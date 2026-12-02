"""Tie an automatic Influmeter submission to a successful weekly ensemble job."""
import argparse
import base64
import csv
from datetime import date
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess


RECORD_STEP = 'Record committed ensemble for Influmeter'


def output(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
        for key, value in values.items():
            if '\n' in str(value) or '\r' in str(value):
                raise ValueError('Unexpected multiline output')
            stream.write(f'{key}={value}\n')


def validate_csv(data, year_week):
    if not re.fullmatch(r'\d{4}_\d{2}', year_week):
        raise ValueError('Invalid ensemble ISO week')
    year, week = map(int, year_week.split('_'))
    date.fromisocalendar(year, week, 1)
    reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig')))
    required = {'anno', 'settimana', 'luogo', 'target', 'orizzonte', 'tipo_valore', 'id_valore', 'valore'}
    if not required <= set(reader.fieldnames or []):
        raise ValueError('Ensemble CSV has missing columns')
    ari = 0
    for row in reader:
        if int(row['anno']) != year or int(row['settimana']) != week:
            raise ValueError('Ensemble CSV belongs to another forecasting round')
        if (row['target'] == 'ARI' and row['tipo_valore'] == 'quantile'
                and int(row['orizzonte']) in (1, 2, 3, 4)):
            ari += 1
    if not ari:
        raise ValueError('Ensemble CSV has no ARI quantiles for horizons 1–4')


def artifact_name(run_id, attempt):
    return f'influmeter-ensemble-{int(run_id)}-{int(attempt)}'


def record(repo, filename, destination):
    if not re.fullmatch(r'\d{4}_\d{2}\.csv', filename):
        raise ValueError('Invalid ensemble filename')
    relative = 'previsioni/Influcast-Ensemble/' + filename
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])
    commit = git('rev-parse', 'HEAD').decode().strip()
    data = git('show', f'{commit}:{relative}')
    if data != (Path(repo) / relative).read_bytes():
        raise ValueError('Ensemble CSV differs from the committed version')
    year_week = filename[:-4]
    validate_csv(data, year_week)
    metadata = {
        'repository': os.environ['GITHUB_REPOSITORY'],
        'run_id': int(os.environ['GITHUB_RUN_ID']),
        'run_attempt': int(os.environ['GITHUB_RUN_ATTEMPT']),
        'year_week': year_week,
        'ensemble_path': relative,
        'commit': commit,
        'blob': git('rev-parse', f'{commit}:{relative}').decode().strip(),
        'sha256': hashlib.sha256(data).hexdigest(),
    }
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata, indent=2) + '\n')


def api(path):
    # gh handles API authentication; tokens never become command arguments.
    response = subprocess.run(['gh', 'api', path], capture_output=True, text=True, timeout=60)
    if response.returncode:
        raise RuntimeError(f'GitHub API request failed for {path}: {response.stderr.strip()}')
    return json.loads(response.stdout)


def collection(path, key, get=api):
    items = []
    for page in range(1, 101):
        result = get(f'{path}?per_page=100&page={page}')
        batch = result[key]
        items.extend(batch)
        if len(items) >= result['total_count']:
            return items
        if not batch:
            break
    raise ValueError('Incomplete GitHub API result')


