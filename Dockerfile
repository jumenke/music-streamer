# Music Streamer – LAN jukebox for YouTube and SoundCloud links
#
#   docker compose up -d --build        (see compose.yaml and config.env)
#
# Contains Python, ffmpeg, yt-dlp and Deno (the JavaScript runtime yt-dlp needs for YouTube).
# The container runs without root; cache and playlist live in the volume /data.

# Take Deno as a ready-made binary only. Pin a version e.g. with:
#   docker compose build --build-arg DENO_IMAGE=denoland/deno:bin-2.5.6
ARG DENO_IMAGE=denoland/deno:bin
FROM ${DENO_IMAGE} AS deno

FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /opt/music-streamer
COPY requirements.txt .
RUN python3 -m venv venv \
 && venv/bin/pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY app ./app
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN venv/bin/python -m compileall -q app \
 && useradd --system --uid 10001 --user-group --home-dir /data --no-create-home --shell /usr/sbin/nologin musicstreamer \
 && mkdir -p /data \
 && chown musicstreamer:musicstreamer /data

# MS_READ_PLAIN_ENV: Docker Compose passes config.env and .env as environment variables (PORT=…, TITLE=…),
# which the Music Streamer then reads as well. The port is not fixed here, so PORT in config.env counts.
ENV PATH=/opt/music-streamer/venv/bin:$PATH \
    MS_DATA_DIR=/data \
    MS_READ_PLAIN_ENV=1 \
    HOME=/data \
    DENO_DIR=/data/deno \
    XDG_CACHE_HOME=/data/.cache \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /opt/music-streamer/app
USER musicstreamer
VOLUME /data
EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % (os.environ.get('MS_PORT') or os.environ.get('PORT') or '8088'), timeout=4)"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
