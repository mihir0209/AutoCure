# H3 encrypted repository-token storage and key management

Status: revised for independent spec review. Baseline: H2b commit
`c3778e9090ca1059db4aff4002509709b604cb24` (tree
`c76b0593b7294c44addfe937e4b84c39a70ac8de`) on `hardening/phase-1-auth`.
Trusted-local quickstart/integration behavior must remain compatible.

## Scope and non-goals

H3 replaces reversible Base64 token storage with authenticated encryption at
rest for repository/access tokens in both SQLite (`TokenStore`) and PostgreSQL
(`PgTokenStore`), adds explicit key management/rotation, migrates legacy rows
on read, and requires an explicit key in production. It does not add request
bounds/rate limits/webhooks (H4) or distributed sessions/sockets (H5), and it
does not change authenticated routes/ownership apart from transparently
decrypting tokens.

Threat model: active table rows, DB-only dumps/copies and read-only DB access
must not reveal tokens without the key. A full app/data-root backup that
includes trusted-local `data/token.key` contains both ciphertext and key and
must be protected as credentials; the key is separated from DB-only backups.
Legacy Base64 migration rewrites active rows in place; old bytes can remain in
SQLite WAL/free pages or PostgreSQL dead tuples until checkpoint/VACUUM/maintenance
are documented as residual disk hygiene (threat model applies to active encrypted
rows after maintenance). Legacy Base64 is recognized only for migration and
never used for new writes.

## 1. Pure token crypto module

Create `src/token_crypto.py` using stdlib + `cryptography.fernet`
(`Fernet`, `MultiFernet`); no config, logger, database, FastAPI or app imports.

- `TOKEN_CIPHER_PREFIX = "enc:v1:"`
- `class TokenCryptoError(RuntimeError)` with generic messages that never
  include a token, key, stored ciphertext or key-file contents.
- `validate_fernet_key(value) -> str`: require `str`; strip outer whitespace
  only; reject whitespace-only; decode URL-safe base64 (`urlsafe_b64decode`)
  and require exactly 32 bytes and Fernet acceptance; invalid raises
  `TokenCryptoError("Invalid token encryption key")` without echoing input.
  Return stripped key. A configured raw key that is non-empty but whitespace
  only is invalid (never treated as absent).
- `class TokenCipher`:
  - `__init__(primary_key: str, previous_keys: Iterable[str] = ())`: validate
    primary and all previous keys; dedupe keys preserving first-seen order
    (primary first, then previous; duplicates ignored); build `Fernet(primary)`
    and `MultiFernet([unique primary, *unique previous])`.
  - `encrypt(token: str) -> str`: `""`/None -> `""`; require `str`; return
    `enc:v1:` + primary Fernet ciphertext ASCII (UTF-8 token). Random IV means
    equal tokens produce different ciphertext. Encryption failure raises
    generic `TokenCryptoError("Token encryption failed")`.
  - `is_encrypted(value) -> bool`: non-empty `str` starting with prefix.
  - `decrypt(value: str) -> str`: empty -> ""; non-encrypted prefix raises
    `TokenCryptoError("Unsupported token format")`; MultiFernet decrypts with
    primary/previous keys and UTF-8 decodes; any failure (tamper/wrong key/
    malformed) raises `TokenCryptoError("Token decryption failed")` without
    ciphertext/value.
- `load_or_create_key_file(path: Path) -> str`:
  - existing file: read UTF-8, strip, validate; apply best-effort
    `os.chmod(path, 0o600)` (ignore unsupported platform errors); return key.
    Malformed/unreadable/empty existing content raises generic
    `TokenCryptoError("Token encryption key file is invalid")` without
    contents.
  - missing: create parent dirs; generate `Fernet.generate_key().decode()`;
    write a complete same-directory exclusive temp file (`tempfile.mkstemp` or
    `os.open` O_CREAT|O_EXCL out of band; mode `0o600`), write key + newline,
    `fsync`, close. Publish atomically without clobbering an existing winner:
    try `os.link(temp, path)` then unlink temp; on `FileExistsError` discard
    temp and re-read/validate the complete winner. If hard links are
    unsupported by the filesystem/platform, fall back to `os.open(path,
    O_WRONLY|O_CREAT|O_EXCL, 0o600)`, write/fsync/close the full key, and
    on any failure close and unlink the partial final/temp file before raising
    generic `TokenCryptoError("Token encryption key file is invalid")`.
    Concurrent readers that see Empty/partial fallback files retry reading a
    bounded number of times before raising invalid. Best-effort `fsync` parent
    directory after publish. Never log key contents.
