FROM python:3.13-alpine

LABEL org.opencontainers.image.source="https://github.com/feocco/homelab-log-watcher"
LABEL org.opencontainers.image.description="Docker log stream watcher for homelab phone alerts"

# The Docker socket is mounted read-only, so its group cannot be changed at
# runtime. DOCKER_GID must match the host docker group or this user cannot connect.
ARG WATCHER_UID=1000
ARG WATCHER_GID=1000
ARG DOCKER_GID=999

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && addgroup -g ${WATCHER_GID} -S watcher \
    && addgroup -g ${DOCKER_GID} -S docker \
    && adduser -S -D -H -u ${WATCHER_UID} -G watcher watcher \
    && addgroup watcher docker \
    && mkdir -p /app/state \
    && chown watcher:watcher /app/state

COPY --chown=watcher:watcher homelab_log_watcher /app/homelab_log_watcher

ENV LOG_WATCHER_STATE_PATH=/app/state/log-watcher-state.json
ENV LOG_WATCHER_IGNORED_CONTAINERS=homelab-log-watcher
ENV SERVICE_HOST=0.0.0.0
ENV SERVICE_PORT=8093

EXPOSE 8093

USER watcher

CMD ["python", "-m", "homelab_log_watcher"]
