"""Explicit, one-way export from read-only SQLite into an empty PostgreSQL schema.

This script never runs at startup, never deletes or modifies the SQLite source,
and requires the operator to pass ``--confirm-empty-target`` after taking a
backup. It is intended for PostgreSQL installations initialized with the
backend schema. Tests exercise it with temporary SQLite databases and a fake
target connection; real PostgreSQL execution is not verified by those tests.

Source application tables are exported in foreign-key-safe order:

    projects, settings, users, cloud_projects, cloud_file_versions, sessions,
    auth_attempts, tasks, workflows, workflow_approvals, workflow_tasks,
    vercel_deployments, workers, jobs, job_artifacts, job_reviews,
    apply_journal, audit_events

Unsupported source tables (anything outside that list and SQLite's internal
``sqlite_*`` tables) are checked before any target insert:

* a populated unsupported table is explicitly rejected with its name and row
  count;
* an empty unsupported table is ignored and documented here as excluded.

Supported tables must have exactly their expected column set. Unknown or
missing source columns are rejected with the table and column names so data is
never silently dropped or written to the wrong column.

PostgreSQL type handling preserves durable identifiers and relationships:

* every BIGSERIAL ``id`` table restores its sequence after insert; an empty
  serial table is set to ``setval(seq, 1, false)`` and a populated table to
  ``setval(seq, max(id), true)``;
* ``TIMESTAMPTZ`` columns are parsed from SQLite ISO-8601 text into
  timezone-aware datetimes (naive values are treated as UTC);
* ``jobs.payload`` is parsed from JSON text and wrapped with psycopg ``Jsonb``
  when psycopg is installed, keeping PostgreSQL-only queue rows safe;
* ``jobs.cancel_requested`` is converted from SQLite 0/1 to a PostgreSQL bool.

The target non-empty guard covers every supported application table (not only
accounts). Tables are copied with plain INSERT statements after the target is
confirmed empty; conflicts or other failures abort and roll back the caller's
transaction. Per-table source/target row counts are verified before success.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


class ExportError(RuntimeError):
    pass


SUPPORTED_TABLES = (
    'projects',
    'settings',
    'users',
    'cloud_projects',
    'cloud_file_versions',
    'sessions',
    'auth_attempts',
    'tasks',
    'workflows',
    'workflow_approvals',
    'workflow_tasks',
    'vercel_deployments',
    'workers',
    'jobs',
    'job_artifacts',
    'job_reviews',
    'apply_journal',
    'audit_events',
)

TABLE_COLUMNS = {
    'projects': (
        'id', 'name', 'path', 'technology', 'created_at',
    ),
    'settings': (
        'key', 'value',
    ),
    'users': (
        'id', 'username', 'password_hash', 'created_at',
    ),
    'cloud_projects': (
        'id', 'owner_id', 'name', 'archived', 'version', 'created_at', 'updated_at',
    ),
    'cloud_file_versions': (
        'project_id', 'relative_path', 'digest', 'updated_at',
    ),
    'sessions': (
        'token_hash', 'user_id', 'csrf_hash', 'csrf_token', 'created_at', 'expires_at',
    ),
    'auth_attempts': (
        'id', 'address_key', 'attempted_at',
    ),
    'tasks': (
        'id', 'title', 'project_id', 'kind', 'status', 'details', 'created_at',
        'output', 'error', 'stderr', 'exit_code', 'duration_seconds',
        'started_at', 'finished_at', 'changes_json', 'approved_paths_json',
        'project_manifest_json', 'applied_at', 'workspace_path', 'owner_id',
    ),
    'workflows': (
        'id', 'project_id', 'request', 'status', 'plan_json', 'created_at',
        'updated_at', 'planned_at', 'plan_approved_at', 'execution_approved_at',
        'started_at', 'finished_at', 'plan_hash', 'plan_approval_expires_at',
        'execution_approval_expires_at', 'owner_id', 'cloud_project_id',
    ),
    'workflow_approvals': (
        'id', 'workflow_id', 'approval_type', 'approver', 'approved_at',
        'plan_hash', 'owner_id',
    ),
    'workflow_tasks': (
        'workflow_id', 'task_id', 'role', 'associated_at', 'baseline_status', 'owner_id',
    ),
    'vercel_deployments': (
        'id', 'project_json', 'target', 'source_digest', 'preview_id', 'status',
        'url', 'created_at', 'updated_at', 'inspection_error', 'metadata_json',
    ),
    'workers': (
        'worker_id', 'last_seen_at', 'active_job_id', 'credential_hash',
        'credential_generation', 'created_at', 'rotated_at', 'revoked_at', 'owner_id',
    ),
    'jobs': (
        'id', 'owner_id', 'project_id', 'workflow_id', 'job_type', 'state', 'payload',
        'created_at', 'scheduled_at', 'started_at', 'completed_at', 'attempt_count',
        'attempt_generation', 'max_attempts', 'worker_id', 'heartbeat_at',
        'cancel_requested', 'error_info', 'execution_timeout_seconds',
        'lease_expires_at', 'deadline_at', 'dedupe_key',
    ),
    'job_artifacts': (
        'id', 'job_id', 'owner_id', 'kind', 'artifact_key', 'digest', 'size_bytes',
        'created_at', 'expires_at',
    ),
    'job_reviews': (
        'id', 'job_id', 'owner_id', 'workflow_id', 'project_id',
        'base_snapshot_digest', 'project_state_digest', 'base_key', 'generation',
        'result_key', 'diff_key', 'diff_digest', 'status', 'created_at',
        'approved_at', 'applied_at',
    ),
    'apply_journal': (
        'id', 'review_id', 'job_id', 'owner_id', 'project_id', 'backup_key',
        'backup_digest', 'expected_digest', 'previous_digest', 'recovery_json',
        'state', 'created_at', 'updated_at', 'detail',
    ),
    'audit_events': (
        'id', 'event', 'actor', 'job_id', 'detail_json', 'created_at',
    ),
}

SERIAL_TABLES = (
    'projects',
    'users',
    'auth_attempts',
    'tasks',
    'workflows',
    'workflow_approvals',
    'job_artifacts',
    'job_reviews',
    'apply_journal',
    'audit_events',
)

TIMESTAMPTZ_COLUMNS = {
    'workers': frozenset({'last_seen_at', 'created_at', 'rotated_at', 'revoked_at'}),
    'jobs': frozenset({
        'created_at', 'scheduled_at', 'started_at', 'completed_at',
        'heartbeat_at', 'lease_expires_at', 'deadline_at',
    }),
    'job_artifacts': frozenset({'created_at', 'expires_at'}),
    'job_reviews': frozenset({'created_at', 'approved_at', 'applied_at'}),
    'apply_journal': frozenset({'created_at', 'updated_at'}),
    'audit_events': frozenset({'created_at'}),
}


def _quote_ident(name):
    return '"' + name.replace('"', '""') + '"'


def _parse_timestamp(value, table, column):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ExportError(f'{table}.{column} contains an invalid timestamp.')
    text = value.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ExportError(f'{table}.{column} contains an invalid timestamp.') from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_bool(value, table, column):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ('0', 'false', ''):
            return False
        if lowered in ('1', 'true'):
            return True
    raise ExportError(f'{table}.{column} contains an invalid boolean value.')


def _parse_json_object(value, table, column):
    if isinstance(value, dict):
        parsed = value
    elif isinstance(value, (str, bytes, bytearray)):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ExportError(f'{table}.{column} contains invalid JSON.') from exc
    else:
        raise ExportError(f'{table}.{column} contains invalid JSON.')
    if not isinstance(parsed, dict):
        raise ExportError(f'{table}.{column} must contain a JSON object.')
    return parsed


def _wrap_jsonb(value):
    try:
        from psycopg.types.json import Jsonb
    except ImportError:
        return value
    return Jsonb(value)


def _convert_row(table, row):
    converted = []
    for column in TABLE_COLUMNS[table]:
        value = row[column]
        if column in TIMESTAMPTZ_COLUMNS.get(table, ()):
            value = _parse_timestamp(value, table, column)
        elif table == 'jobs' and column == 'cancel_requested':
            value = _parse_bool(value, table, column)
        elif table == 'jobs' and column == 'payload':
            value = _wrap_jsonb(_parse_json_object(value, table, column))
        converted.append(value)
    return tuple(converted)


def open_sqlite_readonly(path):
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise ExportError(f'SQLite source not found: {source}')
    connection = sqlite3.connect(f'{source.as_uri()}?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA query_only = ON')
    return connection


def _table_names(connection):
    return {
        row['name']
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _validate_source(source):
    tables = _table_names(source)
    unsupported = sorted(
        table for table in tables
        if not table.startswith('sqlite_') and table not in TABLE_COLUMNS
    )
    populated = []
    for table in unsupported:
        count = int(source.execute(
            f'SELECT COUNT(*) FROM {_quote_ident(table)}'
        ).fetchone()[0])
        if count:
            populated.append((table, count))
    if populated:
        details = ', '.join(f'{table} ({count} rows)' for table, count in populated)
        raise ExportError(
            f'Source contains unsupported populated table(s): {details}. '
            'Refusing export before any target insert.'
        )
    for table in SUPPORTED_TABLES:
        if table not in tables:
            continue
        columns = [
            row['name']
            for row in source.execute(f'PRAGMA table_info({_quote_ident(table)})')
        ]
        expected = TABLE_COLUMNS[table]
        unknown = [column for column in columns if column not in expected]
        missing = [column for column in expected if column not in columns]
        if unknown:
            raise ExportError(
                f'Source table {table} has unsupported column(s): {", ".join(unknown)}.'
            )
        if missing:
            raise ExportError(
                f'Source table {table} is missing expected column(s): {", ".join(missing)}.'
            )
    return tables


def _target_count(target, table):
    row = target.execute(
        f'SELECT COUNT(*) AS n FROM {_quote_ident(table)}'
    ).fetchone()
    return int(row['n'])


def check_target_empty(target):
    nonempty = []
    for table in SUPPORTED_TABLES:
        try:
            count = _target_count(target, table)
        except Exception as exc:
            raise ExportError(
                f'Target table {table} is not readable; initialize the target PostgreSQL schema first.'
            ) from exc
        if count:
            nonempty.append(f'{table}={count}')
    if nonempty:
        raise ExportError(
            'Target contains application data; refusing to import (' + ', '.join(nonempty) + ').'
        )


def export_database(source, target):
    """Copy supported rows from a read-only SQLite connection into an empty target.

    The caller owns the target transaction; any error is intended to roll back
    every insert, sequence change, and count check performed here.
    """
    tables = _validate_source(source)
    check_target_empty(target)
    source_counts = {
        table: (
            int(source.execute(
                f'SELECT COUNT(*) FROM {_quote_ident(table)}'
            ).fetchone()[0])
            if table in tables else 0
        )
        for table in SUPPORTED_TABLES
    }
    for table in SUPPORTED_TABLES:
        if table not in tables:
            continue
        columns = TABLE_COLUMNS[table]
        column_sql = ', '.join(_quote_ident(column) for column in columns)
        placeholder_sql = ', '.join(['%s'] * len(columns))
        insert_sql = (
            f'INSERT INTO {_quote_ident(table)} ({column_sql}) VALUES ({placeholder_sql})'
        )
        for row in source.execute(f'SELECT * FROM {_quote_ident(table)}').fetchall():
            target.execute(insert_sql, _convert_row(table, row))
    for table in SERIAL_TABLES:
        row = target.execute(
            f'SELECT COALESCE(MAX(id), 0) AS max_id FROM {_quote_ident(table)}'
        ).fetchone()
        max_id = int(row['max_id'])
        if max_id > 0:
            target.execute(
                "SELECT setval(pg_get_serial_sequence(%s,'id'), %s, true)",
                (table, max_id),
            )
        else:
            target.execute(
                "SELECT setval(pg_get_serial_sequence(%s,'id'), 1, false)",
                (table,),
            )
    mismatches = []
    for table in SUPPORTED_TABLES:
        actual = _target_count(target, table)
        if actual != source_counts[table]:
            mismatches.append(
                f'{table}: source={source_counts[table]} target={actual}'
            )
    if mismatches:
        raise ExportError('Row count verification failed: ' + '; '.join(mismatches))
    return {
        'tables': {table: source_counts[table] for table in SUPPORTED_TABLES},
        'total': sum(source_counts.values()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--sqlite', required=True,
        help='Path to the source SQLite database (opened read-only).',
    )
    parser.add_argument(
        '--confirm-empty-target', action='store_true',
        help='Confirm the PostgreSQL target is empty and backed up.',
    )
    args = parser.parse_args(argv)
    if not args.confirm_empty_target:
        parser.error(
            'pass --confirm-empty-target after verifying the target is empty and backed up'
        )
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
    from app import config
    if config.DATABASE_BACKEND != 'postgresql':
        raise SystemExit(
            'Set UAD_DATABASE_BACKEND=postgresql and DATABASE_URL first.'
        )
    from app.database import initialize
    from app.postgres import connect
    try:
        initialize()
        with closing(open_sqlite_readonly(args.sqlite)) as source:
            with connect() as target:
                summary = export_database(source, target)
    except ExportError as exc:
        raise SystemExit(f'Export refused/failed: {exc}')
    print(
        f"Export complete: {summary['total']} rows across "
        f"{len(SUPPORTED_TABLES)} supported application tables."
    )
    print(
        'PostgreSQL sequences were restored and per-table source/target '
        'row counts matched.'
    )
    print(
        'Run scripts/verify_migrations.py --database postgresql and retain '
        'the SQLite backup until a separate restore drill succeeds.'
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
