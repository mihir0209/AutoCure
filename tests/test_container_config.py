"""Offline contracts for the shipped image and Compose project."""

from pathlib import Path
import re
import subprocess

import yaml
from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))
SERVICES = COMPOSE['services']
APP = SERVICES['autocure']


def test_build_context_is_an_allowlist():
    rules = [line for line in (ROOT / '.dockerignore').read_text().splitlines()
             if line and not line.startswith('#')]
    tracked = subprocess.check_output(['git', 'ls-files', '-z', '--', 'src'], cwd=ROOT, timeout=10)
    runtime = re.compile(
        r'src/(?:(?:(?:api|database|healing|services|utils|websocket_client)/)?[\w-]+\.py'
        r'|database/schema\.sql|templates/[\w-]+\.html'
        r'|static/(?:css/[\w-][\w.-]*\.css'
        r'|js/[\w-][\w.-]*\.js|visualizer/(?:[\w-][\w.-]*\.(?:html|svg)'
        r'|assets/[\w-][\w.-]*\.(?:js|css))'
        r'|vendor/(?:tailwind\.js|TAILWIND-LICENSE|phosphor/[\w.-]+)))')
    sources = {name for name in tracked.decode().split('\0')
               if runtime.fullmatch(name) and not name.endswith('.test.js')}
    assert {'src/main.py', 'src/static/js/app.js', 'src/database/schema.sql',
            'src/distributed.py', 'src/database/job_store.py'} <= sources
    expected = {'Dockerfile', 'requirements.txt', 'requirements/py312.txt', 'docker/entrypoint.py'} | sources
    assert rules[0] == '**' and len(rules) == len(expected) + 1
    assert set(rules[1:]) == {'!' + name for name in expected}


def test_image_build_and_launch():
    assert APP['build'] == {'context': '.', 'dockerfile': 'Dockerfile'}
    dockerfile = (ROOT / 'Dockerfile').read_text()
    lines = dockerfile.splitlines()
    assert lines[0] == 'FROM python:3.12-slim'
    assert 'WORKDIR /app' in lines and 'EXPOSE 9292' in lines
    assert 'apt-get install -y --no-install-recommends ca-certificates git' in dockerfile
    assert 'pip install -r requirements.txt -c requirements/py312.txt' in dockerfile
    assert '&& python -m pip check' in dockerfile
    assert 'safe.directory' not in dockerfile
    assert [line for line in lines if line.startswith(('ADD ', 'COPY '))] == [
        'COPY requirements.txt ./', 'COPY requirements/py312.txt ./requirements/',
        'COPY docker/entrypoint.py ./docker/', 'COPY src/ ./src/',
    ]
    assert [line for line in lines if line.startswith(('ENTRYPOINT ', 'CMD '))] == [
        'ENTRYPOINT ["python", "/app/docker/entrypoint.py"]']
    assert 'USER 10001:10001' in lines
    assert 'groupadd --gid 10001 autocure' in dockerfile and 'useradd --uid 10001' in dockerfile
    assert 'chown -R autocure:autocure /app' in dockerfile
    assert lines.index('USER 10001:10001') < lines.index('ENTRYPOINT ["python", "/app/docker/entrypoint.py"]')
    assert not {'entrypoint', 'command'} & APP.keys()


def test_project_isolation_and_persistent_mounts():
    assert set(SERVICES) == {'autocure', 'postgres', 'redis'}
    assert all('container_name' not in service for service in SERVICES.values())
    assert COMPOSE['volumes'] == {'postgres_data': None, 'redis_data': None}
    assert SERVICES['postgres']['volumes'] == [
        'postgres_data:/var/lib/postgresql/data',
        './src/database/schema.sql:/docker-entrypoint-initdb.d/01-schema.sql:ro',
    ]
    assert SERVICES['redis']['volumes'] == ['redis_data:/data']
    assert set(APP['volumes']) == {f'./{d}:/app/{d}' for d in ('data', 'logs', 'temp', 'repos', 'reports')}
    assert APP['ports'] == ['127.0.0.1:${AUTOCURE_HOST_PORT:-9292}:9292']
    assert not any(SERVICES[name].get('ports') for name in ('postgres', 'redis'))


def test_service_readiness_and_shutdown():
    pg, redis = SERVICES['postgres'], SERVICES['redis']
    assert pg['image'] == 'postgres:16-alpine'
    assert pg['healthcheck']['test'] == [
        'CMD-SHELL', 'pg_isready -h 127.0.0.1 -U "$$POSTGRES_USER" -d "$$POSTGRES_DB"']
    assert redis['image'] == 'redis:7.4-alpine'
    assert redis['command'][:3] == ['redis-server', '--appendonly', 'yes']
    assert redis['command'][3] == '--requirepass'
    assert redis['command'][4].startswith('${REDIS_PASSWORD:?')
    assert redis['environment']['REDIS_PASSWORD'].startswith('${REDIS_PASSWORD:?')
    assert redis['environment']['REDISCLI_AUTH'].startswith('${REDIS_PASSWORD:?')
    assert redis['healthcheck']['test'] == ['CMD-SHELL', 'test "$$(redis-cli --raw ping)" = PONG']
    assert APP['read_only'] is True
    assert APP['security_opt'] == ['no-new-privileges:true']
    assert APP['cap_drop'] == ['ALL']
    assert APP['tmpfs'] == ['/tmp:size=64m,noexec,nosuid']
    assert APP['pids_limit'] == 256 and APP['mem_limit'] == '1g' and str(APP['cpus']) == '2.0'
    assert pg['security_opt'] == ['no-new-privileges:true']
    assert redis['security_opt'] == ['no-new-privileges:true']
    assert APP['depends_on'] == {name: {'condition': 'service_healthy'} for name in ('postgres', 'redis')}
    assert APP['healthcheck'] == {
        'test': ['CMD', 'python', '/app/docker/entrypoint.py', '--check'],
        'interval': '5s', 'timeout': '12s', 'retries': 20, 'start_period': '20s',
    }
    assert APP['stop_grace_period'] == '30s'


