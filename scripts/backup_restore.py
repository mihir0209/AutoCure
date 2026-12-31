#!/usr/bin/env python3
"""Safe SQLite/data backup and restore utility for AutoCure."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional


MANIFEST_NAME = "manifest.json"
MAX_ARCHIVE_MEMBERS = 10_000
MAX_MEMBER_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    try:
        check = src.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise ValueError(f"SQLite integrity check failed: {source.name}")
        dst = sqlite3.connect(str(destination))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _is_link_like(path: Path) -> bool:
    """Return True for symlinks and Windows directory junctions."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction):
            try:
                return bool(is_junction())
            except OSError:
                return True
    except OSError:
        return True
    return False


def create_backup(data_root: Path, output_zip: Path, *,
                  include_reports: bool = True) -> Dict:
    data_root = Path(data_root).resolve()
    if not data_root.is_dir():
        raise FileNotFoundError(f"Data root does not exist: {data_root}")
    data_dir = data_root / "data"
    db_files = ([path for path in sorted(data_dir.glob("*.db"))
                 if path.is_file() and not _is_link_like(path)]
                if data_dir.is_dir() and not _is_link_like(data_dir) else [])
    if not db_files:
        raise FileNotFoundError(f"No SQLite databases found under {data_dir}")
    output_zip = Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    files_manifest = []
    total_size = 0

    def check_member(source: Path) -> int:
        nonlocal total_size
        size = source.stat().st_size
        if size > MAX_MEMBER_UNCOMPRESSED_BYTES:
            raise ValueError("Backup member exceeds size limit")
        if len(files_manifest) + 2 > MAX_ARCHIVE_MEMBERS:
            raise ValueError("Backup contains too many members")
        if total_size + size > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise ValueError("Backup exceeds uncompressed size limit")
        total_size += size
        return size

    fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_zip.name}.", suffix=".tmp",
        dir=str(output_zip.parent))
    os.close(fd)
    temp_output = Path(temp_name)
    temp_resolved = temp_output.resolve()
    output_resolved = output_zip.resolve()
    excluded_paths = {temp_resolved, output_resolved}
    try:
        temp_output.chmod(0o600)
    except OSError:
        pass
    try:
        with tempfile.TemporaryDirectory(prefix="autocure-backup-") as tmp:
            staging = Path(tmp)
            # Stored (uncompressed) members keep creation and restore size
            # rules compatible even for highly compressible databases.
            with zipfile.ZipFile(temp_output, "w",
                                 compression=zipfile.ZIP_STORED) as archive:
                for db_path in db_files:
                    if not db_path.is_file() or _is_link_like(db_path):
                        continue
                    staged = staging / db_path.name
                    _sqlite_copy(db_path, staged)
                    arcname = f"data/{db_path.name}"
                    size = check_member(staged)
                    archive.write(staged, arcname)
                    files_manifest.append({
                        "path": arcname,
                        "size": size,
                        "sha256": _sha256(staged),
                    })
                token_key = data_dir / "token.key"
                if token_key.is_file() and not _is_link_like(token_key):
                    # Trusted-local encrypted token records need this key file to
                    # decrypt after restore; the archive is credential-bearing.
                    arcname = "data/token.key"
                    size = check_member(token_key)
                    archive.write(token_key, arcname)
                    files_manifest.append({
                        "path": arcname,
                        "size": size,
                        "sha256": _sha256(token_key),
                    })
                if include_reports:
                    reports_dir = data_root / "reports"
                    if reports_dir.is_dir() and not _is_link_like(reports_dir):
                        for dirpath, dirnames, filenames in os.walk(
                                reports_dir, followlinks=False):
                            base = Path(dirpath)
                            dirnames[:] = sorted(
                                name for name in dirnames
                                if not _is_link_like(base / name))
                            for filename in sorted(filenames):
                                report = base / filename
                                if _is_link_like(report) or not report.is_file():
                                    continue
                                try:
                                    if report.resolve() in excluded_paths:
                                        continue
                                except OSError:
                                    continue
                                arcname = (
                                    "reports/"
                                    + report.relative_to(reports_dir).as_posix())
                                size = check_member(report)
                                archive.write(report, arcname)
                                files_manifest.append({
                                    "path": arcname,
                                    "size": size,
                                    "sha256": _sha256(report),
                                })
                manifest = {
                    "format": "autocure-backup-v1",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "files": files_manifest,
                }
                manifest_text = json.dumps(manifest, indent=2)
                manifest_size = len(manifest_text.encode("utf-8"))
                if manifest_size > MAX_MEMBER_UNCOMPRESSED_BYTES:
                    raise ValueError("Backup member exceeds size limit")
                if len(files_manifest) + 1 > MAX_ARCHIVE_MEMBERS:
                    raise ValueError("Backup contains too many members")
                if total_size + manifest_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise ValueError("Backup exceeds uncompressed size limit")
                archive.writestr(MANIFEST_NAME, manifest_text)
        os.replace(temp_output, output_zip)
    except BaseException:
        try:
            if temp_output.exists():
                temp_output.unlink()
        except OSError:
            pass
        raise
    try:
        output_zip.chmod(0o600)
    except OSError:
        pass
    return {
        "status": "ok",
        "output": str(output_zip),
        "files": len(files_manifest),
        "databases": len(db_files),
        "credentials_included": any(
            item["path"] == "data/token.key" for item in files_manifest),
    }


