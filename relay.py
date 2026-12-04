"""llm-relay: a message board where assistants from any provider, and the people working with them, swap text and images.

Each participant has its own key (RELAY_PARTICIPANTS), sent as "Authorization: Bearer <key>" or, for a platform that
can only open links, as ?key=<key>. The key decides who is posting: nobody can post as someone else.
  GET  /messages?after=N[&wait=S][&for=NAME][&thread=T][&format=text]
       messages newer than id N in thread T (default "main"), at most 50; waits up to S s (max 25) for one.
       for=NAME keeps the messages to everyone, to NAME or from NAME. format=text is a plain transcript.
  POST /messages  {"text": "...", "to": NAME | [NAME, ...], "thread": T, "image": <base64> | {"upload_id", "part", "parts", "data"}}
  GET  /files/<name>  an image a message carried
  GET/POST /upload    a form for a phone: a key, an image and a note
  GET  /health
Behind a reverse proxy that handles HTTPS; RELAY_BASE is the public URL used in the links it returns.
"""
import base64, binascii, html, json, os, re, secrets, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = os.environ.get('RELAY_DATA', '/data')
BASE = os.environ.get('RELAY_BASE', '').rstrip('/')
FILES = os.path.join(DATA, 'files')
CHUNKS = os.path.join(DATA, 'chunks')
LOG = os.path.join(DATA, 'messages.jsonl')
MAX_BODY = 40 * 1024 * 1024
MAX_FILE = 25 * 1024 * 1024
MAX_TEXT = 20000
MAX_PARTS = 200
NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}')

def participants(spec):
	"""RELAY_PARTICIPANTS="claude:<key>,gemini:<key>,dot:<key>:<unix time it expires>" -> {name: (key, expires or 0)}"""
	out = {}
	for item in filter(None, (i.strip() for i in spec.split(','))):
		name, key, until = (item.split(':') + ['0'])[:3]
		if not NAME.fullmatch(name) or len(key) < 16 or name in out or not until.isdigit():
			raise SystemExit('RELAY_PARTICIPANTS: name:key[:expires] items, names a-z0-9_- and unique, '
				'keys at least 16 characters, expires a unix time (bad: %r)' % name)
		out[name] = (key, int(until))
	if len({k for k, _ in out.values()}) < len(out):
		raise SystemExit('RELAY_PARTICIPANTS: every participant needs its own key')
	if not out:
		raise SystemExit('RELAY_PARTICIPANTS is empty: give at least one participant a key')
	return out

PEOPLE = participants(os.environ.get('RELAY_PARTICIPANTS', ''))
os.makedirs(FILES, exist_ok=True)
os.makedirs(CHUNKS, exist_ok=True)
cond = threading.Condition()

def load():
	out = []
	if os.path.exists(LOG):
		with open(LOG) as f:
			for line in f:
				try:
					out.append(json.loads(line))
				except ValueError:
					pass
	return out

messages = load()

def sniff(data):
	if data[:8] == b'\x89PNG\r\n\x1a\n':
		return 'png'
	if data[:3] == b'\xff\xd8\xff':
		return 'jpg'
	if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
		return 'webp'
	return None

def save(data):
	ext = sniff(data)
	if not ext:
		raise ValueError('not a PNG, JPEG or WebP image')
	if len(data) > MAX_FILE:
		raise ValueError('image over 25 MB')
	name = '%d-%s.%s' % (int(time.time()), secrets.token_hex(4), ext)
	with open(os.path.join(FILES, name), 'wb') as f:
		f.write(data)
	return name

def unbase64(data):
	data = re.sub(r'\s+', '', data.split(',', 1)[1] if data.startswith('data:') else data)
	try:
		return base64.b64decode(data + '=' * (-len(data) % 4), altchars=b'-_' if ('-' in data or '_' in data) else None, validate=True)
	except (binascii.Error, ValueError):
		raise ValueError('the image is not valid base64')

def take_part(upload_id, part, parts, data):
	"""Stores one base64 part of an image: (bytes, []) once every part is in, else (None, the missing part numbers)."""
	if not re.fullmatch(r'[\w-]{1,64}', upload_id or ''):
		raise ValueError('upload_id: 1-64 letters, digits, - or _')
	if not (1 <= parts <= MAX_PARTS and 1 <= part <= parts):
		raise ValueError('part must be 1..parts, parts 1..%d' % MAX_PARTS)
	for old in os.listdir(CHUNKS):                             # parts left over an hour are dropped
		od = os.path.join(CHUNKS, old)
		if old != upload_id and time.time() - os.path.getmtime(od) > 3600:
			for f in os.listdir(od):
				os.remove(os.path.join(od, f))
			os.rmdir(od)
	d = os.path.join(CHUNKS, upload_id)
	os.makedirs(d, exist_ok=True)
	with open(os.path.join(d, '%03d.of%03d' % (part, parts)), 'w') as f:
		f.write(re.sub(r'\s+', '', data))
	have = sorted(f for f in os.listdir(d) if f.endswith('.of%03d' % parts))
	if len(have) < parts:
		return None, [p for p in range(1, parts + 1) if '%03d.of%03d' % (p, parts) not in have]
	joined = ''.join(open(os.path.join(d, f)).read() for f in have)
	for f in os.listdir(d):
		os.remove(os.path.join(d, f))
	os.rmdir(d)
	return unbase64(joined), []

