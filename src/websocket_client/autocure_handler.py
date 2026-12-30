"""Python logging adapters for synchronous services and ASGI lifespans."""

from datetime import datetime, timezone
import logging
import os
from pathlib import Path

if __package__:
    from .python_client import LogStream, SelfHealerClient, exception_details, source_name
else:
    from python_client import LogStream, SelfHealerClient, exception_details, source_name


class AutoCureHandler(logging.Handler):
    """Call start_background() and await stop() on the owning event loop."""

    def __init__(self, ws_url, level=logging.DEBUG, capacity=256, *, source_root=None, service_name=None, stream=None, token=None):
        super().__init__(level)
        self.ws_url = ws_url
        self.source_root = Path(source_root or Path.cwd()).resolve()
        self.service_name = service_name
        self.stream = stream or LogStream(ws_url, capacity, token=token)

    @property
    def dropped(self):
        return self.stream.dropped

    @property
    def is_connected(self):
        return self.stream.is_connected

    @property
    def last_result(self):
        return self.stream.last_result

    def start_background(self):
        self.stream.start_background()

    async def stop(self):
        await self.stream.stop()

    def emit(self, record):
        if self._closed or record.name == 'websockets' or record.name.startswith('websockets.'):
            return
        try:
            entry = {
                'message': record.getMessage(), 'level': record.levelname, 'source': self.service_name or record.name,
                'timestamp': datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                'source_file': source_name(getattr(record, 'source_file', record.pathname), self.source_root),
                'line_number': getattr(record, 'line_number', record.lineno),
                'metadata': {'logger': record.name, 'func': record.funcName},
            }
            if record.exc_info and record.exc_info[1] is not None:
                entry.update(exception_details(record.exc_info[1], self.source_root, record.exc_info[2]))
            for field in ('api_endpoint', 'http_method', 'response_status', 'is_autocure_try', 'payload', 'metadata'):
                if hasattr(record, field):
                    entry[field] = getattr(record, field)
            self.stream.enqueue(entry)
        except Exception:
            self.handleError(record)


class _AttachedHandler(AutoCureHandler):
    def __init__(self, logger, ws_url, service_name, source_root, capacity, token=None):
        stream = SelfHealerClient(ws_url, service_name, capacity=capacity,
                                  source_root=source_root, token=token)
        super().__init__(ws_url, logging.ERROR, source_root=source_root,
                         service_name=service_name, stream=stream)
        self.logger = logger
        self.stream.connect()

    def close(self):
        if not self._closed:
            self.logger.removeHandler(self)
            self.stream.disconnect()
        super().close()


def attach_autocure(ws_url=None, service_name=None, logger_name=None, *, source_root=None, capacity=256, token=None):
    """Forward ERROR+ from any thread. Close the returned handler at shutdown."""
    url = ws_url or os.getenv('AUTOCURE_WS_URL')
    if not url:
        logging.getLogger('autocure').warning('AUTOCURE_WS_URL is unset. Logging is disabled.')
        return None
    service = service_name or os.getenv('AUTOCURE_SERVICE', 'python-service')
    effective_token = token or os.getenv('AUTOCURE_SERVICE_TOKEN')
    logger = logging.getLogger(logger_name)
    for handler in logger.handlers:
        if isinstance(handler, _AttachedHandler) and handler.ws_url == url:
            return handler
    handler = _AttachedHandler(logger, url, service, source_root, capacity,
                               token=effective_token)
    logger.addHandler(handler)
    return handler
