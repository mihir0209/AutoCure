"""Observe Python socket calls in a disposable, single-peer integration worker."""

from contextlib import contextmanager
import socket
import sys


def _connected_stream(sock, endpoint):
    # Linux asyncio uses sendmsg for buffered writes in both directions.
    # Check the actual connected pair; never authorize a supplied destination.
    if sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM:
        return False
    try:
        local, remote = sock.getsockname(), sock.getpeername()
    except OSError:
        return False
    return local[0] == remote[0] == endpoint[0] and endpoint in (local, remote)


@contextmanager
def restrict_to(port):
    """Permit one numeric loopback endpoint. The hook lives until worker exit.

    A failed connection can look like an expected provider or SMTP failure.
    Remember denied attempts even if the client catches the exception. This
    checks the Python clients in these scenarios; it is not an OS sandbox.
    """
    if type(port) is not int or not 0 < port <= 65535:
        raise ValueError('Expected a bound TCP port')
    endpoint = ('127.0.0.1', port)
    connections = []
    denied = False
    active = True

    def audit(event, args):
        nonlocal denied
        if event == 'socket.connect':
            sock, address = args
            if active and sock.family == socket.AF_INET and address == endpoint:
                connections.append(True)
                return
        elif event == 'socket.getaddrinfo':
            if active and args[0] == endpoint[0]:
                return
        elif event == 'socket.sendmsg':
            sock, address = args
            if active and address is None and _connected_stream(sock, endpoint):
                return
        elif event not in ('socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo',
                           'socket.sendto'):
            return
        denied = True
        raise PermissionError('Unexpected network access in local peer check')

    sys.addaudithook(audit)
    try:
        yield connections
    finally:
        active = False
        if denied:
            raise AssertionError('Local peer restriction violated') from None
    if not connections:
        raise AssertionError('No audited connection to the local peer')