def select(event, repository, get=api):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Invalid source repository')
    parent = event['workflow_run']
    run_id, attempt = int(parent['id']), int(parent['run_attempt'])
    run_path = f'repos/{repository}/actions/runs/{run_id}'
    run = get(run_path)
    if (run['name'] != 'WeeklyPipeline' or run['head_branch'] != 'main'
            or run['head_repository']['full_name'] != repository):
        raise ValueError('Unexpected source workflow or repository')
    if run['run_attempt'] != attempt or run['status'] != 'completed':
        return {'ready': 'false', 'reason': 'A newer weekly attempt is running or has completed'}
    if run['conclusion'] == 'cancelled':
        return {'ready': 'false', 'reason': 'Weekly pipeline was cancelled'}
    if not 1 <= attempt <= 100:
        raise ValueError('Invalid weekly run attempt')
    source_attempt = None
    # A rerun of failed jobs may omit the already successful ensemble job.
    # Use an earlier attempt only when that job is absent, never after failure/skip.
    for candidate in range(attempt, 0, -1):
        jobs = collection(f'{run_path}/attempts/{candidate}/jobs', 'jobs', get)
        matches = [job for job in jobs if any(step['name'] == RECORD_STEP
                                              for step in job.get('steps', []))]
        if not matches:
            continue
        if (len(matches) != 1 or matches[0]['conclusion'] != 'success'
                or not any(step['name'] == RECORD_STEP and step.get('conclusion') == 'success'
                           for step in matches[0].get('steps', []))):
            return {'ready': 'false', 'reason': 'Ensemble job did not complete successfully'}
        source_attempt = int(matches[0].get('run_attempt') or candidate)
        if not 1 <= source_attempt <= candidate:
            raise ValueError('Unexpected ensemble job attempt')
        break
    if source_attempt is None:
        return {'ready': 'false', 'reason': 'No attested successful ensemble job in this weekly run'}
    name = artifact_name(run_id, source_attempt)
    artifacts = collection(f'{run_path}/artifacts', 'artifacts', get)
    matches = [artifact for artifact in artifacts if artifact['name'] == name and not artifact['expired']]
    if len(matches) != 1:
        raise ValueError('Successful ensemble job has no unique available source artifact')
    return {'ready': 'true', 'artifact_name': name, 'source_attempt': str(source_attempt)}


def prepare(metadata, repository, run_id, attempt, destination, get=api):
    if (metadata['repository'] != repository or metadata['run_id'] != int(run_id)
            or metadata['run_attempt'] != int(attempt)):
        raise ValueError('Ensemble metadata belongs to another run or attempt')
    week = metadata['year_week']
    if not re.fullmatch(r'\d{4}_\d{2}', week):
        raise ValueError('Invalid metadata forecasting week')
    if metadata['ensemble_path'] != f'previsioni/Influcast-Ensemble/{week}.csv':
        raise ValueError('Unexpected metadata ensemble path')
    for field in ('commit', 'blob'):
        if not re.fullmatch(r'[a-f0-9]{40}', metadata[field]):
            raise ValueError(f'Invalid ensemble {field}')
    blob = get(f'repos/{repository}/git/blobs/{metadata["blob"]}')
    if blob.get('encoding') != 'base64' or blob.get('size', 0) > 10_000_000:
        raise ValueError('Unexpected ensemble blob encoding or size')
    data = base64.b64decode(blob['content'])
    if hashlib.sha256(data).hexdigest() != metadata['sha256']:
        raise ValueError('Ensemble SHA-256 mismatch')
    validate_csv(data, week)
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    output_path = Path(f'previsioni/influmeter/{week}_influmeter.csv')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    return {'year_week': week, 'csv_path': output_path.as_posix(),
            'ensemble_path': path.as_posix()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['record', 'select', 'prepare'])
    parser.add_argument('--repo', default='repo')
    parser.add_argument('--ensemble-file')
    parser.add_argument('--metadata', default='.influmeter-ensemble/ensemble-source.json')
    parser.add_argument('--ensemble-path', default='.influmeter-source/ensemble.csv')
    args = parser.parse_args()
    if args.operation == 'record':
        record(args.repo, args.ensemble_file, args.metadata)
        return
    if args.operation == 'select':
        values = ({'ready': 'true'} if os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch'
                  else select(json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()),
                              os.environ['GITHUB_REPOSITORY']))
        if values['ready'] == 'false':
            print('::notice::Influmeter skipped: ' + values['reason'])
    else:
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
        values = prepare(json.loads(Path(args.metadata).read_text()), os.environ['GITHUB_REPOSITORY'],
                         event['workflow_run']['id'], os.environ['SOURCE_ATTEMPT'], args.ensemble_path)
    output(values)


if __name__ == '__main__':
    main()