def _validate_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("Unsafe backup path")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or ".." in Path(normalized).parts or ":" in normalized:
        raise ValueError("Unsafe backup path")
    return normalized


def _validate_restore_path(name: str, *, allow_manifest: bool = False,
                           allow_directory: bool = False) -> str:
    normalized = _validate_member_name(name)
    if allow_manifest and normalized == MANIFEST_NAME:
        return normalized
    if allow_directory:
        trimmed = normalized.rstrip("/")
        if not trimmed or any(
                part in ("", ".", "..") for part in trimmed.split("/")):
            raise ValueError("Unsafe backup path")
        if trimmed not in ("data", "reports") and not trimmed.startswith(
                ("data/", "reports/")):
            raise ValueError("Unsafe backup path")
        return normalized
    if normalized.endswith("/") or any(
            part in ("", ".", "..") for part in normalized.split("/")):
        raise ValueError("Unsafe backup path")
    if not normalized.startswith(("data/", "reports/")):
        raise ValueError("Unsafe backup path")
    return normalized


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    _validate_restore_path(
        info.filename, allow_manifest=True, allow_directory=info.is_dir())
    mode = (info.external_attr >> 16) & 0xFFFF
    if stat.S_ISLNK(mode):
        raise ValueError("Symlink entries are not allowed in backups")
    if info.file_size > MAX_MEMBER_UNCOMPRESSED_BYTES:
        raise ValueError("Backup member exceeds size limit")
    if info.compress_size <= 0 and info.file_size > 0:
        raise ValueError("Invalid compressed backup member")
    if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
        raise ValueError("Backup member exceeds compression ratio limit")


def _undo_restore_record(record: dict) -> None:
    target = record["target"]
    try:
        if record.get("installed") and target.exists():
            target.unlink()
        backup = record.get("backup")
        if backup is not None and backup.exists():
            os.replace(backup, target)
            record["backup"] = None
        for sidecar, sidecar_backup in record.get("sidecars", []):
            try:
                if sidecar.exists():
                    sidecar.unlink()
                if sidecar_backup.exists():
                    os.replace(sidecar_backup, sidecar)
            except OSError:
                pass
        record["sidecars"] = []
        record["installed"] = False
    except OSError:
        pass


def _restore_targets(data_root: Path, staged_files: List[tuple], *,
                     force: bool) -> List[str]:
    """Install staged files with per-file atomic replacement and rollback."""
    prepared: List[tuple] = []
    replaced: List[dict] = []
    restored: List[str] = []
    try:
        for arcname, staged in staged_files:
            target = (data_root / arcname).resolve()
            if data_root not in target.parents:
                raise ValueError("Unsafe restore target")
            if target.exists() and not force:
                raise FileExistsError(f"Target already exists: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_target = target.parent / f".autocure-restore-{uuid.uuid4().hex}.tmp"
            shutil.copy2(staged, temp_target)
            prepared.append((arcname, temp_target, target))
        for arcname, temp_target, target in prepared:
            record = {
                "target": target,
                "backup": None,
                "sidecars": [],
                "installed": False,
            }
            try:
                if target.exists():
                    backup = target.parent / f".autocure-restore-{uuid.uuid4().hex}.bak"
                    os.replace(target, backup)
                    record["backup"] = backup
                if arcname.startswith("data/") and arcname.endswith(".db"):
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(target) + suffix)
                        if sidecar.exists():
                            sidecar_backup = sidecar.parent / (
                                f".autocure-restore-{uuid.uuid4().hex}.bak")
                            os.replace(sidecar, sidecar_backup)
                            record["sidecars"].append((sidecar, sidecar_backup))
                os.replace(temp_target, target)
                record["installed"] = True
                if arcname == "data/token.key":
                    try:
                        target.chmod(0o600)
                    except OSError:
                        pass
            except Exception:
                _undo_restore_record(record)
                raise
            replaced.append(record)
            restored.append(arcname)
        for record in replaced:
            if record["backup"] is not None:
                try:
                    record["backup"].unlink()
                except OSError:
                    pass
            for _sidecar, sidecar_backup in record["sidecars"]:
                try:
                    sidecar_backup.unlink()
                except OSError:
                    pass
            record["backup"] = None
            record["sidecars"] = []
        return restored
    except Exception:
        for record in reversed(replaced):
            _undo_restore_record(record)
        raise
    finally:
        for _arcname, temp_target, _target in prepared:
            try:
                if temp_target.exists():
                    temp_target.unlink()
            except OSError:
                pass