def test_app_and_database_share_required_credentials():
    env = APP['environment']
    assert env['DB_PASSWORD'].startswith('${DB_PASSWORD:?')
    assert SERVICES['postgres']['environment'] == {
        'POSTGRES_DB': env['DB_NAME'], 'POSTGRES_USER': env['DB_USER'], 'POSTGRES_PASSWORD': env['DB_PASSWORD'],
    }
    assert env['DB_NAME'] == '${DB_NAME:-selfhealer}' and env['DB_USER'] == '${DB_USER:-postgres}'


def test_app_overrides_local_settings_and_defaults_to_offline():
    assert APP['env_file'] == ['.env']
    example = dotenv_values(ROOT / '.env.example', interpolate=False)
    for key, default in {'AI_PROVIDER': 'mock', 'GIT_PULL_INTERVAL': '0', 'ENABLE_EMAIL_NOTIFICATIONS': 'false'}.items():
        assert example[key] == default
        assert APP['environment'][key] == f'${{{key}:-{default}}}'
    assert {
        'SERVER_HOST': '0.0.0.0', 'SERVER_PORT': '9292', 'AUTOCURE_DATA_ROOT': '/app',
        'AUTOCURE_PROFILE': 'trusted-local', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER': '1',
        'AUTOCURE_BIND_NON_LOOPBACK': '0',
        'WEB_CONCURRENCY': '1', 'AUTOCURE_WORKERS': '1', 'UVICORN_RELOAD': 'false',
        'PYTHON_DOTENV_DISABLED': '1',
        'DB_TYPE': 'postgres', 'DB_HOST': 'postgres', 'DB_PORT': '5432',
        'REDIS_HOST': 'redis', 'REDIS_PORT': '6379', 'REDIS_DB': '0',
        'WAIT_FOR_SERVICES_TIMEOUT': '${WAIT_FOR_SERVICES_TIMEOUT:-120}',
    }.items() <= APP['environment'].items()
    assert APP['environment']['REDIS_PASSWORD'].startswith('${REDIS_PASSWORD:?')
    assert SERVICES['redis']['environment']['REDIS_PASSWORD'] == APP['environment']['REDIS_PASSWORD']
    assert SERVICES['redis']['environment']['REDISCLI_AUTH'] == APP['environment']['REDIS_PASSWORD']
    example_text = (ROOT / '.env.example').read_text(encoding='utf-8').splitlines()
    required_example = [
        '# H2a runtime profile (commented: quickstart keeps trusted-local)',
        '# AUTOCURE_PROFILE=production',
        '# AUTOCURE_BIND_NON_LOOPBACK=0',
        '# AUTOCURE_TRUSTED_LOCAL_CONTAINER=0',
        '# AUTOCURE_BOOTSTRAP_ADMIN_USERNAME=admin',
        '# AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD=',
        '# H2b security (commented: production defaults to same-origin and Secure cookies)',
        '# CORS_ORIGINS=https://autocure.example.com',
        '# AUTOCURE_COOKIE_SECURE=1',
        '# H3 token encryption (generate once and keep secret; production requires it)',
        '# AUTOCURE_TOKEN_KEY=',
        '# AUTOCURE_TOKEN_KEY_PREVIOUS=',
        '# H4 request limits (commented defaults)',
        '# AUTOCURE_MAX_REQUEST_BYTES=2097152',
        '# AUTOCURE_MAX_UPLOAD_BYTES=20971520',
        '# AUTOCURE_MAX_ZIP_ENTRIES=1000',
        '# AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES=52428800',
        '# AUTOCURE_MAX_ZIP_FILE_BYTES=5242880',
        '# AUTOCURE_MAX_WS_MESSAGE_BYTES=262144',
        '# AUTOCURE_MAX_LOG_MESSAGE_BYTES=8192',
        '# AUTOCURE_WORKERS=1',
    ]
    assert all(line in example_text for line in required_example)
    assert not any(line.startswith(('AUTOCURE_PROFILE=', 'AUTOCURE_BIND_NON_LOOPBACK=',
                                    'AUTOCURE_TRUSTED_LOCAL_CONTAINER=',
                                    'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME=',
                                    'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD=',
                                    'CORS_ORIGINS=', 'AUTOCURE_COOKIE_SECURE=',
                                    'AUTOCURE_TOKEN_KEY=', 'AUTOCURE_TOKEN_KEY_PREVIOUS=',
                                    'AUTOCURE_MAX_REQUEST_BYTES=', 'AUTOCURE_MAX_UPLOAD_BYTES=',
                                    'AUTOCURE_MAX_ZIP_ENTRIES=', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES=',
                                    'AUTOCURE_MAX_ZIP_FILE_BYTES=', 'AUTOCURE_MAX_WS_MESSAGE_BYTES=',
                                    'AUTOCURE_MAX_LOG_MESSAGE_BYTES=', 'AUTOCURE_WORKERS='))
                   for line in example_text)
