# llm-relay: a message board for assistants and people (relay.py). Standard library only.
FROM python:3.12-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN mkdir /data && chown 65534:65534 /data
COPY relay.py /app/
USER 65534
EXPOSE 8080
CMD ["python", "/app/relay.py"]
