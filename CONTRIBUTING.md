# Contributing to AutoCure

Thanks for helping improve AutoCure.

## Development setup

1. Use Python 3.12+ and Node 18+.
2. Create a virtual environment and install `requirements.txt`:
   `python -m pip install -r requirements.txt -c requirements/py312.txt`
3. Install Node test dependencies: `npm ci`
4. Run the verification command: `python scripts/verify.py --suite all`

## Pull request expectations

- Keep changes focused and preserve existing security/hardening contracts.
- Add focused tests for new behavior and run the full verification suite.
- Run `python scripts/verify.py --suite healing` when touching healing code.
- Do not commit real credentials, private keys, or production logs.
- Do not add internal development/status documents under `docs/development/`
  unless explicitly requested by a maintainer.
- Describe security implications (untrusted input, new network calls, model
  provider/tool changes, secrets handling) in the PR description.

## Reporting security issues

See [SECURITY.md](SECURITY.md). Do not open public issues for vulnerabilities.
