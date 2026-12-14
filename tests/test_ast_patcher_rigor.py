"""Exercise generated candidates and reject ambiguous or unsupported requests."""
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from healing.ast_patcher import ASTPatcher


@pytest.mark.parametrize('source,kind,message', [
    ('def f(x)\n    return x[0]', 'SyntaxError', "expected ':'"),
    ('def f():\n    if x = 1: pass', 'SyntaxError', 'invalid syntax'),
    ('def f():\n    return [1, 2', 'SyntaxError', 'unclosed'),
    ('def f():\n    return "text', 'SyntaxError', 'unterminated'),
    ('def f():\n    return d[k]', 'RuntimeError', 'out of range'),
    ('def f():\n    return x.profile', 'AttributeError', "'User' object has no attribute 'profile'"),
    ('def f():\n    return x.profile', 'AttributeError', "'NoneType' object has no attribute 'id'"),
    ('def f():\n    return x[0]', 'TypeError', "'NoneType' object is not iterable"),
    ('def f():\n    return 1 / 2', 'ZeroDivisionError', ''),
    ('def f():\n    return a / b / c', 'ZeroDivisionError', ''),
    ('def f():\n    return x[i] - x[0]', 'IndexError', ''),
    ('def f():\n    return x[y[i]]', 'IndexError', ''),
    ('def f():\n    return x[:2]', 'IndexError', ''),
    ('def f():\n    return x["id"]', 'IndexError', ''),
    ('def f():\n    return x["id"]', 'KeyError', "'other'"),
    ('def f():\n    return x[i].name', 'IndexError', ''),
    ('def f():\n    x[i] = 3', 'IndexError', ''),
    ('def f():\n    x[i] += 1', 'KeyError', ''),
    ('def f():\n    del x[i]', 'KeyError', ''),
    ('def f():\n    a = x[i]; return y[j]', 'IndexError', ''),
    ('def f():\n    return x[i] if i else None', 'IndexError', ''),
    ('def f():\n    return 42\n    return x[i]', 'IndexError', ''),
])
def test_no_speculative_patch(tmp_path, source, kind, message):
    file = tmp_path / 'app.py'
    file.write_bytes(source.encode())
    assert ASTPatcher(tmp_path).generate_patch(file, 2, kind, message) is None
    assert file.read_bytes() == source.encode()


@pytest.mark.parametrize('name', ['test_app.py', 'app_test.py', 'conftest.py', 'tests/helper.py',
                                  'test/helper.py', 'app.txt', '../outside.py', '.venv/lib/app.py'])
def test_exact_workspace_target(tmp_path, name):
    root = tmp_path / 'workspace'
    root.mkdir()
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('result = x[0]')
    patcher = ASTPatcher(root)
    assert patcher.generate_patch(name, 1, 'IndexError') is None
    assert patcher.generate_patch(str(path.resolve()), 1, 'IndexError') is None


def test_traceback_never_substitutes_a_different_frame_or_basename(tmp_path):
    path = tmp_path / 'app.py'
    path.write_text('value = d[key]')
    (tmp_path / 'test_app.py').write_bytes(path.read_bytes())
    patcher = ASTPatcher(tmp_path)
    for wrong in ('missing/app.py', 'test_app.py', '/other/app.py'):
        trace = f'File "app.py", line 1\nFile "{wrong}", line 1\nKeyError: 5'
        assert patcher.generate_patch_from_traceback(trace) is None
    assert patcher.generate_patch_from_traceback('app.py:1: in load\nE   KeyError: 5')
    assert patcher.parse_traceback('File "pkg/util.py", line 42\nSyntaxError: invalid syntax') == (
        'pkg/util.py', 42, 'SyntaxError', 'invalid syntax')
    for line in (0, 2, 100):
        assert patcher.generate_patch('app.py', line, 'KeyError') is None


@pytest.mark.parametrize('expr,kind,first,second,expected,membership', [
    ('a()[b()]', 'IndexError', [1, 2], -1, 2, False),
    ('a()[b()]', 'IndexError', [1, 2], -3, None, False),
    ('a()[b()]', 'KeyError', {}, 'k', None, False),
    ('a()[b()]', 'KeyError', {'k': 7}, 'k', 7, True),
    ('a()[b()]', 'TypeError', None, 1, None, False),
    ('a() / b()', 'ZeroDivisionError', 9, 0, 0, False),
    ('a() // b()', 'ZeroDivisionError', 9, 2, 4, False),
    ('a() % b()', 'ZeroDivisionError', 9, 2, 1, False),
    ('(a() + 3) / (b() - 2)', 'ZeroDivisionError', 9, 5, 4, False),
])
def test_operands_run_once_left_to_right(tmp_path, expr, kind, first, second, expected, membership):
    (tmp_path / 'app.py').write_text(f'def f(a, b):\n    return {expr}')
    message = "'NoneType' object is not subscriptable" if kind == 'TypeError' else ''
    patch = ASTPatcher(tmp_path).generate_patch('app.py', 2, kind, message, use_membership_guard=membership)
    calls = []
    ns = {}
    exec(patch.patched_code, ns)
    assert ns['f'](lambda: calls.append('a') or first, lambda: calls.append('b') or second) == expected
    assert calls == ['a', 'b']


def test_attribute_receivers_evaluated_once(tmp_path):
    class User:
        calls = 0

        @property
        def profile(self):
            self.calls += 1
            return None

    (tmp_path / 'app.py').write_text('def f(user):\n    return user.profile.name')
    patch = ASTPatcher(tmp_path).generate_patch('app.py', 2, 'AttributeError',
                                              "'NoneType' object has no attribute 'name'")
    ns = {}
    exec(patch.patched_code, ns)
    user = User()
    assert ns['f'](user) is None and user.calls == 1


def test_random_indices_and_source_round_trip(tmp_path):
    rng = random.Random(1337)
    source = tmp_path / 'app.py'
    patcher = ASTPatcher(tmp_path)
    for _ in range(40):
        values = [rng.randrange(100) for _ in range(rng.randrange(15))]
        index = rng.randrange(-20, 20)
        source.write_bytes(f'def lookup(x):\r\n    return x[{index}] # keep'.encode())
        original = source.read_bytes()
        patch = patcher.generate_patch('app.py', 2, 'IndexError')
        assert patch.to_dict()['diff'].startswith('--- a/app.py')
        with patcher.transaction(patch) as transaction:
            transaction.apply()
            ns = {}
            exec(source.read_bytes(), ns)
            try:
                expected = values[index]
            except IndexError:
                expected = None
            assert ns['lookup'](values) == expected
        assert source.read_bytes() == original
