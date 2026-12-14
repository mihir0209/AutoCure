"""Bounded AutoCure log delivery. Requires websockets >= 12."""

import asyncio
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import traceback

import websockets
from websockets.exceptions import WebSocketException


def source_name(path, root):
    source = Path(path)
    if not source.is_absolute():
        return source.as_posix()
    try:
        return source.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return source.as_posix()


def exception_details(exc, root, tb=None):
    trace = traceback.TracebackException(type(exc), exc, tb if tb is not None else exc.__traceback__)
    for frame in trace.stack:
        frame.filename = source_name(frame.filename, root)
    details = {'stack_trace': ''.join(trace.format())}
    if trace.stack:
        details.update(source_file=trace.stack[-1].filename, line_number=trace.stack[-1].lineno)
    return details


class LogStream:
    """Single-loop socket with a thread-safe queue and one sender at a time."""

    def __init__(self, url, capacity=256, auto_reconnect=True, reconnect_delay=1):
        if capacity < 1 or reconnect_delay <= 0:
            raise ValueError('capacity and reconnect_delay must be positive')
        self.server_url = url
        self.auto_reconnect = auto_reconnect
        self.reconnect_delay = reconnect_delay
        self.is_connected = False
        self.last_result = None
        self.last_error = None
        self.dropped = 0
        self._pending = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._loop = self._task = self._ready = None

    def enqueue(self, entry):
        payload = json.dumps(entry, allow_nan=False)
        with self._lock:
            notify = not self._pending
            if len(self._pending) == self._pending.maxlen:
                self.dropped += 1
            self._pending.append(payload)
            if notify and self._loop:
                self._loop.call_soon_threadsafe(self._ready.set)

    def start_background(self):
        with self._lock:
            if self._task and not self._task.done():
                return self._task
            self._loop = asyncio.get_running_loop()
            self._ready = asyncio.Event()
            self._task = self._loop.create_task(self._connect(), name='autocure-ws')
            return self._task

    def cancel(self):
        with self._lock:
            if self._loop:
                self._loop.call_soon_threadsafe(self._task.cancel)

    async def stop(self):
        task = self._task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with self._lock:
            self._loop = self._task = self._ready = None
            self._pending.clear()

    async def _connect(self):
        delay = self.reconnect_delay
        while True:
            try:
                async with websockets.connect(self.server_url, open_timeout=3, close_timeout=1) as ws:
                    self.is_connected = True
                    self.last_error = None
                    delay = self.reconnect_delay
                    tasks = [asyncio.create_task(self._send(ws)), asyncio.create_task(self._receive(ws))]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        self.is_connected = False
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            except (OSError, asyncio.TimeoutError, WebSocketException, ValueError) as exc:
                self.last_error = str(exc)
            if not self.auto_reconnect:
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _send(self, ws):
        while True:
            with self._lock:
                payload = self._pending[0] if self._pending else None
                if payload is None:
                    self._ready.clear()
            if payload is None:
                await self._ready.wait()
                continue
            await ws.send(payload)
            with self._lock:
                # A burst of logs can evict the in-flight entry during send.
                if self._pending and self._pending[0] is payload:
                    self._pending.popleft()

    async def _receive(self, ws):
        async for raw in ws:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('type') in ('analysis_complete', 'analysis_failed', 'error_ignored', 'error'):
                self.last_result = event


class SelfHealerClient(LogStream):
    """Synchronous logging API with one owned background thread per connection."""

    def __init__(self, server_url, service_name='unknown', auto_reconnect=True, reconnect_delay=5.0,
                 *, capacity=256, source_root=None):
        super().__init__(server_url, capacity, auto_reconnect, reconnect_delay)
        self.service_name = service_name
        self.source_root = Path(source_root or Path.cwd()).resolve()
        self._thread = None
        self._lifecycle = threading.Lock()
        self._stopping = threading.Event()

    def connect(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._run, name='autocure-client', daemon=True)
            self._thread.start()

    def _run(self):
        asyncio.run(self._serve())

    async def _serve(self):
        task = self.start_background()
        if self._stopping.is_set():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    def disconnect(self):
        with self._lifecycle:
            self._stopping.set()
            self.cancel()
            if self._thread:
                self._thread.join(timeout=5)
                if self._thread.is_alive():
                    raise TimeoutError('AutoCure WebSocket thread did not stop')
                self._thread = None

    def _queue_log(self, level, message, metadata=None, **fields):
        if fields.get('source_file'):
            fields['source_file'] = source_name(fields['source_file'], self.source_root)
        self.enqueue(dict(timestamp=datetime.now(timezone.utc).isoformat(), level=level,
                          message=message, source=self.service_name, metadata=metadata, **fields))

    def debug(self, message, metadata=None, **fields):
        self._queue_log('DEBUG', message, metadata, **fields)

    def info(self, message, metadata=None, **fields):
        self._queue_log('INFO', message, metadata, **fields)

    def warning(self, message, metadata=None, **fields):
        self._queue_log('WARNING', message, metadata, **fields)

    def error(self, message, metadata=None, payload=None, api_endpoint=None, http_method=None,
              exception=None, **fields):
        if exception is not None:
            fields.update(exception_details(exception, self.source_root))
        self._queue_log('ERROR', message, metadata, payload=payload, api_endpoint=api_endpoint,
                        http_method=http_method, **fields)

    def critical(self, message, metadata=None, **fields):
        self._queue_log('CRITICAL', message, metadata, **fields)


def create_client(user_id, server_host='localhost', server_port=9292, service_name='python-service', **kwargs):
    client = SelfHealerClient(f'ws://{server_host}:{server_port}/ws/logs/{user_id}', service_name, **kwargs)
    client.connect()
    return client
