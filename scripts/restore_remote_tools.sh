
#!/usr/bin/env bash
set -euo pipefail

# Restore selected Tool Registry tables and associated schema objects
# to a remote PostgreSQL database.
#
# Usage:
# PGHOST=your-remote-host \
# PGPORT=5432 \
# PGUSER=tooluser \
# PGDATABASE=tooldb \
# ./scripts/restore_remote_tools.sh ./backups/backup.dump
#
# Authentication: PGPASSWORD or ~/.pgpass
#
# WARNING: Existing selected tables will be replaced.

DUMP_FILE="${1:?Usage: $0 <dump-file>}"

: "${PGHOST:?Set PGHOST}"
: "${PGUSER:?Set PGUSER}"

export PGHOST PGUSER
export PGPORT="${PGPORT:-5432}"
export PGDATABASE="${PGDATABASE:-tooldb}"

BACKUP_DIR="${BACKUP_DIR:-./backups}"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

# Tables to restore.
TABLES=(
    tool_metadata
    tool_embeddings
    tool_metadata_enrichment
    harvest_source
    toolmeta_schema_version
)

# Functions required by the selected tables.
FUNCTIONS=(
    'update_tool_search_types()'
)

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

if [[ ! -f "$DUMP_FILE" ]]; then
    echo "ERROR: Dump file not found: $DUMP_FILE" >&2
    exit 1
fi

# Temporary files.
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

DUMP_LIST="$WORK_DIR/dump.list"
RESTORE_LIST="$WORK_DIR/restore.list"

echo "Validating dump..."

pg_restore --list "$DUMP_FILE" > "$DUMP_LIST"

for table in "${TABLES[@]}"; do
    if ! grep -Eq " TABLE public ${table} " "$DUMP_LIST"; then
        echo "ERROR: Missing table $table in dump" >&2
        exit 1
    fi
done

for function in "${FUNCTIONS[@]}"; do
    if ! grep -Fq " FUNCTION public ${function} " "$DUMP_LIST"; then
        echo "ERROR: Missing function $function in dump" >&2
        exit 1
    fi
done

# Build table arguments for pg_dump and vacuumdb.
TABLE_ARGS=()

for table in "${TABLES[@]}"; do
    TABLE_ARGS+=("--table=public.${table}")
done

# Build allowlists for the archive TOC filter.
TABLE_NAMES="${TABLES[*]}"
FUNCTION_NAMES="${FUNCTIONS[*]}"

echo "Preparing selective restore list..."

awk -v tables="$TABLE_NAMES" \
    -v functions="$FUNCTION_NAMES" '
BEGIN {
    n = split(tables, names, " ")
    for (i = 1; i <= n; i++) {
        selected[names[i]] = 1
    }

    n = split(functions, names, " ")
    for (i = 1; i <= n; i++) {
        selected_functions[names[i]] = 1
    }
}

# Preserve archive comments.
/^;/ {
    print
    next
}

# Table definitions.
$4 == "TABLE" && $5 == "public" && ($6 in selected) {
    print
    next
}

# Table data.
$4 == "TABLE" && $5 == "DATA" &&
$6 == "public" && ($7 in selected) {
    print
    next
}

# Primary keys, unique constraints and other constraints.
$4 == "CONSTRAINT" && $5 == "public" &&
($6 in selected) {
    print
    next
}

# Foreign key constraints.
$4 == "FK" && $5 == "CONSTRAINT" &&
$6 == "public" && ($7 in selected) {
    print
    next
}

# Triggers and rules.
($4 == "TRIGGER" || $4 == "RULE") &&
$5 == "public" && ($6 in selected) {
    print
    next
}

# Column defaults.
$4 == "DEFAULT" && $5 == "public" &&
($6 in selected) {
    print
    next
}

# Indexes following the Tool Registry naming convention.
$4 == "INDEX" && $5 == "public" {
    for (table in selected) {
        if (index($6, "ix_" table "_") == 1) {
            print
            next
        }
    }
}

# Explicitly selected functions.
$4 == "FUNCTION" && $5 == "public" &&
($6 in selected_functions) {
    print
    next
}
' "$DUMP_LIST" > "$RESTORE_LIST"

# Verify that critical schema objects are included.
REQUIRED_OBJECTS=(
    tool_metadata_pkey
    tool_embeddings_pkey
    tool_metadata_enrichment_pkey
    harvest_source_pkey
    toolmeta_schema_version_pkey
    uq_tool_metadata_source
    uq_tool_embedding
    harvest_source_url_key
    tool_embeddings_tool_id_fkey
    tool_metadata_enrichment_tool_id_fkey
    trg_tool_search_types
)

for object in "${REQUIRED_OBJECTS[@]}"; do
    if ! grep -Fq " ${object} " "$RESTORE_LIST"; then
        echo "ERROR: Missing required object $object" >&2
        exit 1
    fi
done

echo "Selected archive objects:"
grep -v '^;' "$RESTORE_LIST"

echo
echo "Checking remote connection..."

psql -X -v ON_ERROR_STOP=1 -Atc \
    "SELECT current_database(), current_user, version();" \
    >/dev/null