- `resolve_cipher(profile, token_key, token_key_previous, key_file_path) ->
  TokenCipher`:
  - trim `profile`; accept only `production` or `trusted-local`, otherwise
    raise `ValueError("Invalid token profile")`.
  - `token_key` non-empty raw string (including whitespace-only) must validate
    via `validate_fernet_key`; if provided, ignore key file.
  - if `token_key` is None/"" and profile == production: raise
    `TokenCryptoError("AUTOCURE_TOKEN_KEY is required in production")`.
  - `token_key_previous`: if raw is not None/non-empty, split commas/strip;
    whitespace-only raw or empty segments are ignored only when at least one
    non-empty segment exists; if raw is non-empty but has no non-empty segment
    raise invalid key error; validate every previous key **before** loading or
    creating a key file. Previous keys without primary follow profile rule.
  - if `token_key` empty trusted-local: `load_or_create_key_file(key_file_path)`
    only after previous-key validation; return `TokenCipher(primary, previous)`.
  - Callers invoke resolve lazily only when encryption/decryption/legacy
    migration actually needs a cipher.

## 2. Configuration and key management

In `src/config.py`:

- `SystemConfig` adds secret fields `token_key: str = Field(default="",
  repr=False)` and `token_key_previous: str = Field(default="", repr=False)`
  so default `repr()`/`str()` and validation errors never include key values.
- `load_config` reads raw `os.getenv("AUTOCURE_TOKEN_KEY")` and
  `os.getenv("AUTOCURE_TOKEN_KEY_PREVIOUS")`. Determine absent only when raw is
  None or exact `""`; whitespace-only raw is configured-but-invalid. If
  primary absent and `profile.strip() == "production"`: raise
  `ValueError("AUTOCURE_TOKEN_KEY is required in production")`. Validate primary
  and each previous key when configured; catch `TokenCryptoError` and raise
  `ValueError("Invalid token encryption key") from None` (never chain key/
  ciphertext). Trusted-local absent key allowed. Store trimmed primary and
  normalized comma-separated previous keys (trimmed, deduped/empty dropped) in
  config fields. Config guard runs before logger/auth/DB/files imports; no key
  file is created by config load.
- `.env.example` appends exactly:

```sh
# H3 token encryption (generate once and keep secret; production requires it)
# AUTOCURE_TOKEN_KEY=
# AUTOCURE_TOKEN_KEY_PREVIOUS=
```

`tests/test_container_config.py` asserts these commented lines and no
uncommented assignment.
- Add `!src/token_crypto.py` to `.dockerignore` exact runtime allowlist.
- Add explicit `cryptography>=43.0.0` to `requirements.txt` (already installed
  transitively via python-jose[cryptography]); add `cryptography` to base
  required modules in `integration/worker.py` and `quickstart.py`
  prerequisite `modules` list so missing crypto yields a controlled prerequisite
  failure rather than traceback. Healing lane remains cryptography-free (its
  six files do not import config/token_crypto).
- Extend case-insensitive env scrub for `AUTOCURE_TOKEN_KEY` and
  `AUTOCURE_TOKEN_KEY_PREVIOUS` in `tests/conftest.py`,
  `tests/test_runtime_profile.py`, `tests/test_access_control.py`,
  `tests/test_launchers.py`, `integration/worker.py`, `scripts/verify.py`, and
  update `tests/test_verification_runner.py` and
  `tests/test_integration_runner.py` contamination tests to inject/remove
  mixed-case token-key sentinel values. Production startup test helpers pass a
  fixed valid test Fernet key explicitly.

## 3. SQLite and PostgreSQL token stores

- `TokenStore.__init__(self, db_path: Path = DB_PATH, *, profile: Optional[str]
  = None, cipher: Optional[TokenCipher] = None)`:
  - resolve profile from explicit arg else
    `getattr(get_config(), "profile", "trusted-local")`; require isinstance
    `str`, strip, validate in `("production", "trusted-local")`; invalid raises
    `ValueError("Invalid token profile")` **before** any directory/schema/key
    side effect. Store `self.profile` and optional cipher.
  - resolve cipher lazily via helper using `getattr` defaults for
    `token_key`/`token_key_previous` and `resolve_cipher(profile, ...,
    self.db_path.parent / "token.key")` unless `cipher` passed. Do not resolve
    cipher or create a key file in `__init__`/schema init, for `count()`, for
    absent rows, or when a stored/requested token is `None`/`""`. Production
    direct construction without key raises generic
    `TokenCryptoError("AUTOCURE_TOKEN_KEY is required in production")` only
    when a non-empty token needs cipher (config guard normally prevents startup).
