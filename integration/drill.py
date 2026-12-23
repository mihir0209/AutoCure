"""Ordered checkpoints and the small set of observations safe to retain."""

import json
import math
import re
import subprocess
import time

from integration.support import Context
from scripts.verify import _write_report


STAGES = {
    'recovery': ('prepare', 'crash', 'inspect', 'restore', 'rollback', 'complete'),
    'operations': ('seed', 'backup', 'restore', 'publish', 'observe', 'reconcile', 'duplicate', 'complete'),
    'workload': ('prepare', 'info', 'analysis', 'complete'),
}
LIMITS = {
    'recovery': {'child_seconds': 15},
    'operations': {},
    'workload': {'info_seconds': 30, 'health_seconds': 5, 'analysis_seconds': 45},
}
BLOCKED = 'Drill requires Git and the full Python requirements'
_SERVER = re.compile(r'server-[0-9a-f]{12}\.log')
_START = re.compile(rf'Started server pid=([1-9][0-9]*), log=({_SERVER.pattern})')
_SHUTDOWN = b'SELF-HEALING SYSTEM SHUTDOWN COMPLETE\n'
_ERRORS = (AssertionError, ValueError, OSError, FileNotFoundError, PermissionError, TimeoutError,
           RuntimeError, TypeError, KeyError, subprocess.TimeoutExpired, subprocess.CalledProcessError)


def error_name(exc):
    return type(exc).__name__ if type(exc) in _ERRORS else 'Exception'


def _require(condition):
    if not condition:
        raise ValueError('Invalid drill evidence')


def _unique(items):
    values = dict(items)
    _require(len(values) == len(items))
    return values


def read_record(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique)


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _hex(value, size):
    return type(value) is str and len(value) == size and re.fullmatch('[0-9a-f]+', value)


def _valid(value, kind):
    if kind in (int, bool):
        return type(value) is kind
    if kind == 'server':
        return type(value) is str and _SERVER.fullmatch(value)
    if kind == 'probes':
        return type(value) is list and all(_seconds(v) for v in value)
    if kind == 'reports':
        return type(value) is list and all(_hex(v, 12) for v in value)
    return _seconds(value) if kind == 'seconds' else _hex(value, kind)


_FIELDS = {
    'recovery': dict(child_exit=int, tree_stopped=bool, lease_blocked=bool, original_sha256=64,
                     candidate_sha256=64, restored_sha256=64, mode_restored=bool, rollback_verified=bool),
    'operations': dict(backup_files=int, restore_verified=bool, crash_log='server', crash_exit=int,
                       crash_stopped=bool, created_sha=40, branch_verified=bool, pending_verified=bool,
                       retry_calls=int, reconciled_rows=int, duplicate_status=int),
    'workload': dict(events=int, info_seconds='seconds', health_seconds='probes', max_health_seconds='seconds',
                     healthy=int, analysis_seconds='seconds', report_ids='reports', routing_verified=bool),
}


def _check_fields(lane, facts):
    fields = _FIELDS[lane]
    _require(type(facts) is dict and facts.keys() <= fields.keys())
    for key, value in facts.items():
        _require(_valid(value, fields[key]))


def _check_complete(lane, data):
    _require(type(data) is dict and set(data) == {'lane', 'stage', 'stages', 'status', 'facts', 'seconds', 'limits'})
    _require(data['lane'] == lane and data['stage'] == 'complete' and data['status'] == 'passed')
    _require(data['stages'] == list(STAGES[lane]) and _seconds(data['seconds']) and data['seconds'] <= 240)
    limits = LIMITS[lane]
    _require(data['limits'] == limits and all(type(v) is int for v in data['limits'].values()))
    f = data['facts']
    _check_fields(lane, f)
    _require(f.keys() == _FIELDS[lane].keys())
    if lane == 'recovery':
        _require(f['child_exit'] == 73 and f['tree_stopped'] and f['lease_blocked'] and f['mode_restored']
                 and f['rollback_verified'] and f['restored_sha256'] == f['original_sha256'] != f['candidate_sha256'])
    elif lane == 'operations':
        _require(f['backup_files'] > 0 and f['restore_verified'] and f['crash_exit'] == 74 and not f['crash_stopped']
                 and f['branch_verified'] and f['pending_verified'] and f['retry_calls'] == 0
                 and f['reconciled_rows'] == 1 and f['duplicate_status'] == 409)
    else:
        _require(f['events'] == 400 and f['info_seconds'] <= limits['info_seconds'] and f['routing_verified']
                 and len(f['health_seconds']) == f['healthy'] == 10
                 and len(f['report_ids']) == len(set(f['report_ids'])) == 2
                 and max(f['health_seconds']) == f['max_health_seconds'] <= limits['health_seconds']
                 and f['analysis_seconds'] <= limits['analysis_seconds'])


