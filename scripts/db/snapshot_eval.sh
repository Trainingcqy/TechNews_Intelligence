#!/usr/bin/env bash
set -euo pipefail

# Builds a frozen evaluation database from the news schema of the configured database.
# Usage:
#   bash scripts/db/snapshot_eval.sh <name>

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
COMMON_LIB="${SCRIPT_DIR}/common.sh"
SCHEMA_SQL="${REPO_ROOT}/sql/public.sql"
NAME_PATTERN='^eval_[a-z0-9_]+$'

usage() {
  cat <<'EOF'
Usage:
  bash scripts/db/snapshot_eval.sh <name>

Dumps the news schema of the configured database to ${BACKUP_DIR:-~/backups}/<name>.dump
and restores it into a new database <name> in the same PostgreSQL instance.
<name> must match ^eval_[a-z0-9_]+$. The new database also gets sql/public.sql
and a public.eval_snapshot row, which marks it as an evaluation snapshot.
EOF
}

if [[ ! -f "${COMMON_LIB}" ]]; then
  echo "Missing common helper: ${COMMON_LIB}" >&2
  exit 1
fi
source "${COMMON_LIB}"

SNAPSHOT_NAME=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      if [[ -n "${SNAPSHOT_NAME}" ]]; then
        echo "Unexpected argument: $1" >&2
        usage >&2
        exit 1
      fi
      SNAPSHOT_NAME="$1"
      ;;
  esac
  shift
done

if [[ -z "${SNAPSHOT_NAME}" ]]; then
  usage >&2
  exit 1
fi
if [[ ! "${SNAPSHOT_NAME}" =~ ${NAME_PATTERN} ]]; then
  db_die "Invalid snapshot name '${SNAPSHOT_NAME}': it must match ${NAME_PATTERN}"
fi
# PostgreSQL truncates longer identifiers, so the database would get a different name.
if [[ ${#SNAPSHOT_NAME} -gt 63 ]]; then
  db_die "Invalid snapshot name '${SNAPSHOT_NAME}': it must be at most 63 characters"
fi

db_require_file "${SCHEMA_SQL}" "schema DDL SQL"

db_init_runtime "${REPO_ROOT}"
db_ensure_postgres_running

SOURCE_DB="${DB_NAME}"
DUMP_DIR="${BACKUP_DIR:-$HOME/backups}"
DUMP_FILE="${DUMP_DIR}/${SNAPSHOT_NAME}.dump"

# common.sh's db_psql_file always connects to DB_NAME; this script works on two databases.
psql_db() {
  local db="$1"
  shift
  (
    cd "${REPO_ROOT}"
    "${COMPOSE_CMD[@]}" exec -T postgres \
      psql -X -v ON_ERROR_STOP=1 -U "${DB_USER}" -d "${db}" "$@"
  )
}

exists="$(psql_db "${SOURCE_DB}" -At -c "SELECT 1 FROM pg_database WHERE datname = '${SNAPSHOT_NAME}'")"
if [[ -n "${exists}" ]]; then
  db_die "Database ${SNAPSHOT_NAME} already exists."
fi

mkdir -p "${DUMP_DIR}"
if [[ -e "${DUMP_FILE}" ]]; then
  db_die "Dump file already exists: ${DUMP_FILE}"
fi

echo "Dumping schema news of ${SOURCE_DB} to ${DUMP_FILE}..."
if ! (
  cd "${REPO_ROOT}"
  "${COMPOSE_CMD[@]}" exec -T postgres \
    pg_dump -Fc -n news -U "${DB_USER}" -d "${SOURCE_DB}"
) >"${DUMP_FILE}"; then
  rm -f "${DUMP_FILE}"
  db_die "pg_dump failed; removed the partial dump file."
fi

on_exit() {
  local status=$?
  if [[ ${status} -ne 0 ]]; then
    cat >&2 <<EOF

Snapshot ${SNAPSHOT_NAME} failed after its dump was written. Nothing was removed; if database
${SNAPSHOT_NAME} exists, it is incomplete. To clean up, run in database ${SOURCE_DB}:
  DROP DATABASE IF EXISTS ${SNAPSHOT_NAME};
and delete the dump file:
  ${DUMP_FILE}
EOF
  fi
}
trap on_exit EXIT

# Taken after the dump finishes: evaluation pins its clock to taken_at, so every row in the
# snapshot must be no later than it.
TAKEN_AT="$(psql_db "${SOURCE_DB}" -At -c "SELECT now()")"

echo "Creating database ${SNAPSHOT_NAME}..."
psql_db "${SOURCE_DB}" -c "CREATE DATABASE ${SNAPSHOT_NAME}"

echo "Applying schema DDL..."
psql_db "${SNAPSHOT_NAME}" <"${SCHEMA_SQL}"

echo "Restoring schema news..."
(
  cd "${REPO_ROOT}"
  "${COMPOSE_CMD[@]}" exec -T postgres \
    pg_restore --no-owner --exit-on-error -U "${DB_USER}" -d "${SNAPSHOT_NAME}"
) <"${DUMP_FILE}"

# The marker table lives only here, never in sql/public.sql: the production database must not
# have it, which is what keeps evaluation runs off production.
echo "Writing public.eval_snapshot..."
psql_db "${SNAPSHOT_NAME}" \
  -v snapshot_name="${SNAPSHOT_NAME}" \
  -v taken_at="${TAKEN_AT}" \
  -v source_db="${SOURCE_DB}" <<'SQL'
CREATE TABLE public.eval_snapshot (
    name      TEXT PRIMARY KEY,
    taken_at  TIMESTAMPTZ NOT NULL,
    source_db TEXT NOT NULL,
    articles  INTEGER NOT NULL
);
INSERT INTO public.eval_snapshot (name, taken_at, source_db, articles)
SELECT :'snapshot_name', :'taken_at'::timestamptz, :'source_db', count(*)::integer
FROM news.article
WHERE status = 'ready';
SQL

echo "Row counts in schema news:"
psql_db "${SNAPSHOT_NAME}" <<'SQL'
SELECT string_agg(
           format('SELECT %L AS table_name, count(*) AS row_count FROM news.%I', tablename, tablename),
           ' UNION ALL ' ORDER BY tablename
       ) || ' ORDER BY table_name'
FROM pg_tables
WHERE schemaname = 'news'
\gexec
SQL

echo "Snapshot: ${SNAPSHOT_NAME}"
echo "taken_at: ${TAKEN_AT}"
echo "Dump file: ${DUMP_FILE}"