- `PgTokenStore.__init__(self, *, profile: Optional[str] = None,
  cipher: Optional[TokenCipher] = None)`: same profile validation before
  `_ensure_schema`/connection; use `getattr` defaults for profile/token_key/
  token_key_previous/logs_path so `tests/test_pg_connections.py` SimpleNamespace
  config works with no key resolution during init/count; lazy cipher; key file
  path `Path(getattr(get_config(), "logs_path", "logs")).parent / "data" /
  "token.key"`. Keep literal connection dict copying/child-process behavior.
- New writes: both stores encrypt non-empty `repo_token` via cipher before SQL
  (`enc:v1:...`); empty/None token saved as `""` without resolving cipher. SQLite
  upsert and PostgreSQL insert/update use encrypted value; no plaintext/Base64
  tokens in DB, logs or errors.
- Reads/migration (both stores; PG includes `get_registrations_by_owner`):
  - SQLite `_row_to_dict(row, conn)` runs inside the active connection scope
    of `get_registration`, `get_all_registrations`, `get_registrations_by_owner`;
    decodes empty -> "", encrypted -> cipher.decrypt, legacy non-encrypted ->
    legacy Base64 decode (invalid Base64 returns raw legacy value as before),
    then executes `UPDATE registrations SET repo_token=? WHERE user_id=?` with
    encrypted value and commits **before** returning decoded row. Any
    cipher/update/commit failure closes and raises (never returns plaintext/
    ciphertext); `get_all_registrations`/by-owner fail the whole call.
  - PostgreSQL move `get_registration` decode/migration inside its open
    cursor/connection context; add `_row_to_dict(row, cursor)`/migration helper
    used by `get_registration`, `get_all_registrations` and
    `get_registrations_by_owner`; legacy row issues `UPDATE token_registrations
    SET repo_token=%s WHERE user_id=%s` on the same cursor (autocommit true, no
    commit call); cipher/SQL failure raises without returning token; whole-call
    failure for all/owner lists. Fake PG tests cover all three methods plus
    `count()` not resolving cipher/key.
  - Empty value -> "" no cipher/key file. Malformed encrypted/tampered/wrong-key
    -> raise `TokenCryptoError` fail closed, never fallback to ciphertext/legacy.
  - Legacy Base64 module helpers may remain private for migration only; all
    normal writes use cipher. Remove stale Base64-obfuscation docstrings and
    document encryption-at-rest.
- Failure/startup semantics: `main._load_registrations()`/lifespan startup is
  unguarded and fail-closed. Any corrupt/wrong-key token causes
  `get_all_registrations()` to raise, startup fails before the app serves, and
  auth/report DB files remain intact but app HTTP data is unavailable until the
  matching key, a pre-H3 backup, or cleaned/restored registration rows are
  provided. Tests cover wrong-key/corrupt startup failure with no secret leaked.
- Integration compatibility: `integration/worker.py` `isolated_environment`
  scrubs inherited token keys case-insensitively then sets a fixed valid
  test-only `AUTOCURE_TOKEN_KEY` (and clears previous) in its isolated child
  environment so legacy migration rows, stores and spawned server processes
  across integration `legacy`/`app` data roots share one key. This fixed key is
  test-only, documented as non-production, and worker scrub probes assert
  inherited sentinels are removed and the fixed key equals expected value.
- Backups/restores: rolling back H3 code to H2b leaves `enc:v1:` rows that H2b
  Base64 decode cannot understand; docs require restoring a pre-H3 backup or
  keeping H3 code with key. Full trusted-local app/data backups include
  `data/token.key` and must be protected as credentials; DB-only backups do not
  include the key. Keep production key out of source/logs/backups whenever
  possible; restoring a backup without key leaves auth/report files intact but
  token-dependent startup fails closed until key/backup/cleaned rows are
  restored. Document residual legacy bytes and maintenance (`VACUUM`/checkpoint
  SQLite, `VACUUM FULL`/secure delete PostgreSQL where applicable) offline.

## 4. Documentation

- `README.md`: remove stale reversible-token/H3-deferred claims; token
  encryption at rest H3, production `AUTOCURE_TOKEN_KEY` requirement/generation
  command, trusted-local automatic `data/token.key`, key backup/rotation
  summary; remaining limits H4 bounds/rate/webhook and H5 distributed.
- `docs/ARCHITECTURE.md`: H3 module/format/random IV/legacy migration/key
  rotation/stores/key-file path/permissions/production requirement/fail-closed
  startup/KEY separation; remove stale "reversibly encoded"/H3-deferred text.
- `docs/OPERATIONS.md`: fix top/current-limits stale reversible/H3-deferred
  lines; key generation (Fernet base64 32-byte), production env key, rotation
  with `AUTOCURE_TOKEN_KEY_PREVIOUS` and re-save/re-register workflow,
  backup/restore/rollback warnings naming `data/token.key` co-located backups
  and DB-only separation, legacy residual maintenance, corrupt/wrong-key
  startup failure recovery, trusted-local key file permissions, never
  log/commit keys.
