"""
Automated Dashboard & Web UI API Integration Tests
===================================================
Tests FastAPI endpoints:
  - GET /api/v1/reports/{report_id}
  - GET /api/v1/reports/{report_id}/proposals
  - GET /api/v1/reports/{report_id}/view (AST nodes + fix diff verification)
  - GET /visualizer (with authentication session)
  - POST /api/v1/fix/apply/{user_id} and /api/v1/repo/{user_id}/apply-fix
"""

import pytest
from fastapi.testclient import TestClient

from conftest import make_log


REGISTRATION = dict(user_id='test-service', repo_url='https://github.com/test/repo',
                    repo_token='offline-placeholder', email='test@example.org')


@pytest.fixture(scope='module')
def client(offline_server):
    main, _, _ = offline_server
    with TestClient(main.app) as http:
        response = http.post('/api/v1/register', json=REGISTRATION)
        assert response.status_code == 200, response.text
        assert http.get('/api/v1/repo/test-service/status').json()['status'] == 'ready'
        yield http


@pytest.fixture(scope='module')
def registered_report_id(client, offline_server):
    _, github, repo = offline_server
    before = (repo / 'processor.py').read_bytes()
    github.reset_mock()
    with client.websocket_connect('/ws/logs/test-service') as ws:
        ws.send_json(make_log('ERROR', 'IndexError: list index out of range', 'processor.py', 2,
                              'Traceback (most recent call last):\n  File "processor.py", line 2, in pick\n'
                              '    return items[index]\nIndexError: list index out of range'))
        assert ws.receive_json()['type'] == 'error_received'
        result = ws.receive_json()
    assert result['type'] == 'analysis_complete', result
    info = result['payload']
    assert info['error_type'] == 'IndexError' and info['confidence_met']
    assert info['fix_proposals_count'] == 1 and not info['email_sent']
    assert (repo / 'processor.py').read_bytes() == before
    github.pull_repository.assert_not_called()
    github.publish_fixes.assert_not_called()
    assert info['report_id']
    return info['report_id']


# ============================================================================
# 1. Report Metadata & Proposals Endpoints
# ============================================================================

def test_get_report_metadata(client, registered_report_id):
    """Verify GET /api/v1/reports/{report_id} returns accurate metadata and proposals."""
    resp = client.get(f"/api/v1/reports/{registered_report_id}")
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()

    assert data["report_id"] == registered_report_id
    assert "user_id" in data
    assert "error_type" in data
    assert "root_cause" in data
    assert "confidence" in data
    assert "proposals" in data
    assert "view_url" in data
    assert isinstance(data["proposals"], list)
    assert data['proposals_count'] == 1
    assert data['error_type'] == 'IndexError'


def test_get_report_proposals(client, registered_report_id):
    """Verify GET /api/v1/reports/{report_id}/proposals returns proposals array."""
    resp = client.get(f"/api/v1/reports/{registered_report_id}/proposals")
    assert resp.status_code == 200
    data = resp.json()

    assert data["report_id"] == registered_report_id
    assert "proposals" in data
    assert isinstance(data["proposals"], list)
    p, = data['proposals']
    assert p['target_file'] == 'processor.py' and p['line_number'] == 2
    assert p['original_code'] == 'return items[index]'
    assert p['suggested_code'] != p['original_code']


def test_get_report_metadata_not_found(client):
    """Verify 404 response for invalid report ID."""
    resp = client.get("/api/v1/reports/nonexistent-report-xyz-999")
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"].lower()


# ============================================================================
# 2. HTML Visualizer Report View (AST Nodes & Fix Diff Verification)
# ============================================================================

def test_report_view_html_ast_nodes_and_fix_diff(client, registered_report_id):
    """
    Verify GET /api/v1/reports/{report_id}/view serves the standalone HTML report
    containing interactive AST visualization components and code fix diff.
    """
    resp = client.get(f"/api/v1/reports/{registered_report_id}/view")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")

    html_content = resp.text
    assert len(html_content) > 1000, "HTML report should be populated"

    # Assert interactive AST nodes & visualizer components are present
    assert any(
        term in html_content
        for term in ["ast-viz-wrap", "ast-viz-toolbar", "AST Parser Trace", "class=\"ast-tree\""]
    ), "Report HTML must contain AST visualizer container or tree markup"

    assert any(
        btn in html_content
        for btn in ["Zoom In", "Zoom Out", "Reset", "Fit", "toolbar"]
    ), "Report HTML must contain interactive AST toolbar actions"

    # Assert fix proposal and code diff elements are present
    assert any(
        diff_marker in html_content
        for diff_marker in ["Fix Proposal", "Suggested Fix", "Original Code", "code-ctx", "proposal"]
    ), "Report HTML must contain code fix proposal and diff sections"


# ============================================================================
# 3. Web Visualizer SPA Route (/visualizer)
# ============================================================================

