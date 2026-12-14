"""Generate one exact, compile-checked Python expression replacement for review."""
from __future__ import annotations

import ast
import difflib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from .transaction import PatchTransaction, SourceSnapshot, TransactionError

logger = logging.getLogger('ast_patcher')


class DefectPattern:
    INDEX_ERROR = 'IndexError'
    KEY_ERROR = 'KeyError'
    ATTRIBUTE_ERROR = 'AttributeError'
    TYPE_ERROR = 'TypeError'
    ZERO_DIVISION = 'ZeroDivisionError'
    SYNTAX_ERROR = 'SyntaxError'  # Recognized for diagnostics only.


@dataclass
class ASTPatch:
    file_path: str
    line_number: int
    defect_type: str
    original_code: str
    patched_code: str
    diff: str
    node_type: str
    explanation: str
    original_line: str = ''
    patched_line: str = ''
    confidence: float = 0.95
    metadata: Dict[str, Any] = field(default_factory=dict)
    snapshot: Optional[SourceSnapshot] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {key: getattr(self, key) for key in (
            'file_path', 'line_number', 'defect_type', 'diff', 'node_type', 'explanation',
            'original_line', 'patched_line', 'confidence', 'metadata',
        )}


def _source_name(relative: Path) -> bool:
    name = relative.name.casefold()
    return (name.endswith('.py') and name not in {'conftest.py', 'test.py', 'tests.py'}
            and not name.startswith('test_') and not name.endswith(('_test.py', '_tests.py'))
            and not any(part.casefold() in {'test', 'tests', '.git', '.venv', 'venv', 'site-packages'}
                        for part in relative.parts[:-1]))


def resolve_source(file_path: str, repo_path: str) -> Optional[Path]:
    """Accept only the supplied repository path, without aliases or basename searches."""
    try:
        root = Path(repo_path).resolve(strict=True)
        path = Path(os.fspath(file_path).replace('\\', '/'))
        if '..' in path.parts or (path.anchor and not path.is_absolute()):
            return None
        target = root / path
        relative = target.relative_to(root)
        if not _source_name(relative) or target.resolve(strict=True) != target:
            return None
        if target.is_file() and target.stat().st_nlink == 1:
            return target
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def _value(stmt: ast.stmt):
    # A fallback of None can't safely participate in arithmetic, a call, or unpacking.
    if isinstance(stmt, ast.Return):
        return stmt.value
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        return stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return stmt.value
    return None


_DIVISION = {ast.Div: '/', ast.FloorDiv: '//', ast.Mod: '%'}


def _replacement(node: ast.expr, kind: str, message: str, membership: bool):
    """Bind operands as call arguments to preserve evaluation order and multiplicity."""
    if kind == DefectPattern.ZERO_DIVISION and isinstance(node, ast.BinOp):
        op = _DIVISION.get(type(node.op))
        if not op or sum(isinstance(n, ast.BinOp) and type(n.op) in _DIVISION for n in ast.walk(node)) != 1:
            return None
        if isinstance(node.right, ast.Constant) and node.right.value != 0:
            return None
        left, right = ast.unparse(node.left), ast.unparse(node.right)
        return (f'(lambda numerator, divisor: numerator {op} divisor if divisor != 0 else 0)({left}, {right})',
                'Use zero when the divisor is zero.')

    if kind == DefectPattern.ATTRIBUTE_ERROR and isinstance(node, ast.Attribute):
        match = re.search(r'''['"]NoneType['"] object has no attribute ['"](\w+)['"]''', message)
        attrs = []
        while isinstance(node, ast.Attribute):
            attrs.append(node.attr)
            node = node.value
        if not match or match[1] not in attrs or not isinstance(node, ast.Name):
            return None
        result = node.id
        for name in reversed(attrs):
            result = f'(lambda obj: obj.{name} if obj is not None else None)({result})'
        return result, 'Return None if any receiver in the attribute chain is None.'

    if not isinstance(node, ast.Subscript) or not isinstance(node.ctx, ast.Load):
        return None
    if isinstance(node.slice, (ast.Slice, ast.Tuple, ast.Starred)):
        return None
    if sum(isinstance(n, ast.Subscript) for n in ast.walk(node)) != 1:
        return None
    obj, key = ast.unparse(node.value), ast.unparse(node.slice)
    if kind == DefectPattern.INDEX_ERROR:
        if isinstance(node.slice, ast.Constant) and not isinstance(node.slice.value, int):
            return None
        return ('(lambda seq, index: seq[index] if -(size := len(seq)) <= index < size else None)'
                f'({obj}, {key})', 'Preserve negative indices and return None for out-of-range reads.')
    if kind == DefectPattern.KEY_ERROR:
        if message and isinstance(node.slice, ast.Constant):
            try:
                reported = ast.literal_eval(message.removeprefix('KeyError:').strip())
            except (ValueError, SyntaxError):
                return None
            if reported != node.slice.value:
                return None
        if membership:
            return (f'(lambda mapping, key: mapping[key] if key in mapping else None)({obj}, {key})',
                    'Check key membership and return None for a missing key.')
        return ast.unparse(ast.Call(ast.Attribute(node.value, 'get', ast.Load()),
                                    [node.slice, ast.Constant(None)], [])), 'Use dict.get for a missing key.'
    if kind == DefectPattern.TYPE_ERROR and re.search(r'''['"]NoneType['"] object is not subscriptable''', message):
        return (f'(lambda obj, key: obj[key] if obj is not None else None)({obj}, {key})',
                'Return None when the indexed object is None.')
    return None