class DrillContext(Context):
    """Separate server start observations from untrusted worker stdout/stderr."""

    def note(self, message):
        match = _START.fullmatch(message)
        if match:
            pid, name = match.groups()
            with (self.root / 'starts').open('a', encoding='ascii', newline='\n') as starts:
                starts.write(f'{int(pid)} {name}\n')


def _starts(root):
    path = root / 'starts'
    if not path.exists():
        return []
    observed = []
    for line in path.read_text(encoding='ascii').splitlines():
        match = re.fullmatch(rf'([1-9][0-9]*) ({_SERVER.pattern})', line)
        _require(match)
        observed.append((int(match[1]), match[2]))
    return observed


def _lifecycles(lane, directory, root, facts):
    observed = _starts(root)
    names = {name for _, name in observed}
    _require(len(observed) == len(names) == {'operations': 4, 'workload': 1, 'recovery': 0}[lane])
    _require(names == {p.name for p in directory.iterdir()} - {f'{lane}.json', 'completion.json'})
    crash = facts.get('crash_log')
    if lane == 'operations':
        _require(crash == observed[1][1])
    for pid, name in observed:
        expected = b'74 tree_stopped=1\n' if name == crash else b'0 tree_stopped=1\n' + _SHUTDOWN
        _require((directory / name).read_bytes() == f'pid={pid} exit='.encode('ascii') + expected)
    return observed


def validate(lane, directory, root):
    data = read_record(directory / f'{lane}.json')
    _check_complete(lane, data)
    return _lifecycles(lane, directory, root, data['facts'])


def worker_log(lane, status, directory, root):
    """Build a new log from typed facts. Never read the supervisor capture."""
    lines = [f'[{lane}] result={status}']
    if status == 'passed':
        for pid, name in _starts(root):
            lines.append(f'[{lane}] Started server pid={pid}, log={name}')
    else:
        failure = root / 'drill-error'
        if failure.exists():
            error = failure.read_text(encoding='ascii')
            if error in {cls.__name__ for cls in _ERRORS} | {'Exception'}:
                lines.append(f'[{lane}] error={error}')
        path = directory / f'{lane}.json'
        if path.exists():
            try:
                stage = read_record(path)['stage']
            except (OSError, ValueError, KeyError, TypeError):
                stage = None
            if stage in STAGES[lane]:
                lines.append(f'[{lane}] stage={stage}')
    return '\n'.join(lines) + '\n'


class Drill:
    """Retain the last reached stage and its observations even when assertions fail."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.path = ctx.artifacts / f'{ctx.lane}.json'
        self.order = STAGES[ctx.lane]
        self.stages = []
        self.facts = {}

    def __enter__(self):
        self.start = time.monotonic()
        self.record(self.order[0])
        return self

    def record(self, stage, **facts):
        _check_fields(self.ctx.lane, facts)
        if not self.stages or stage != self.stages[-1]:
            _require(len(self.stages) < len(self.order) and stage == self.order[len(self.stages)])
            self.stages.append(stage)
        # The workload keeps updating its lists while later operations run.
        self.facts.update({k: v.copy() if type(v) is list else v for k, v in facts.items()})
        self._write('running')

    def _write(self, status):
        data = dict(lane=self.ctx.lane, stage=self.stages[-1], stages=self.stages, status=status,
                    seconds=time.monotonic() - self.start, facts=self.facts, limits=LIMITS[self.ctx.lane])
        if status == 'passed':
            _check_complete(self.ctx.lane, data)
            _lifecycles(self.ctx.lane, self.ctx.artifacts, self.ctx.root, self.facts)
        _write_report(self.path, data)

    def __exit__(self, exc_type, *_):
        if exc_type is None:
            try:
                self._write('passed')
            except BaseException:
                self._write('failed')
                raise
        else:
            self._write('failed')