- `docs/development/PRODUCTION_HARDENING.md`: H2b committed local `c3778e9`;
  H3 status; remove stale H3 deferred wording.

## 5. Tests and acceptance

Create `tests/test_token_encryption.py`:

- pure: validate good/bad/non-string/whitespace-only keys no echo; TokenCipher
  encrypt prefix, randomized ciphertext, empty token, decrypt round-trip,
  tamper/wrong key/malformed errors generic, non-encrypted decrypt error, key
  rotation primary/previous multi-key decrypt+new primary encrypt, duplicate
  previous/primary dedupe preserving order; `resolve_cipher` invalid profile,
  production missing/invalid/valid, trusted-local env vs generated key file,
  previous-key invalid validated before key-file creation; lazy no file until
  invoked; `load_or_create_key_file` create/read/reuse/invalid contents/mode
  best-effort, concurrent/interleaved creation (winner read), failed write/fsync
  cleanup leaves no partial final/temp file (monkeypatch failure).
- config: production missing/whitespace/invalid primary/previous fails load
  generic ValueError; valid keys parsed/normalized/deduped; trusted-local
  missing allowed; `repr`/`str` SystemConfig omit both keys; startup subprocess
  production missing/invalid key fails `AutoCure configuration error:` exit 1
  no data root/files/no secret; quickstart `--check` production missing/invalid
  key exit 1 `Cannot load configuration:` no traceback/secret/files.
- SQLite store: save token raw DB row starts `enc:v1:` and contains no
  plaintext/Base64; empty token save creates no key file; get/get_all/by_owner
  decrypt; legacy Base64 row decodes and migrates raw DB to `enc:v1:` after
  update/commit before return; all reads after migration decrypt; corrupt/
  tampered/wrong key raises TokenCryptoError; wrong-key new store cannot
  decrypt and startup-like get_all fails closed; rotation previous key reads +
  legacy migration; invalid profile raises before directory/file creation;
  lazy key file absent until non-empty token write/read needing cipher; key
  file persisted across store instances; direct explicit `cipher=` works;
  migration update failure raises and does not return plaintext.
- PostgreSQL store parity with fake connection/cursor (no real PG): literal
  connection params remain; schema unchanged; save passes encrypted token params
  and not plaintext; get/get_all/get_registrations_by_owner decrypt encrypted
  rows, legacy rows decode and issue encryption UPDATE on same cursor, tamper/
  wrong key/update failure raises; count() and empty rows do not resolve cipher
  or create key file; invalid profile before schema; SimpleNamespace config
  minimal attributes works (test_pg_connections compatibility); lazy key path.
- env scrub: conftest/verify/worker/launchers/integration-runner contamination
  probes strip mixed-case token key sentinels, worker sets fixed test key;
  test_verification_runner/test_integration_runner assertions updated.
- docs/container assertions for `.env.example` lines and `.dockerignore` entry;
  stale doc claims removed assertions.
- existing acceptance suite (including updated production env keys in
  test_runtime_profile/test_access_control) and full/healing/integration.

```sh
git add <H3 allowlisted files>
python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
  tests/test_token_encryption.py tests/test_access_control.py \
  tests/test_runtime_profile.py tests/test_auth_hardening.py \
  tests/test_dashboard_api.py tests/test_server_lifecycle.py \
  tests/test_launchers.py tests/test_container_config.py \
  tests/test_verification_runner.py tests/test_pg_connections.py \
  tests/test_integration_runner.py tests/test_operations_drill.py
python scripts/verify.py --suite all
python scripts/verify.py --suite healing
python scripts/verify_integration.py all --pg-bin <PG_BIN> \
  --redis-server <REDIS_SERVER> --browser-path <PLAYWRIGHT_BROWSERS_PATH>
```

Fresh independent spec review READY before implementation; fresh independent
implementation review READY before local commit; no push.

## Allowed files

New: `docs/development/H3_TOKEN_ENCRYPTION.md`, `src/token_crypto.py`,
`tests/test_token_encryption.py`.

Modified: `.dockerignore`, `.env.example`, `requirements.txt`, `src/config.py`,
`src/database/token_store.py`, `src/database/pg_token_store.py`, `quickstart.py`,
`README.md`, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
`docs/development/PRODUCTION_HARDENING.md`, `tests/conftest.py`,
`tests/test_runtime_profile.py`, `tests/test_access_control.py`,
`tests/test_launchers.py`, `tests/test_verification_runner.py`,
`tests/test_integration_runner.py`, `tests/test_container_config.py`,
`integration/worker.py`, `scripts/verify.py`.
