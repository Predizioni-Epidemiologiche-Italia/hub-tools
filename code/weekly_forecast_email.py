"""Prepare weekly report emails and keep a durable record of delivery attempts.

This module never sends mail. The Influcast workflow owns SMTP and its secrets.
"""
import argparse
import base64
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen


TARGET = 'Predizioni-Epidemiologiche-Italia/Influcast'
RECEIPTS = 'supporting-files/weekly-email-deliveries'


def now():
    return datetime.now(timezone.utc).isoformat()


def boolean(name, default):
    value = os.environ.get(name, default)
    if value not in ('true', 'false'):
        raise ValueError(f'{name} must be explicitly true or false')
    return value == 'true'


def output(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
        for key, value in values.items():
            if '\n' in str(value) or '\r' in str(value):
                raise ValueError('Multiline workflow output is not allowed')
            stream.write(f'{key}={value}\n')


def summary(message):
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
        stream.write(message + '\n')


def context(week, source_commit, source_repository):
    if not re.fullmatch(r'[0-9]{4}_[0-9]{2}', week):
        raise ValueError('Week must have the form YYYY_WW')
    date.fromisocalendar(*map(int, week.split('_')), 1)
    if not re.fullmatch(r'[0-9a-f]{40}', source_commit):
        raise ValueError('Source commit must be a full 40-character commit SHA')
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*',
                        source_repository):
        raise ValueError('Invalid configured source repository')
    return {'week': week, 'source_commit': source_commit,
            'source_repository': source_repository}


def read_file(root, relative, limit):
    root = Path(root).resolve()
    path = root / relative
    # Reject symlinks in both the filename and its parent directories.
    if any(part.is_symlink() for part in (path, *path.parents)) or not path.is_file():
        raise ValueError(f'Missing file or symbolic link: {relative}')
    size = path.stat().st_size
    if not 0 < size <= limit:
        raise ValueError(f'Empty or oversized file: {relative}')
    return path.read_bytes()


