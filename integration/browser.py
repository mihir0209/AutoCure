"""Review a real report and publish its changes through the local dashboard."""

from __future__ import annotations

import os
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

from integration.support import Blocked, Context, Server, emit_python, git, make_origin, wait_for
from integration.workflow import verify_branch

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Locator, Page


SERVICE = 'browser-svc'
WIDTHS = (320, 768, 1440)


@contextmanager
def _chromium(ctx: Context):
    if not ctx.browser_path or not ctx.browser_path.is_dir():
        raise Blocked('Supply --browser-path with the installed Chromium cache')
    try:
        for package, pin in [('playwright', '1.66.1'), ('greenlet', '3.5.6')]:
            if metadata.version(package) != pin:
                raise Blocked(f'Install {package}=={pin} from requirements/browser.txt')
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise Blocked('Install requirements/browser.txt in the integration environment') from exc

    # The worker owns this environment. Let Playwright select its matching headless shell.
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(ctx.browser_path)
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True, args=[
                '--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
            ])
        except Error as exc:
            if "Executable doesn't exist" in str(exc) or 'missing dependencies' in str(exc):
                raise Blocked('Install the matching Chromium headless shell and OS dependencies') from exc
            raise
        with browser:
            ctx.note(f'Chromium {browser.version}, headless')
            yield browser


@contextmanager
def _admin_page(browser: Browser, app: Server):
    errors = []
    with browser.new_context(service_workers='block') as context:
        context.set_default_timeout(10_000)
        context.on('weberror', lambda event: errors.append(str(event.error)))
        # Apply to the entire context, including the report opened in a new tab.
        context.route(lambda url: not url.startswith(app.url + '/'), lambda route: route.abort())
        dashboard = app.url.replace('http://', 'ws://') + '/ws/dashboard'
        context.route_web_socket(lambda url: url != dashboard, lambda socket: socket.close())
        page = context.new_page()
        page.goto(app.url + '/login')
        page.get_by_placeholder('Enter username').fill('admin')
        page.get_by_placeholder('Enter password').fill('admin')
        page.get_by_role('button', name='Sign In').click()
        page.get_by_role('heading', name='Dashboard', exact=True).wait_for()
        yield page
    assert not errors, f'Uncaught page errors: {errors}'


def _register(page: Page, app: Server, origin: Path) -> None:
    page.get_by_role('link', name='Integration', exact=True).click()
    page.get_by_label('Service ID').fill(SERVICE)
    page.get_by_label('Repository URL').fill(origin.as_uri())
    page.get_by_label('GitHub access token').fill('local-integration-only')
    page.get_by_label('Base branch').fill('main')
    page.get_by_role('button', name='Register service').click()
    result = page.locator('#regResult')
    result.get_by_text(f'{SERVICE} registered.', exact=True).wait_for()
    result.get_by_text(app.ws(SERVICE), exact=True).wait_for()
    app.ready(SERVICE)
    page.get_by_role('button', name='Refresh', exact=True).click()
    service = page.locator('#registeredList > div').filter(has_text=SERVICE)
    service.get_by_text('Ready', exact=True).wait_for()


def _check_width(page: Page, width: int) -> None:
    viewport, client, content = page.evaluate('''() => [window.innerWidth,
        document.documentElement.clientWidth, document.documentElement.scrollWidth]''')
    assert viewport == width and content <= client, (page.url, width, viewport, client, content)


def _open_changes(page: Page, proposal: dict) -> Locator:
    page.get_by_role('button', name='Show Changes', exact=True).press('Enter')
    dialog = page.get_by_role('dialog', name='Proposed changes', exact=True)
    dialog.get_by_text('processor.py:2', exact=True).wait_for()
    code = dialog.locator('pre')
    for index, (label, field) in enumerate([('Original', 'original_code'), ('Suggested', 'suggested_code')]):
        dialog.get_by_text(label, exact=True).wait_for()
        code.nth(index).wait_for()
        assert code.nth(index).inner_text() == proposal[field], f'Incorrect {label} code in dialog'
    assert code.count() == 2
    return dialog


