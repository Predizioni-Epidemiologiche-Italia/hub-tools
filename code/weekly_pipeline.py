"""Resolve a shared forecasting round and report the orchestrator's results."""
import argparse
import csv
from datetime import date
import json
import os
from pathlib import Path
import re


def resolve_round(hub_path, season='', year_week=''):
    with (Path(hub_path) / 'supporting-files/forecasting_weeks.csv').open() as stream:
        rows = [row for row in csv.DictReader(stream)
                if row['is_latest'].strip().lower() == 'true']
    latest = {(row['season'], int(row['year']), int(row['week'])) for row in rows}
    if len(latest) != 1:
        raise ValueError('forecasting_weeks.csv must identify one current forecasting round')
    current_season, year, week = latest.pop()
    season = season or current_season
    year_week = year_week or f'{year}_{week:02d}'
    if not re.fullmatch(r'\d{4}-\d{4}', season) or not re.fullmatch(r'\d{4}_\d{2}', year_week):
        raise ValueError('Expected season YYYY-YYYY and ISO week YYYY_WW')
    start, end = map(int, season.split('-'))
    year, week = map(int, year_week.split('_'))
    monday = date.fromisocalendar(year, week, 1)
    if end != start + 1 or start != (monday.year if monday.month >= 7 else monday.year - 1):
        raise ValueError('Forecasting week does not belong to selected season')
    if not (Path(hub_path) / f'supporting-files/settimane_{season}.csv').is_file():
        raise ValueError('Missing ISO week calendar for selected season')
    return {'season': season, 'year_week': year_week}


def summarize(results):
    failed = any(job['result'] != 'success' for job in results.values())
    url = (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
           f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    lines = ['## Weekly pipeline', '', '| Stage | Result |', '| --- | --- |']
    lines += [f"| {name} | {job['result']} |" for name, job in results.items()]
    lines += ['', f'Run: {url}']
    report = '\n'.join(lines) + '\n'
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
        out.write(report)
    Path('pipeline-result.txt').write_text(report)
    return {'failed': str(failed).lower(), 'email_configured': str(bool(
        os.getenv('EMAIL_USERNAME') and os.getenv('EMAIL_PASSWORD'))).lower()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['context', 'summary'])
    parser.add_argument('--hub_path', default='./repo')
    parser.add_argument('--season', default='')
    parser.add_argument('--year-week', default='')
    args = parser.parse_args()
    values = (resolve_round(args.hub_path, args.season, args.year_week)
              if args.operation == 'context' else summarize(json.loads(os.environ['RESULTS'])))
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for key, value in values.items():
            out.write(f'{key}={value}\n')


if __name__ == '__main__':
    main()
