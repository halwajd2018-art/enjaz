#!/usr/bin/env bash
# Safe logical-backup restore drill; never modifies the source DB.
# Run only from an authorized isolated runner with two distinct DB connections.
set -Eeuo pipefail
umask 077

for tool in pg_dump pg_restore psql sha256sum mktemp; do
  command -v "$tool" >/dev/null 2>&1 || { echo "ERROR: missing tool $tool" >&2; exit 2; }
done

if [[ -z "$SOURCE_DATABASE_URL" || -z "$TARGET_DATABASE_URL" ]]; then
  echo "ERROR: set SOURCE_DATABASE_URL and TARGET_DATABASE_URL without printing them" >&2
  exit 2
fi
if [[ "$ISOLATED_RESTORE_ACK" != "I_VERIFIED_TARGET_IS_ISOLATED" ]]; then
  echo "ERROR: set ISOLATED_RESTORE_ACK only after independently verifying the target is NOT production" >&2
  exit 2
fi
if [[ "$SOURCE_DATABASE_URL" == "$TARGET_DATABASE_URL" ]]; then
  echo "ERROR: identical source and target connection strings" >&2
  exit 2
fi

# Source is used for read-only metadata and pg_dump. Never run destructive SQL on it.
query_identity="SELECT COALESCE(inet_server_addr()::text,'socket') || ':' || COALESCE(inet_server_port()::text,'socket') || '/' || current_database()"
source_identity=$(psql "$SOURCE_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c "$query_identity")
target_identity=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c "$query_identity")
if [[ -z "$source_identity" || -z "$target_identity" || "$source_identity" == "$target_identity" ]]; then
  echo "ERROR: cannot establish distinct database targets; stop and inspect connections" >&2
  exit 2
fi

# Fail closed: the operator must have pre-provisioned a dedicated marker on the
# scratch database only. No production database should have this schema.
target_guard=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c "SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema='restore_drill_guard' AND table_name='authorization')")
if [[ "$target_guard" != "t" ]]; then
  echo "ERROR: isolated target authorization marker is absent" >&2
  exit 2
fi
target_marker=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c "SELECT marker FROM restore_drill_guard.authorization LIMIT 1")
if [[ "$target_marker" != "ENJAZ_ISOLATED_RESTORE_TARGET_ONLY" ]]; then
  echo "ERROR: target authorization marker is incorrect" >&2
  exit 2
fi
target_tables=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c "SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema','restore_drill_guard') AND schemaname NOT LIKE 'pg_toast%'")
if [[ "$target_tables" != "0" ]]; then
  echo "ERROR: target contains non-guard user tables; refusing any restoration" >&2
  exit 2
fi

tmpdir=$(mktemp -d)
cleanup() { rm -rf -- "$tmpdir"; }
trap cleanup EXIT
archive="$tmpdir/enjaz_restore_drill.dump"
start_utc=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
start_seconds=$(date +%s)
echo "Started: $start_utc"
echo "pg_dump: $(pg_dump --version)"
echo "Target isolation and empty schema: confirmed"

# The archive contains sensitive production data. Keep it on ephemeral private storage.
pg_dump --format=custom --no-owner --no-acl --file="$archive" "$SOURCE_DATABASE_URL"
if [[ ! -s "$archive" ]]; then
  echo "ERROR: empty or missing dump" >&2
  exit 3
fi
pg_restore --list "$archive" >/dev/null
digest=$(sha256sum "$archive" | cut -d ' ' -f 1)
size_bytes=$(wc -c < "$archive" | tr -d ' ')

echo "Restoring into isolated target (never into source)"
# --clean --if-exists handles built-in public schemas on the scratch DB.
# This may drop/recreate restored objects on the isolated TARGET only.
pg_restore --no-owner --no-acl --exit-on-error --clean --if-exists --dbname="$TARGET_DATABASE_URL" "$archive"

# Sensitive row contents are never printed; these counts are for smoke validation.
users_count=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c 'SELECT count(*) FROM users')
tasks_count=$(psql "$TARGET_DATABASE_URL" -X -qAt -v ON_ERROR_STOP=1 -c 'SELECT count(*) FROM tasks')
if [[ -z "$users_count" || -z "$tasks_count" ]]; then
  echo "ERROR: basic restored tables are absent" >&2
  exit 3
fi
end_utc=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
elapsed=$(($(date +%s) - start_seconds))
echo "RESTORE DRILL PASSED"
echo "Start UTC: $start_utc"
echo "Finish UTC: $end_utc"
echo "Duration seconds: $elapsed"
echo "Logical archive SHA256: $digest"
echo "Logical archive size bytes: $size_bytes"
echo "Target aggregate rows: users=$users_count tasks=$tasks_count"
echo "IMPORTANT: scratch target is NOT automatically deleted; clean it up separately after sign-off."
echo "Temporary local archive will be removed at exit; this drill is not a persistent backup schedule."
