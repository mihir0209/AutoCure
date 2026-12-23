"""Start the AutoCure dashboard locally, honoring environment and .env overrides."""

import argparse
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parent


def check_prerequisites():
    if sys.version_info < (3, 10):
        print('Python 3.10 or newer is required. Python 3.12 is recommended.', file=sys.stderr)
        return False

    if find_spec('dotenv'):
        from dotenv import load_dotenv
        load_dotenv(ROOT / '.env')
    for key, value in {'DB_TYPE': 'sqlite', 'AI_PROVIDER': 'mock', 'SERVER_HOST': '127.0.0.1',
                       'ENABLE_EMAIL_NOTIFICATIONS': 'false', 'GIT_PULL_INTERVAL': '0'}.items():
        os.environ.setdefault(key, value)

    issues = []
    modules = ['fastapi', 'uvicorn', 'websockets', 'multipart', 'jinja2', 'pydantic',
               'dotenv', 'aiohttp', 'jsonschema', 'tree_sitter', 'tree_sitter_languages']
    backend = os.environ['DB_TYPE'].lower()
    if backend == 'postgres':
        modules.append('psycopg2')
    elif backend != 'sqlite':
        issues.append('DB_TYPE must be sqlite or postgres')
    if os.environ['AI_PROVIDER'] not in ('mock', 'groq', 'cerebras', 'azure'):
        issues.append('AI_PROVIDER must be mock, groq, cerebras or azure')
    try:
        if not 1 <= int(os.getenv('SERVER_PORT', '9292')) <= 65535:
            raise ValueError
    except ValueError:
        issues.append('SERVER_PORT must be an integer between 1 and 65535')
    if not shutil.which('git'):
        issues.append('Install Git for repository operations')
    missing = [module for module in modules if find_spec(module) is None]
    if missing:
        issues.append('Missing modules: ' + ', '.join(missing) + '. Run python -m pip install -r requirements.txt')
    if sys.platform == 'win32' and 'uvicorn' not in missing:
        from uvicorn import Config
        if not hasattr(Config, 'get_loop_factory'):
            issues.append('Windows requires Uvicorn 0.36 or newer. Run python -m pip install -r requirements.txt')
    for issue in issues:
        print(issue, file=sys.stderr)
    return not issues


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Check dependencies and configuration, then exit')
    group.add_argument('-y', '--yes', action='store_true', help='Start without the confirmation prompt')
    args = parser.parse_args(argv)
    if not check_prerequisites():
        return 1
    sys.path.insert(0, str(ROOT / 'src'))
    try:
        from config import get_config
        config = get_config()
    except (ValueError, ImportError) as exc:
        print(f'Cannot load configuration: {exc}', file=sys.stderr)
        return 1
    print(f'AutoCure on http://{config.server.host}:{config.server.port} '
          f'({config.database.type}, {config.ai.provider})', flush=True)
    if args.check:
        return 0
    if not args.yes and input('Start AutoCure? [Y/n] ').strip().lower() not in ('', 'y', 'yes'):
        return 0
    from main import main as serve
    serve()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