def prepare(source, destination, ctx):
    source, destination = Path(source).resolve(), Path(destination)
    commit = subprocess.check_output(
        ['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    if commit != ctx['source_commit']:
        raise ValueError('Source checkout does not match the requested commit')
    week = ctx['week']
    folder = Path('output') / week
    names = [f'Influcast_forecasts_{week}.pdf', 'email_subject.txt', 'email_body.txt']
    files = {name: read_file(source, folder / name, limit) for name, limit in zip(
        names, [20 * 1024 * 1024, 4096, 100 * 1024])}
    pdf, subject_bytes, body = (files[name] for name in names)
    if not pdf.startswith(b'%PDF-') or b'%%EOF' not in pdf[-1024:]:
        raise ValueError('Attachment is not a complete PDF file')
    subject = subject_bytes.decode('utf-8').rstrip('\n')
    if (not subject.strip() or len(subject.encode('utf-8')) > 998
            or any(ord(char) < 32 or ord(char) == 127 for char in subject)):
        raise ValueError('Email subject must be a single nonempty line without control characters')
    text = body.decode('utf-8')
    if not text.strip() or '\x00' in text:
        raise ValueError('Email body must be nonempty UTF-8 text without NUL characters')
    # Confirm these are the committed bytes, not modified files left in the checkout.
    for name, data in files.items():
        committed = subprocess.check_output(
            ['git', '-C', str(source), 'show', f'{commit}:{folder.as_posix()}/{name}'])
        if committed != data:
            raise ValueError(f'Source file differs from its committed version: {name}')
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (destination / name).write_bytes(data)
    metadata = dict(ctx, files={name: {'sha256': hashlib.sha256(data).hexdigest(),
                                      'bytes': len(data)} for name, data in files.items()})
    (destination / 'metadata.json').write_text(json.dumps(metadata, indent=2) + '\n')
    return {'subject': subject, 'body_path': (destination / names[2]).as_posix(),
            'pdf_path': (destination / names[0]).as_posix()}


def github(method, path, payload=None, missing_ok=False):
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    request = Request('https://api.github.com/' + path, data=data, method=method, headers={
        'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
        'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json',
        'User-Agent': 'Influcast-weekly-email',
    })
    try:
        with urlopen(request, timeout=60) as response:
            return json.load(response)
    except HTTPError as error:
        if missing_ok and error.code == 404:
            return None
        # Do not log request headers, tokens or response bodies.
        raise RuntimeError(f'GitHub {method} failed (HTTP {error.code}) for {path}') from None


def receipt_path(week):
    return f'repos/{TARGET}/contents/{RECEIPTS}/{week}.json'


def get_receipt(week, api):
    item = api('GET', receipt_path(week) + '?ref=main', missing_ok=True)
    if item is None:
        return None, None
    if item.get('type') != 'file' or item.get('encoding') != 'base64':
        raise ValueError('Unexpected delivery record format')
    record = json.loads(base64.b64decode(item['content']))
    if record.get('week') != week or record.get('status') not in ('sending', 'sent'):
        raise ValueError('Invalid existing delivery record')
    return record, item['sha']


def put_receipt(record, sha, api):
    payload = {
        'branch': 'main',
        'message': f"Weekly email {record['week']}: {record['status']}",
        'content': base64.b64encode((json.dumps(record, indent=2) + '\n').encode()).decode(),
    }
    if sha:
        payload['sha'] = sha  # Conditional update: never overwrite a concurrent change.
    api('PUT', receipt_path(record['week']), payload=payload)


def check_bundle(folder, ctx):
    folder = Path(folder)
    metadata = json.loads((folder / 'metadata.json').read_text())
    if any(metadata.get(key) != value for key, value in ctx.items()):
        raise ValueError('Prepared email does not match the requested source')
    expected = {f"Influcast_forecasts_{ctx['week']}.pdf", 'email_subject.txt', 'email_body.txt'}
    if set(metadata.get('files', {})) != expected:
        raise ValueError('Prepared email has an unexpected file list')
    for name, info in metadata['files'].items():
        data = read_file(folder, name, 20 * 1024 * 1024)
        if len(data) != info['bytes'] or hashlib.sha256(data).hexdigest() != info['sha256']:
            raise ValueError('Prepared email changed after validation')
    return metadata


def reserve(folder, ctx, run_id, run_attempt, dry_run=False, resend=False, api=github):
    metadata = check_bundle(folder, ctx)
    previous, sha = get_receipt(ctx['week'], api)
    if dry_run:
        state = previous['status'] if previous else 'none'
        summary(f"## Weekly forecast email: dry run\n\nWeek: {ctx['week']}. "
                f"Files validated at `{ctx['source_commit']}`. Existing delivery record: {state}.\n\n"
                'No email sent and no delivery record changed.')
        return {'send': 'false', 'result': 'dry-run'}
    if previous and not resend:
        if previous['status'] == 'sent':
            summary(f"## Weekly forecast email\n\nWeek {ctx['week']} was already sent. "
                    'Duplicate request skipped, even if the source commit changed.')
            return {'send': 'false', 'result': 'already-sent'}
        raise ValueError('An earlier delivery attempt has an uncertain outcome. '
                         'Check its run and the mailbox before explicitly requesting resend.')
    record = dict(metadata, status='sending', started_at=now(),
                  run_id=str(run_id), run_attempt=str(run_attempt))
    if previous:
        record['previous_attempts'] = previous.get('previous_attempts', []) + [
            {key: value for key, value in previous.items() if key != 'previous_attempts'}]
    put_receipt(record, sha, api)
    summary(f"## Weekly forecast email\n\nWeek: {ctx['week']}. Delivery attempt recorded "
            f"before SMTP. Source: `{ctx['source_repository']}@{ctx['source_commit']}`.")
    return {'send': 'true', 'result': 'reserved'}


def mark_sent(folder, ctx, run_id, run_attempt, api=github):
    metadata = check_bundle(folder, ctx)
    record, sha = get_receipt(ctx['week'], api)
    if (not record or record['status'] != 'sending' or record.get('run_id') != str(run_id)
            or record.get('run_attempt') != str(run_attempt)
            or any(record.get(key) != value for key, value in metadata.items())):
        raise ValueError('Delivery reservation does not belong to this run and content')
    record.update(status='sent', sent_at=now())
    put_receipt(record, sha, api)
    summary('SMTP action completed successfully. Delivery record updated to **sent**.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['validate', 'prepare', 'reserve', 'sent'])
    parser.add_argument('--source', default='weekly-email-source')
    parser.add_argument('--bundle', default='weekly-email')
    args = parser.parse_args()
    if os.environ.get('GITHUB_REPOSITORY') != TARGET or os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ValueError('Weekly email delivery must run from Influcast main')
    ctx = context(os.environ['REPORT_WEEK'], os.environ['SOURCE_COMMIT'],
                  os.environ['SOURCE_REPOSITORY'])
    if args.operation == 'validate':
        output(ctx)
    elif args.operation == 'prepare':
        output(prepare(args.source, args.bundle, ctx))
    elif args.operation == 'reserve':
        dry_run = boolean('DRY_RUN', 'true')
        resend = boolean('RESEND', 'false')
        if not dry_run:
            for name in ('EMAIL_USERNAME', 'EMAIL_PASSWORD', 'EMAIL_RECIPIENTS'):
                if not os.environ.get(name, '').strip():
                    raise ValueError(f'Missing {name}: refusing to reserve a live delivery')
        output(reserve(args.bundle, ctx, os.environ['GITHUB_RUN_ID'],
                       os.environ['GITHUB_RUN_ATTEMPT'], dry_run=dry_run,
                       resend=resend))
    else:
        mark_sent(args.bundle, ctx, os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT'])


if __name__ == '__main__':
    main()
