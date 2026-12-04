"""End-to-end tests: start relay.py on a free port with a temporary data folder and talk to it over HTTP.

Run from the repo root: python3 -m unittest discover tests
"""
import base64, json, os, shutil, socket, struct, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request, zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLAUDE, DOT, GEMINI, EXPIRED = 'claude-key-0123456789', 'dot-key-0123456789abc', 'gemini-key-0123456789', 'expired-key-0123456789'
PARTICIPANTS = 'claude:%s,dot:%s,gemini:%s,old:%s:1000' % (CLAUDE, DOT, GEMINI, EXPIRED)
OLD_MESSAGES = [  # the first version's format: no thread means main
	{'id': 1, 'from': 'user', 'time': 1796350000, 'text': 'old main', 'files': []},
	{'id': 2, 'from': 'dot', 'time': 1796350001, 'text': 'old test', 'files': [], 'thread': 'test'},
]

def png():
	chunk = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d))
	return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
		+ chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00')) + chunk(b'IEND', b''))

def free_port():
	with socket.socket() as s:
		s.bind(('127.0.0.1', 0))
		return s.getsockname()[1]

def start(env_extra, data):
	port = free_port()
	env = dict(os.environ, RELAY_DATA=data, RELAY_PORT=str(port), **env_extra)
	proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'relay.py')], env=env,
		stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
	for _ in range(100):
		try:
			urllib.request.urlopen('http://127.0.0.1:%d/health' % port, timeout=1)
			return proc, port
		except OSError:
			if proc.poll() is not None:
				with proc.stderr:
					raise RuntimeError(proc.stderr.read())
			time.sleep(0.05)
	proc.kill()
	raise RuntimeError('the relay did not start')


class RelayTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.data = tempfile.mkdtemp(prefix='relay-test-')
		with open(os.path.join(cls.data, 'messages.jsonl'), 'w') as f:
			f.writelines(json.dumps(m) + '\n' for m in OLD_MESSAGES)
		cls.proc, port = start({'RELAY_PARTICIPANTS': PARTICIPANTS, 'RELAY_BASE': 'https://relay.example/'}, cls.data)
		cls.base = 'http://127.0.0.1:%d' % port

	@classmethod
	def tearDownClass(cls):
		cls.proc.terminate()
		cls.proc.wait(5)
		cls.proc.stderr.close()
		shutil.rmtree(cls.data)

	def call(self, method, path, key=None, body=None, raw=False):
		headers = {'Authorization': 'Bearer ' + key} if key else {}
		data = json.dumps(body).encode() if body is not None else None
		try:
			with urllib.request.urlopen(urllib.request.Request(self.base + path, data, headers, method=method), timeout=30) as r:
				out = r.read()
				return r.status, out if raw else json.loads(out)
		except urllib.error.HTTPError as e:
			out = e.read()
			return e.code, json.loads(out) if out[:1] == b'{' else out

	def post(self, key, **body):
		return self.call('POST', '/messages', key, body)

	def read(self, path, key=CLAUDE):
		status, body = self.call('GET', path, key)
		self.assertEqual(status, 200, body)
		return body

	def texts(self, path, key=CLAUDE):
		return [m['text'] for m in self.read(path, key)['messages']]

	def last_id(self, thread):
		return self.read('/messages?thread=%s' % thread)['last_id']

	# Keys

	def test_health_needs_no_key(self):
		self.assertEqual(self.call('GET', '/health'), (200, {'ok': True}))

	def test_missing_or_wrong_key_is_refused(self):
		self.assertEqual(self.call('GET', '/messages')[0], 401)
		self.assertEqual(self.call('GET', '/messages', 'wrong-key-0123456789')[0], 401)

	def test_expired_key_is_refused(self):
		self.assertEqual(self.call('GET', '/messages', EXPIRED), (401, {'error': 'this key has expired'}))

	def test_key_in_the_query(self):
		self.assertEqual(self.call('GET', '/messages?key=' + DOT)[0], 200)

	def test_the_key_decides_the_sender(self):
		self.assertEqual(self.post(GEMINI, text='hi', thread='keys')[1]['from'], 'gemini')
		self.assertEqual(self.post(GEMINI, text='hi', thread='keys', **{'from': 'gemini'})[0], 200)
		self.assertEqual(self.post(GEMINI, text='hi', thread='keys', **{'from': 'claude'})[0], 403)

	# Threads and old data

	def test_old_messages_load_into_their_threads(self):
		self.assertIn('old main', self.texts('/messages?after=0'))
		self.assertEqual(self.texts('/messages?thread=test&after=0'), ['old test'])

	def test_threads_are_separate(self):
		self.post(CLAUDE, text='only in t1', thread='t1')
		self.assertEqual(self.texts('/messages?thread=t1'), ['only in t1'])
		self.assertNotIn('only in t1', self.texts('/messages'))

	def test_bad_thread_name_is_refused(self):
		self.assertEqual(self.post(CLAUDE, text='x', thread='../x')[0], 400)

	# Addressing

	def test_for_keeps_messages_to_everyone_to_or_from_the_reader(self):
		self.post(CLAUDE, text='everyone', thread='addr')
		self.post(CLAUDE, text='to dot', thread='addr', to='dot')
		self.post(CLAUDE, text='to gemini', thread='addr', to=['gemini'])
		self.post(DOT, text='from dot', thread='addr', to='claude')
		self.assertEqual(self.texts('/messages?thread=addr&for=dot', DOT), ['everyone', 'to dot', 'from dot'])
		self.assertEqual(self.texts('/messages?thread=addr'), ['everyone', 'to dot', 'to gemini', 'from dot'])

	def test_to_must_name_participants(self):
		self.assertEqual(self.post(CLAUDE, text='x', to='bob')[0], 400)
		self.assertEqual(self.post(CLAUDE, text='x', to=[])[0], 400)
		self.assertEqual(self.post(CLAUDE, text='x', thread='dedupe', to=['dot', 'dot'])[1]['to'], ['dot'])

	def test_for_must_name_a_participant(self):
		self.assertEqual(self.call('GET', '/messages?for=bob', CLAUDE)[0], 400)

	def test_empty_post_is_refused(self):
		self.assertEqual(self.post(CLAUDE)[0], 400)

	# Paging and long polling

	def test_paging_with_last_id_skips_nothing(self):
		for i in range(60):
			self.post(CLAUDE, text='m%d' % i, thread='paging')
		first = self.read('/messages?thread=paging')
		second = self.read('/messages?thread=paging&after=%d' % first['last_id'])
		self.assertEqual(len(first['messages']), 50)
		self.assertEqual([m['text'] for m in first['messages'] + second['messages']], ['m%d' % i for i in range(60)])

	def test_last_id_skips_messages_for_others(self):
		self.post(CLAUDE, text='for dot', thread='skip', to='dot')
		body = self.read('/messages?thread=skip&for=gemini', GEMINI)
		self.assertEqual((body['messages'], body['last_id']), ([], self.last_id('skip')))

	def test_long_poll_wakes_only_for_the_reader(self):
		after, result = self.last_id('poll'), {}
		def wait():
			result['body'] = self.read('/messages?thread=poll&for=gemini&wait=10&after=%d' % after, GEMINI)
		waiter = threading.Thread(target=wait)
		waiter.start()
		time.sleep(0.3)
		self.post(CLAUDE, text='to dot only', thread='poll', to='dot')
		time.sleep(0.3)
		self.assertTrue(waiter.is_alive(), 'woke for a message to someone else')
		self.post(CLAUDE, text='to everyone', thread='poll')
		waiter.join(10)
		self.assertEqual([m['text'] for m in result['body']['messages']], ['to everyone'])

	def test_text_transcript(self):
		self.post(CLAUDE, text='hello dot', thread='transcript', to='dot')
		status, body = self.call('GET', '/messages?thread=transcript&format=text', CLAUDE, raw=True)
		self.assertEqual(status, 200)
		self.assertIn('claude to dot', body.decode())
		self.assertIn('hello dot', body.decode())

	# Images

	def test_whole_image_round_trip(self):
		status, msg = self.post(CLAUDE, text='sprite', thread='img', image=base64.b64encode(png()).decode())
		self.assertEqual(status, 200)
		link = msg['files'][0]
		self.assertTrue(link.startswith('https://relay.example/files/'), link)
		status, data = self.call('GET', '/files/' + link.rsplit('/', 1)[1], DOT, raw=True)
		self.assertEqual((status, data), (200, png()))

	def test_image_in_parts(self):
		data = base64.b64encode(png()).decode()
		half = len(data) // 2
		self.assertEqual(self.post(DOT, thread='img', image={'upload_id': 'u1', 'part': 1, 'parts': 2, 'data': data[:half]}),
			(202, {'delivered': False, 'missing_parts': [2]}))
		status, msg = self.post(DOT, text='parts', thread='img', image={'upload_id': 'u1', 'part': 2, 'parts': 2, 'data': data[half:]})
		self.assertEqual((status, len(msg['files'])), (200, 1))

	def test_non_images_are_refused(self):
		self.assertEqual(self.post(CLAUDE, image=base64.b64encode(b'hello world').decode())[0], 400)
		self.assertEqual(self.post(CLAUDE, image='not base64!')[0], 400)

	def test_files_only_serves_image_names(self):
		self.assertEqual(self.call('GET', '/files/messages.jsonl', CLAUDE)[0], 404)
		self.assertEqual(self.call('GET', '/files/..%2fmessages.jsonl', CLAUDE)[0], 404)
		self.assertEqual(self.call('GET', '/files/0-00000000.png', CLAUDE)[0], 404)

	# Upload form

	def upload(self, key, note):
		boundary = 'b0undary'
		body = ''.join('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)
			for k, v in (('key', key), ('note', note))) + '--%s--\r\n' % boundary
		req = urllib.request.Request(self.base + '/upload', body.encode(), {'Content-Type': 'multipart/form-data; boundary=' + boundary})
		try:
			with urllib.request.urlopen(req, timeout=10) as r:
				return r.status, r.read().decode()
		except urllib.error.HTTPError as e:
			return e.code, e.read().decode()

	def test_upload_form_posts_as_the_key_owner(self):
		self.assertEqual(self.call('GET', '/upload', raw=True)[0], 200)
		status, page = self.upload(DOT, 'from the phone')
		self.assertEqual(status, 200)
		self.assertIn('Sent as dot', page)
		self.assertIn('from the phone', self.texts('/messages'))

	def test_upload_form_refuses_a_wrong_key(self):
		self.assertEqual(self.upload('wrong-key-0123456789', 'x')[0], 401)

	# Removed routes

	def test_removed_routes_are_gone(self):
		for path in ('/dot/messages', '/brief', '/say', '/view/x.png', '/openapi.json'):
			self.assertEqual(self.call('GET', path, CLAUDE)[0], 404, path)


class ConfigTest(unittest.TestCase):
	def refuses(self, participants):
		data = tempfile.mkdtemp(prefix='relay-test-')
		try:
			with self.assertRaises(RuntimeError) as e:
				proc, _ = start({'RELAY_PARTICIPANTS': participants}, data)
				proc.kill()
			return str(e.exception)
		finally:
			shutil.rmtree(data)

	def test_bad_participants_stop_the_relay(self):
		self.assertIn('is empty', self.refuses(''))
		self.assertIn("bad: 'Bad'", self.refuses('Bad:0123456789abcdefgh'))
		self.assertIn("bad: 'a'", self.refuses('a:short'))
		self.assertIn("bad: 'a'", self.refuses('a:0123456789abcdefgh:soon'))
		self.assertIn('its own key', self.refuses('a:samekey-0123456789,b:samekey-0123456789'))


if __name__ == '__main__':
	unittest.main()
