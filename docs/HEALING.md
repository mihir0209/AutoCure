# Local healing contract

The supported Python entry points are `autocure.py heal`, `healing.ASTPatcher`, and `healing.RegressionVerifier`. `healing.CascadingASTPatcher` generates signature previews and lists possible callers. A successful preview means a diff was produced. It leaves every file alone, including subsequent edits when the preview is discarded.

## Choosing a candidate

Use an exact path in the checkout and a one-based source line. Tracebacks must identify the innermost failing frame. The patcher requires a regular, single-link UTF-8 Python file, optionally with a BOM. It refuses tests, missing or ambiguous locations, malformed syntax, writes through a subscript, and unsupported expressions. It replaces a direct return value or a value assigned to a single name.

| Reported exception | Supported candidate | Fallback to review |
| --- | --- | --- |
| `IndexError` | Single index read with a bounds check, including negative indices | `None` |
| `KeyError` | Single key read using `get` or a membership guard | `None` |
| `AttributeError` | Attribute chain with a matching `NoneType` diagnostic | `None` |
| `TypeError` | Subscript on `None` with the corresponding diagnostic | `None` |
| `ZeroDivisionError` | One division, floor division or remainder operation | `0` |

Review the fallback against the application's requirements. For example, returning zero for a missing price can change a total. Tests can establish only the behavior they exercise.

## Verification and recovery

Run the CLI with the interpreter that has the target project's dependencies. Use a disposable checkout when its tests may write files. The transaction owns one source file and the verification process tree. Other files written by project tests remain the project's responsibility.

```sh
python autocure.py heal --repo ../project --file src/catalog.py --line 12 --error IndexError --check
python autocure.py heal --repo ../project --traceback ../failure.txt --apply --output ../verification.json
```

The default and `--check` restore the original bytes after testing. `--check` takes precedence over `--apply`. Only `--apply` can retain a candidate. Default pytest retention requires an executed test to reproduce the exception at that file and line, followed by the same executed tests passing. An empty or skipped-only suite, infrastructure failure, timeout, unrelated failure, or changed test set cannot authorize retention. An explicit custom command supplied to the Python verifier defines success by exit status. The Python retention option is keyword-only, `retain_on_success=True`.

Use a new report path outside the project. Inspect `metadata.final_state`, `metadata.test_outcome`, and any `metadata.errors` in the JSON. If a recovery path is reported, stop concurrent work, inspect the saved manifest and original bytes against the current file, and reconcile any independent edits before clearing the recovery directory. An unresolved snapshot blocks another transaction. Workspace exclusion is cooperative. It does not isolate untrusted tests from the host.

## Retained standalone modules

The following experiments remain importable by explicit module path under `src/healing/`. Each has its own test module. They are excluded from `healing.__all__`, CLI candidate selection, and server proposal generation. Their individual tests do not establish transaction support or production readiness.

| Group | Modules |
| --- | --- |
| Runtime and resource handling | `async_deadlock_sanitizer`, `exception_boundary_synthesizer`, `executor_session_sanitizer`, `import_cycle_synthesizer`, `invariant_guard_synthesizer`, `null_safety_synthesizer`, `reentrancy_dos_healer`, `resource_leak_synthesizer`, `stream_memory_sanitizer` |
| Parsing and data handling | `command_injection_sanitizer`, `deserialization_rce_healer`, `deserialization_sanitizer`, `dict_pollution_sanitizer`, `format_string_healer`, `ldap_injection_healer`, `nosql_injection_sanitizer`, `redos_synthesizer`, `shell_injection_healer`, `sql_injection_synthesizer`, `xxe_sanitizer` |
| Files and requests | `open_redirect_healer`, `path_traversal_healer`, `path_traversal_sanitizer`, `ssrf_jail_healer`, `ssrf_sanitizer`, `tempfile_symlink_healer`, `tempfile_toctou_sanitizer` |
| Other experiments | `crypto_sanitizer`, `insecure_random_sanitizer`, `jwt_confusion_sanitizer`, `secrets_sanitizer`, `timing_attack_sanitizer` |
