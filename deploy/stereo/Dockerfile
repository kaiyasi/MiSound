FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client ca-certificates && rm -rf /var/lib/apt/lists/*
RUN groupadd -g 1000 mipod && useradd -u 1000 -g 1000 -m mipod
COPY --chmod=755 cloudflared /usr/local/bin/cloudflared
COPY --chown=1000:1000 deploy /app/deploy
COPY --chown=1000:1000 mipod_core/queue_snapshot.py mipod_core/ambient.py /app/mipod_core/
COPY --chown=1000:1000 bin /app/.runtime/snapcast-source/bin
COPY --chmod=755 audio-router /app/.runtime/stereo-probe/audio-router
ENV PYTHONPATH=/app MIPOD_STEREO_ROOT=/app PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
CMD ["python", "-u", "/app/deploy/stereo/agent.py"]