def test_visualizer_redirects_unauthenticated(client):
    """Verify accessing /visualizer without auth redirects to /login."""
    client.cookies.clear()
    resp = client.get("/visualizer", follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert "/login" in resp.headers.get("location", "")


def test_visualizer_authenticated(client):
    """Verify authenticated user can view /visualizer page."""
    # Login as admin
    login_resp = client.post(
        "/login",
        data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    # Access visualizer with authenticated session
    viz_resp = client.get("/visualizer")
    client.cookies.clear()
    assert viz_resp.status_code == 200
    assert "text/html" in viz_resp.headers.get("content-type", "")
    assert len(viz_resp.text) > 0


# ============================================================================
# 4. Apply Fix Proposal Endpoints (/api/v1/fix/apply/{user_id})
# ============================================================================

def test_post_apply_fix_proposal_success(client, offline_server):
    """Verify POST /api/v1/fix/apply/{user_id} queues fix application."""
    fix_payload = {
        "fixes": [
            {
                "target_file": "processor.py",
                "original_code": "return items[index]",
                "suggested_code": "return items[index] if 0 <= index < len(items) else None",
                "explanation": "Add bounds check to prevent IndexError",
            }
        ],
        "branch_name": "autocure/test-fix-apply",
        "commit_message": "test: automated apply fix verification",
    }

    _, github, _ = offline_server
    github.reset_mock()
    resp = client.post("/api/v1/fix/apply/test-service", json=fix_payload)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "queued"
    assert data["fixes_count"] == 1
    assert data["branch_name"] == "autocure/test-fix-apply"

    # Also test /api/v1/repo/{user_id}/apply-fix alias
    resp_alias = client.post("/api/v1/repo/test-service/apply-fix", json=fix_payload)
    assert resp_alias.status_code == 200
    assert resp_alias.json()["status"] == "queued"
    assert github.publish_fixes.await_count == 2
    first_call, second_call = github.publish_fixes.await_args_list
    for call in (first_call, second_call):
        assert call.args == ('test-service', 'main', fix_payload['branch_name'],
                             fix_payload['fixes'], fix_payload['commit_message'],
                             REGISTRATION['repo_token'])
        assert call.kwargs.get('replay_state') is None
        assert callable(call.kwargs.get('on_expected'))


def test_publish_from_saved_report_tracks_failures_retry_and_success(client, registered_report_id, offline_server):
    _, github, _ = offline_server
    github.reset_mock()
    endpoint = '/api/v1/fix/apply/test-service'
    url = f'/api/v1/reports/{registered_report_id}'
    saved = client.get(url).json()
    assert saved['fix_status'] == 'pending'
    payload = {'report_id': registered_report_id}
    assert client.post(endpoint, json=dict(payload, fixes=saved['proposals'])).status_code == 400
    assert client.post(endpoint, json={'report_id': 'missing'}).status_code == 404
    github.publish_fixes.assert_not_awaited()
    github.publish_fixes.return_value = None
    try:
        assert client.post(endpoint, json=payload).json()['status'] == 'queued'
        assert client.get(url).json()['fix_status'] == 'failed'
    finally:
        github.publish_fixes.return_value = 'abc123'
    assert client.post(endpoint, json=payload).json()['status'] == 'queued'
    updated = client.get(url).json()
    assert updated['fix_status'] == 'pushed'
    branch = updated['branch_name']
    assert updated['branch_url'] == f'https://github.com/test/repo/tree/{branch}'
    assert updated['compare_url'] == f'https://github.com/test/repo/compare/main...{branch}'
    assert github.publish_fixes.await_args.args[3] == saved['proposals']
    assert callable(github.publish_fixes.await_args.kwargs.get('on_expected'))
    assert client.post(endpoint, json=payload).status_code == 409
    assert github.publish_fixes.await_count == 2


def test_post_apply_fix_user_not_found(client):
    """Verify 404 response when applying fix for unknown user."""
    resp = client.post(
        "/api/v1/fix/apply/unknown-user-999",
        json={"fixes": [{"target_file": "app.py", "original_code": "x", "suggested_code": "y"}]},
    )
    assert resp.status_code == 404
    assert "user not found" in resp.json()["detail"].lower()


def test_post_apply_fix_missing_fixes(client):
    """Verify 400 response when fixes list is empty."""
    resp = client.post("/api/v1/fix/apply/test-service", json={"fixes": []})
    assert resp.status_code == 400
    assert "no fixes provided" in resp.json()["detail"].lower()


# ============================================================================
# 5. OpenAPI Specification Export & Schema Validation (/api/v1/openapi.json)
# ============================================================================

def test_get_openapi_specification_and_schema_validation(client):
    """
    Verify GET /api/v1/openapi.json exports valid OpenAPI 3.x specification
    and satisfies JSON schema validation rules.
    """
    import jsonschema

    resp = client.get("/api/v1/openapi.json")
    assert resp.status_code == 200
    assert "application/json" in resp.headers.get("content-type", "")

    spec = resp.json()
    assert "openapi" in spec
    assert spec["openapi"].startswith("3.")
    assert "info" in spec
    assert spec["info"]["title"] == "Self-Healing Software System"
    assert spec["info"]["version"] == "2.0.0"
    assert "paths" in spec

    # Verify key routes are mapped in OpenAPI paths
    paths = spec["paths"]
    assert "/health" in paths
    assert "/api/v1/status" in paths
    assert "/api/v1/openapi.json" in paths
    assert "/api/v1/reports" in paths
    assert "/api/v1/reports/{report_id}" in paths
    assert "/api/v1/fix/apply/{user_id}" in paths

    # Structural JSON schema validation for OpenAPI 3.x document
    openapi_meta_schema = {
        "type": "object",
        "required": ["openapi", "info", "paths"],
        "properties": {
            "openapi": {"type": "string", "pattern": r"^3\.\d+\.\d+"},
            "info": {
                "type": "object",
                "required": ["title", "version"],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "version": {"type": "string", "minLength": 1},
                    "description": {"type": "string"},
                },
            },
            "paths": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {"type": "object"},
            },
            "components": {"type": "object"},
        },
    }

    jsonschema.validate(instance=spec, schema=openapi_meta_schema)
