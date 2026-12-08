#!/usr/bin/env python3
"""Selective PostgreSQL restore with transactional, server-side checkpoints.
Requires Python 3.10+ and PostgreSQL client utilities on PATH.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess as sp
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

TABLES = ('tool_metadata', 'tool_embeddings', 'tool_metadata_enrichment',
          'harvest_source', 'toolmeta_schema_version')
FUNCTIONS = ('update_tool_search_types()',)
REQUIRED = {'tool_metadata_pkey', 'uq_tool_metadata_source',
            'tool_embeddings_pkey', 'uq_tool_embedding',
            'tool_metadata_enrichment_pkey', 'harvest_source_pkey',
            'harvest_source_url_key', 'toolmeta_schema_version_pkey',
            'tool_embeddings_tool_id_fkey', 'tool_metadata_enrichment_tool_id_fkey',
            'trg_tool_search_types'}
MARKER = 'tool_restore_admin.checkpoint'
CONNECTION_ERROR = re.compile(r'connection (?:to server .* failed|refused|reset|timed out|closed|lost|failed)|server closed the connection|could not (?:connect|receive data|send data|translate host name)|no connection to the server|SSL (?:SYSCALL|connection)|terminating connection due to administrator command|database system is (?:starting up|shutting down|in recovery mode)|broken pipe', re.I)


def run(cmd, **kwargs):
    return sp.run(cmd, check=True, text=True, **kwargs)


def sql(statement):
    return run(['psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1', '-c', statement],
               capture_output=True).stdout.strip()


def retry(action, args):
    for attempt in range(args.retries + 1):
        try:
            return action()
        except sp.CalledProcessError as e:
            error = e.stderr or ''
            if isinstance(error, bytes):
                error = error.decode(errors='replace')
            if not CONNECTION_ERROR.search(error) or attempt == args.retries:
                raise
            delay = min(args.retry_delay * 2 ** attempt, 120)
            print(f'Connection failure; retrying in {delay}s', file=sys.stderr, flush=True)
            time.sleep(delay)


def parse_toc(dump, validate=True):
    lines = run(['pg_restore', '--list', str(dump)], capture_output=True).stdout.splitlines()
    selected, data, names, tables, functions = [], {}, set(), set(), set()
    for line in lines:
        m = re.match(r'^\d+;\s+\d+\s+\d+\s+(.*)$', line)
        if not m:
            continue
        s = m.group(1).split()
        if len(s) < 3:
            continue
        kind, schema, name = s[:3]
        if kind == 'TABLE' and schema == 'public' and name in TABLES:
            tables.add(name)
            selected.append(line)
        elif s[:3] == ['TABLE', 'DATA', 'public'] and len(s) > 3 and s[3] in TABLES:
            data[s[3]] = line
        elif kind in ('CONSTRAINT', 'TRIGGER', 'RULE', 'DEFAULT') and schema == 'public' and name in TABLES:
            selected.append(line)
            if len(s) > 3:
                names.add(s[3])
        elif s[:3] == ['FK', 'CONSTRAINT', 'public'] and len(s) > 4 and s[3] in TABLES:
            selected.append(line)
            names.add(s[4])
        elif kind == 'INDEX' and schema == 'public' and any(name.startswith(f'ix_{t}_') for t in TABLES):
            selected.append(line)
        elif kind == 'FUNCTION' and schema == 'public' and name in FUNCTIONS:
            selected.append(line)
            functions.add(name)
    missing = (set(TABLES) - tables) | (set(TABLES) - data.keys()) | (set(FUNCTIONS) - functions) | (REQUIRED - names)
    if validate and missing:
        raise RuntimeError(f'Missing expected archive objects: {sorted(missing)}')
    return selected, data


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.restore-')
    with os.fdopen(fd, 'w') as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def completed(job, phase):
    return sql(f"SELECT EXISTS (SELECT 1 FROM {MARKER} WHERE job_id='{job}' AND phase='{phase}')") == 't'


def restore_phase(args, job, phase, lines, section, prefix=''):
    # The checkpoint and the restored objects commit in the same transaction.
    # No client-side guess is needed if the connection dies during COMMIT.
    if completed(job, phase):
        print(f'{phase}: already committed; skipping', flush=True)
        return
    print(f'{phase}: restoring', flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        toc = Path(tmp) / 'toc.list'
        toc.write_text('\n'.join(lines) + '\n')
        # Stream SQL through psql, without writing the potentially huge data section to disk.
        with tempfile.TemporaryFile() as errors, tempfile.TemporaryFile() as producer_errors:
            consumer = sp.Popen(['psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-f', '-'],
                                stdin=sp.PIPE, stderr=errors)
            producer = None
            producer_rc = None
            try:
                consumer.stdin.write(('BEGIN;\n' + prefix + '\n').encode())
                producer = sp.Popen(['pg_restore', '--no-owner', '--no-acl', '--exit-on-error',
                                     f'--section={section}', f'--use-list={toc}', str(args.dump)],
                                    stdout=sp.PIPE, stderr=producer_errors)
                while chunk := producer.stdout.read(1024 * 1024):
                    consumer.stdin.write(chunk)
                producer_rc = producer.wait()
                if producer_rc == 0:
                    consumer.stdin.write((f"\nINSERT INTO {MARKER} (job_id, phase) VALUES "
                                          f"('{job}', '{phase}');\nCOMMIT;\n").encode())
                else:
                    consumer.stdin.write(b'\nROLLBACK;\n')
            except BrokenPipeError:
                pass
            finally:
                if producer is not None and producer.poll() is None:
                    producer.terminate()
                    producer.wait()
                try:
                    consumer.stdin.close()
                except BrokenPipeError:
                    pass
                rc = consumer.wait()
            errors.seek(0)
            err = errors.read().decode(errors='replace')
            producer_errors.seek(0)
            perr = producer_errors.read().decode(errors='replace')
            if rc or producer_rc != 0:
                raise sp.CalledProcessError(rc or 1, 'restore ' + phase, stderr=err + '\n' + perr)
            if not completed(job, phase):
                raise RuntimeError(f'{phase}: commit checkpoint missing')
    print(f'{phase}: committed', flush=True)


def backup(path):
    partial = path.with_suffix('.partial')
    try:
        run(['pg_dump', '-Fc', *[f'--table=public.{t}' for t in TABLES],
             f'--file={partial}'], capture_output=True)
        definition = sql("SELECT pg_get_functiondef(oid) || ';' FROM pg_proc WHERE oid = to_regprocedure('public.update_tool_search_types()')")
        path.with_suffix('.functions.sql').write_text(definition + '\n')
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def maintain_indexes(args):
    tables = [args.table] if args.table else TABLES
    print('Index maintenance:', args.index_action, ', '.join(tables), file=sys.stderr if args.index_action == 'print' else sys.stdout)
    if args.index_action in ('create', 'print'):
        if args.dump is None or not args.dump.is_file():
            raise RuntimeError('Index creation or printing requires a valid dump file')
        selected, _ = parse_toc(args.dump, validate=False)
        indexes = []
        for line in selected:
            fields = line.split()
            if fields[3:5] != ['INDEX', 'public']:
                continue
            name = fields[5]
            # Match the longest table name first (enrichment vs metadata).
            owner = next((t for t in sorted(TABLES, key=len, reverse=True)
                          if name.startswith(f'ix_{t}_')), None)
            if owner in tables:
                if not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', name):
                    raise RuntimeError(f'Unsupported index name: {name}')
                indexes.append((owner, name, line))
        if not indexes:
            print('No standalone indexes selected from archive.', file=sys.stderr)
    if args.index_action == 'print':
        if indexes:
            with tempfile.TemporaryDirectory() as tmp:
                toc = Path(tmp) / 'indexes.list'
                toc.write_text(''.join(line + '\n' for _, _, line in indexes))
                run(['pg_restore', '--section=post-data', '--use-list=' + str(toc),
                     '--no-owner', '--no-acl', '--file=-', str(args.dump)])
        return
    if not args.yes and input('Type INDEX to continue: ') != 'INDEX':
        return
    retry(lambda: sql('SELECT 1'), args)
    for table in tables:
        retry(lambda: sql(f"SELECT 'public.{table}'::regclass"), args)
    if args.index_action == 'reindex':
        for table in tables:
            print(f'Reindexing public.{table}', flush=True)
            retry(lambda: sql(f'REINDEX TABLE public.{table}'), args)
            retry(lambda: sql(f'ANALYZE public.{table}'), args)
        return

    def create_index(table, name, line):
        existing = sql(f"""SELECT CASE WHEN i.indrelid = 'public.{table}'::regclass
                           AND i.indisvalid THEN 'valid' ELSE 'conflict' END
                         FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                         LEFT JOIN pg_index i ON i.indexrelid=c.oid
                         WHERE n.nspname='public' AND c.relname='{name}'""")
        if existing == 'valid':
            print(f'{name}: already exists; skipping', flush=True)
            return
        if existing:
            raise RuntimeError(f'{name}: existing invalid index or conflicting object; inspect before retrying')
        print(f'Creating {name}', flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            toc = Path(tmp) / 'index.list'
            toc.write_text(line + '\n')
            result = run(['pg_restore', '--dbname=' + os.environ['PGDATABASE'],
                          '--section=post-data', '--use-list=' + str(toc),
                          '--no-owner', '--no-acl', '--single-transaction',
                          '--exit-on-error', str(args.dump)], capture_output=True)
        if sql(f"SELECT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('public.{name}') AND indrelid='public.{table}'::regclass AND indisvalid)") != 't':
            raise RuntimeError(f'{name}: index verification failed')
        print(f'{name}: created', flush=True)

    for table, name, line in indexes:
        retry(lambda: create_index(table, name, line), args)
    for table in tables:
        retry(lambda: sql(f'ANALYZE public.{table}'), args)
    print('Index creation completed.')


def add_missing_schema_objects(args):
    """Restore missing constraints, triggers and their allowlisted function."""
    if args.dump is None or not args.dump.is_file():
        raise RuntimeError('A valid dump file is required')
    tables = (args.table,) if args.table else TABLES
    selected, _ = parse_toc(args.dump, validate=False)
    objects = []
    for line in selected:
        fields = line.split()[3:]
        if fields[:2] == ['FUNCTION', 'public']:
            if 'tool_metadata' in tables and fields[2] in FUNCTIONS:
                objects.append((0, 'function', None, fields[2], line))
        elif fields[:3] == ['FK', 'CONSTRAINT', 'public']:
            if fields[3] in tables:
                objects.append((2, 'constraint', fields[3], fields[4], line))
        elif fields[0] in ('CONSTRAINT', 'TRIGGER') and fields[1] == 'public':
            if fields[2] in tables:
                kind = fields[0].lower()
                objects.append((1 if kind == 'constraint' else 3,
                                kind, fields[2], fields[3], line))
    # Functions first, then primary/unique/check constraints, foreign keys,
    # and finally triggers. Preserve archive order within each group.
    objects.sort(key=lambda obj: obj[0])
    if not objects:
        raise RuntimeError('No matching constraints, triggers or functions in archive')
    for table in tables:
        retry(lambda: sql(f"SELECT 'public.{table}'::regclass"), args)
    print('Target tables:', ', '.join(tables))
    print('Only missing schema objects will be added; existing objects are preserved.')
    if not args.yes and input('Type REPAIR to continue: ') != 'REPAIR':
        return

    def exists(kind, table, name):
        if kind == 'function':
            return sql(f"SELECT to_regprocedure('public.{name}') IS NOT NULL") == 't'
        if not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', name):
            raise RuntimeError(f'Unsupported object name: {name}')
        catalog, relation, column = (('pg_constraint', 'conrelid', 'conname')
                                     if kind == 'constraint' else
                                     ('pg_trigger', 'tgrelid', 'tgname'))
        return sql(f"SELECT EXISTS (SELECT 1 FROM {catalog} WHERE "
                   f"{relation}='public.{table}'::regclass AND {column}='{name}')") == 't'

    def create(kind, table, name, line):
        if exists(kind, table, name):
            print(f'{name}: already exists; skipping', flush=True)
            return
        print(f'Creating {kind} {name}', flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            toc = Path(tmp) / 'object.list'
            toc.write_text(line + '\n')
            # Some CHECK constraints reside in pre-data. Select by TOC entry
            # without a section filter so either location is supported.
            run(['pg_restore', '--dbname=' + os.environ['PGDATABASE'],
                 '--use-list=' + str(toc), '--no-owner', '--no-acl',
                 '--single-transaction', '--exit-on-error', str(args.dump)],
                capture_output=True)
        if not exists(kind, table, name):
            raise RuntimeError(f'{name}: object verification failed')
        print(f'{name}: created', flush=True)

    for _, kind, table, name, line in objects:
        retry(lambda: create(kind, table, name, line), args)
    print('Missing schema object restoration completed.')


def report_database(args):
    """Report live database objects without modifying the target."""
    tables = (args.table,) if args.table else TABLES
    def query(statement):
        return retry(lambda: sql(statement), args)

    def section(title, statement):
        result = query(statement)
        print(f'\n  {title}:')
        print(result if result else '    (none)')

    print('REMOTE DATABASE REPORT')
    print(f'Target: {os.environ["PGHOST"]}:{os.environ["PGPORT"]}')
    print(query("SELECT current_database() || ' | user=' || current_user || ' | PostgreSQL ' || current_setting('server_version')"))
    print(query("SELECT 'Database size: ' || pg_size_pretty(pg_database_size(current_database()))"))
    section('Extensions', "SELECT extname || ' ' || extversion FROM pg_extension ORDER BY extname")
    section('Memory settings', "SELECT name || ' = ' || setting || COALESCE(' ' || unit, '') FROM pg_settings WHERE name IN ('maintenance_work_mem','shared_buffers','work_mem','max_parallel_maintenance_workers') ORDER BY name")
    total = 0
    missing = []
    for table in tables:
        relation = f'public.{table}'
        reg = f"to_regclass('{relation}')"
        print(f'\n=== {relation} ===', flush=True)
        if query(f'SELECT {reg} IS NOT NULL') != 't':
            print('  MISSING TABLE')
            missing.append(table)
            continue
        count = int(query(f'SELECT count(*) FROM {relation}'))
        total += count
        print(f'  Rows: {count:,}')
        print(query(f"""SELECT '  Owner: ' || pg_get_userbyid(relowner)
            || E'\\n  Table size: ' || pg_size_pretty(pg_table_size(oid))
            || E'\\n  Index size: ' || pg_size_pretty(pg_indexes_size(oid))
            || E'\\n  Total size: ' || pg_size_pretty(pg_total_relation_size(oid))
            FROM pg_class WHERE oid = {reg}"""))
        section('Indexes', f"""SELECT format('    %s | %s | size=%s | valid=%s | ready=%s | primary=%s | unique=%s',
            c.relname, a.amname, pg_size_pretty(pg_relation_size(c.oid)),
            i.indisvalid, i.indisready, i.indisprimary, i.indisunique)
            || E'\\n      ' || pg_get_indexdef(c.oid) || ';'
            FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
            JOIN pg_am a ON a.oid=c.relam WHERE i.indrelid={reg} ORDER BY c.relname""")
        section('Constraints', f"""SELECT format('    %s | validated=%s | %s', conname, convalidated, pg_get_constraintdef(oid))
            FROM pg_constraint WHERE conrelid={reg} ORDER BY conname""")
        section('Triggers (excluding internal constraint triggers)', f"""SELECT format('    %s | enabled=%s | function=%s', t.tgname,
            CASE t.tgenabled WHEN 'O' THEN 'origin' WHEN 'D' THEN 'disabled' WHEN 'R' THEN 'replica' WHEN 'A' THEN 'always' END,
            t.tgfoid::regprocedure) || E'\\n      ' || pg_get_triggerdef(t.oid) || ';'
            FROM pg_trigger t WHERE t.tgrelid={reg} AND NOT t.tgisinternal ORDER BY t.tgname""")
        section('Trigger function definitions', f"""SELECT pg_get_functiondef(p.oid) FROM pg_proc p
            WHERE p.oid IN (SELECT tgfoid FROM pg_trigger WHERE tgrelid={reg} AND NOT tgisinternal)
            ORDER BY p.oid""")
    print(f'\nTotal rows across present selected tables: {total:,}')
    if missing:
        print('Missing tables: ' + ', '.join(missing))
    section('Expected constraints and triggers missing', """SELECT name FROM (VALUES """ +
        ','.join("('%s','%s')" % (t,n) for t,n in (
            ('tool_metadata','tool_metadata_pkey'), ('tool_metadata','uq_tool_metadata_source'),
            ('tool_metadata','trg_tool_search_types'), ('tool_embeddings','tool_embeddings_pkey'),
            ('tool_embeddings','uq_tool_embedding'), ('tool_embeddings','tool_embeddings_tool_id_fkey'),
            ('tool_metadata_enrichment','tool_metadata_enrichment_pkey'),
            ('tool_metadata_enrichment','tool_metadata_enrichment_tool_id_fkey'),
            ('harvest_source','harvest_source_pkey'), ('harvest_source','harvest_source_url_key'),
            ('toolmeta_schema_version','toolmeta_schema_version_pkey')) if t in tables) +
        """ ) AS expected(tbl,name) WHERE NOT EXISTS (SELECT 1 FROM pg_constraint c
        WHERE c.conrelid=to_regclass('public.' || tbl) AND c.conname=name)
        AND NOT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid=to_regclass('public.' || tbl)
        AND t.tgname=name AND NOT t.tgisinternal) ORDER BY name""")


# pg_dump and pg_restore use the same object headers in plain SQL output.
DUMP_HEADER = re.compile(r'^-- Name: (.*?); Type: (.*?); Schema: (.*?); Owner: .*$', re.M)


def schema_objects(source, tables):
    """Extract scoped DDL blocks, including indexes with arbitrary names."""
    headers = list(DUMP_HEADER.finditer(source))
    result = {}
    functions = {}
    referenced = set()
    for i, header in enumerate(headers):
        name, kind, schema = header.groups()
        if schema != 'public':
            continue
        body = source[header.end():headers[i+1].start() if i+1 < len(headers) else len(source)]
        body = re.split(r'^-- PostgreSQL database dump complete\s*$', body, maxsplit=1, flags=re.M)[0]
        # Remove archive framing, not SQL or function-body whitespace.
        lines = body.strip().splitlines()
        while lines and (not lines[0].strip() or lines[0].strip() == '--'):
            lines.pop(0)
        while lines and (not lines[-1].strip() or lines[-1].strip() == '--' or lines[-1].startswith('\\unrestrict ')):
            lines.pop()
        # pg_dump can emit session settings between table definitions.
        while lines and (lines[-1].startswith('SET default_table_access_method = ') or lines[-1].startswith('SET default_tablespace = ')):
            lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
        ddl = '\n'.join(lines).strip()
        if kind == 'FUNCTION':
            functions[name] = ddl
            continue
        table = None
        if kind == 'TABLE':
            table = name
        elif kind in ('CONSTRAINT', 'FK CONSTRAINT', 'CHECK CONSTRAINT', 'TRIGGER', 'RULE', 'DEFAULT', 'ROW SECURITY', 'POLICY'):
            table = name.split(' ', 1)[0]
        elif kind in ('INDEX', 'INDEX ATTACH'):
            match = re.search(r'\bON\s+(?:ONLY\s+)?public\."?([a-zA-Z_][a-zA-Z_0-9]*)"?(?=\s|\()', ddl, re.I)
            if match:
                table = match.group(1)
        if table not in tables:
            continue
        result[(table, kind, name)] = ddl
        if kind == 'TRIGGER':
            match = re.search(r'\bEXECUTE\s+(?:FUNCTION|PROCEDURE)\s+public\."?([a-zA-Z_][a-zA-Z_0-9]*)"?\s*\(', ddl, re.I)
            if match:
                referenced.add(match.group(1) + '()')
    if 'tool_metadata' in tables:
        referenced.update(FUNCTIONS)
    return result, functions, referenced


def archive_row_count(dump, line):
    """Count COPY text records without importing data or buffering the archive."""
    with tempfile.TemporaryDirectory() as tmp:
        toc = Path(tmp) / 'data.list'
        toc.write_text(line + '\n')
        with tempfile.TemporaryFile() as errors:
            proc = sp.Popen(['pg_restore', '--data-only', '--no-owner', '--no-acl',
                             '--use-list=' + str(toc), '--file=-', str(dump)],
                            stdout=sp.PIPE, stderr=errors)
            count, copying, found = 0, False, False
            try:
                for row in proc.stdout:
                    if copying:
                        if row.rstrip(b'\r\n') == b'\\.':
                            copying = False
                        else:
                            count += 1
                    elif row.startswith(b'COPY ') and row.rstrip().endswith(b'FROM stdin;'):
                        copying = found = True
                rc = proc.wait()
                if rc:
                    errors.seek(0)
                    raise sp.CalledProcessError(rc, 'pg_restore data count', stderr=errors.read().decode(errors='replace'))
                if copying or not found:
                    raise RuntimeError('No complete COPY data block found (INSERT-format archives are not supported for exact counts)')
                return count
            finally:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()


def compare_database(args):
    """Read-only comparison of selected archive objects and remote database."""
    import difflib
    if args.dump is None or not args.dump.is_file():
        raise RuntimeError('Comparison requires a valid dump file')
    tables = (args.table,) if args.table else TABLES
    print(f'Comparing {args.dump} with {os.environ["PGUSER"]}@{os.environ["PGHOST"]}:{os.environ["PGPORT"]}/{os.environ["PGDATABASE"]}', flush=True)
    # Full public schema extraction permits matching non-conventionally named indexes.
    # Only the selected tables and their public trigger functions are reported.
    source = run(['pg_restore', '--schema-only', '--schema=public', '--no-owner', '--no-acl', '--file=-', str(args.dump)], capture_output=True).stdout
    remote = retry(lambda: run(['pg_dump', '--schema-only', '--schema=public', '--no-owner', '--no-acl'], capture_output=True).stdout, args)
    expected, ef, er = schema_objects(source, tables)
    actual, af, ar = schema_objects(remote, tables)
    for name in er | ar:
        key = ('public', 'FUNCTION', name)
        if name in ef:
            expected[key] = ef[name]
        if name in af:
            actual[key] = af[name]
    _, data = parse_toc(args.dump, validate=False)
    differences = 0
    unknown = 0
    print('\n=== Exact row counts ===', flush=True)
    for table in tables:
        key = (table, 'TABLE', table)
        archive_count = remote_count = None
        if table in data:
            try:
                archive_count = archive_row_count(args.dump, data[table])
            except RuntimeError as exc:
                print(f'  {table}: archive count unavailable: {exc}')
        if key in actual:
            remote_count = int(retry(lambda: sql(f'SELECT count(*) FROM public.{table}'), args))
        if archive_count is None or remote_count is None:
            unknown += 1
            status = 'UNAVAILABLE (missing table/data or unsupported format)'
        else:
            delta = remote_count - archive_count
            differences += bool(delta)
            status = f'delta={delta:+,}' if delta else 'MATCH'
        print(f'  {table}: dump={archive_count} remote={remote_count} | {status}', flush=True)
    print('\n=== Schema differences (dump -> remote) ===')
    for key in sorted(expected.keys() | actual.keys()):
        label = ' / '.join(key)
        if key not in actual:
            differences += 1
            print(f'MISSING REMOTE: {label}\n{expected[key]}')
        elif key not in expected:
            differences += 1
            print(f'EXTRA REMOTE: {label}\n{actual[key]}')
        elif expected[key] != actual[key]:
            differences += 1
            print(f'CHANGED: {label}')
            print('\n'.join(difflib.unified_diff(expected[key].splitlines(), actual[key].splitlines(), fromfile='dump', tofile='remote', lineterm='')))
        else:
            print(f'MATCH: {label}')
    # Index validity is not represented by CREATE INDEX statements.
    print('\n=== Remote invalid or not-ready indexes ===')
    names = ','.join("'" + t + "'" for t in tables)
    invalid = retry(lambda: sql(f'''SELECT format('%s.%s: valid=%s ready=%s live=%s', t.relname, c.relname, i.indisvalid, i.indisready, i.indislive)
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE n.nspname='public' AND t.relname IN ({names})
        AND NOT (i.indisvalid AND i.indisready AND i.indislive) ORDER BY t.relname,c.relname'''), args)
    print(invalid or '(none)')
    differences += len(invalid.splitlines())
    print(f'\nSummary: {differences} differences; {unknown} unavailable count comparisons.')
    print('DDL comparison is textual; formatting or PostgreSQL version differences can produce false positives.')
    print('Counts do not establish row-content equality. Remote queries are not a single snapshot.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('dump', type=Path, nargs='?')
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--create-indexes', dest='index_action', action='store_const', const='create',
                       help='Create missing standalone indexes from the dump')
    modes.add_argument('--print-indexes', dest='index_action', action='store_const', const='print',
                       help='Print index creation SQL from the dump without connecting to PostgreSQL')
    modes.add_argument('--reindex', dest='index_action', action='store_const', const='reindex',
                       help='Rebuild existing indexes; dump not required')
    modes.add_argument('--compare', '--compare-dump', dest='index_action', action='store_const', const='compare',
                       help='Compare remote row counts and schema with a dump, without modifying the database')
    modes.add_argument('--report', dest='index_action', action='store_const', const='report',
                       help='Read-only report of remote tables, indexes, constraints and trigger functions; no dump required')
    modes.add_argument('--add-missing-constraints-triggers', '--repair-schema',
                       dest='index_action', action='store_const', const='repair',
                       help='Restore missing constraints, triggers and allowlisted functions from dump')
    p.add_argument('--table', choices=TABLES, help='Limit maintenance or reporting to one table')
    for flag in ('backup', 'pre-data', 'data', 'post-data'):
        p.add_argument('--skip-' + flag, action='store_true')
    p.add_argument('--resume', action='store_true')
    p.add_argument('--state', type=Path)
    p.add_argument('--backup-dir', type=Path, default=Path('backups'))
    p.add_argument('--retries', type=int, default=8)
    p.add_argument('--retry-delay', type=float, default=5)
    p.add_argument('--yes', action='store_true')
    args = p.parse_args()
    if args.retries < 0 or args.retry_delay < 0:
        p.error('Retry values must be nonnegative')
    if args.table and not args.index_action:
        p.error('--table is only supported for index maintenance or reporting')
    if args.index_action and (args.resume or args.state or any((args.skip_backup, args.skip_pre_data, args.skip_data, args.skip_post_data))):
        p.error('Restore skip flags, --state and --resume do not apply to index maintenance or reporting')
    if not args.index_action:
        if args.dump is None or not args.dump.is_file():
            p.error('Dump file does not exist')
        if args.skip_pre_data and args.skip_data and args.skip_post_data:
            p.error('All restore phases are disabled')
    if args.index_action == 'print':
        maintain_indexes(args)
        return
    for key in ('PGHOST', 'PGUSER'):
        if not os.environ.get(key):
            p.error(f'Set {key}')
    os.environ.setdefault('PGPORT', '5432')
    os.environ.setdefault('PGDATABASE', 'tooldb')
    os.environ.setdefault('PGCONNECT_TIMEOUT', '10')
    os.environ.setdefault('PGAPPNAME', 'tool_registry_restore')
    os.environ.setdefault('LC_ALL', 'C')
    os.umask(0o077)
    if args.index_action == 'compare':
        compare_database(args)
        return
    if args.index_action == 'repair':
        add_missing_schema_objects(args)
        return
    if args.index_action == 'report':
        report_database(args)
        return
    if args.index_action:
        maintain_indexes(args)
        return
    selected, data = parse_toc(args.dump)
    state_path = args.state or args.dump.with_suffix('.restore-state.json')
    config = {'dump_sha256': digest(args.dump), 'target': {k: os.environ[k] for k in ('PGHOST', 'PGPORT', 'PGUSER', 'PGDATABASE')},
              'flags': [args.skip_backup, args.skip_pre_data, args.skip_data, args.skip_post_data]}
    if args.resume:
        state = json.loads(state_path.read_text())
        if state['config'] != config:
            p.error('Resume requires the same dump, target and skip flags')
        job = str(uuid.UUID(state['job']))
    else:
        if state_path.exists():
            p.error(f'State exists: {state_path}; use --resume or a new --state path')
        job = str(uuid.uuid4())
        state = {'job': job, 'config': config, 'backup_done': False,
                 'backup': str(args.backup_dir / f'remote-tools-{datetime.now():%Y%m%d-%H%M%S}-{job[:8]}.dump')}
    print(f'Target: {os.environ["PGUSER"]}@{os.environ["PGHOST"]}:{os.environ["PGPORT"]}/{os.environ["PGDATABASE"]}')
    print('Tables:', ', '.join(TABLES))
    print('WARNING: pre-data replaces selected tables; data without pre-data appends to existing tables.')
    print('Run only one restore process against this target and stop writers until completion.')
    if not args.yes and input('Type RESTORE to continue: ') != 'RESTORE':
        return
    retry(lambda: sql('SELECT 1'), args)
    extensions = retry(lambda: sql("SELECT extname FROM pg_extension WHERE extname IN ('vector','pg_textsearch','pg_trgm')"), args)
    if set(extensions.splitlines()) != {'vector', 'pg_textsearch', 'pg_trgm'}:
        raise RuntimeError('Required extensions missing')
    save_state(state_path, state)
    retry(lambda: sql(f'''CREATE SCHEMA IF NOT EXISTS tool_restore_admin;
CREATE TABLE IF NOT EXISTS {MARKER} (job_id uuid NOT NULL, phase text NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(job_id, phase));'''), args)
    if not args.skip_backup and not state['backup_done']:
        path = Path(state['backup'])
        path.parent.mkdir(parents=True, exist_ok=True)
        retry(lambda: backup(path), args)
        state['backup_done'] = True
        save_state(state_path, state)
    if not args.skip_pre_data:
        # No CASCADE: unrelated dependencies cause a safe rollback.
        drops = 'DROP TABLE IF EXISTS ' + ', '.join('public.' + t for t in TABLES) + ';\n'
        drops += '\n'.join('DROP FUNCTION IF EXISTS public.' + f + ';' for f in FUNCTIONS)
        retry(lambda: restore_phase(args, job, 'pre-data', selected, 'pre-data', drops), args)
    if not args.skip_data:
        for table in TABLES:
            retry(lambda: restore_phase(args, job, 'data:' + table, [data[table]], 'data'), args)
    if not args.skip_post_data:
        retry(lambda: restore_phase(args, job, 'post-data', selected, 'post-data'), args)
    for table in TABLES:
        retry(lambda: sql(f'ANALYZE public.{table}'), args)
    if not args.skip_post_data:
        actual = retry(lambda: sql("SELECT conname FROM pg_constraint WHERE conrelid IN (" + ','.join(f"'public.{t}'::regclass" for t in TABLES) + ") UNION SELECT tgname FROM pg_trigger WHERE tgrelid='public.tool_metadata'::regclass AND NOT tgisinternal"), args)
        if missing := REQUIRED - set(actual.splitlines()):
            raise RuntimeError(f'Missing restored objects: {sorted(missing)}')
    for table in TABLES:
        count = retry(lambda: sql(f'SELECT count(*) FROM public.{table}'), args)
        print(f'{table}: {count} rows')
    print(f'Restore completed. State retained: {state_path}')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, sp.CalledProcessError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        if isinstance(e, sp.CalledProcessError) and e.stderr:
            print(e.stderr, file=sys.stderr)
        print('If a state file was created, resume with the same options plus --resume.', file=sys.stderr)
        sys.exit(1)
