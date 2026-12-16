"""HTTP behaviour that needs no database: refusals must be refusals, not pretend saves."""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import store
from app.config import Settings
from app.main import create_app
from tests.samples import sample_draft

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 40
# Port 1 is closed on purpose: every request must fail loudly instead of appearing to save.
DEAD = 'postgresql://workbench:not-a-real-password@127.0.0.1:1/workbench'
TOKEN = 'demo-operator-token-long-enough'


@pytest.fixture
def client(tmp_path):
    settings = Settings(database_url=DEAD, attachment_dir=tmp_path / 'attachments', operator_token=TOKEN)
    return TestClient(create_app(settings))


def test_private_routes_require_operator_session_before_database(client):
    draft, _ = sample_draft()
    assert client.get('/api/drafts').status_code == 401
    assert client.get('/api/drafts/collection').status_code == 401
    assert client.put('/api/drafts/collection', json={'baseVersion': None, 'draft': draft.doc()}).status_code == 401
    assert client.delete('/api/drafts').status_code == 401
    assert client.post('/api/attachments', content=PNG, headers={'content-type': 'image/png'}).status_code == 401
    assert client.get('/api/attachments/nope.png').status_code == 401


def test_removed_bulk_delete_leaves_saved_drafts_untouched(client, monkeypatch):
    from app import main

    draft, _ = sample_draft()
    saved = {'collection': (7, datetime.now(UTC), draft)}
    connection = Mock()
    monkeypatch.setattr(main, 'connect', lambda _: connection)
    monkeypatch.setattr(store, 'schema_version', lambda _: main.latest_version())
    monkeypatch.setattr(store, 'load_draft', lambda _, slot: saved.get(slot))
    delete_all = Mock(side_effect=lambda _: saved.clear())
    monkeypatch.setattr(store, 'delete_all', delete_all)

    assert client.post('/api/session', json={'token': TOKEN}).status_code == 204
    before = client.get('/api/drafts/collection')
    assert before.status_code == 200 and before.json()['version'] == 7
    assert client.delete('/api/drafts').status_code == 405
    assert client.get('/api/drafts/collection').json() == before.json()
    delete_all.assert_not_called()


def test_private_routes_accept_http_only_session_cookie(client):
    response = client.post('/api/session', json={'token': TOKEN})
    assert response.status_code == 204
    assert 'httponly' in response.headers['set-cookie'].lower()
    cookie = client.cookies.get('wvb_operator')
    assert cookie
    assert client.get('/api/drafts').status_code == 503


@pytest.fixture
def attachments(tmp_path):
    return tmp_path / 'attachments'


def test_health_reports_an_unavailable_database_instead_of_pretending(client):
    response = client.get('/api/health')
    assert response.status_code == 503
    assert response.json()['database'] == 'unavailable'


def test_saving_without_a_database_is_a_failure_and_says_nothing_was_written(client):
    client.post('/api/session', json={'token': TOKEN})
    draft, _ = sample_draft()
    response = client.put('/api/drafts/collection', json={'baseVersion': None, 'draft': draft.doc()})
    assert response.status_code == 503
    assert '未执行' in response.json()['detail']


def test_listing_and_reading_fail_loudly(client):
    client.post('/api/session', json={'token': TOKEN})
    assert client.get('/api/drafts').status_code == 503
    assert client.get('/api/drafts/collection').status_code == 503


def test_unknown_slots_are_404_not_500(client):
    client.post('/api/session', json={'token': TOKEN})
    assert client.get('/api/drafts/single:').status_code == 404
    assert client.get('/api/drafts/edits').status_code == 404


def test_inline_image_payload_is_rejected_before_any_write(client):
    client.post('/api/session', json={'token': TOKEN})
    draft, _ = sample_draft()
    payload = draft.doc()
    payload['frames'][0]['image'] = 'data:image/png;base64,iVBORw0KGgo='
    response = client.put('/api/drafts/collection', json={'baseVersion': None, 'draft': payload})
    assert response.status_code == 422


def test_extra_top_level_fields_are_rejected(client):
    client.post('/api/session', json={'token': TOKEN})
    draft, _ = sample_draft()
    response = client.put('/api/drafts/collection', json={'baseVersion': None, 'draft': draft.doc(), 'force': True})
    assert response.status_code == 422


def test_upload_does_not_leave_a_file_when_the_database_is_down(client, attachments):
    client.post('/api/session', json={'token': TOKEN})
    response = client.post('/api/attachments', content=PNG, headers={'content-type': 'image/png'})
    assert response.status_code == 503
    assert not attachments.exists() or not any(attachments.rglob('*.[!m]*'))


def test_non_image_uploads_are_refused_by_type(client):
    client.post('/api/session', json={'token': TOKEN})
    response = client.post('/api/attachments', content=b'GIF89a' + b'\x00' * 20, headers={'content-type': 'image/gif'})
    assert response.status_code == 422


def test_read_attachment_validates_the_name(client):
    client.post('/api/session', json={'token': TOKEN})
    assert client.get('/api/attachments/nope.png').status_code == 404
    assert client.get('/api/attachments/../../etc/passwd').status_code == 401
