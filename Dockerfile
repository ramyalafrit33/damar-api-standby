# DAMAR BOT HOSTING API — standby image for a container host (Back4App).
#
# This image runs the API exactly as the primary does, but with the process-local
# runtime instead of the Docker daemon: a container host has no docker.sock. Every
# setting arrives through environment variables; nothing secret is baked in. The
# database is the same Neon database, and the runtime lease in it decides which
# instance actually runs bot processes, so two of these containers never spawn the
# same bot twice.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DAMAR_RUNTIME=local \
    DAMAR_DATA_DIR=/data \
    PORT=8000

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv/damar
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY schema.sql ./

RUN useradd -m -u 10001 damar && mkdir -p /data && chown -R 10001:10001 /data /srv/damar
USER 10001

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"

# One worker on purpose: the supervisor thread, the watchdog and the runtime lease all
# live inside this process, and a second worker would be a second instance competing
# for the same lease for no benefit.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips '*'"]