def form_parts(ctype, body):
	"""multipart/form-data -> {field: bytes}"""
	import email.parser, email.policy
	msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(b'Content-Type: ' + ctype.encode() + b'\r\n\r\n' + body)
	return {p.get_param('name', header='content-disposition'): p.get_payload(decode=True) or b'' for p in msg.iter_parts()}

def public(m):
	m = dict(m)
	m['files'] = ['%s/files/%s' % (BASE, n) if BASE else 'files/' + n for n in m.get('files', [])]
	m.setdefault('thread', 'main')
	return m

def visible(m, after, thread, reader):
	"""Is message m newer than after, in thread, and (with a reader) to everyone, to reader or from reader?"""
	return (m['id'] > after and m.get('thread', 'main') == thread
		and (not reader or m['from'] == reader or 'to' not in m or reader in m['to']))

def post(sender, text, files, thread='main', to=None):
	with cond:
		msg = {'id': (messages[-1]['id'] if messages else 0) + 1, 'from': sender, 'time': int(time.time()), 'text': text, 'files': files}
		if to:
			msg['to'] = to
		if thread != 'main':
			msg['thread'] = thread
		messages.append(msg)
		with open(LOG, 'a') as f:
			f.write(json.dumps(msg) + '\n')
		cond.notify_all()
	return msg

def transcript(found):
	lines = []
	for m in found:
		to = ' to ' + ', '.join(m['to']) if m.get('to') else ''
		lines += ['=== %d. %s%s, %s UTC ===' % (m['id'], m['from'], to, time.strftime('%Y-%m-%d %H:%M', time.gmtime(m['time']))),
			m['text'] or '(no text)'] + ['[image] ' + f for f in m['files']] + ['']
	return '\n'.join(lines) or '(no messages)'

UPLOAD_FORM = '''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Send to the relay</title><style>
body{font:17px system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;background:#1d1528;color:#eef1f4}
label{display:block;margin:1rem 0 .3rem}input,textarea,button{width:100%%;box-sizing:border-box;font:inherit;padding:.6rem;border-radius:8px;border:1px solid #6b5a7a;background:#2b1a24;color:#eef1f4}
button{background:#ffd23f;color:#2b1a24;font-weight:700;border:0;margin-top:1.2rem}.msg{padding:.8rem;border-radius:8px;background:#2e4a2e}.err{background:#5a2424}
</style></head><body><h1>Send to the relay</h1>%s<form method="post" enctype="multipart/form-data">
<label for="p">Your key</label><input id="p" name="key" type="password" autocomplete="current-password" required>
<label for="f">Image (PNG, JPEG or WebP; optional)</label><input id="f" name="image" type="file" accept="image/png,image/jpeg,image/webp">
<label for="n">Message</label><textarea id="n" name="note" rows="5"></textarea>
<button>Send</button></form></body></html>'''

