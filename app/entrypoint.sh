#!/bin/sh
set -e

# In Kubernetes, STATIC_PUBLISH_DIR points at the emptyDir shared with the
# nginx sidecar; assets baked into the image are copied there so nginx can
# serve them. Unset (e.g. plain local run), Flask serves /static itself.
if [ -n "$STATIC_PUBLISH_DIR" ]; then
    mkdir -p "$STATIC_PUBLISH_DIR"
    cp -r /app/static/. "$STATIC_PUBLISH_DIR/"
fi

exec gunicorn --bind 0.0.0.0:8000 --workers 2 --access-logfile - app:app
