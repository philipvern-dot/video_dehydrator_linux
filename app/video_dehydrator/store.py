"""Settings, held originals, size skips, and the convert log."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .engine import CONTINUOUS_INTERVALS, GIB, app_dir, app_version

DEFAULTS = {
    'folder': '',
    'includeSubfolders': True,
    'autoDelete': False,
    'autoWarnAccepted': False,
    'reencodeAudio': False,
    'detailed': False,
    'budgets': '',
    'shutdown': False,
    'updatePrompt': '',
    'deleteConfirmVersion': '',
    'autoAsk': True,
    'purgeRecycle': False,
    'recycleAlertMuted': False,
    'jobs': 1,
    'dynamicJobs': False,
    'cpuTarget': 100,
    'findLimit': 0,
    'continuous': False,
    'continuousFolders': [],
    'continuousInterval': '24h',
    'listExtra': 0,
    'jobExtra': 0,
    'columnOrder': [],
    'columnWidths': {},
}


def _path(name: str) -> Path:
    return app_dir() / name


def load_settings() -> dict:
    settings = dict(DEFAULTS)
    path = _path('settings.json')
    if not path.is_file():
        return settings
    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError):
        return settings
    for key in settings:
        if key in payload and payload[key] is not None:
            settings[key] = payload[key]
    try:
        settings['listExtra'] = int(settings.get('listExtra') or 0)
    except (TypeError, ValueError):
        settings['listExtra'] = 0
    if settings['listExtra'] > 800:
        settings['listExtra'] = 800
    if settings['listExtra'] < -400:
        settings['listExtra'] = -400
    try:
        settings['jobExtra'] = int(settings.get('jobExtra') or 0)
    except (TypeError, ValueError):
        settings['jobExtra'] = 0
    if settings['jobExtra'] > 800:
        settings['jobExtra'] = 800
    if settings['jobExtra'] < -400:
        settings['jobExtra'] = -400
    try:
        settings['jobs'] = int(settings.get('jobs') or 1)
    except (TypeError, ValueError):
        settings['jobs'] = 1
    if settings['jobs'] < 1:
        settings['jobs'] = 1
    if settings['jobs'] > 6:
        settings['jobs'] = 6
    settings['dynamicJobs'] = bool(settings.get('dynamicJobs'))
    try:
        settings['cpuTarget'] = int(settings.get('cpuTarget') or 100)
    except (TypeError, ValueError):
        settings['cpuTarget'] = 100
    if settings['cpuTarget'] not in (25, 50, 75, 95, 100):
        settings['cpuTarget'] = 100
    try:
        settings['findLimit'] = int(settings.get('findLimit') or 0)
    except (TypeError, ValueError):
        settings['findLimit'] = 0
    if settings['findLimit'] < 0:
        settings['findLimit'] = 0
    settings['continuous'] = bool(settings.get('continuous'))
    settings['continuousFolders'] = clean_continuous_folders(settings.get('continuousFolders'))
    settings['continuousInterval'] = clean_continuous_interval(settings.get('continuousInterval'))
    order = settings.get('columnOrder')
    settings['columnOrder'] = [str(name) for name in order] if isinstance(order, list) else []
    settings['columnWidths'] = clean_column_widths(settings.get('columnWidths'))
    settings['autoAsk'] = bool(settings.get('autoAsk', True))
    settings['purgeRecycle'] = bool(settings.get('purgeRecycle'))
    settings['recycleAlertMuted'] = bool(settings.get('recycleAlertMuted'))
    return settings


def save_settings(settings: dict) -> None:
    path = _path('settings.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: settings.get(key, DEFAULTS[key]) for key in DEFAULTS}
    path.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')


def clean_continuous_folders(value) -> list:
    if not isinstance(value, list):
        return []
    clean = []
    for item in value:
        text = str(item or '').strip()
        if text and text not in clean:
            clean.append(text)
        if len(clean) >= 100:
            break
    return clean


def clean_continuous_interval(value) -> str:
    text = str(value or '').strip()
    for ident, _label, _seconds in CONTINUOUS_INTERVALS:
        if ident == text:
            return text
    return '24h'


def clean_column_widths(value) -> dict:
    if not isinstance(value, dict):
        return {}
    clean = {}
    for key, raw in value.items():
        try:
            width = int(raw)
        except (TypeError, ValueError):
            continue
        if 48 <= width <= 4000:
            clean[str(key)] = width
    return clean


def flatten_rows(value):
    rows = []
    stack = list(value or [])
    stack.reverse()
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            for inner in reversed(item):
                if inner is not None:
                    stack.append(inner)
            continue
        if item is not None:
            rows.append(item)
    return rows


def read_pending() -> list:
    path = _path('pending.json')
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError):
        return []
    return [row for row in flatten_rows(payload) if isinstance(row, dict)]


def write_pending(rows) -> None:
    path = _path('pending.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = [row for row in rows or [] if isinstance(row, dict)]
    path.write_text(json.dumps(clean, indent=2) + '\n', encoding='utf-8')


def read_skips() -> list:
    path = _path('skipped.json')
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError):
        return []
    return [row for row in flatten_rows(payload) if isinstance(row, dict) and row.get('path')]


def write_skips(rows) -> None:
    path = _path('skipped.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = []
    for row in rows or []:
        if not row or not row.get('path'):
            continue
        try:
            size = int(row.get('size') or 0)
            target = int(row.get('targetKbps') or 0)
        except (TypeError, ValueError):
            continue
        if size <= 0 or target <= 0:
            continue
        clean.append({'path': str(row['path']), 'size': size, 'targetKbps': target})
    path.write_text(json.dumps(clean, indent=2) + '\n', encoding='utf-8')


FAILURE_LOG_LIMIT = 200


def failure_log_path() -> Path:
    return _path('failure-log.json')


def trim_failure_log(rows, record, limit: int = FAILURE_LOG_LIMIT) -> list:
    clean = [row for row in (rows or []) if isinstance(row, dict) and row.get('source')]
    if isinstance(record, dict) and record.get('source'):
        clean.append(record)
    if len(clean) > limit:
        clean = clean[-limit:]
    return clean


def append_failure_log(record) -> None:
    """Keep a failure after Clear issues removes the scan mark."""
    if not isinstance(record, dict) or not record.get('source'):
        return
    path = failure_log_path()
    rows = []
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError):
            payload = []
        if isinstance(payload, list):
            rows = payload
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(trim_failure_log(rows, record), indent=2) + '\n', encoding='utf-8')


def read_faults() -> list:
    path = _path('faults.json')
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError):
        return []
    return [row for row in flatten_rows(payload) if isinstance(row, dict) and row.get('source')]


def write_faults(rows) -> None:
    path = _path('faults.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = [row for row in rows or [] if isinstance(row, dict) and row.get('source')]
    path.write_text(json.dumps(clean, indent=2) + '\n', encoding='utf-8')


def append_convert_log(status, reason, source, new_path, kept, old_bytes, new_bytes, old_rate, new_rate, width, height, kbps) -> None:
    path = _path('convert-log.tsv')
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        header = 'Timestamp\tStatus\tReason\tSource\tNew\tKept\tOldGiB\tNewGiB\tOldGiBph\tNewGiBph\tWidth\tHeight\tKbps\n'
        path.write_text(header, encoding='utf-8')
    def gib(value):
        if not value:
            return ''
        return f'{int(value) / GIB:.3f}'
    def rate(value):
        if value is None or value == '':
            return ''
        return f'{float(value):.3f}'
    reason_text = ' '.join(str(reason or '').split())
    row = [
        datetime.now().strftime('%Y-%m-%dT%H:%M:%S'),
        status, reason_text, source or '', new_path or '', kept or '',
        gib(old_bytes), gib(new_bytes), rate(old_rate), rate(new_rate),
        '' if width is None else str(width),
        '' if height is None else str(height),
        '' if kbps is None else str(kbps),
    ]
    with path.open('a', encoding='utf-8', newline='') as handle:
        handle.write('\t'.join(row) + '\n')


def current_version() -> str:
    return app_version()
