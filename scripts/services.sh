#!/usr/bin/env bash
# Start/stop a throwaway local PostgreSQL + Redis (no Docker needed).
#   scripts/services.sh start|stop|status
# Data lives in ./.data. Alternatively just run `docker compose up -d`.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DATA="$ROOT/.data"
PGBIN="$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1 || true)"
PGBIN="${PGBIN:-$(dirname "$(command -v postgres)")}"
PGPORT="${PGPORT:-5432}"; REDISPORT="${REDISPORT:-6379}"

# postgres refuses to run as root; borrow the 'postgres' OS user if we are root.
as_pg() { if [ "$(id -u)" = 0 ]; then su postgres -s /bin/bash -c "$*"; else bash -c "$*"; fi; }

start() {
  mkdir -p "$DATA"
  if [ "$(id -u)" = 0 ]; then chown -R postgres "$DATA" 2>/dev/null || true; chmod 755 "$ROOT" "$DATA"; fi
  if [ ! -d "$DATA/pg" ]; then as_pg "$PGBIN/initdb -D '$DATA/pg' -A trust >/dev/null"; fi
  as_pg "$PGBIN/pg_ctl -D '$DATA/pg' -o '-p $PGPORT -k /tmp -c listen_addresses=127.0.0.1' -l '$DATA/pg.log' -w start" >/dev/null || true
  as_pg "psql -h 127.0.0.1 -p $PGPORT -d postgres -tc \"SELECT 1 FROM pg_roles WHERE rolname='seatrush'\" | grep -q 1 \
     || psql -h 127.0.0.1 -p $PGPORT -d postgres -c \"CREATE ROLE seatrush LOGIN SUPERUSER PASSWORD 'seatrush'\"" >/dev/null
  as_pg "psql -h 127.0.0.1 -p $PGPORT -d postgres -tc \"SELECT 1 FROM pg_database WHERE datname='seatrush'\" | grep -q 1 \
     || createdb -h 127.0.0.1 -p $PGPORT -O seatrush seatrush"
  if ! redis-cli -p "$REDISPORT" ping >/dev/null 2>&1; then
    redis-server --port "$REDISPORT" --daemonize yes --save "" --appendonly no --dir "$DATA" >/dev/null
  fi
  status
}
stop() {
  as_pg "$PGBIN/pg_ctl -D '$DATA/pg' -m fast stop" 2>/dev/null || true
  redis-cli -p "$REDISPORT" shutdown nosave 2>/dev/null || true
}
status() {
  echo -n "postgres: "; "$PGBIN/pg_isready" -h 127.0.0.1 -p "$PGPORT" || true
  echo -n "redis:    "; redis-cli -p "$REDISPORT" ping || echo "down"
}
"${1:-status}"
