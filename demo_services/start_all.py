"""Run the demo services as a group until interrupted or a service exits."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


HERE = Path(__file__).resolve().parent
SERVICES = [('inventory', 9001), ('payment', 9002), ('notification', 9003), ('analytics', 9004)]


def stop_services(processes):
    """Give all children a shared grace period, then reap any stragglers."""
    for proc in processes:
        if proc.poll() is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 5
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    for proc in processes:
        if proc.poll() is None:
            proc.wait(timeout=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--all', action='store_true', help='Run all four services (default)')
    group.add_argument('--equipped', action='store_true', help='Run Inventory and Payment')
    group.add_argument('--bare', action='store_true', help='Run Notification and Analytics')
    args = parser.parse_args(argv)
    selected = SERVICES[:2] if args.equipped else SERVICES[2:] if args.bare else SERVICES
    template = os.getenv('AUTOCURE_WS')
    if template and '{user_id}' not in template:
        parser.error('Use AUTOCURE_WS_BASE or include {user_id} in AUTOCURE_WS for grouped demos')

    processes = {}
    stopping = threading.Event()
    previous = {sig: signal.signal(sig, lambda *_: stopping.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        for name, port in selected:
            if stopping.is_set():
                return 0
            env = os.environ.copy()
            if template:
                env['AUTOCURE_WS'] = template.replace('{user_id}', f'{name}-svc')
            print(f'Starting {name} on http://127.0.0.1:{port}', flush=True)
            processes[name] = subprocess.Popen(
                [sys.executable, '-u', str(HERE / f'{name}_service.py')], cwd=HERE, env=env,
                stdin=subprocess.DEVNULL,
            )
        print('Press Ctrl+C to stop the group.', flush=True)
        while not stopping.wait(0.25):
            for name, proc in processes.items():
                status = proc.poll()
                if status is not None:
                    print(f'{name} exited unexpectedly with code {status}', file=sys.stderr)
                    return status if status > 0 else 1
        return 0
    except OSError as exc:
        print(f'Could not launch demo services: {exc}', file=sys.stderr)
        return 1
    finally:
        try:
            stop_services(processes.values())
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


if __name__ == '__main__':
    raise SystemExit(main())
