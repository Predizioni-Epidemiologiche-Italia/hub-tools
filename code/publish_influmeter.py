"""Verify a validated and merged Influmeter PR before persistence and upload."""
import argparse
import json
import os
from pathlib import Path
import re
import time

from influmeter_source import api, collection, output


def changes(metadata):
    value = metadata.get('pr-changes')
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Missing validated changes')
    files = list(dict.fromkeys(value.split()))
    if not all(re.fullmatch(r'previsioni/influmeter/\d{4}_\d{2}_influmeter\.csv', file)
               for file in files):
        raise ValueError('Receipt contains non-Influmeter changes')
    return files


def receipt(destination='pr_changes.json'):
    metadata = {'pr-changes': os.environ['CHANGED_FILES']}
    metadata['validation'] = {
        'repository': os.environ['GITHUB_REPOSITORY'],
        'run_id': int(os.environ['GITHUB_RUN_ID']),
        'run_attempt': int(os.environ['GITHUB_RUN_ATTEMPT']),
        'pr_number': int(os.environ['PR_NUMBER']),
        'head_sha': os.environ['HEAD_SHA'],
    }
    changes(metadata)
    if not re.fullmatch(r'[a-f0-9]{40}', metadata['validation']['head_sha']):
        raise ValueError('Invalid validated head SHA')
    Path(destination).write_text(json.dumps(metadata, indent=2) + '\n')


def select(repository, run_id, expected_attempt='', get=api):
    run_id = int(run_id)
    if run_id <= 0:
        raise ValueError('Invalid validation run ID')
    prefix = f'repos/{repository}/actions/runs/{run_id}'
    run = get(prefix)
    if (run['name'] != 'ValidateInflumeter' or run['event'] != 'pull_request_target'
            or run['repository']['full_name'] != repository):
        raise ValueError('Source is not an Influcast Influmeter validation run')
    attempt = int(run['run_attempt'])
    if expected_attempt and attempt != int(expected_attempt):
        return {'ready': 'false', 'reason': 'Validation run was superseded by a new attempt'}
    if run['status'] != 'completed' or run['conclusion'] != 'success':
        return {'ready': 'false', 'reason': 'Validation workflow did not complete successfully'}
    jobs = collection(f'{prefix}/attempts/{attempt}/jobs', 'jobs', get)
    successful = [job for job in jobs if job['name'] == 'on_successful_validation']
    if len(successful) != 1 or successful[0]['conclusion'] != 'success':
        # A failed validation can still produce a green run after commenting on the PR.
        return {'ready': 'false', 'reason': 'No successful validation-and-merge job'}
    artifacts = collection(f'{prefix}/artifacts', 'artifacts', get)
    artifacts = [a for a in artifacts if a['name'] == 'pr_changes' and not a['expired']]
    if len(artifacts) != 1:
        raise ValueError('Missing or ambiguous validation artifact')
    return {'ready': 'true', 'validation_run_id': str(run_id),
            'validation_attempt': str(successful[0].get('run_attempt') or attempt),
            'artifact_id': str(artifacts[0]['id'])}


def pull_files(repository, number, get):
    files = []
    for page in range(1, 101):
        batch = get(f'repos/{repository}/pulls/{number}/files?per_page=100&page={page}')
        if not isinstance(batch, list):
            raise ValueError('Unexpected PR file list')
        files.extend(batch)
        if len(batch) < 100:
            return files
    raise ValueError('Incomplete PR file list')


def verify_merge(metadata, repository, run_id, attempt, get=api,
                 wait_seconds=600, sleep=time.sleep, clock=time.monotonic):
    files = changes(metadata)
    validation = metadata.get('validation', {})
    if (validation.get('repository') != repository or validation.get('run_id') != int(run_id)
            or validation.get('run_attempt') != int(attempt)):
        raise ValueError('Validation receipt does not match the selected run and attempt')
    number = int(validation['pr_number'])
    head = validation['head_sha']
    if number <= 0 or not re.fullmatch(r'[a-f0-9]{40}', head):
        raise ValueError('Invalid validated PR identity')
    deadline = clock() + wait_seconds
    while True:
        pr = get(f'repos/{repository}/pulls/{number}')
        if pr['base']['repo']['full_name'] != repository or pr['base']['ref'] != 'main':
            raise ValueError('Validated PR does not target this repository main branch')
        if pr['head']['sha'] != head:
            raise ValueError('PR changed after validation; a new validation is required')
        if pr['merged']:
            break
        if pr['state'] == 'closed':
            raise ValueError('Validated PR was closed without merging')
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError('PR has not merged yet; retry publication after the merge completes')
        sleep(min(10, remaining))
    merge_sha = pr['merge_commit_sha']
    if not re.fullmatch(r'[a-f0-9]{40}', merge_sha or ''):
        raise ValueError('Missing actual merge commit')
    pr_files = pull_files(repository, number, get)
    if len(pr_files) != pr['changed_files'] or {file['filename'] for file in pr_files} != set(files):
        raise ValueError('Validated change list does not match the merged PR')
    main_sha = get(f'repos/{repository}/commits/main')['sha']
    for file in pr_files:
        if file['status'] not in ('added', 'modified'):
            raise ValueError('Unsupported merged file operation')
        for ref in (merge_sha, main_sha):
            content = get(f'repos/{repository}/contents/{file["filename"]}?ref={ref}')
            if content.get('type') != 'file' or content.get('sha') != file['sha']:
                raise ValueError('Validated CSV is missing or changed on main')
    return {'ready': 'true', 'pr_number': str(number), 'merge_commit': merge_sha}


def summarize(results):
    check = results['check_validation']
    expected_skip = check['result'] == 'success' and check.get('outputs', {}).get('ready') != 'true'
    failed = not expected_skip and any(job['result'] != 'success' for job in results.values())
    url = (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
           f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    lines = ['## Publish Influmeter', '', '| Stage | Result |', '| --- | --- |']
    lines += [f"| {name} | {job['result']} |" for name, job in results.items()]
    if expected_skip:
        lines += ['', 'No eligible successful validation: persistence and upload skipped.']
    lines += ['', f'Run: {url}']
    report = '\n'.join(lines) + '\n'
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
        stream.write(report)
    Path('publish-influmeter-result.txt').write_text(report)
    return {'failed': str(failed).lower(), 'email_configured': str(bool(
        os.getenv('EMAIL_USERNAME') and os.getenv('EMAIL_PASSWORD'))).lower()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['receipt', 'select', 'merge', 'summary'])
    parser.add_argument('--metadata', default='validated-artifact/pr_changes.json')
    args = parser.parse_args()
    if args.operation == 'receipt':
        receipt()
        return
    if args.operation == 'select':
        values = select(os.environ['GITHUB_REPOSITORY'], os.environ['VALIDATION_RUN_ID'],
                        os.getenv('VALIDATION_ATTEMPT', ''))
        if values['ready'] == 'false':
            print('::notice::Influmeter publication skipped: ' + values['reason'])
    elif args.operation == 'merge':
        values = verify_merge(json.loads(Path(args.metadata).read_text()),
                              os.environ['GITHUB_REPOSITORY'], os.environ['VALIDATION_RUN_ID'],
                              os.environ['VALIDATION_ATTEMPT'])
    else:
        values = summarize(json.loads(os.environ['RESULTS']))
    output(values)


if __name__ == '__main__':
    main()
