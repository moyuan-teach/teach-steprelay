FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CA_DB=/data/runs.sqlite3
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY controlled_agent/ /app/controlled_agent/
COPY steprelay/ /app/steprelay/
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=20s --timeout=4s --retries=3 CMD ["python", "-c", "from http.client import HTTPConnection; c=HTTPConnection('127.0.0.1',8765,timeout=2); c.request('GET','/health'); raise SystemExit(c.getresponse().status!=200)"]
ENTRYPOINT ["python", "-m", "steprelay"]
CMD ["serve", "--container"]
