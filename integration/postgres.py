"""A private foreground PostgreSQL 16 instance for one supervised worker."""

import ctypes
import os
import secrets
import socket
import subprocess
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from integration.support import Blocked, Context, wait_for


_HOST = "127.0.0.1"
_USER = "ac_runner"


def _tool(ctx, name):
    if ctx.pg_bin is None:
        raise Blocked("PostgreSQL 16 requires --pg-bin DIR")
    path = ctx.pg_bin / (name + ".exe" if os.name == "nt" else name)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Blocked(f"Missing PostgreSQL executable: {path}")
    return path


def _private_root(ctx):
    root = ctx.root / "postgres"
    root.mkdir(mode=0o700)  # Refuse even an existing empty directory.
    if os.name == "nt" and ctypes.windll.shell32.IsUserAnAdmin():
        # In elevated sessions Administrators owns a mode-0700 directory. Allow
        # the same user's restricted initdb/postgres token into this subtree only.
        system = Path(os.environ["SystemRoot"]) / "System32"
        identity = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], timeout=5)
        sid = identity.rsplit(b",", 1)[1].strip().strip(b'"').decode("ascii")
        subprocess.run([system / "icacls.exe", root, "/grant", f"*{sid}:(OI)(CI)F", "/Q"],
                       check=True, timeout=5)
    return root


def _restricted_postgres(argv):
    """Drop Windows administrator privileges while retaining the foreground handle.

    initdb drops privileges itself. Direct postgres refuses an elevated token;
    pg_ctl start would detach the server. Inherit the worker's Job and log handles.
    """
    import _winapi
    from ctypes import byref, wintypes as w

    class StartupInfo(ctypes.Structure):
        _fields_ = [
            ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
            ("position_size_fill", w.DWORD * 7), ("flags", w.DWORD), ("show", w.WORD),
            ("reserved_size", w.WORD), ("reserved_bytes", w.LPBYTE),
            ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
        ]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]

    def check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    level, token = w.HANDLE(), w.HANDLE()
    with ExitStack() as cleanup:
        # SAFER_SCOPEID_MACHINE, SAFER_LEVELID_NORMALUSER, SAFER_LEVEL_OPEN
        check(api.SaferCreateLevel(1, 0x20000, 1, byref(level), None))
        cleanup.callback(api.SaferCloseLevel, level)
        check(api.SaferComputeTokenFromLevel(level, None, byref(token), 0, None))
        cleanup.callback(_winapi.CloseHandle, token.value)
        startup = StartupInfo(
            cb=ctypes.sizeof(StartupInfo), flags=subprocess.STARTF_USESTDHANDLES,
            stdin=_winapi.GetStdHandle(_winapi.STD_INPUT_HANDLE),
            stdout=_winapi.GetStdHandle(_winapi.STD_OUTPUT_HANDLE),
            stderr=_winapi.GetStdHandle(_winapi.STD_ERROR_HANDLE),
        )
        info = ProcessInfo()
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        check(api.CreateProcessAsUserW(token, str(argv[0]), line, None, None, True, 0,
                                       None, None, byref(startup), byref(info)))
        _winapi.CloseHandle(info.thread)
        return info.process


@contextmanager
def _foreground(argv):
    if os.name == "nt" and ctypes.windll.shell32.IsUserAnAdmin():
        import _winapi

        handle = _restricted_postgres(argv)

        def poll():
            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
                return _winapi.GetExitCodeProcess(handle)
            return None

        try:
            yield poll
        finally:
            _winapi.CloseHandle(handle)
    else:
        process = subprocess.Popen(argv)
        yield process.poll


def _create_databases(ctx, data, port, password, poll, psycopg2):
    def connect():
        status = poll()
        if status is not None:
            raise RuntimeError(f"postgres exited during startup: {status}")
        try:
            return psycopg2.connect(host=_HOST, port=port, user=_USER, password=password,
                                    dbname="postgres", connect_timeout=2)
        except psycopg2.OperationalError:
            return None

    with closing(wait_for(connect, timeout=25)) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("""
                SELECT current_setting('data_directory'), current_setting('server_version'),
                       current_setting('listen_addresses'), current_setting('unix_socket_directories')
            """)
            directory, version, addresses, sockets = cur.fetchone()
            if not data.samefile(directory) or addresses != _HOST or sockets:
                raise RuntimeError("Unexpected PostgreSQL data directory or listening configuration")
            if conn.server_version // 10000 != 16:
                raise Blocked(f"PostgreSQL 16 required, found {version}")
            ctx.note(f"PostgreSQL {version}: verified private cluster on {_HOST}:{port}")
            cur.execute("CREATE DATABASE ac_legacy")
            cur.execute("CREATE DATABASE ac_workflow")


@contextmanager
def cluster(ctx: Context):
    try:
        import psycopg2
    except ImportError as exc:
        raise Blocked("Install psycopg2-binary from the full Python requirements") from exc
    initdb, postgres, pg_ctl = (_tool(ctx, name) for name in ("initdb", "postgres", "pg_ctl"))
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise Blocked("PostgreSQL requires a non-root user")
    root = _private_root(ctx)
    data = root / "data"
    password = secrets.token_hex(32)
    # Close before sharing with initdb on Windows. Unlink even on failed initialization.
    with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="ascii", delete_on_close=False) as secret:
        secret.write(password + "\n")
        secret.close()
        subprocess.run([
            initdb, "-D", data, "--no-locale", "--encoding=UTF8", "--auth=scram-sha-256",
            f"--username={_USER}", f"--pwfile={secret.name}",
        ], check=True, timeout=45)

    with socket.socket() as reservation:
        reservation.bind((_HOST, 0))
        port = str(reservation.getsockname()[1])
    # Expected duplicate-account errors should not log SQL containing sample data.
    argv = [postgres, "-D", data, "-h", _HOST, "-p", port,
            "-c", "unix_socket_directories=", "-c", "log_min_error_statement=panic"]
    with _foreground(argv) as poll:
        try:
            _create_databases(ctx, data, port, password, poll, psycopg2)
            os.environ.update(DB_TYPE="postgres", DB_HOST=_HOST, DB_PORT=port,
                              DB_USER=_USER, DB_PASSWORD=password, DB_NAME="ac_legacy")
            yield
        finally:
            status = poll()
            if status is not None:
                raise RuntimeError(f"postgres exited before shutdown: {status}")
            subprocess.run([pg_ctl, "-D", data, "-m", "fast", "-w", "-t", "30", "stop"],
                           check=True, timeout=35)
            wait_for(lambda: poll() is not None, timeout=5)
            if poll() != 0:
                raise RuntimeError(f"postgres exited with status {poll()}")
