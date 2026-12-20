"""Small outbound SSH bridge: server queues file jobs, PC runs them in one folder.
Transport is a forced SSH command, never a remote shell. Python stdlib only.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import uuid

LIMIT = 131072

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass


@contextlib.contextmanager
def database(path):
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            'CREATE TABLE IF NOT EXISTS jobs ('
            'id TEXT PRIMARY KEY, pc TEXT, state TEXT, payload TEXT, result TEXT, '
            'created REAL, expires REAL, lease TEXT, leased_until REAL)'
        )
        conn.commit()
        if os.name != 'nt':
            os.chmod(path, 0o600)
        yield conn
    finally:
        conn.close()


def dumps_utf8(obj):
    return json.dumps(obj, ensure_ascii=False)


def validate_payload(payload):
    if not isinstance(payload, dict) or payload.get('action') not in ['write_file', 'read_file', 'list_files']:
        raise ValueError('unsupported_file_action')
    if len(dumps_utf8(payload).encode('utf-8')) > LIMIT:
        raise ValueError('payload_too_large')


def submit(conn, pc, payload):
    validate_payload(payload)
    now = time.time()
    job = uuid.uuid4().hex[:16]
    conn.execute(
        'INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?)',
        (job, pc, 'queued', dumps_utf8(payload), None, now, now + 300, None, 0),
    )
    conn.commit()
    return {'id': job, 'state': 'queued', 'expires_in_seconds': 300}


def transport(conn, pc, request):
    if not isinstance(request, dict):
        raise ValueError('invalid_request')
    now = time.time()
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            "UPDATE jobs SET state='expired' WHERE pc=? AND expires<? AND state IN ('queued','running')",
            (pc, now),
        )
        if request.get('op') == 'claim':
            row = conn.execute(
                "SELECT * FROM jobs WHERE pc=? AND (state='queued' OR (state='running' AND leased_until<?)) "
                "ORDER BY created LIMIT 1",
                (pc, now),
            ).fetchone()
            if row is None:
                return {'ok': True, 'job': None}
            lease = secrets.token_hex(16)
            conn.execute(
                "UPDATE jobs SET state='running',lease=?,leased_until=? WHERE id=?",
                (lease, now + 60, row['id']),
            )
            return {'ok': True, 'job': {'id': row['id'], 'lease': lease, 'payload': json.loads(row['payload'])}}
        if request.get('op') == 'finish':
            row = conn.execute('SELECT * FROM jobs WHERE id=? AND pc=?', (str(request.get('id', '')), pc)).fetchone()
            if (
                row is None
                or row['state'] != 'running'
                or not secrets.compare_digest(row['lease'] or '', str(request.get('lease', '')))
                or row['leased_until'] < now
            ):
                raise ValueError('invalid_job_lease')
            result = request.get('result')
            if not isinstance(result, dict) or len(dumps_utf8(result).encode('utf-8')) > LIMIT:
                raise ValueError('invalid_result')
            state = 'completed' if result.get('ok') is True else 'failed'
            conn.execute(
                'UPDATE jobs SET state=?,result=?,lease=NULL,leased_until=0 WHERE id=?',
                (state, dumps_utf8(result), row['id']),
            )
            return {'ok': True, 'state': state}
        raise ValueError('unsupported_transport_operation')


def scoped_file(workspace, name):
    if not isinstance(name, str) or not name or '\\' in name:
        raise ValueError('relative_file_required')
    rel = Path(name)
    if (
        rel.is_absolute()
        or rel.drive
        or any(part in ['..', '.'] or part.startswith('.') or part.lower() == 'secrets' for part in rel.parts)
    ):
        raise ValueError('file_outside_scope')
    target = (workspace / rel).resolve()
    if not target.is_relative_to(workspace) or target == workspace or target.suffix.lower() not in ['.txt', '.md', '.csv', '.json']:
        raise ValueError('file_outside_scope')
    return target


def execute(workspace, payload):
    validate_payload(payload)
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise ValueError('workspace_missing')
    action = payload['action']
    if action == 'list_files':
        files = []
        for p in sorted(workspace.rglob('*')):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(workspace).parts
            if any(part.startswith('.') or part.lower() == 'secrets' for part in rel_parts):
                continue
            if p.suffix.lower() in ['.txt', '.md', '.csv', '.json']:
                files.append(p.relative_to(workspace).as_posix())
            if len(files) >= 40:
                break
        return {'ok': True, 'files': files}
    target = scoped_file(workspace, payload.get('path'))
    if action == 'write_file':
        content = payload.get('content')
        if not isinstance(content, str) or len(content.encode('utf-8')) > 60000:
            raise ValueError('invalid_file_content')
        raw = content.encode('utf-8')
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open('xb') as stream:
                stream.write(raw)
        except FileExistsError:
            if target.stat().st_size > 60000 or target.read_bytes() != raw:
                raise ValueError('existing_file_preserved') from None
        return {
            'ok': True,
            'path': str(target),
            'bytes': len(raw),
            'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'needs_owner_review': True,
        }
    if not target.is_file() or target.stat().st_size > 60000:
        raise ValueError('file_missing_or_too_large')
    return {'ok': True, 'path': str(target), 'text': target.read_text(encoding='utf-8-sig')}


def rpc(config, request):
    host = config.get('ssh_host', '')
    if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@:-]{0,200}', host):
        raise ValueError('invalid_ssh_alias')
    wire = dumps_utf8(request).encode('utf-8')
    if len(wire) > LIMIT:
        raise ValueError('request_too_large')
    result = subprocess.run(
        ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10', host, 'boost-pc-link'],
        input=wire,
        capture_output=True,
        timeout=25,
    )
    if result.returncode or len(result.stdout) > LIMIT * 2:
        raise ValueError('pc_transport_unavailable')
    response = json.loads(result.stdout.decode('utf-8'))
    if not isinstance(response, dict) or response.get('ok') is not True:
        raise ValueError('pc_transport_rejected')
    return response


def worker(config, once=False):
    workspace = Path(config.get('workspace', ''))
    if not workspace.is_absolute() or not workspace.is_dir():
        raise ValueError('absolute_existing_workspace_required')
    while True:
        try:
            job = rpc(config, {'op': 'claim'}).get('job')
        except (OSError, ValueError, subprocess.SubprocessError):
            if once:
                raise
            print(dumps_utf8({'state': 'waiting_for_server'}), flush=True)
            time.sleep(5)
            continue
        if job:
            try:
                result = execute(workspace, job['payload'])
            except Exception as error:
                result = {'ok': False, 'error': str(error) if isinstance(error, ValueError) else 'pc_file_operation_failed'}
            reply = {'op': 'finish', 'id': job['id'], 'lease': job['lease'], 'result': result}
            if len(dumps_utf8(reply).encode('utf-8')) > LIMIT:
                reply['result'] = {'ok': False, 'error': 'result_too_large'}
            try:
                rpc(config, reply)
            except (OSError, ValueError, subprocess.SubprocessError):
                if once:
                    raise
                print(dumps_utf8({'job_id': job['id'], 'state': 'result_delivery_unconfirmed'}), flush=True)
                time.sleep(5)
                continue
            print(dumps_utf8({'job_id': job['id'], 'ok': reply['result'].get('ok')}), flush=True)
        if once:
            return
        time.sleep(5)


def load_request_arg(raw_arg):
    if not raw_arg:
        raise ValueError('request_required')
    stripped = raw_arg.strip()
    if stripped.startswith('{'):
        return json.loads(stripped)
    return json.loads(Path(raw_arg).read_text(encoding='utf-8-sig'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['submit', 'status', 'transport', 'worker'])
    parser.add_argument('--db', type=Path)
    parser.add_argument('--pc-id')
    parser.add_argument('--job')
    parser.add_argument('--request')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    try:
        if args.mode == 'worker':
            worker(json.loads(args.config.read_text(encoding='utf-8-sig')), args.once)
            return 0
        if not args.db or not args.pc_id:
            raise ValueError('db_and_pc_id_required')
        with database(args.db) as conn:
            if args.mode == 'submit':
                result = submit(conn, args.pc_id, load_request_arg(args.request))
            elif args.mode == 'transport':
                raw = sys.stdin.buffer.read(LIMIT + 1)
                if len(raw) > LIMIT:
                    raise ValueError('request_too_large')
                result = transport(conn, args.pc_id, json.loads(raw.decode('utf-8-sig')))
            else:
                row = conn.execute('SELECT id,state,result,expires FROM jobs WHERE id=? AND pc=?', (args.job, args.pc_id)).fetchone()
                if row is None:
                    raise ValueError('job_not_found')
                result = dict(row)
                result['result'] = json.loads(result['result']) if result['result'] else None
                if result['expires'] < time.time() and result['state'] in ['queued', 'running']:
                    result['state'] = 'expired'
        print(dumps_utf8(result))
        return 0
    except Exception as error:
        code = str(error) if isinstance(error, ValueError) and re.fullmatch('[a-z_]+', str(error)) else 'pc_link_error_check_setup'
        print(dumps_utf8({'ok': False, 'error': code}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
