"""Apply, test and finalize one exact source candidate under workspace ownership."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .ast_patcher import ASTPatcher, ASTPatch
from .sandbox import SandboxUnavailable, wrap_command
from .test_runner import TestRun, run_tests
from .transaction import TransactionError, WorkspaceLease


@dataclass
class VerificationResult:
    success: bool
    patch: Optional[ASTPatch]
    tests_passed: bool
    regression_detected: bool
    rolled_back: bool
    exit_code: int
    test_output: str
    warning: Optional[str] = None
    duration_seconds: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "tests_passed": self.tests_passed,
            "regression_detected": self.regression_detected,
            "rolled_back": self.rolled_back,
            "exit_code": self.exit_code,
            "warning": self.warning,
            "duration_seconds": round(self.duration_seconds, 2),
            "patch": self.patch.to_dict() if self.patch else None,
            "metadata": self.metadata,
        }


class RegressionVerifier:
    def __init__(self, patcher: Optional[ASTPatcher] = None,
                 test_cmd: Optional[List[str]] = None, timeout: float = 120,
                 isolate_network: bool = False):
        self.patcher = patcher or ASTPatcher()
        self.test_cmd = test_cmd
        self.timeout = timeout
        self.isolate_network = isolate_network
        self.last_test_run: Optional[TestRun] = None

    def _execute(self, repo_path: str = "", test_target: Optional[str] = None) -> TestRun:
        cwd = repo_path or self.patcher.repo_path or os.getcwd()
        command = list(self.test_cmd) if self.test_cmd is not None else [
            sys.executable, str(Path(__file__).with_name('pytest_probe.py').resolve()), '-q', '--tb=short']
        if test_target:
            if self.test_cmd is None:
                command.append('--')
            command.append(test_target)
        try:
            command = wrap_command(command, isolate_network=self.isolate_network)
        except SandboxUnavailable as exc:
            return TestRun(127, '', 0, 'sandbox-error', True, str(exc))
        return run_tests(command, cwd, self.timeout, pytest_probe=self.test_cmd is None)

    def execute_tests(self, repo_path: str = "", test_target: Optional[str] = None) -> Tuple[int, str, float]:
        """Baseline discovery; success requires the entire admitted tree to be stopped."""
        try:
            with WorkspaceLease(repo_path or self.patcher.repo_path):
                run = self._execute(repo_path, test_target)
        except (TransactionError, OSError) as exc:
            run = TestRun(127, '', 0, 'workspace-error', True, str(exc))
        self.last_test_run = run
        code = run.exit_code
        output = run.output
        if run.error or not run.tree_stopped:
            code = code or 127
            output = "ERROR: Execution failure: " + (run.error or "test tree unresolved") + "\n" + output
        return code, output, run.duration_seconds

    def verify_and_heal(self, patch: ASTPatch, repo_path: str = "",
                        test_target: Optional[str] = None, *,
                        retain_on_success: bool = False) -> VerificationResult:
        """Default pytest retention requires a matching failure and the same tests passing.

        A caller supplying its own command defines the pass/fail contract via its exit code.
        """
        start = time.monotonic()
        transaction = None
        run = None
        baseline = None
        errors = []
        try:
            transaction = self.patcher.transaction(patch, repo_path)
            with transaction:
                def execute(stage):
                    transaction.stage = stage
                    transaction.tree_stopped = False
                    try:
                        execution = self._execute(repo_path, test_target)
                    except BaseException as error:
                        transaction.tree_stopped = getattr(error, 'tree_stopped', False)
                        raise
                    transaction.tree_stopped = execution.tree_stopped
                    return execution

                if retain_on_success and self.test_cmd is None:
                    baseline = execute('baseline')
                    target = Path(transaction.path).resolve()
                    if baseline.error or not baseline.tree_stopped or baseline.outcome != 'completed-fail':
                        raise TransactionError(baseline.error or f'No reproduced failure ({baseline.outcome})')
                    if any(Path(p) == target for p in baseline.tests):
                        raise TransactionError('Cannot modify a collected test file')
                    if not any(Path(p) == target and line == patch.line_number and kind == patch.defect_type
                               for _, p, line, kind, _ in baseline.failures):
                        raise TransactionError('Baseline did not reproduce the requested defect at the target line')
                self.patcher.apply_patch(patch, transaction=transaction)
                run = execute('testing')
                if run.error:
                    errors.append(run.error)
                if not run.tree_stopped:
                    errors.append("Test-process tree termination unresolved")
                elif run.outcome == "completed-pass" and not run.error:
                    if baseline and set(run.passed) != set(baseline.passed).union(f[0] for f in baseline.failures):
                        errors.append('Candidate did not pass the same executed tests as the baseline')
                    elif retain_on_success:
                        transaction.retain()
                    else:
                        transaction.restore()
                # All other outcomes restore on context exit, regardless of persistence mode.
        except Exception as error:
            errors.append(f"{transaction.stage if transaction else 'admission'}: {error}")
        except BaseException as error:
            if transaction is not None:
                error.transaction_metadata = transaction.metadata()
            raise

        metadata = transaction.metadata() if transaction else {
            "stage": "admission", "final_state": "unknown", "recovery_state": "unavailable",
            "tree_stopped": True, "errors": [],
        }
        errors.extend(metadata["errors"])
        metadata["errors"] = errors
        metadata["test_outcome"] = run.outcome if run else "not-run"
        if baseline:
            metadata['baseline_outcome'] = baseline.outcome
            metadata['baseline_failed'] = len(baseline.failures)
        if run and self.test_cmd is None:
            metadata['passed_count'] = len(run.passed)
        passed = run is not None and run.outcome == "completed-pass"
        finalized = transaction is not None and transaction.finalized
        success = passed and finalized and not errors
        failed = run is not None and run.outcome == "completed-fail"
        warning = None
        if not success:
            warning = "; ".join(errors) or (
                "Regression warning: candidate tests failed; this is not proof of a newly introduced regression."
                if failed else f"Verification did not complete successfully ({metadata['test_outcome']})."
            )
        return VerificationResult(
            success=success, patch=patch, tests_passed=passed,
            regression_detected=failed,
            rolled_back=metadata["final_state"] == "original-restored",
            exit_code=run.exit_code if run else (baseline.exit_code if baseline else -1),
            test_output=run.output if run else (baseline.output if baseline else "Tests were not run."), warning=warning,
            duration_seconds=time.monotonic() - start, metadata=metadata,
        )
