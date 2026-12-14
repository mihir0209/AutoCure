"""CLI witnesses for transaction modes and independent, no-clobber reports."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from healing import cli
from healing.cli import main as cli_main


MODES = [[], ["--check"], ["--apply"], ["--check", "--apply"]]
ORIGINAL = b"def lookup(store, key):\n    return store[key]\n"


@pytest.fixture(autouse=True)
def isolated_child_pytest(monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")


def make_repo(tmp_path, assertion="assert lookup({}, 'missing') is None", extra=""):
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "service.py"
    source.write_bytes(ORIGINAL)
    observed = repo / "observed-source"
    (repo / "test_service.py").write_text(
        "from pathlib import Path\n"
        "from service import lookup\n\n"
        "def test_behavior():\n"
        "    source = Path(__file__).with_name('service.py')\n"
        "    source.with_name('observed-source').write_bytes(source.read_bytes())\n"
        + extra
        + "    " + assertion + "\n",
        encoding="utf-8",
    )
    return repo, source, observed


def explicit_args(repo):
    return [
        "heal", "--repo", str(repo), "--file", "service.py", "--line", "2",
        "--error", "KeyError", "--test-target", "test_service.py",
    ]


def read_report(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("mode", MODES, ids=["default", "check", "apply", "both"])
def test_passing_modes_describe_observed_source(tmp_path, capsys, mode):
    repo, source, observed = make_repo(tmp_path)
    report_path = tmp_path / "result.json"
    status = cli_main(explicit_args(repo) + mode + ["--output", str(report_path)])
    captured = capsys.readouterr()
    report = read_report(report_path)
    retained = mode == ["--apply"]

    assert status == 0, captured.err
    assert observed.is_file(), "The candidate must actually reach the test runner"
    candidate = observed.read_bytes()
    assert candidate != ORIGINAL
    assert b"store.get(key, None)" in candidate
    assert source.read_bytes() == (candidate if retained else ORIGINAL)
    assert report["success"] is True
    assert report["tests_passed"] is True
    assert report["exit_code"] == 0
    assert report["rolled_back"] is not retained
    assert report["metadata"]["final_state"] == (
        "candidate-retained" if retained else "original-restored"
    )
    assert report["metadata"]["recovery_state"] == "disposed"
    assert report["metadata"]["test_outcome"] == "completed-pass"
    assert report["metadata"]["errors"] == []
    if retained:
        assert "Verified candidate retained" in captured.out
        assert "Original source restored" not in captured.out
    else:
        assert "Original source restored" in captured.out
        assert "Verified candidate retained" not in captured.out
    assert "Verification report written to:" in captured.out


@pytest.mark.parametrize("mode", MODES, ids=["default", "check", "apply", "both"])
def test_failed_candidate_runs_then_restores_in_every_mode(tmp_path, capsys, mode):
    repo, source, observed = make_repo(
        tmp_path, "assert lookup({}, 'missing') == 'required-value'"
    )
    report_path = tmp_path / "failed.json"
    status = cli_main(explicit_args(repo) + mode + ["--output", str(report_path)])
    captured = capsys.readouterr()
    report = read_report(report_path)

    assert status == 1
    assert observed.is_file(), "A rejected generation is not a failed-apply witness"
    assert observed.read_bytes() != ORIGINAL
    assert b"store.get(key, None)" in observed.read_bytes()
    assert source.read_bytes() == ORIGINAL
    assert report["patch"] is not None
    assert report["success"] is False
    assert report["tests_passed"] is False
    assert report["exit_code"] == 1
    assert report["rolled_back"] is True
    assert report["metadata"]["final_state"] == "original-restored"
    assert report["metadata"]["test_outcome"] == "completed-fail"
    assert "Original source restored" in captured.out
    assert "Verified candidate retained" not in captured.out
    assert "Patch verified successfully" not in captured.out


@pytest.mark.parametrize("discovery", [False, True], ids=["explicit", "baseline"])
@pytest.mark.parametrize(
    "collision",
    ["target", "target-alias", "inside-repo", "existing", "symlink", "hardlink", "parent-symlink", "dangling-symlink", "missing-parent"],
)
def test_report_preflight_prevents_tests_and_mutation(tmp_path, capsys, collision, discovery):
    repo, source, observed = make_repo(tmp_path)
    preserved = None
    if collision == "target":
        output = source
    elif collision == "target-alias":
        output = repo / ".." / "repo" / "service.py"
    elif collision == "inside-repo":
        output = repo / "new-report.json"
    elif collision == "existing":
        output = tmp_path / "existing.json"
        preserved = b"keep this existing report\n"
        output.write_bytes(preserved)
    elif collision == "missing-parent":
        output = tmp_path / "missing" / "report.json"
    elif collision == "hardlink":
        output = tmp_path / "hardlink.json"
        os.link(source, output)
    else:
        output = tmp_path / "alias"
        target = repo if collision == "parent-symlink" else source
        if collision == "dangling-symlink":
            target = tmp_path / "not-created"
        try:
            output.symlink_to(target, target_is_directory=collision == "parent-symlink")
        except (OSError, NotImplementedError):
            pytest.skip("This platform does not permit fixture symlinks")
        if collision == "parent-symlink":
            output = output / "report.json"

    args = ["heal", "--repo", str(repo)] if discovery else explicit_args(repo)
    status = cli_main(args + ["--apply", "--output", str(output)])
    captured = capsys.readouterr()

    assert status == 1
    assert source.read_bytes() == ORIGINAL
    assert not observed.exists(), "Preflight rejection must precede even baseline tests"
    assert "Invalid report destination" in captured.err
    assert "Verification report written" not in captured.out
    if preserved is not None:
        assert output.read_bytes() == preserved
    if collision in {"target", "target-alias", "symlink", "hardlink"}:
        assert output.read_bytes() == ORIGINAL
    if collision == "dangling-symlink":
        assert output.is_symlink()
        assert not target.exists()
    assert not list(tmp_path.glob(".autocure-report-*"))


@pytest.mark.parametrize("healthy", [True, False], ids=["healthy", "unrecognized-failure"])
def test_no_transaction_reports_have_same_truthful_shape(tmp_path, capsys, healthy):
    assertion = "assert lookup({'key': 7}, 'key') == 7" if healthy else "assert 1 == 2"
    repo, source, observed = make_repo(tmp_path, assertion)
    report_path = tmp_path / "baseline.json"
    status = cli_main(["heal", "--repo", str(repo), "--output", str(report_path)])
    captured = capsys.readouterr()
    report = read_report(report_path)

    assert status == (0 if healthy else 1)
    assert observed.read_bytes() == ORIGINAL
    assert source.read_bytes() == ORIGINAL
    assert report["success"] is healthy
    assert report["tests_passed"] is healthy
    assert report["regression_detected"] is False
    assert report["rolled_back"] is False
    assert report["exit_code"] == (0 if healthy else 1)
    assert report["patch"] is None
    assert report["duration_seconds"] >= 0
    assert report["metadata"]["final_state"] == "original-unchanged"
    assert report["metadata"]["recovery_state"] == "unavailable"
    assert report["metadata"]["test_outcome"] == (
        "completed-pass" if healthy else "completed-fail"
    )
    assert report["metadata"]["errors"] == []
    assert "Verification report written to:" in captured.out
    assert "Original source restored" not in captured.out


@pytest.mark.parametrize("mode", [[], ["--apply"]], ids=["restore", "retain"])
def test_report_created_by_test_is_never_overwritten(tmp_path, capsys, mode):
    report_path = tmp_path / "raced-report.json"
    preserved = "created by the admitted test"
    repo, source, observed = make_repo(
        tmp_path,
        extra=f"    Path({str(report_path)!r}).write_text({preserved!r}, encoding='utf-8')\n",
    )
    status = cli_main(explicit_args(repo) + mode + ["--output", str(report_path)])
    captured = capsys.readouterr()

    assert status == 1
    assert report_path.read_text(encoding="utf-8") == preserved
    assert observed.read_bytes() != ORIGINAL
    assert source.read_bytes() == (observed.read_bytes() if mode else ORIGINAL)
    assert "Could not write output JSON" in captured.err
    assert "Verification report written" not in captured.out
    assert not list(tmp_path.glob(".autocure-report-*"))


@pytest.mark.parametrize("branch", ["healthy", "unrecognized", "patched"])
def test_report_serialization_failure_is_fatal_and_removes_staging(tmp_path, capsys, monkeypatch, branch):
    assertion = "assert 1 == 2" if branch == "unrecognized" else "assert lookup({'key': 7}, 'key') == 7"
    repo, source, observed = make_repo(tmp_path, assertion)
    report_path = tmp_path / "failed-report.json"

    def fail_dump(*args, **kwargs):
        raise OSError("injected report serialization failure")

    # Only the report serializer is faulted; the real verifier still owns cleanup.
    monkeypatch.setattr(cli, "json", SimpleNamespace(dump=fail_dump))
    args = explicit_args(repo) if branch == "patched" else ["heal", "--repo", str(repo)]
    status = cli_main(args + ["--output", str(report_path)])
    captured = capsys.readouterr()

    assert status == 1
    assert observed.exists()
    assert source.read_bytes() == ORIGINAL
    assert not report_path.exists()
    assert not list(tmp_path.glob(".autocure-report-*"))
    assert "Could not write output JSON" in captured.err
    assert "Verification report written" not in captured.out
    assert ("Original source restored" in captured.out) is (branch == "patched")


def test_explicit_unrecognized_patch_does_not_run_tests(tmp_path, capsys):
    repo, source, observed = make_repo(tmp_path)
    report_path = tmp_path / "no-patch.json"
    args = explicit_args(repo)
    args[args.index("KeyError")] = "UnknownError"
    assert cli_main(args + ["--output", str(report_path)]) == 1
    report = read_report(report_path)
    assert source.read_bytes() == ORIGINAL
    assert not observed.exists()
    assert report["patch"] is None
    assert report["success"] is False
    assert report["metadata"]["final_state"] == "original-unchanged"
    assert report["metadata"]["test_outcome"] == "not-run"
    assert "Original source restored" not in capsys.readouterr().out


def test_cli_help_describes_report_policy_and_version(capsys):
    with pytest.raises(SystemExit) as help_exit:
        cli_main(["heal", "--help"])
    assert help_exit.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "outside --repo" in help_text
    assert "never overwritten" in help_text
    assert "--check overrides --apply" in help_text
    assert "Failed verification always attempts restoration" in help_text
    with pytest.raises(SystemExit) as version_exit:
        cli_main(["--version"])
    assert version_exit.value.code == 0
    assert "AutoCure 2.0.0" in capsys.readouterr().out


@pytest.mark.parametrize('body,outcome', [
    ("def test_skip(): pytest.skip('none')", 'no-tests'),
    ('def test_valid(): assert lookup({1: 2}, 1) == 2', 'completed-pass'),
    ('def test_wrong(): raise KeyError(5)', 'completed-fail'),
    ('def test_invalid(', 'pytest-error'),
    ('', 'no-tests'),
])
def test_apply_requires_matching_failure(tmp_path, body, outcome):
    repo, source, observed = make_repo(tmp_path)
    (repo / 'test_service.py').write_text('import pytest\nfrom service import lookup\n' + body)
    output = tmp_path / 'report.json'
    assert cli_main(explicit_args(repo) + ['--apply', '--output', str(output)]) == 1
    report = read_report(output)
    assert not report['regression_detected'] and not report['rolled_back']
    assert report['metadata']['baseline_outcome'] == outcome
    assert report['metadata']['test_outcome'] == 'not-run'
    assert source.read_bytes() == ORIGINAL


def test_async_failure_executes_and_must_pass_after_repair(tmp_path):
    repo, source, observed = make_repo(tmp_path)
    (repo / 'test_service.py').write_text('''import pytest, asyncio
from service import lookup
@pytest.mark.asyncio
async def test_missing():
    await asyncio.sleep(0)
    assert lookup({}, 'x') is None
''')
    assert cli_main(explicit_args(repo) + ['--apply']) == 0
    assert source.read_bytes() != ORIGINAL


def test_cannot_skip_reproduced_failure_and_keep_patch(tmp_path):
    repo, source, observed = make_repo(tmp_path)
    (repo / 'test_service.py').write_text('''import pytest
from service import lookup
def test_regular(): assert lookup({1: 3}, 1) == 3
def test_missing():
    if lookup({}, 1) is None: pytest.skip('missing')
''')
    assert cli_main(explicit_args(repo) + ['--apply']) == 1
    assert source.read_bytes() == ORIGINAL


def test_discovery_cannot_observe_temporary_candidate(tmp_path, capsys):
    repo, source, observed = make_repo(tmp_path)
    patcher = cli.ASTPatcher(str(repo))
    with patcher.transaction(patcher.generate_patch('service.py', 2, 'KeyError')) as tx:
        tx.apply()
        assert cli_main(['heal', '--repo', str(repo)]) == 1
        assert 'owned' in capsys.readouterr().err and not observed.exists()
    assert source.read_bytes() == ORIGINAL
