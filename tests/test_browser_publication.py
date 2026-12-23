"""Offline checks for the dashboard's publication readback."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integration import browser


URL = 'http://127.0.0.1:8000'
BRANCH = 'autocure/fix-r1'


def _reports(*, ok=True, url=URL + '/reports', redirected_from=None):
    return SimpleNamespace(ok=ok, url=url, request=SimpleNamespace(redirected_from=redirected_from))


def _page(events, proposal, response, missing):
    post = SimpleNamespace(method='POST', post_data_json={'report_id': 'r1'})
    queued = SimpleNamespace(ok=True, request=post, json=lambda: {'status': 'queued', 'branch_name': BRANCH})
    page = Mock()
    page.expect_response.return_value = nullcontext(SimpleNamespace(value=queued))
    page.keyboard.press.side_effect = events.append
    page.evaluate.return_value = [1440] * 3
    page.screenshot.side_effect = lambda *, path: events.append(path.name)

    def reload():
        events.append('reload')
        return response

    def visible(text, *, exact=False):
        def wait_for():
            events.append(text)
            if page.reload.called and text == missing:
                raise TimeoutError(text)
        return SimpleNamespace(wait_for=wait_for)

    def table_text(text, *, exact):
        assert exact
        # A WebSocket update already put the same status in the old table.
        document = 'new' if page.reload.called else 'old'
        return visible(f'{document} {text}')

    page.reload.side_effect = reload
    page.locator.side_effect = {'#rptTableBody': SimpleNamespace(get_by_text=table_text)}.__getitem__

    def role(kind, *, name, exact):
        assert exact
        if kind == 'dialog':
            assert name == 'Proposed changes'
            return dialog
        assert kind == 'button'
        return SimpleNamespace(click=lambda: events.append(f'click {name}'),
                               press=lambda key: events.append(f'{key} {name}'),
                               wait_for=lambda: events.append(name))

    def footer():
        events.append('footer')
        return ['Close']

    page.get_by_role.side_effect = role
    dialog = Mock(get_by_role=role, get_by_text=visible, wait_for=lambda *, state: events.append(state))
    lines = (proposal['original_code'], proposal['suggested_code'])
    code = Mock(count=lambda: 2)
    code.nth.side_effect = lambda i: Mock(inner_text=lambda: lines[i])
    dialog.locator.side_effect = {
        'pre': code,
        '#showChangesFooter button, #showChangesFooter a': SimpleNamespace(all_inner_texts=footer),
    }.__getitem__
    return page


@pytest.fixture(params=[('Push review branch', 'failed'), ('Retry push', 'pushed')], ids=['failed', 'pushed'])
def publication(request, tmp_path):
    action, expected = request.param
    events = []
    proposal = {'original_code': 'return data[0]', 'suggested_code': 'return data and data[0]'}
    detail = {'report_id': 'r1', 'proposals': [proposal]}

    def saved(rid):
        assert rid == 'r1'
        events.append('saved')
        return dict(detail, publishing=False, fix_status=expected, branch_name=BRANCH)

    def publish(response, *, missing=None):
        app = SimpleNamespace(url=URL, detail=saved)
        page = _page(events, proposal, response, missing)
        browser._publish(SimpleNamespace(artifacts=tmp_path), page, app, detail, action, expected)

    start = [f'click {action}', 'saved', 'Escape', 'hidden', 'reload']
    return SimpleNamespace(run=publish, events=events, start=start, expected=expected)


def test_reopens_changes_after_fresh_terminal_row(publication):
    expected = publication.expected
    publication.run(_reports())
    terminal = (['The push failed.', 'Retry push'] if expected == 'failed' else
                [f'Review branch published · {BRANCH}', 'footer'])
    assert publication.events == publication.start + [
        f'new {expected.title()}', 'Enter Show Changes', 'processor.py:2',
        'Original', 'Suggested', *terminal, f'{expected}.png',
    ]


@pytest.mark.parametrize('response', [None, _reports(ok=False), _reports(url=URL + '/reports?stale=1'),
                                      _reports(redirected_from=object())],
                         ids=['absent', 'non-ok', 'wrong-url', 'redirect-back'])
def test_rejects_invalid_reload_before_reading_table(publication, response):
    with pytest.raises(AssertionError):
        publication.run(response)
    assert publication.events == publication.start


@pytest.mark.parametrize('missing', ['status', 'proposal'])
def test_missing_readback_stops_without_repeating_action(publication, missing):
    steps = [f'new {publication.expected.title()}']
    if missing == 'proposal':
        steps.extend(['Enter Show Changes', 'processor.py:2'])
    with pytest.raises(TimeoutError):
        publication.run(_reports(), missing=steps[-1])
    assert publication.events == publication.start + steps