def _review(ctx: Context, page: Page, app: Server, detail: dict) -> None:
    proposal, = detail['proposals']
    assert detail['user_id'] == SERVICE and detail['error_type'] == 'IndexError'
    assert (proposal['target_file'], proposal['line_number']) == ('processor.py', 2)
    assert proposal['original_code'] == 'return data[0]'
    assert proposal['suggested_code'].strip() and proposal['suggested_code'] != proposal['original_code']

    page.get_by_role('link', name='Reports', exact=True).click()
    row = page.locator('#rptTableBody tr')
    for text in ('IndexError', 'processor.py:2', 'Pending'):
        row.get_by_text(text, exact=True).wait_for()
    with page.expect_popup() as opened:
        row.get_by_role('link', name='View', exact=True).click()
    with opened.value as report:
        report.wait_for_url(f"{app.url}/api/v1/reports/{detail['report_id']}/view")
        report.get_by_role('heading', name='Error Analysis: IndexError', exact=True).wait_for()
        report.get_by_text('processor.py:2', exact=True).wait_for()
        report.get_by_text('Mock analysis of IndexError').wait_for()
        suggested = report.locator('.proposal pre')
        suggested.wait_for()
        assert suggested.inner_text() == proposal['suggested_code']
        for width in WIDTHS:
            report.set_viewport_size({'width': width, 'height': 900})
            _check_width(report, width)
            report.screenshot(path=ctx.artifacts / f'report-{width}.png', full_page=True)

    for width in WIDTHS:
        page.set_viewport_size({'width': width, 'height': 900})
        _check_width(page, width)
        dialog = _open_changes(page, proposal)
        dialog.get_by_role('button', name='Push review branch').wait_for()
        _check_width(page, width)
        page.screenshot(path=ctx.artifacts / f'changes-{width}.png')
        page.keyboard.press('Escape')
        dialog.wait_for(state='hidden')
        ctx.note(f'Checked report and proposed changes at {width}px')


def _publish(ctx: Context, page: Page, app: Server, detail: dict, action: str, expected: str) -> None:
    rid = detail['report_id']
    branch = f'autocure/fix-{rid}'
    with page.expect_response(f'{app.url}/api/v1/fix/apply/{SERVICE}') as queued:
        page.get_by_role('button', name=action, exact=True).click()
    response = queued.value
    assert response.ok and response.request.method == 'POST'
    assert response.request.post_data_json == {'report_id': rid}
    result = response.json()
    assert result['status'] == 'queued' and result['branch_name'] == branch

    def finished():
        current = app.detail(rid)
        return current if not current['publishing'] and current['fix_status'] == expected else None

    saved = wait_for(finished)
    assert saved['branch_name'] == branch and saved['proposals'] == detail['proposals']
    page.keyboard.press('Escape')
    page.get_by_role('dialog', name='Proposed changes', exact=True).wait_for(state='hidden')
    # A WebSocket update may already show the terminal state in the old table.
    reloaded = page.reload()
    assert reloaded is not None and reloaded.ok
    assert reloaded.url == app.url + '/reports' and reloaded.request.redirected_from is None
    page.locator('#rptTableBody').get_by_text(expected.title(), exact=True).wait_for()
    dialog = _open_changes(page, detail['proposals'][0])
    if expected == 'failed':
        dialog.get_by_text('The push failed.').wait_for()
        dialog.get_by_role('button', name='Retry push', exact=True).wait_for()
    else:
        dialog.get_by_text(f'Review branch published · {branch}', exact=True).wait_for()
        assert dialog.locator('#showChangesFooter button, #showChangesFooter a').all_inner_texts() == ['Close']
    _check_width(page, WIDTHS[-1])
    page.screenshot(path=ctx.artifacts / f'{expected}.png')


def run(ctx: Context) -> None:
    with _chromium(ctx) as browser:
        source, origin = make_origin(ctx)
        base = git(origin, 'rev-parse', '--verify', 'refs/heads/main').decode().strip()
        with Server(ctx) as app:
            with _admin_page(browser, app) as page:
                _register(page, app, origin)
            detail = emit_python(app, SERVICE, source)

        with Server(ctx) as app, _admin_page(browser, app) as page:
            app.ready(SERVICE)
            _review(ctx, page, app, detail)
            _open_changes(page, detail['proposals'][0])
            # An existing ref at main would allow an ordinary fast-forward push.
            ref = f"refs/heads/autocure/fix-{detail['report_id']}"
            git(origin, 'update-ref', ref, base, '0' * len(base))
            _publish(ctx, page, app, detail, 'Push review branch', 'failed')
            assert git(origin, 'rev-parse', '--verify', ref).decode().strip() == base
            git(origin, 'update-ref', '-d', ref, base)
            _publish(ctx, page, app, detail, 'Retry push', 'pushed')
            verify_branch(origin, base, detail)
            ctx.note('Verified failed publication, retry and exact review branch contents')