echo "Remote database:"
echo "  Host:     $PGHOST:$PGPORT"
echo "  Database: $PGDATABASE"
echo "  User:     $PGUSER"
echo

# Ensure essential extensions are installed.
echo "Checking extensions..."

psql -X -v ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE
    missing text[];
BEGIN
    SELECT array_agg(required.name)
    INTO missing
    FROM (
        VALUES
            ('vector'),
            ('pg_textsearch'),
            ('pg_trgm')
    ) AS required(name)
    WHERE NOT EXISTS (
        SELECT 1
        FROM pg_extension e
        WHERE e.extname = required.name
    );

    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'Missing extensions: %', missing;
    END IF;
END
$$;
SQL

# Back up remote tables before replacement.
BACKUP_FILE="$BACKUP_DIR/remote-tools-$TIMESTAMP.dump"
FUNCTION_BACKUP="$BACKUP_DIR/remote-functions-$TIMESTAMP.sql"

echo "Backing up existing remote tables..."

pg_dump \
    --format=custom \
    "${TABLE_ARGS[@]}" \
    --file="$BACKUP_FILE"

echo "Backup saved: $BACKUP_FILE"

# Back up existing required function definitions.
echo "Backing up existing functions..."

: > "$FUNCTION_BACKUP"

for function in "${FUNCTIONS[@]}"; do
    psql -X -v ON_ERROR_STOP=1 -At \
        -v function_name="public.${function}" \
        >> "$FUNCTION_BACKUP" <<'SQL'
SELECT pg_get_functiondef(oid) || ';'
FROM pg_proc
WHERE oid = to_regprocedure(:'function_name');
SQL
done

echo "Function backup saved: $FUNCTION_BACKUP"

echo
echo "WARNING: The following remote tables will be replaced:"

printf '  %s\n' "${TABLES[@]}"

echo
echo "Associated constraints, indexes, triggers and selected"
echo "functions will also be replaced."
echo

read -r -p "Type RESTORE to continue: " confirmation

if [[ "$confirmation" != "RESTORE" ]]; then
    echo "Cancelled."
    exit 0
fi

# Preserve the restore list for auditing.
cp "$RESTORE_LIST" "$BACKUP_DIR/restore-$TIMESTAMP.list"

echo "Restoring database tables and schema objects..."

pg_restore \
    --dbname="$PGDATABASE" \
    --use-list="$RESTORE_LIST" \
    --clean \
    --if-exists \
    --no-owner \
    --no-acl \
    --single-transaction \
    --exit-on-error \
    --verbose \
    "$DUMP_FILE"

# Update planner statistics.
echo "Updating database statistics..."

vacuumdb \
    --dbname="$PGDATABASE" \
    --analyze-only \
    "${TABLE_ARGS[@]}"

# Verify restored data.
echo "Verifying restored tables..."

for table in "${TABLES[@]}"; do
    psql -X -v ON_ERROR_STOP=1 -c "
        SELECT
            '${table}' AS table_name,
            count(*) AS rows
        FROM public.${table};
    "
done

# Verify restored constraints.
echo "Verifying restored constraints..."

psql -X -v ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE
    missing text[];
BEGIN
    SELECT array_agg(required.name)
    INTO missing
    FROM (
        VALUES
            ('tool_metadata', 'tool_metadata_pkey'),
            ('tool_metadata', 'uq_tool_metadata_source'),
            ('tool_embeddings', 'tool_embeddings_pkey'),
            ('tool_embeddings', 'uq_tool_embedding'),
            ('tool_embeddings', 'tool_embeddings_tool_id_fkey'),
            ('tool_metadata_enrichment', 'tool_metadata_enrichment_pkey'),
            ('tool_metadata_enrichment', 'tool_metadata_enrichment_tool_id_fkey'),
            ('harvest_source', 'harvest_source_pkey'),
            ('harvest_source', 'harvest_source_url_key'),
            ('toolmeta_schema_version', 'toolmeta_schema_version_pkey')
    ) AS required(table_name, name)
    WHERE NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = required.table_name
          AND c.conname = required.name
    );

    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'Missing constraints: %', missing;
    END IF;
END
$$;
SQL

echo "Verifying required function and trigger..."

psql -X -v ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
    IF to_regprocedure(
        'public.update_tool_search_types()'
    ) IS NULL THEN
        RAISE EXCEPTION 'Missing function update_tool_search_types()';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_trigger
        WHERE tgrelid = 'public.tool_metadata'::regclass
          AND tgname = 'trg_tool_search_types'
          AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION 'Missing trigger trg_tool_search_types';
    END IF;
END
$$;
SQL

echo "Restored indexes:"

for table in "${TABLES[@]}"; do
    psql -X -v ON_ERROR_STOP=1 -c "
        SELECT tablename, indexname
        FROM pg_indexes
        WHERE schemaname = 'public'
          AND tablename = '${table}'
        ORDER BY indexname;
    "
done

echo
echo "Restore completed successfully."
echo "Previous remote data backed up to: $BACKUP_FILE"
echo "Previous functions backed up to: $FUNCTION_BACKUP"
echo "Restore list: $BACKUP_DIR/restore-$TIMESTAMP.list"

