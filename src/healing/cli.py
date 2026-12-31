"""
AutoCure CLI Entry Point
========================
Provides the 'autocure heal' command for local use and GitHub Actions CI integration.
Supports:
  autocure heal --check --repo <path>
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from .ast_patcher import ASTPatcher, ASTPatch
from .verifier import RegressionVerifier, VerificationResult

logger = logging.getLogger("autocure_cli")


def build_parser() -> argparse.ArgumentParser:
    """Construct command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="autocure",
        description="AutoCure: AI-Driven Self-Healing Software System CLI",
    )
    parser.add_argument(
        "--version", "-v", action="version", version="AutoCure 2.0.0"
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # 'heal' subcommand
    heal_parser = subparsers.add_parser(
        "heal", help="Analyze defect and apply verified AST patches",
        epilog=("Default and --check restore after verification. --apply alone retains only "
                "a successfully verified candidate; --check overrides --apply. "
                "Failed verification always attempts restoration."),
    )
    heal_parser.add_argument(
        "--repo",
        "-r",
        type=str,
        default=".",
        help="Path to repository or target directory (default: current working directory)",
    )
    heal_parser.add_argument(
        "--check",
        "-c",
        action="store_true",
        help="Verify a candidate and restore original source, even when --apply is present",
    )
    heal_parser.add_argument(
        "--traceback",
        "-t",
        type=str,
        default=None,
        help="Path to traceback text file, or inline traceback string",
    )
    heal_parser.add_argument(
        "--log",
        "-l",
        type=str,
        default=None,
        help="Path to log file to parse for error tracebacks",
    )
    heal_parser.add_argument(
        "--file",
        "-f",
        type=str,
        default=None,
        help="Target source file to patch",
    )
    heal_parser.add_argument(
        "--line",
        type=int,
        default=None,
        help="Line number containing the defect",
    )
    heal_parser.add_argument(
        "--error",
        "-e",
        type=str,
        default=None,
        help="Defect type (IndexError, KeyError, AttributeError, ZeroDivisionError)",
    )
    heal_parser.add_argument(
        "--message",
        "-m",
        type=str,
        default="",
        help="Error message detail",
    )
    heal_parser.add_argument(
        "--test-target",
        type=str,
        default=None,
        help="Specific test file or path for pytest verification (default: repo root)",
    )
    heal_parser.add_argument(
        "--apply",
        "-a",
        action="store_true",
        help="Retain only a successfully verified candidate (--check overrides this option)",
    )
    heal_parser.add_argument(
        "--output",
        "-o",
        type=str,
        default=None,
        help=("New JSON report path outside --repo; existing files and aliases are never overwritten"),
    )
    heal_parser.add_argument(
        "--isolate-network",
        action="store_true",
        help="Opt-in Linux network namespace isolation for verification tests",
    )

    subparsers.add_parser(
        "sanitizers", help="List deterministic opt-in experimental sanitizers",
    )

    return parser


def _report_destination(output: str, repo_path: str) -> Path:
    """Resolve a separate, new report destination before running repository code."""
    destination = Path(os.path.abspath(output))
    if os.path.lexists(destination):
        raise ValueError(f"Report destination already exists (no overwrite): {destination}")
    destination = destination.resolve()
    repository = Path(repo_path).resolve()
    if destination == repository or repository in destination.parents:
        raise ValueError("Report destination must be outside the repository (--repo)")
    if not destination.parent.is_dir():
        raise ValueError(f"Report parent directory does not exist: {destination.parent}")
    return destination


def _write_report(destination: Path, repo_path: str, result: VerificationResult) -> None:
    """Publish a complete, fsynced report without replacing any existing path."""
    # Repeat separation checks at publication, including paths created by tests.
    destination = _report_destination(str(destination), repo_path)
    descriptor, temporary = tempfile.mkstemp(prefix=".autocure-report-", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as report:
            json.dump(result.to_dict(), report, indent=2)
            report.write("\n")
            report.flush()
            os.fsync(report.fileno())
        # Unlike replace/rename, link fails if a file, hardlink or symlink exists.
        os.link(temporary, destination)
    finally:
        os.unlink(temporary)


def _finish(result: VerificationResult, output: Optional[Path], repo_path: str) -> int:
    """One reporting path for healthy, unrecognized and patched results."""
    report_written = True
    if output is not None:
        try:
            _write_report(output, repo_path, result)
        except Exception as error:
            report_written = False
            print(f"[AutoCure] Error: Could not write output JSON: {error}", file=sys.stderr)
        else:
            print(f"[AutoCure] Verification report written to: {output}")

    if result.patch is not None:
        if result.success:
            print(f"[AutoCure] Patch verified successfully in {result.duration_seconds:.2f}s!")
        final_state = result.metadata.get("final_state", "unknown")
        if final_state == "original-restored":
            print("[AutoCure] Original source restored and verified.")
        elif final_state == "candidate-retained":
            print(f"[AutoCure] Verified candidate retained in {result.patch.file_path}")
        elif final_state == "original-unchanged":
            print("[AutoCure] Original source unchanged; no patch retained.")
        else:
            print(f"[AutoCure] Source final state: {final_state}.", file=sys.stderr)
        if result.metadata.get('recovery_path'):
            print(f"[AutoCure] Recovery snapshot: {result.metadata['recovery_path']}", file=sys.stderr)
    if not result.success and result.warning:
        print(f"[AutoCure] Warning: {result.warning}", file=sys.stderr)
    return 0 if result.success and report_written else 1




def handle_heal(args: argparse.Namespace) -> int:
    """Execute the 'heal' command under the transaction's final-state contract."""
    repo_path = os.path.abspath(args.repo)
    if not os.path.isdir(repo_path):
        print(f"Error: Repository directory does not exist: {repo_path}", file=sys.stderr)
        return 1

    try:
        output = _report_destination(args.output, repo_path) if args.output else None
    except (OSError, ValueError, RuntimeError) as error:
        print(f"[AutoCure] Error: Invalid report destination: {error}", file=sys.stderr)
        return 1

    patcher = ASTPatcher(repo_path=repo_path)
    verifier = RegressionVerifier(
        patcher=patcher, isolate_network=bool(getattr(args, 'isolate_network', False)))
    patch: Optional[ASTPatch] = None
    baseline_code = 1
    baseline_output = ""
    baseline_duration = 0.0
    baseline_outcome = "not-run"

    if any(value is not None for value in (args.file, args.line, args.error)) and not (args.file and args.line and args.error):
        print('[AutoCure] A source target requires --file, --line and --error.', file=sys.stderr)
        return 1
    if args.log and not os.path.isfile(args.log):
        print('[AutoCure] Log file does not exist.', file=sys.stderr)
        return 1
    if args.file and args.line and args.error:
        print(f"[AutoCure] Generating AST patch for {args.error} at {args.file}:{args.line}...")
        patch = patcher.generate_patch(
            file_path=args.file,
            line_number=args.line,
            defect_type=args.error,
            error_message=args.message,
            repo_path=repo_path,
        )
    elif args.traceback:
        tb_text = args.traceback
        if os.path.isfile(args.traceback):
            with open(args.traceback, "r", encoding="utf-8") as trace:
                tb_text = trace.read()
        print(f"[AutoCure] Analyzing provided traceback for {repo_path}...")
        patch = patcher.generate_patch_from_traceback(tb_text, repo_path=repo_path)
    elif args.log and os.path.isfile(args.log):
        with open(args.log, "r", encoding="utf-8") as log:
            log_text = log.read()
        print(f"[AutoCure] Parsing log file {args.log} for defect tracebacks...")
        patch = patcher.generate_patch_from_traceback(log_text, repo_path=repo_path)
    else:
        print(f"[AutoCure] Running baseline verification on {repo_path}...")
        baseline_code, baseline_output, baseline_duration = verifier.execute_tests(
            repo_path=repo_path, test_target=args.test_target
        )
        baseline = verifier.last_test_run
        baseline_outcome = baseline.outcome
        if baseline.error or not baseline.tree_stopped or baseline_outcome not in ("completed-pass", "completed-fail"):
            return _finish(VerificationResult(
                success=False, patch=None, tests_passed=baseline_outcome == "completed-pass",
                regression_detected=False, rolled_back=False, exit_code=baseline.exit_code,
                test_output=baseline_output, warning=baseline.error or f"Baseline {baseline_outcome}",
                duration_seconds=baseline_duration,
                metadata={"final_state": "original-unchanged" if baseline.tree_stopped and baseline_outcome != 'workspace-error' else "unknown",
                          "recovery_state": "unavailable", "stage": "baseline",
                          "test_outcome": baseline_outcome, "tree_stopped": baseline.tree_stopped,
                          "errors": [baseline.error] if baseline.error else []},
            ), output, repo_path)
        if baseline_code == 0:
            print(f"[AutoCure] Selected tests passed in {baseline_duration:.2f}s.")
            return _finish(VerificationResult(
                success=True, patch=None, tests_passed=True, regression_detected=False,
                rolled_back=False, exit_code=baseline_code, test_output=baseline_output,
                duration_seconds=baseline_duration,
                metadata={"final_state": "original-unchanged", "recovery_state": "unavailable",
                          "stage": "baseline", "test_outcome": baseline_outcome, "errors": []},
            ), output, repo_path)
        print(f"[AutoCure] Baseline tests failed (exit code {baseline_code}). Extracting traceback...")
        locations = {(p, line, kind, message) for _, p, line, kind, message in baseline.failures}
        if len(locations) == 1:
            path, line, kind, message = locations.pop()
            if path not in baseline.tests:
                patch = patcher.generate_patch(path, line, kind, message)

    if not patch:
        return _finish(VerificationResult(
            success=False, patch=None, tests_passed=False, regression_detected=False,
            rolled_back=False, exit_code=baseline_code, test_output=baseline_output,
            warning="Could not generate AST patch. No recognized defect pattern located.",
            duration_seconds=baseline_duration,
            metadata={"final_state": "original-unchanged", "recovery_state": "unavailable",
                      "stage": "patch-generation", "test_outcome": baseline_outcome, "errors": []},
        ), output, repo_path)

    print("\n[AutoCure] ==================== Generated AST Patch ====================")
    print(f"Target:      {patch.file_path}:{patch.line_number}")
    print(f"Defect:      {patch.defect_type}")
    print(f"Explanation: {patch.explanation}")
    print(f"Diff:\n{patch.diff}")
    print("========================================================================\n")
    print("[AutoCure] Running regression verification suite...")
    result = verifier.verify_and_heal(
        patch=patch,
        repo_path=repo_path,
        test_target=args.test_target,
        retain_on_success=args.apply and not args.check,
    )
    return _finish(result, output, repo_path)


def handle_sanitizers() -> int:
    from .experimental import list_sanitizers
    print(json.dumps({"sanitizers": list_sanitizers()}, indent=2))
    return 0




def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    if argv is None:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(errors='backslashreplace')
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.subcommand:
        parser.print_help()
        return 0

    if args.subcommand == "heal":
        try:
            return handle_heal(args)
        except (OSError, UnicodeError) as error:
            print(f'[AutoCure] {error}', file=sys.stderr)
            return 1
        except KeyboardInterrupt as error:
            metadata = getattr(error, 'transaction_metadata', {})
            print(f"[AutoCure] Interrupted. Source final state: {metadata.get('final_state', 'unknown')}", file=sys.stderr)
            if metadata.get('recovery_path'):
                print(f"[AutoCure] Recovery snapshot: {metadata['recovery_path']}", file=sys.stderr)
            return 130
    if args.subcommand == "sanitizers":
        return handle_sanitizers()

    return 0


if __name__ == "__main__":
    sys.exit(main())