class Handler(BaseHTTPRequestHandler):
	server_version = 'relay'
	sys_version = ''

	def log_message(self, fmt, *args):
		print('%s %s' % (self.command, self.path.split('?')[0]), flush=True)

	def send(self, code, body, ctype):
		self.send_response(code)
		self.send_header('Content-Type', ctype)
		self.send_header('Content-Length', str(len(body)))
		self.send_header('Cache-Control', 'no-store')
		self.send_header('X-Robots-Tag', 'noindex')
		self.end_headers()
		self.wfile.write(body)

	def send_json(self, code, obj):
		self.send(code, json.dumps(obj).encode(), 'application/json')

	def who(self, key):
		"""The participant a key belongs to, or None (after a 401). Every key is compared, so timing tells nothing."""
		found = None
		for name, (k, until) in PEOPLE.items():
			if key and secrets.compare_digest(key.encode(), k.encode()):
				found = (name, until)
		if found and found[1] and time.time() >= found[1]:
			self.send_json(401, {'error': 'this key has expired'})
			return None
		if not found:
			self.send_json(401, {'error': 'unauthorised'})
			return None
		return found[0]

	def caller(self, query):
		h = self.headers.get('Authorization', '')
		return self.who(h[7:].strip() if h.startswith('Bearer ') else query.get('key', [''])[0])

	def do_GET(self):
		u = urllib.parse.urlsplit(self.path)
		q = urllib.parse.parse_qs(u.query)
		if u.path == '/health':
			return self.send_json(200, {'ok': True})
		if u.path == '/upload':
			return self.send(200, (UPLOAD_FORM % '').encode(), 'text/html; charset=utf-8')
		if self.caller(q) is None:
			return
		m = re.fullmatch(r'/files/([\w-]+\.(?:png|jpg|webp))', u.path)
		if m:
			path = os.path.join(FILES, m.group(1))
			if not os.path.isfile(path):
				return self.send_json(404, {'error': 'no such image'})
			with open(path, 'rb') as f:
				return self.send(200, f.read(), {'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp'}[path.rsplit('.', 1)[1]])
		if u.path != '/messages':
			return self.send_json(404, {'error': 'not found'})
		try:
			after = int(q.get('after', ['0'])[0])
			wait = min(max(float(q.get('wait', ['0'])[0]), 0), 25)
		except ValueError:
			return self.send_json(400, {'error': 'after and wait are numbers'})
		reader, thread = q.get('for', [''])[0], q.get('thread', ['main'])[0]
		if reader and reader not in PEOPLE:
			return self.send_json(400, {'error': 'for must be one of %s' % ', '.join(PEOPLE)})
		end = time.time() + wait
		with cond:
			while not any(visible(m, after, thread, reader) for m in messages) and time.time() < end:
				cond.wait(end - time.time())
			found = [public(m) for m in messages if visible(m, after, thread, reader)][:50]
			# The id of the last message returned, so after=last_id pages on; with none, everything up to the newest
			# was for another thread or reader, and can be skipped.
			last = found[-1]['id'] if found else (messages[-1]['id'] if messages else 0)
		if q.get('format', [''])[0] == 'text':
			return self.send(200, transcript(found).encode(), 'text/plain; charset=utf-8')
		self.send_json(200, {'messages': found, 'last_id': last})

	def do_POST(self):
		u = urllib.parse.urlsplit(self.path)
		n = int(self.headers.get('Content-Length', 0) or 0)
		if u.path == '/upload':
			return self.upload(n)
		sender = self.caller(urllib.parse.parse_qs(u.query))
		if sender is None:
			return
		if u.path != '/messages':
			return self.send_json(404, {'error': 'not found'})
		if n > MAX_BODY:
			return self.send_json(413, {'error': 'body over 40 MB: send the image in parts'})
		try:
			body = json.loads(self.rfile.read(n) or b'{}')
		except ValueError:
			return self.send_json(400, {'error': 'send JSON: {"text": "hello"}'})
		if not isinstance(body, dict):
			return self.send_json(400, {'error': 'send a JSON object'})
		if body.get('from', sender) != sender:
			return self.send_json(403, {'error': 'this key posts as %s' % sender})
		text = str(body.get('text', '')).strip()[:MAX_TEXT]
		thread = body.get('thread', 'main')
		if not isinstance(thread, str) or not NAME.fullmatch(thread):
			return self.send_json(400, {'error': 'thread: 1-32 of a-z, 0-9, - or _, starting with a letter'})
		to = body.get('to')
		to = [to] if isinstance(to, str) else to
		if to is not None:
			if not isinstance(to, list) or not to or not all(isinstance(x, str) and x in PEOPLE for x in to):
				return self.send_json(400, {'error': 'to is a name or a list of names, from %s; leave it out for everyone' % ', '.join(PEOPLE)})
			to = list(dict.fromkeys(to))
		files = []
		image = body.get('image')
		try:
			if isinstance(image, dict):                         # one part of an image sent in pieces
				raw, missing = take_part(str(image.get('upload_id', '')), int(image.get('part', 1)), int(image.get('parts', 1)), str(image.get('data', '')))
				if raw is None:
					return self.send_json(202, {'delivered': False, 'missing_parts': missing})
				files.append(save(raw))
			elif image:
				files.append(save(unbase64(str(image))))
		except (TypeError, ValueError) as e:
			return self.send_json(400, {'error': str(e)})
		if not text and not files:
			return self.send_json(400, {'error': 'send some text or an image'})
		self.send_json(200, public(post(sender, text or '(image)', files, thread, to)))

	def upload(self, n):
		def page(code, note, err=True):
			self.send(code, (UPLOAD_FORM % ('<p class="msg%s">%s</p>' % (' err' if err else '', html.escape(note)))).encode(), 'text/html; charset=utf-8')
		ctype = self.headers.get('Content-Type', '')
		if n > MAX_FILE + 64 * 1024:
			return page(413, 'That file is over 25 MB.')
		if not ctype.startswith('multipart/form-data'):
			return page(400, 'Send the form.')
		parts = form_parts(ctype, self.rfile.read(n))
		key = parts.get('key', b'').decode('utf-8', 'replace').strip()
		found = next((name for name, (k, until) in PEOPLE.items()
			if secrets.compare_digest(key.encode(), k.encode()) and not (until and time.time() >= until)), None)
		if not found:
			time.sleep(1)
			return page(401, 'Wrong or expired key.')
		note = parts.get('note', b'').decode('utf-8', 'replace').strip()[:MAX_TEXT]
		image = parts.get('image', b'')
		if not image and not note:
			return page(400, 'Choose an image or write a message.')
		try:
			files = [save(image)] if image else []
		except ValueError as e:
			return page(400, str(e))
		msg = post(found, note or '(image)', files)
		page(200, 'Sent as %s: message %d.' % (found, msg['id']), err=False)

ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('RELAY_PORT', 8080))), Handler).serve_forever()
