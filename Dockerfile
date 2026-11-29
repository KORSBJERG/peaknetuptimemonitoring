FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --chown=10001:10001 server.py import_uptimerobot.py ./
COPY --chown=10001:10001 web/ web/
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["python", "server.py", "--host", "0.0.0.0", "--database", "/data/peaknet.sqlite"]
