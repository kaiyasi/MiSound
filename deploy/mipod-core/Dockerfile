FROM python:3.12.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY mipod_core/login-requirements.txt /tmp/login-requirements.txt
RUN python -B -m pip install \
        --disable-pip-version-check \
        --no-cache-dir \
        --no-compile \
        -r /tmp/login-requirements.txt \
    && rm /tmp/login-requirements.txt \
    && groupadd --gid 10001 mipod \
    && useradd \
        --uid 10001 \
        --gid mipod \
        --no-create-home \
        --home-dir /nonexistent \
        --shell /usr/sbin/nologin \
        mipod \
    && mkdir -p /var/lib/mipod-core \
    && chown 10001:10001 /var/lib/mipod-core

# Application code and every web file the server maps (legacy UI, v2 UI, fonts, backgrounds).
COPY --chown=10001:10001 mipod_core/ /app/mipod_core/

USER 10001:10001
EXPOSE 18765
ENTRYPOINT ["python", "-B", "-m", "mipod_core.http_server"]
