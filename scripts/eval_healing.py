#!/usr/bin/env python3
"""Repeatable healing evaluation harness for AutoCure.

Runs deterministic bug fixtures through ASTPatcher + RegressionVerifier and
emits a JSON report with fix generation, baseline reproduction and test pass
metrics. This is intentionally a small, auditable benchmark that can grow into
a larger corpus without requiring network access or live provider keys.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from healing.ast_patcher import ASTPatcher  # noqa: E402
from healing.verifier import RegressionVerifier  # noqa: E402


CASES = [
    {
        "name": "index_error_empty_list",
        "defect_type": "IndexError",
        "line": 2,
        "error_message": "list index out of range",
        "source": "def get_item(values):\n    return values[0]\n",
        "test": (
            "from target import get_item\n\n"
            "def test_empty():\n    assert get_item([]) is None\n\n"
            "def test_present():\n    assert get_item([7]) == 7\n"
        ),
    },
    {
        "name": "key_error_missing",
        "defect_type": "KeyError",
        "line": 2,
        "error_message": "KeyError: 'missing'",
        "source": "def get_value(mapping):\n    return mapping['missing']\n",
        "test": (
            "from target import get_value\n\n"
            "def test_missing():\n    assert get_value({}) is None\n\n"
            "def test_present():\n    assert get_value({'missing': 3}) == 3\n"
        ),
    },
    {
        "name": "zero_division",
        "defect_type": "ZeroDivisionError",
        "line": 2,
        "error_message": "division by zero",
        "source": "def ratio(a, b):\n    return a / b\n",
        "test": (
            "from target import ratio\n\n"
            "def test_zero():\n    assert ratio(5, 0) == 0\n\n"
            "def test_nonzero():\n    assert ratio(6, 2) == 3\n"
        ),
    },
    {
        "name": "attribute_error_none",
        "defect_type": "AttributeError",
        "line": 2,
        "error_message": "'NoneType' object has no attribute 'address'",
        "source": "def get_address(user):\n    return user.address\n",
        "test": (
            "from types import SimpleNamespace\n"
            "from target import get_address\n\n"
            "def test_none():\n    assert get_address(None) is None\n\n"
            "def test_value():\n    assert get_address(SimpleNamespace(address='Main')) == 'Main'\n"
        ),
    },
    {
        "name": "type_error_none_subscript",
        "defect_type": "TypeError",
        "line": 2,
        "error_message": "'NoneType' object is not subscriptable",
        "source": "def first_char(value):\n    return value[0]\n",
        "test": (
            "from target import first_char\n\n"
            "def test_none():\n    assert first_char(None) is None\n\n"
            "def test_value():\n    assert first_char('ab') == 'a'\n"
        ),
    },
]


def run_case(case: dict) -> dict:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="autocure-eval-") as tmp:
        repo = Path(tmp)
        (repo / "target.py").write_text(case["source"], encoding="utf-8")
        (repo / "test_target.py").write_text(case["test"], encoding="utf-8")
        patcher = ASTPatcher(repo_path=str(repo))
        patch = patcher.generate_patch(
            "target.py", case["line"], case["defect_type"],
            error_message=case["error_message"], repo_path=str(repo),
        )
        if patch is None:
            return {
                "name": case["name"], "patch_generated": False,
                "verified": False, "success": False,
                "duration_seconds": round(time.perf_counter() - started, 3),
                "detail": "patch generation returned None",
            }
        verifier = RegressionVerifier(patcher=patcher, timeout=30)
        result = verifier.verify_and_heal(
            patch, repo_path=str(repo), retain_on_success=True)
        return {
            "name": case["name"],
            "patch_generated": True,
            "verified": bool(result.tests_passed and not result.regression_detected),
            "success": bool(result.success and not result.rolled_back),
            "tests_passed": bool(result.tests_passed),
            "rolled_back": bool(result.rolled_back),
            "warning": result.warning,
            "duration_seconds": round(time.perf_counter() - started, 3),
        }


def run_evaluation(cases=None) -> dict:
    selected = list(cases if cases is not None else CASES)
    results = [run_case(case) for case in selected]
    total = len(results)
    succeeded = sum(1 for result in results if result.get("success"))
    verified = sum(1 for result in results if result.get("verified"))
    return {
        "benchmark": "deterministic-healing-v1",
        "total": total,
        "patch_generated": sum(1 for r in results if r.get("patch_generated")),
        "verified": verified,
        "passed": succeeded,
        "accuracy": round(succeeded / total, 4) if total else 0.0,
        "cases": results,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", "-o", help="Write JSON report to this path")
    args = parser.parse_args(argv)
    report = run_evaluation()
    text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
