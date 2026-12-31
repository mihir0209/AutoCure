"""Exercise a private Compose project against a local Linux Docker Engine."""

import argparse
import http.client
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from healing.test_runner import run_tests
from scripts.verify import _utc_now, _write_report


BIN = '/usr/local/bin:/usr/bin:/bin'
SOCKET = '/var/run/docker.sock'
BINDS = ('data', 'logs', 'reports', 'repos', 'temp')
SERVICES = ('autocure', 'postgres', 'redis')
PROJECT_LABEL = 'com.docker.compose.project'
PROBE = 'integration/container_probe.py'
REQUIRED = {'Dockerfile', '.dockerignore', 'docker-compose.yml', 'requirements.txt',
            'requirements/py312.txt', 'docker/entrypoint.py', 'src/database/schema.sql',
            'src/main.py', 'src/config.py', 'src/templates/dashboard.html',
            'src/static/css/style.css', 'src/static/js/app.js', PROBE}

# run_tests owns the CLI and all plugin processes. Supply only the explicit
# environment below and separate stderr from machine-readable stdout.
_EXEC = '''
import os, sys
scratch, source, path, *args = sys.argv[1:]
os.dup2(os.open(scratch + '/stderr', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 2)
if source:
    os.dup2(os.open(source, os.O_RDONLY), 0)
os.execve(args[0], args, dict(PATH=path, HOME=scratch, DOCKER_CONFIG=scratch + '/docker',
                               LANG='C.UTF-8', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0'))
'''

# Root-owned bind contents must be removable by the host user. Only these
# disposable directories are mounted; never traverse a symlink or mount /app.
_OWN = '''
import os, sys
from pathlib import Path
project, uid, gid, *names = sys.argv[1:]
marker = Path('/scratch/data/.ac-verifier')
if marker.is_symlink() or marker.read_text() != project:
    sys.exit(1)
for name in names:
    for _, dirs, files, fd in os.fwalk('/scratch/' + name, follow_symlinks=False):
        for child in dirs + files:
            os.chown(child, int(uid), int(gid), dir_fd=fd, follow_symlinks=False)
'''


class Blocked(Exception):
    pass


