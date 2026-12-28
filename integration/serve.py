"""One real Uvicorn process; signal readiness and graceful exit via private files."""

import os
from pathlib import Path
import re
import socket
import sys


ROOT = Path(__file__).resolve().parents[1]


def _fixture_output(control):
    root = Path.cwd()
    if (not sys.flags.isolated or root.is_relative_to(ROOT) or control.parent != root
            or not re.fullmatch(r'server-[0-9a-f]{12}', control.name)
            or not control.is_dir() or control.resolve() != control
            or (root / 'app').resolve() != root / 'app'):
        raise RuntimeError('Expected a private server control directory')
    with (control / 'raw.log').open('xb') as stream:
        os.dup2(stream.fileno(), 1)
        os.dup2(stream.fileno(), 2)
    (control / 'pid.tmp').write_text(str(os.getpid()), encoding='ascii')
    (control / 'pid.tmp').replace(control / 'pid')


# Redirect the fixture before importing the server or any application modules.
if __name__ == '__main__' and sys.argv[1:2] == ['--fixture']:
    _fixture_output(Path(sys.argv[2]))
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

import uvicorn


def _limit_git_timeout(github_service):
    """Apply the fixture deadline to application Git calls in this child only."""
    run_git = github_service._run_git

    def bounded_git(*args, timeout=15, **kwargs):
        return run_git(*args, timeout=min(timeout, 15), **kwargs)

    github_service._run_git = bounded_git


def _instrument(control, service):
    crash, reject = control / 'crash-after-push', control / 'reject-publication'
    if reject.exists():
        if crash.exists():
            raise RuntimeError('Conflicting publication controls')

        async def reject_publication(*args, **kwargs):
            with (control / 'publication-calls').open('ab') as stream:
                stream.write(b'1')
            raise RuntimeError('Unexpected publication during recovery')

        service.publish_fixes = reject_publication
        (control / 'rejecting').touch(exist_ok=False)
    elif crash.exists():
        report_id = crash.read_text(encoding='ascii')
        if not re.fullmatch(r'[0-9a-f]{12}', report_id):
            raise RuntimeError('Invalid crash report ID')
        publish = service.publish_fixes

        async def crash_after_push(user_id, base_branch, branch, fixes, message, token,
                                   *args, **kwargs):
            if branch != f'autocure/fix-{report_id}' or base_branch != 'main':
                raise RuntimeError('Unexpected publication target')
            crash.unlink()  # Consume the one-shot control before the first await.
            sha = await publish(user_id, base_branch, branch, fixes, message, token,
                                *args, **kwargs)
            if not sha or not re.fullmatch(r'[0-9a-f]{40}', sha):
                raise RuntimeError('Publication did not create the expected commit')
            with (control / 'created').open('xb') as stream:
                stream.write(sha.encode('ascii'))
                stream.flush()
                os.fsync(stream.fileno())
            os._exit(74)

        service.publish_fixes = crash_after_push


def serve(control, *, fixture=False):
    if (os.environ.get('GIT_ALLOW_PROTOCOL') != 'file' or os.environ.get('AI_PROVIDER') != 'mock'
            or os.environ.get('ENABLE_EMAIL_NOTIFICATIONS') != 'false'
            or os.environ.get('PYTHON_DOTENV_DISABLED') != '1'
            or Path(os.environ['AUTOCURE_DATA_ROOT']).resolve() != control.parent / 'app'):
        raise RuntimeError('Run the server through the integration worker')
    os.environ.setdefault('AUTOCURE_PROFILE', 'trusted-local')
    if os.environ['AUTOCURE_PROFILE'] != 'trusted-local':
        raise RuntimeError('Integration server requires trusted-local profile')
    sys.path.insert(0, str(ROOT / 'src'))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        host, port = listener.getsockname()
        os.environ.update(SERVER_HOST=host, SERVER_PORT=str(port))
        import main

        if fixture:
            from services import github_service

            _limit_git_timeout(github_service)
            _instrument(control, main.get_github_service())

        class ControlledServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if not self.started or self.should_exit or self.force_exit or self.lifespan.should_exit:
                    raise RuntimeError('Application failed or exited during startup')
                (control / 'port.tmp').write_text(str(port), encoding='ascii')
                (control / 'port.tmp').replace(control / 'port')

            async def on_tick(self, counter):
                return (control / 'stop').exists() or await super().on_tick(counter)

        # The parent enforces the shutdown deadline. An internal timeout can
        # silently cancel outstanding requests and return with a zero exit.
        server = ControlledServer(uvicorn.Config(main.app, host=host, port=port,
                                                loop=main.SERVER_LOOP, lifespan='on'))
        server.run(sockets=[listener])
        if (not server.started or server.force_exit or server.lifespan.should_exit
                or not (control / 'stop').exists()):
            raise RuntimeError('Application lifespan failed or exited unexpectedly')
    (control / 'stopped').touch()


if __name__ == '__main__':
    if sys.argv[1] == '--fixture':
        from integration.worker import isolated_environment

        with isolated_environment(Path.cwd()):
            serve(Path(sys.argv[2]), fixture=True)
    else:
        serve(Path(sys.argv[1]))