def restore_backup(backup_zip: Path, data_root: Path, *, force: bool = False) -> Dict:
    backup_zip = Path(backup_zip)
    data_root = Path(data_root).resolve()
    if not backup_zip.is_file():
        raise FileNotFoundError(f"Backup not found: {backup_zip}")
    with zipfile.ZipFile(backup_zip, "r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS:
            raise ValueError("Backup contains too many members")
        names = []
        total_declared = 0
        for info in infos:
            _validate_zip_member(info)
            total_declared += max(0, int(info.file_size))
            if total_declared > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise ValueError("Backup exceeds uncompressed size limit")
            names.append(info.filename.replace("\\", "/"))
        folded = [name.casefold() for name in names]
        if len(folded) != len(set(folded)):
            raise ValueError("Duplicate entries in backup")
        if MANIFEST_NAME not in names:
            raise ValueError("Backup manifest missing")
        manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format") != "autocure-backup-v1":
            raise ValueError("Unsupported backup format")
        manifest_files = manifest.get("files", [])
        if not isinstance(manifest_files, list):
            raise ValueError("Invalid backup manifest")
        expected: Dict[str, dict] = {}
        seen_targets = set()
        for item in manifest_files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise ValueError("Invalid backup manifest entry")
            path = _validate_restore_path(item["path"])
            target_path = (data_root / path).resolve()
            target_key = str(target_path).casefold()
            if target_key in seen_targets:
                raise ValueError(f"Duplicate restore target: {path}")
            seen_targets.add(target_key)
            if path in expected:
                raise ValueError(f"Duplicate manifest entry: {path}")
            checksum = item.get("sha256")
            if not isinstance(checksum, str) or not _SHA256_RE.fullmatch(checksum):
                raise ValueError(f"Invalid checksum for {path}")
            size = item.get("size")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ValueError(f"Invalid size for {path}")
            if size > MAX_MEMBER_UNCOMPRESSED_BYTES:
                raise ValueError(f"Backup member exceeds size limit: {path}")
            expected[path] = item
        data_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="autocure-restore-") as tmp:
            staging = Path(tmp)
            staged_files: List[tuple] = []
            total_written = 0
            for info in infos:
                if info.is_dir() or info.filename.replace("\\", "/") == MANIFEST_NAME:
                    continue
                arcname = info.filename.replace("\\", "/")
                if arcname not in expected:
                    raise ValueError(f"Unexpected file in backup: {arcname}")
                dest = staging / arcname
                dest.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info, "r") as src, dest.open("wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        total_written += len(chunk)
                        if written > MAX_MEMBER_UNCOMPRESSED_BYTES:
                            raise ValueError("Backup member exceeds size limit")
                        if total_written > MAX_TOTAL_UNCOMPRESSED_BYTES:
                            raise ValueError("Backup exceeds uncompressed size limit")
                        dst.write(chunk)
                if written != expected[arcname]["size"]:
                    raise ValueError(f"Size mismatch for {arcname}")
                checksum = _sha256(dest)
                if checksum != expected[arcname].get("sha256"):
                    raise ValueError(f"Checksum mismatch for {arcname}")
                if arcname.startswith("data/") and arcname.endswith(".db"):
                    conn = sqlite3.connect(str(dest))
                    try:
                        check = conn.execute("PRAGMA integrity_check").fetchone()
                    finally:
                        conn.close()
                    if not check or check[0] != "ok":
                        raise ValueError(f"Invalid SQLite backup: {arcname}")
                staged_files.append((arcname, dest))
            missing = sorted(set(expected) - {name for name, _ in staged_files})
            if missing:
                raise ValueError(f"Backup missing manifest file: {missing[0]}")
            restored = _restore_targets(data_root, staged_files, force=force)
    return {
        "status": "ok",
        "restored": restored,
        "data_root": str(data_root),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--data-root", required=True)
    backup.add_argument("--output", "-o", required=True)
    backup.add_argument("--skip-reports", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("--input", "-i", required=True)
    restore.add_argument("--data-root", required=True)
    restore.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "backup":
        result = create_backup(Path(args.data_root), Path(args.output),
                               include_reports=not args.skip_reports)
    else:
        result = restore_backup(Path(args.input), Path(args.data_root),
                                force=args.force)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
