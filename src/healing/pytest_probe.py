"""Run pytest with machine-readable evidence independent of its terminal output."""
import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest


class Evidence:
    def __init__(self):
        self.passed = []
        self.failures = []
        self.errors = []
        self.tests = set()

    def pytest_collection_finish(self, session):
        self.tests.update(str(item.path.resolve()) for item in session.items)

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(report.nodeid)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        if call.when != 'call':
            if report.failed:
                self.errors.append(item.nodeid)
        elif report.failed and call.excinfo:
            frame = call.excinfo.traceback[-1]
            self.failures.append([item.nodeid, str(Path(frame.path).resolve()), frame.lineno + 1,
                                  call.excinfo.typename, str(call.excinfo.value)[:1000]])
        elif report.passed and not hasattr(report, 'wasxfail'):
            self.passed.append(item.nodeid)


if __name__ == '__main__':
    probe = Evidence()
    plugins = [probe]
    if importlib.util.find_spec('pytest_asyncio'):
        from pytest_asyncio import plugin
        plugins.append(plugin)
    sys.path.insert(0, os.getcwd())
    status = pytest.main(sys.argv[1:], plugins=plugins)
    with open(os.environ['AUTOCURE_PYTEST_RESULT'], 'x', encoding='utf-8') as stream:
        json.dump(dict(passed=probe.passed, failures=probe.failures, errors=probe.errors,
                       tests=sorted(probe.tests)), stream)
    sys.exit(status)
