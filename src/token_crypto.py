"""Authenticated token encryption and key-file management (H3)."""

from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path
from typing import Iterable, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

TOKEN_CIPHER_PREFIX = "enc:v1:"
PROFILES = ("production", "trusted-local")


class TokenCryptoError(RuntimeError):
    """Generic token encryption/key error without secret values."""


def validate_fernet_key(value) -> str:
    if not isinstance(value, str):
        raise TokenCryptoError("Invalid token encryption key")
    stripped = value.strip()
    if not stripped:
        raise TokenCryptoError("Invalid token encryption key")
    try:
        raw = base64.urlsafe_b64decode(stripped.encode("ascii"))
        if len(raw) != 32:
            raise ValueError
        Fernet(stripped.encode("ascii"))
    except Exception:
        raise TokenCryptoError("Invalid token encryption key") from None
    return stripped


class TokenCipher:
    def __init__(self, primary_key: str, previous_keys: Iterable[str] = ()):
        primary = validate_fernet_key(primary_key)
        unique = [primary]
        for key in previous_keys or ():
            normalized = validate_fernet_key(key)
            if normalized not in unique:
                unique.append(normalized)
        self._primary = Fernet(unique[0].encode("ascii"))
        self._multi = MultiFernet([Fernet(key.encode("ascii")) for key in unique])

    @staticmethod
    def is_encrypted(value) -> bool:
        return isinstance(value, str) and value.startswith(TOKEN_CIPHER_PREFIX)

    def encrypt(self, token: Optional[str]) -> str:
        if token is None or token == "":
            return ""
        if not isinstance(token, str):
            raise TokenCryptoError("Token encryption failed")
        try:
            encrypted = self._primary.encrypt(token.encode("utf-8")).decode("ascii")
        except Exception:
            raise TokenCryptoError("Token encryption failed") from None
        return TOKEN_CIPHER_PREFIX + encrypted

    def decrypt(self, value: str) -> str:
        if value is None or value == "":
            return ""
        if not self.is_encrypted(value):
            raise TokenCryptoError("Unsupported token format")
        try:
            raw = self._multi.decrypt(value[len(TOKEN_CIPHER_PREFIX):].encode("ascii"))
            return raw.decode("utf-8")
        except Exception:
            raise TokenCryptoError("Token decryption failed") from None


def _fsync_dir_best_effort(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _chmod_best_effort(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_key_file(path: Path, *, retries: int = 3) -> str:
    last_error = False
    for attempt in range(retries + 1):
        try:
            raw = path.read_text(encoding="utf-8")
            key = validate_fernet_key(raw)
            _chmod_best_effort(path)
            return key
        except FileNotFoundError:
            last_error = True
        except (OSError, UnicodeError):
            last_error = True
        except TokenCryptoError:
            last_error = True
        if attempt < retries:
            continue
    raise TokenCryptoError("Token encryption key file is invalid") from None


def load_or_create_key_file(path: Path) -> str:
    path = Path(path)
    if path.exists():
        return _read_key_file(path)
    key = Fernet.generate_key().decode("ascii")
    temp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".token.key.", dir=str(path.parent))
        _chmod_best_effort(Path(temp_name))
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(key + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, str(path))
            _chmod_best_effort(path)
            _fsync_dir_best_effort(path.parent)
            return key
        except FileExistsError:
            return _read_key_file(path)
        except OSError:
            # Fallback for filesystems/platforms without hard links.
            try:
                final_fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return _read_key_file(path)
            try:
                with os.fdopen(final_fd, "w", encoding="ascii") as out:
                    out.write(key + "\n")
                    out.flush()
                    os.fsync(out.fileno())
                _chmod_best_effort(path)
                _fsync_dir_best_effort(path.parent)
                return key
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
    except TokenCryptoError:
        raise
    except Exception:
        raise TokenCryptoError("Token encryption key file is invalid") from None
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def resolve_cipher(profile, token_key, token_key_previous, key_file_path) -> TokenCipher:
    if not isinstance(profile, str) or profile.strip() not in PROFILES:
        raise ValueError("Invalid token profile")
    profile = profile.strip()
    if token_key is not None and not isinstance(token_key, str):
        raise TokenCryptoError("Invalid token encryption key")
    primary = None
    if token_key is not None and token_key != "":
        primary = validate_fernet_key(token_key)
    if primary is None and profile == "production":
        raise TokenCryptoError("AUTOCURE_TOKEN_KEY is required in production")
    previous = []
    if token_key_previous is not None and token_key_previous != "":
        if not isinstance(token_key_previous, str):
            raise TokenCryptoError("Invalid token encryption key")
        previous = [part.strip() for part in token_key_previous.split(",") if part.strip()]
        if not previous:
            raise TokenCryptoError("Invalid token encryption key")
        normalized_previous = []
        for part in previous:
            value = validate_fernet_key(part)
            if value not in normalized_previous:
                normalized_previous.append(value)
        previous = normalized_previous
    if primary is None:
        primary = load_or_create_key_file(Path(key_file_path))
    return TokenCipher(primary, previous)
