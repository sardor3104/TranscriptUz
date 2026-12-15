#!/usr/bin/env sh
# Container entrypoint. Database schema creation happens in app.main
# (Base.metadata.create_all); for large production deployments use Alembic.
set -eu

mkdir -p "${STORAGE_DIR:-/data}"
exec "$@"