class ASTPatcher:
    def __init__(self, repo_path: str = ''):
        self.repo_path = repo_path or os.getcwd()

    def generate_patch_from_traceback(self, traceback_str: str, repo_path: str = '') -> Optional[ASTPatch]:
        root = repo_path or self.repo_path
        parsed = self.parse_traceback(traceback_str, root)
        return self.generate_patch(*parsed, repo_path=root) if parsed else None

    def generate_patch(self, file_path: str, line_number: int, defect_type: str,
                       error_message: str = '', repo_path: str = '',
                       use_membership_guard: bool = False) -> Optional[ASTPatch]:
        root = repo_path or self.repo_path
        path = resolve_source(file_path, root)
        if path is None or type(line_number) is not int or line_number < 1:
            return None
        try:
            snapshot = SourceSnapshot.capture(str(path))
            source = snapshot.text
            tree = ast.parse(source, filename=str(path))
            compile(tree, str(path), 'exec', dont_inherit=True)
            values = [v for stmt in ast.walk(tree) if isinstance(stmt, ast.stmt)
                      and (v := _value(stmt)) is not None and v.lineno == line_number]
            candidates = [(v, r) for v in values if (r := _replacement(
                v, defect_type, error_message, use_membership_guard)) is not None]
            if len(candidates) != 1:
                return None
            node, (replacement, explanation) = candidates[0]
            # AST columns are UTF-8 byte offsets. Preserve original physical line endings.
            lines = re.findall(r'[^\r\n]*(?:\r\n?|\n|\Z)', source)[:-1]
            start, end = node.lineno - 1, node.end_lineno
            prefix = lines[start].encode()[:node.col_offset].decode()
            suffix = lines[end - 1].encode()[node.end_col_offset:].decode()
            original = ''.join(lines[start:end])
            if '#' in ast.get_source_segment(source, node):
                return None  # Never drop an embedded comment from a multiline expression.
            changed = prefix + replacement + suffix
            updated = lines[:start] + [changed] + lines[end:]
            patched = ''.join(updated)
            compile(patched, str(path), 'exec', dont_inherit=True)
        except (OSError, ValueError, SyntaxError, TransactionError, RecursionError) as exc:
            logger.debug('Cannot generate patch for %s: %s', path, exc)
            return None
        relative = path.relative_to(Path(root).resolve()).as_posix()
        diff = ''.join(difflib.unified_diff(lines, updated, fromfile=f'a/{relative}', tofile=f'b/{relative}'))
        return ASTPatch(relative, line_number, defect_type, source, patched, diff,
                        f'ast.{type(node).__name__}', explanation, original.strip(), changed.strip(),
                        snapshot=snapshot, metadata={'error_message': error_message, 'norm_defect': defect_type})

    def transaction(self, patch: ASTPatch, repo_path: str = '') -> PatchTransaction:
        root = repo_path or self.repo_path
        path = resolve_source(patch.file_path, root)
        if path is None or patch.snapshot is None:
            raise TransactionError('Patch requires an exact source snapshot')
        if patch.original_code != patch.snapshot.text:
            raise TransactionError('Patch source differs from its generation snapshot')
        return PatchTransaction(root, str(path), patch.snapshot, patch.snapshot.encode(patch.patched_code))

    def apply_patch(self, patch: ASTPatch, *, transaction: PatchTransaction) -> bool:
        if transaction.original is not patch.snapshot or transaction.candidate != patch.snapshot.encode(patch.patched_code):
            raise TransactionError('Patch does not belong to this transaction')
        return transaction.apply()

    def rollback_patch(self, patch: ASTPatch, *, transaction: PatchTransaction) -> bool:
        if transaction.original is not patch.snapshot:
            raise TransactionError('Patch does not belong to this transaction')
        return transaction.restore()

    @staticmethod
    def parse_traceback(traceback_str: str, repo_path: str = ''):
        """Pair the final exception only with its innermost Python/pytest frame."""
        frame = result = None
        for raw in (traceback_str or '').splitlines():
            line = raw.strip()
            if line.startswith('Traceback ('):
                frame = result = None
            location = (re.match(r'''File\s+['"](.+?)['"],\s*line\s+(\d+)''', line)
                        or re.match(r'^(.+?\.py):(\d+):(?:\s+in\s+.*)?$', line))
            if location:
                frame = (location[1].replace('\\', '/'), int(location[2]))
                result = None
                continue
            error = re.match(r'^(?:E\s+)?(\w+(?:Error|Exception)):\s*(.*)$', line)
            if error:
                result = (*frame, error[1], error[2]) if frame else None
                frame = None
        if result is None:
            return None
        name, number, kind, message = result
        if repo_path:
            path = resolve_source(name, repo_path)
            if path is None:
                return None
            name = path.relative_to(Path(repo_path).resolve()).as_posix()
        if not _source_name(Path(name)) or '..' in Path(name).parts:
            return None
        return name, number, kind, message