class Failed(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failed(message)


def stage(root, work, index):
    """Copy only regular, tracked runtime inputs; never copy the user's .env."""
    included = set()
    for record in index.rstrip('\0').split('\0'):
        metadata, name = record.split('\t', 1)
        if name not in REQUIRED and not re.fullmatch(
                r'src/(?:(?:(?:api|database|healing|services|utils|websocket_client)/)?[\w-]+\.py'
                r'|database/schema\.sql|templates/[\w-]+\.html'
                r'|static/(?:css/[\w-][\w.-]*\.css'
                r'|js/[\w-][\w.-]*\.js|visualizer/(?:[\w-][\w.-]*\.(?:html|svg)'
                r'|assets/[\w-][\w.-]*\.(?:js|css))'
                r'|vendor/(?:tailwind\.js|TAILWIND-LICENSE|phosphor/[\w.-]+)))', name):
            continue
        source = root / name
        require(metadata.split()[0] in ('100644', '100755') and metadata.endswith(' 0')
                and source.resolve() == source and source.is_relative_to(root) and source.is_file()
                and source.stat().st_nlink == 1
                and not {'node_modules', '__pycache__', 'test-results', 'reports', 'data'}
                .intersection(source.relative_to(root).parts), 'Invalid build input')
        destination = work.parent / 'probe.py' if name == PROBE else work / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        included.add(name)
    require(REQUIRED <= included, 'Missing tracked build inputs or container probe')


def check_port(bindings):
    published = {port: values for port, values in bindings.items() if values}
    require(set(published) == {'9292/tcp'} and len(published['9292/tcp']) == 1,
            'Unexpected application port mapping')
    address, = published['9292/tcp']
    require(address['HostIp'] == '127.0.0.1' and 0 < int(address['HostPort']) <= 65535,
            'Application port is not on host loopback')
    return int(address['HostPort'])


def check_http(port):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('GET', '/health')
        response = conn.getresponse()
        require(response.status == 200 and json.loads(response.read(16384))['status'] == 'healthy',
                'Host health check failed')
    finally:
        conn.close()


def check_probe(output, mode, previous=None):
    data = json.loads(output)
    require(len(output.strip().splitlines()) == 1 and isinstance(data, dict)
            and set(data) == {'mode', 'report_id', 'html_sha256'} and data['mode'] == mode
            and re.fullmatch('[a-f0-9]{12}', data['report_id'])
            and re.fullmatch('[a-f0-9]{64}', data['html_sha256']), 'Invalid probe proof')
    if previous is not None:
        require(data == {**previous, 'mode': 'restore'}, 'Persistent report changed')
    return data


def check_shutdown(state, logs):
    require(state['Status'] == 'exited' and not state['OOMKilled'] and state['ExitCode'] in (0, 143)
            and 'SELF-HEALING SYSTEM SHUTDOWN COMPLETE' in logs, 'Graceful shutdown not confirmed')


class Project:
    def __init__(self, scratch, artifacts, report):
        self.scratch, self.work = scratch, scratch / 'project'
        self.artifacts, self.report = artifacts, report
        self.name = report['project']
        self.image = self.name + '-autocure:latest'
        self.password = f'{secrets.token_hex(16)} {secrets.token_hex(16)}'
        self.owned = False
        self.tree_stopped = True
        self.uncertain = False
        self.oneoffs = {self.name + '-' + suffix: PROJECT_LABEL for suffix in ('badpg', 'badredis', 'waiting')}
        self.oneoffs[self.name + '-owner'] = 'autocure.owner'
        self.docker = []
        self.compose = []

    def save(self):
        _write_report(self.artifacts / 'containers.json', self.report)

    def redact(self, text):
        for part in self.password.split():
            text = text.replace(part, '[redacted]')
        return re.sub(r'(?i)\b([\w-]*(?:password|token|secret|api_key))\s*[:=].*',
                      r'\1=[redacted]', text)

    def command(self, label, args, *, source='', timeout=150, expected=0, log=False,
                mutating=False, combine=False):
        require(self.tree_stopped, 'Previous process cleanup unconfirmed')
        require(not mutating or self.owned, 'Project ownership not established')
        step = {'step': label, 'status': 'running'}
        self.report['steps'].append(step)
        command = [sys.executable, '-I', '-B', '-c', _EXEC, str(self.scratch), str(source), BIN, *args]
        self.tree_stopped = False
        try:
            result = run_tests(command, str(self.work), timeout)
            self.tree_stopped = result.tree_stopped
        except BaseException as exc:
            self.tree_stopped = getattr(exc, 'tree_stopped', False)
            self.uncertain |= mutating
            step.update(status='interrupted', tree_stopped=self.tree_stopped)
            if evidence := getattr(exc, 'test_run', None):
                step.update(exit_code=evidence.exit_code, outcome=evidence.outcome,
                            seconds=round(evidence.duration_seconds, 3))
            raise
        step.update(status='failed', exit_code=result.exit_code, outcome=result.outcome,
                    tree_stopped=self.tree_stopped, seconds=round(result.duration_seconds, 3))
        # A killed CLI can leave a submitted daemon operation in flight even
        # when the supervisor observed and reaped the whole local process tree.
        if (result.outcome not in ('completed-pass', 'completed-fail')
                or result.exit_code < 0 or result.exit_code > 128):
            self.uncertain |= mutating
        require(result.tree_stopped and result.error is None, f'{label}: CLI supervision failed')
        stderr = self.scratch / 'stderr'
        errors = ''
        if stderr.is_file():
            with stderr.open('rb') as stream:
                errors = stream.read(1024 * 1024).decode(errors='replace')
            stderr.unlink()
        output = result.output
        if log:
            step['log'] = f'{len(self.report["steps"]):03d}-{label}.log'
            (self.artifacts / step['log']).write_text(self.redact(output + errors), encoding='utf-8')
        require(result.exit_code == expected and result.outcome == (
            'completed-fail' if expected else 'completed-pass'), f'{label}: unexpected CLI result')
        require(len(output.encode()) < 1024 * 1024, f'{label}: output limit reached')
        step['status'] = 'passed'
        return output + errors if combine else output

    def prepare(self):
        if (not __debug__ or sys.version_info[:2] != (3, 12) or sys.platform != 'linux'
                or platform.machine() != 'x86_64'):
            raise Blocked('Requires unoptimized Python 3.12 on Linux x86-64')
        docker, git = (shutil.which(name, path=BIN) for name in ('docker', 'git'))
        if not docker or not git or not Path(SOCKET).is_socket():
            raise Blocked('Requires Git, Docker and the local Docker Engine socket')
        require(not self.scratch.is_relative_to(ROOT), 'Temporary directory must be outside checkout')
        self.work.mkdir()
        (self.scratch / 'docker').mkdir()
        self.docker = [docker, '--host', 'unix://' + SOCKET]
        self.compose = [*self.docker, 'compose', '-p', self.name, '-f', str(self.work / 'docker-compose.yml'),
                        '--env-file', str(self.work / '.env')]
        index = self.command('tracked', [git, '-C', str(ROOT), 'ls-files', '--stage', '-z'])
        stage(ROOT, self.work, index)
        for path in ('src/local_settings.py', 'src/static/js/settings.js'):
            with (self.work / path).open('x', encoding='ascii') as stream:
                stream.write('synthetic untracked settings\n')
        for directory in BINDS:
            bind_path = self.work / directory
            bind_path.mkdir()
            os.chmod(bind_path, 0o777)
        marker = self.work / 'data/.ac-verifier'
        marker.write_text(self.name, encoding='ascii')
        os.chmod(marker, 0o644)
        (self.work / '.env').write_text(
            f"DB_PASSWORD='{self.password}'\nDB_NAME=ac_fixture\nDB_USER=ac_local\n"
            f"REDIS_PASSWORD='{secrets.token_urlsafe(24)}'\n"
            f'AUTOCURE_HOST_PORT=0\nAUTOCURE_VERIFY_PROJECT={self.name}\n'
            'AI_PROVIDER=mock\nENABLE_EMAIL_NOTIFICATIONS=false\nGIT_PULL_INTERVAL=0\n'
            'UVICORN_RELOAD=false\nGIT_ALLOW_PROTOCOL=file\nGIT_TERMINAL_PROMPT=0\n', encoding='ascii')
        try:
            version = self.command('engine', [*self.docker, 'version', '--format',
                                   '{{.Server.Os}} {{.Server.Arch}} {{.Server.Version}}']).strip()
            compose = self.command('compose', [*self.docker, 'compose', 'version', '--short']).strip()
            self.command('buildx', [*self.docker, 'buildx', 'version'])
        except Failed as exc:
            if not self.tree_stopped:
                raise
            raise Blocked('Docker Engine, Buildx and Compose v2 are required') from exc
        self.report.update(engine=version, compose=compose)
        if not (re.match(r'linux amd64 \d+\.', version) and int(version.split()[2].split('.')[0]) >= 28
                and re.match(r'v?2\.', compose)):
            raise Blocked('Requires Linux amd64 Docker Engine 28+ and Compose v2')
        self.check_absent()
        self.owned = True
        self.report['ownership_checked'] = True
        self.save()

    def names(self, kind, *, labeled=False):
        cmd, template = {'containers': (['ps', '-a'], '{{.Names}}'),
                         'networks': (['network', 'ls'], '{{.Name}}'),
                         'volumes': (['volume', 'ls'], '{{.Name}}'),
                         'images': (['image', 'ls'], '{{.Repository}}:{{.Tag}}')}[kind]
        if labeled:
            cmd += ['--filter', f'label={PROJECT_LABEL}={self.name}']
        return set(self.command('list-' + kind, [*self.docker, *cmd, '--format', template]).splitlines())

    def check_absent(self):
        containers = set(self.oneoffs) | {f'{self.name}-{s}-1' for s in SERVICES}
        expected = {'containers': containers, 'networks': {self.name + '_default'},
                    'volumes': {self.name + '_' + s + '_data' for s in SERVICES[1:]},
                    'images': {self.image}}
        for kind, names in expected.items():
            require(not names.intersection(self.names(kind)) and
                    (kind == 'images' or not self.names(kind, labeled=True)),
                    f'Project {kind} already present')

    def inspect(self, *ids):
        return json.loads(self.command('inspect', [*self.docker, 'container', 'inspect', *ids]))

    def snapshot(self):
        ids = self.command('running', [*self.compose, 'ps', '-q']).splitlines()
        require(len(set(ids)) == len(ids) == 3, 'Expected three distinct running containers')
        current = {}
        for item in self.inspect(*ids):
            labels, state = item['Config']['Labels'], item['State']
            service = labels['com.docker.compose.service']
            require(item['Id'] in ids and labels[PROJECT_LABEL] == self.name and service in SERVICES
                    and state['Running'] and state['Health']['Status'] == 'healthy'
                    and not state['OOMKilled'] and item['RestartCount'] == 0, 'Unexpected service state')
            mounts = {m['Destination']: (m['Type'], m.get('Name') or m['Source'], m['RW'])
                      for m in item['Mounts']}
            tmp_mount = mounts.pop('/tmp', None)
            ports = item['NetworkSettings']['Ports']
            if service == 'autocure':
                expected = {'/app/' + d: ('bind', str(self.work / d), True) for d in BINDS}
                require(tmp_mount is None or tmp_mount[0] == 'tmpfs', 'Unexpected autocure tmp mount')
                port = check_port(ports)
                check_http(port)
            else:
                require(tmp_mount is None, 'Unexpected dependency tmp mount')
                require(not any(ports.values()), 'Dependency port exposed')
                destination = '/data' if service == 'redis' else '/var/lib/postgresql/data'
                expected = {destination: ('volume', f'{self.name}_{service}_data', True)}
                if service == 'postgres':
                    expected['/docker-entrypoint-initdb.d/01-schema.sql'] = (
                        'bind', str(self.work / 'src/database/schema.sql'), False)
            require(mounts == expected, f'Unexpected {service} mounts')
            current[service] = {'id': item['Id'], 'image': item['Image']}
        require(set(current) == set(SERVICES), 'Missing service')
        return {'services': current, 'host_port': port}

    def negative(self, suffix, component, override):
        output = self.command(suffix, [*self.compose, 'run', '--name', self.name + '-' + suffix,
                              '--rm', '--no-deps', '-T', '-e', 'WAIT_FOR_SERVICES_TIMEOUT=8',
                              '-e', override, 'autocure'], expected=1, log=True, mutating=True, combine=True)
        require(f'Timed out waiting for {component}' in output and 'SYSTEM v2.0 - STARTING' not in output,
                f'{component}: wrong readiness failure')

    def stop_waiting(self):
        name = self.name + '-waiting'
        self.command('waiting-start', [*self.compose, 'run', '-d', '--no-deps', '-T', '--name', name,
                                       '-e', 'DB_HOST=127.0.0.1', '-e', 'WAIT_FOR_SERVICES_TIMEOUT=120',
                                       'autocure'], mutating=True)
        item, = self.inspect(name)
        labels = item['Config']['Labels']
        require(labels.get(PROJECT_LABEL) == self.name and labels.get('com.docker.compose.service') == 'autocure'
                and item['State']['Running'], 'Expected an owned app awaiting readiness')
        cid = item['Id']
        for _ in range(10):
            output = self.command('waiting-progress', [*self.docker, 'logs', cid], timeout=5, combine=True)
            if 'Waiting for PostgreSQL' in output.splitlines():
                break
            time.sleep(0.25)
        else:
            raise Failed('Application did not enter readiness wait')
        self.command('waiting-stop', [*self.docker, 'stop', '-t', '10', cid], timeout=20, mutating=True)
        item, = self.inspect(cid)
        state = item['State']
        logs = self.command('waiting-logs', [*self.docker, 'logs', cid], log=True, combine=True)
        require(state['Status'] == 'exited' and state['ExitCode'] == 143 and not state['OOMKilled']
                and not item['RestartCount'] and logs.splitlines().count('Waiting for PostgreSQL') == 1
                and 'SYSTEM v2.0 - STARTING' not in logs and 'Timed out waiting' not in logs,
                'Termination during readiness was not confirmed')
        self.report['readiness_stop'] = {'id': cid, 'exit_code': state['ExitCode']}
        self.command('waiting-remove', [*self.docker, 'rm', cid], mutating=True)

    def cycle(self, mode, previous=None):
        self.command(mode + '-up', [*self.compose, 'up', '-d', '--no-build', '--wait',
                                   '--wait-timeout', '240'], timeout=300, log=True, mutating=True)
        cycle = self.snapshot()
        services = cycle['services']
        if mode == 'seed':
            self.command('image-files', [*self.docker, 'exec', services['autocure']['id'], 'python', '-I', '-c',
                         "from pathlib import Path; root = Path('/app/src'); "
                         "assert (root/'main.py').is_file() and (root/'static/js/app.js').is_file(); "
                         "assert not (root/'local_settings.py').exists() and not (root/'static/js/settings.js').exists()"])
        if previous:
            for name, item in services.items():
                old = previous['services'][name]
                require(item['id'] != old['id'] and item['image'] == old['image'],
                        f'{name}: replacement not confirmed')
        output = self.command(mode + '-probe', [*self.compose, 'exec', '-T', 'autocure', 'python', '-', mode],
                              source=self.scratch / 'probe.py', log=True, mutating=True)
        cycle['proof'] = check_probe(output, mode, previous and previous['proof'])
        self.command(mode + '-stop', [*self.compose, 'stop', 'autocure'], log=True, mutating=True)
        for service, item in services.items():
            logs = self.command(f'{mode}-{service}', [*self.docker, 'logs', item['id']], log=True, combine=True)
            stopped, = self.inspect(item['id'])
            state = stopped['State']
            require(not stopped['RestartCount'] and not state['OOMKilled'], 'Unexpected service restart')
            if service == 'autocure':
                check_shutdown(state, logs)
                cycle['exit_code'] = state['ExitCode']
        self.report['cycles'].append(cycle)
        self.save()
        return cycle

    def exercise(self):
        print('Building isolated application image', flush=True)
        self.command('build', [*self.compose, 'build', 'autocure'], timeout=1200, log=True, mutating=True)
        self.save()
        print('Checking dependencies and expected startup failures', flush=True)
        self.command('dependencies', [*self.compose, 'up', '-d', '--wait', '--wait-timeout', '240',
                                     'postgres', 'redis'], timeout=300, log=True, mutating=True)
        self.negative('badpg', 'PostgreSQL', 'DB_PASSWORD=intentionally-wrong')
        self.negative('badredis', 'Redis', 'REDIS_HOST=127.0.0.1')
        self.stop_waiting()
        print('Checking fresh volumes', flush=True)
        seed = self.cycle('seed')
        self.command('preserve', [*self.compose, 'down'], log=True, mutating=True)
        print('Checking restored volumes', flush=True)
        self.cycle('restore', seed)

    def reclaim(self):
        mounts = []
        needed = False
        for name in BINDS:
            path = self.work / name
            require(path.resolve() == path and path.is_dir(), 'Unsafe scratch bind')
            mounts.extend(['--mount', f'type=bind,src={path},dst=/scratch/{name}'])
            needed |= any(child.lstat().st_uid != os.getuid() for child in path.rglob('*'))
        if needed:
            self.command('owner', [*self.docker, 'run', '--rm', '--name', self.name + '-owner',
                                   '--user', '0:0',
                                   '--label', 'autocure.owner=' + self.name, '--network', 'none',
                                   '--pull', 'never', *mounts, '--entrypoint', 'python', self.image,
                                   '-c', _OWN, self.name, str(os.getuid()), str(os.getgid()), *BINDS],
                         mutating=True)

    def remove_oneoffs(self):
        for name in self.names('containers').intersection(self.oneoffs):
            item, = self.inspect(name)
            require(item['Config']['Labels'].get(self.oneoffs[name]) == self.name,
                    'Unknown one-off container')
            self.command('remove', [*self.docker, 'rm', '-f', item['Id']], mutating=True)

    def cleanup(self):
        errors = []
        interrupted = False
        if self.owned:
            operations = [
                ('stop', lambda: self.command('final-stop', [*self.compose, 'stop', 'autocure'], mutating=True)),
                ('logs', lambda: self.command('final-logs', [*self.compose, 'logs', '--no-color'], log=True)),
                ('oneoffs', self.remove_oneoffs), ('ownership', self.reclaim),
                ('helper', self.remove_oneoffs),
                ('down', lambda: self.command('down', [*self.compose, 'down', '--volumes', '--rmi', 'local'],
                                              log=True, mutating=True)), ('absence', self.check_absent),
            ]
            for label, operation in operations:
                if not self.tree_stopped:
                    break
                try:
                    operation()
                except (Exception, KeyboardInterrupt) as exc:
                    interrupted |= isinstance(exc, KeyboardInterrupt)
                    errors.append(label)
        if not self.tree_stopped:
            errors.append('unconfirmed CLI cleanup')
        if self.uncertain:
            errors.append('inspect daemon for interrupted work')
        if not errors:
            try:
                shutil.rmtree(self.scratch)
                self.report.pop('scratch', None)
            except (OSError, KeyboardInterrupt) as exc:
                interrupted |= isinstance(exc, KeyboardInterrupt)
                errors.append('scratch')
        self.report['cleanup'] = {'status': 'failed' if errors else 'passed', 'errors': errors}
        if interrupted:
            raise KeyboardInterrupt
        require(not errors, 'Manual recovery required')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifacts', type=Path, default=ROOT / 'test-results/containers')
    artifacts = parser.parse_args(argv).artifacts.resolve() / uuid.uuid4().hex
    artifacts.mkdir(mode=0o700, parents=True)
    print('Report:', artifacts / 'containers.json', flush=True)
    scratch = Path(tempfile.mkdtemp(prefix='ac-compose-')).resolve()
    report = dict(project='acverify' + uuid.uuid4().hex, scratch=str(scratch), started=_utc_now(),
                  status='running', steps=[], cycles=[], cleanup={'status': 'pending'})
    project = Project(scratch, artifacts, report)
    status = 'failed'
    cancelled = cleaning = False
    handlers = {}

    def cancel(_number, _frame):
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            if not cleaning:
                raise KeyboardInterrupt

    try:
        if sys.platform == 'linux':
            for number in (signal.SIGTERM, signal.SIGINT):
                handlers[number] = signal.getsignal(number)
                signal.signal(number, cancel)
        project.save()
        project.prepare()
        project.exercise()
        status = 'passed'
    except Blocked as exc:
        status, report['error'] = 'blocked', str(exc)
    except KeyboardInterrupt:
        status = 'interrupted'
    except Exception as exc:
        status = 'failed'
        report['error'] = str(exc) if isinstance(exc, Failed) else type(exc).__name__
    finally:
        cleaning = True
        try:
            project.cleanup()
        except KeyboardInterrupt:
            status = 'interrupted'
        except Exception:
            if status != 'interrupted':
                status = 'failed'
        finally:
            for number, previous in handlers.items():
                signal.signal(number, previous)
        if cancelled:
            status = 'interrupted'
        report.update(status=status, finished=_utc_now())
        project.save()
    print(status, report.get('error', ''), report['cleanup'], flush=True)
    return {'passed': 0, 'failed': 1, 'blocked': 2, 'interrupted': 130}[status]


if __name__ == '__main__':
    raise SystemExit(main())
