FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client ca-certificates && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --user-group --home-dir /tmp --no-create-home mipod
COPY --chmod=755 cloudflared /usr/local/bin/cloudflared
COPY server.py /app/server.py
CMD ["python", "-u", "/app/server.py"]
