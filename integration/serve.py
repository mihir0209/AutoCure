"""One real Uvicorn process; signal readiness and graceful exit via private files."""

import os
from pathlib import Path
import socket
import sys

import uvicorn


def serve(control):
    if (os.environ.get('GIT_ALLOW_PROTOCOL') != 'file' or os.environ.get('AI_PROVIDER') != 'mock'
            or os.environ.get('ENABLE_EMAIL_NOTIFICATIONS') != 'false'
            or os.environ.get('PYTHON_DOTENV_DISABLED') != '1'
            or Path(os.environ['AUTOCURE_DATA_ROOT']).resolve() != control.parent / 'app'):
        raise RuntimeError('Run the server through the integration worker')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        host, port = listener.getsockname()
        os.environ.update(SERVER_HOST=host, SERVER_PORT=str(port))
        import main

        class ControlledServer(uvicorn.Server):
            async def on_tick(self, counter):
                return (control / 'stop').exists() or await super().on_tick(counter)

        # The parent enforces the shutdown deadline. An internal timeout can
        # silently cancel outstanding requests and return with a zero exit.
        server = ControlledServer(uvicorn.Config(main.app, host=host, port=port,
                                                loop=main.SERVER_LOOP, lifespan='on'))
        (control / 'port.tmp').write_text(str(port), encoding='ascii')
        (control / 'port.tmp').replace(control / 'port')
        server.run(sockets=[listener])
        if (not server.started or server.force_exit or server.lifespan.should_exit
                or not (control / 'stop').exists()):
            raise RuntimeError('Application lifespan failed or exited unexpectedly')
    (control / 'stopped').touch()


if __name__ == '__main__':
    serve(Path(sys.argv[1]))
