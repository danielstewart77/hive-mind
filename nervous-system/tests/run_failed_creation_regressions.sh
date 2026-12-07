#!/bin/sh
# Disposable PostgreSQL + ASGI regressions. Run as an authorized Docker owner.
# Supply an absolute isolated checkout path. No production DSN or volume is read.
set -eu
worktree=${1:?Usage: sh run_failed_creation_regressions.sh /absolute/isolated/checkout}
case "$worktree" in /*) ;; *) echo 'Checkout must be absolute' >&2; exit 2 ;; esac
hive_data="$worktree/modules/hive-data"
[ -f "$hive_data/hive_data/core.py" ] || { echo 'The checkout must contain modules/hive-data' >&2; exit 2; }
suffix="$$"
network="atlas-failed-create-test-$suffix"
pg="atlas-failed-create-pg-$suffix"
runner="atlas-failed-create-runner-$suffix"
cleanup() {
    sudo -n docker rm -f "$runner" "$pg" >/dev/null 2>&1 || true
    sudo -n docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT HUP INT TERM
sudo -n docker network create "$network" >/dev/null
# Trust only inside this private, unpublished, throwaway instance. No secrets.
sudo -n docker run -d --name "$pg" --network "$network" --network-alias scratch-pg \
    -e POSTGRES_HOST_AUTH_METHOD=trust --tmpfs /var/lib/postgresql/data \
    pgvector/pgvector:pg17 >/dev/null
ready=0
for attempt in $(seq 1 30); do
    if sudo -n docker exec "$pg" pg_isready -U postgres >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
[ "$ready" = 1 ] || { echo 'Private Postgres did not become ready' >&2; exit 1; }
sudo -n docker run --rm --name "$runner" --network "$network" \
    -v "$worktree:/worktree:ro" -v "$hive_data:/hive-data:ro" \
    -e HIVE_DATA_TEST_ADMIN_DSN=postgresql://postgres@scratch-pg/postgres \
    -e HIVE_DATABASE_URL=postgresql://postgres@scratch-pg/postgres \
    -e PYTHONPATH=/hive-data:/worktree/nervous-system:/worktree:/worktree/modules/hive-surfaces \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -w /worktree/nervous-system --entrypoint sh python:3.12-slim -c '
        set -eu
        python -m venv /tmp/test-venv
        /tmp/test-venv/bin/pip install -q pytest pytest-asyncio aiohttp fastapi httpx requests asyncpg pyyaml python-dotenv
        /tmp/test-venv/bin/python -m pytest -q -p no:cacheprovider \
            tests/test_failed_session_creation.py tests/test_failed_session_creation_pg.py \
            tests/test_failed_session_creation_asgi.py tests/test_creation_publication_arbitration.py \
            tests/test_pending_creation_destructive_guards.py
    '
