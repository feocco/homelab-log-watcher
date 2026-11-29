FROM python:3.13-alpine

LABEL org.opencontainers.image.source="https://github.com/feocco/homelab-log-watcher"
LABEL org.opencontainers.image.description="Docker log stream watcher for homelab phone alerts"

ARG WATCHER_UID=1000
ARG WATCHER_GID=1000
ARG DOCKER_GID=999

WORKDIR /app

COPY requirements.txt /app/requirements.txt
COPY scripts/provision-watcher-user.sh /tmp/provision-watcher-user.sh
RUN chmod 755 /tmp/provision-watcher-user.sh \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && WATCHER_UID="${WATCHER_UID}" \
       WATCHER_GID="${WATCHER_GID}" \
       DOCKER_GID="${DOCKER_GID}" \
       /tmp/provision-watcher-user.sh \
    && rm /tmp/provision-watcher-user.sh \
    && mkdir -p /app/state \
    && chown "${WATCHER_UID}:${WATCHER_GID}" /app/state

COPY --chown=${WATCHER_UID}:${WATCHER_GID} homelab_log_watcher /app/homelab_log_watcher

ENV LOG_WATCHER_STATE_PATH=/app/state/log-watcher-state.json
ENV LOG_WATCHER_IGNORED_CONTAINERS=homelab-log-watcher
ENV SERVICE_HOST=0.0.0.0
ENV SERVICE_PORT=8093

EXPOSE 8093

USER ${WATCHER_UID}

CMD ["python", "-m", "homelab_log_watcher"]
