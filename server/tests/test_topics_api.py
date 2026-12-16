"""Formal-mode source/topic endpoints. The database is down on purpose: topics must not need it."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.fake_forum import ScriptedFetcher, topic

DEAD = 'postgresql://workbench:not-a-real-password@127.0.0.1:1/workbench'

SOURCES = [
    {'id': 'ch-north', 'kind': 'channel', 'name': '北境频道', 'peer': -1001111111111},
    {'id': 'g-winter', 'kind': 'group', 'name': '冬日外景', 'peer': -1002222222222,
     'account': 'user:7200000001', 'forum': True},
    {'id': 'g-cut', 'kind': 'group', 'name': '成片剪辑', 'peer': -1003333333333,
     'account': 'user:7200000001', 'forum': True},
    {'id': 'g-archive', 'kind': 'group', 'name': '归档群', 'peer': -1004444444444},
    {'id': 'g-nobody', 'kind': 'group', 'name': '待接账号群', 'peer': -1005555555555, 'forum': True},
]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv('WVB_SOURCES', json.dumps(SOURCES, ensure_ascii=False))


TOKEN = 'topics-offline-fixture'


def build(fetcher=None):
    settings = Settings(database_url=DEAD, attachment_dir='./data/none', operator_token=TOKEN)
    client = TestClient(create_app(settings, topic_fetcher=fetcher))
    assert client.post('/api/session', json={'token': TOKEN}).status_code == 204
    return client


def test_the_source_list_names_each_source_without_exposing_peers_or_sessions(env):
    token = 'operator-offline-fixture'
    client = TestClient(create_app(Settings(database_url=DEAD, attachment_dir='./data/none', operator_token=token)))
    assert client.get('/api/sources').status_code == 401
    assert client.post('/api/session', json={'token': token}).status_code == 204
    body = client.get('/api/sources').json()
    assert [s['id'] for s in body['sources']] == ['ch-north', 'g-winter', 'g-cut', 'g-archive', 'g-nobody']
    assert body['sources'][1]['topics'] == 'forum'
    assert body['sources'][0]['topics'] == 'none'
    assert body['sources'][4]['account'] == 'missing'
    assert '-1002222222222' not in json.dumps(body)


def test_an_unconfigured_source_id_is_refused(env):
    response = build().get('/api/sources/g-stranger/topics')
    assert response.status_code == 404


def test_a_channel_never_returns_topics(env):
    response = build().get('/api/sources/ch-north/topics')
    assert response.status_code == 200
    assert response.json()['topics'] == []
    assert response.json()['status'] == 'empty'


def test_without_a_wired_account_the_server_says_so_instead_of_showing_an_empty_group(env):
    response = build().get('/api/sources/g-winter/topics')
    assert response.status_code == 503
    body = response.json()
    assert body['status'] == 'no_account'
    assert body['topics'] == []


def test_paged_topics_come_back_keyed_by_group_and_thread(env):
    fetcher = ScriptedFetcher({-1002222222222: [[topic(11, '雪景'), topic(12, '建筑')],
                                                [topic(12, '建筑'), topic(13, '冰河')]]})
    body = build(fetcher).get('/api/sources/g-winter/topics').json()
    assert body['status'] == 'ok'
    assert [(t['id'], t['name']) for t in body['topics']] == [('11', '雪景'), ('12', '建筑'), ('13', '冰河')]
    assert {t['groupId'] for t in body['topics']} == {'-1002222222222'}


def test_switching_groups_cannot_leak_the_previous_group_topics(env):
    fetcher = ScriptedFetcher({-1002222222222: [[topic(11, '雪景')]],
                               -1003333333333: [[topic(11, '雪景'), topic(21, '成片评审')]]})
    client = build(fetcher)
    winter = client.get('/api/sources/g-winter/topics').json()
    cut = client.get('/api/sources/g-cut/topics').json()
    assert len(winter['topics']) == 1
    assert [t['name'] for t in cut['topics']] == ['雪景', '成片评审']
    assert {t['groupId'] for t in cut['topics']} == {'-1003333333333'}


def test_refresh_asks_telegram_again_while_a_plain_read_is_cached(env):
    fetcher = ScriptedFetcher({-1002222222222: [[topic(11, '雪景')]]})
    client = build(fetcher)
    client.get('/api/sources/g-winter/topics')
    client.get('/api/sources/g-winter/topics')
    assert len(fetcher.calls) == 1
    client.get('/api/sources/g-winter/topics?refresh=true')
    assert len(fetcher.calls) == 2


def test_permission_loss_is_a_403_with_no_topics_rather_than_an_empty_group(env):
    from app.topics import NoPermission

    fetcher = ScriptedFetcher({}, errors={-1002222222222: NoPermission('当前账号没有读取该群话题的权限。')})
    response = build(fetcher).get('/api/sources/g-winter/topics')
    assert response.status_code == 403
    body = response.json()
    assert body['status'] == 'no_permission'
    assert body['status'] != 'empty'
    assert body['topics'] == []


def test_a_rate_limit_is_a_429_that_tells_the_client_when_to_retry(env):
    from app.topics import RateLimited

    fetcher = ScriptedFetcher({}, errors={-1002222222222: RateLimited('读取话题被限流。', retry_after=30)})
    response = build(fetcher).get('/api/sources/g-winter/topics')
    assert response.status_code == 429
    assert response.json()['retryAfter'] == 30


def test_a_retryable_failure_is_a_502_that_does_not_claim_success(env):
    from app.topics import TopicError

    fetcher = ScriptedFetcher({}, errors={-1002222222222: TopicError('读取话题失败：TimeoutError.')})
    response = build(fetcher).get('/api/sources/g-winter/topics')
    assert response.status_code == 502
    assert response.json()['status'] == 'error'
    assert response.json()['topics'] == []


def test_a_forum_group_with_no_topics_is_a_200_with_an_explicit_empty_status(env):
    fetcher = ScriptedFetcher({-1002222222222: [[]]})
    response = build(fetcher).get('/api/sources/g-winter/topics')
    assert response.status_code == 200
    assert response.json()['status'] == 'empty'
    assert response.json()['topics'] == []


def test_a_group_with_forum_topics_off_needs_no_telegram_read(env):
    fetcher = ScriptedFetcher({-1004444444444: [[topic(1, '不该出现')]]})
    body = build(fetcher).get('/api/sources/g-archive/topics').json()
    assert body['status'] == 'empty'
    assert fetcher.calls == []


def test_a_broken_source_configuration_stops_the_server_from_starting(monkeypatch):
    monkeypatch.setenv('WVB_SOURCES', '[{"id":"g","kind":"dm","peer":1}]')
    settings = Settings(database_url=DEAD, attachment_dir='./data/none')
    with pytest.raises(RuntimeError, match='来源配置'):
        create_app(settings)


def test_formal_topics_require_operator_and_read_the_configured_account(env, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from telethon.tl.functions.messages import GetForumTopicsRequest

    from app import main

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    peer = -1002222222222
    entity = SimpleNamespace(id=2222222222, megagroup=True, forum=True, left=False)
    opened = []
    requests = []

    class Client:
        get_entity = AsyncMock(return_value=entity)

        async def __call__(self, request):
            assert isinstance(request, GetForumTopicsRequest)
            requests.append(request)
            return SimpleNamespace(topics=[SimpleNamespace(id=23, title='测试话题')], count=1)

    @asynccontextmanager
    async def user(_db, account):
        opened.append(account)
        yield Client()

    monkeypatch.setattr(main, 'authorized_user', user, raising=False)
    token = 'offline-operator-test-token'
    settings = Settings(database_url=DEAD, attachment_dir='./data/none', operator_token=token)
    http = TestClient(create_app(settings))
    path = '/api/sources/g-winter/topics'
    assert http.get(path).status_code == 401
    assert opened == []
    headers = {'Authorization': f'Bearer {token}'}
    assert http.get(path, headers=headers).json()['topics'][0]['id'] == '23'
    assert opened == ['user:7200000001']
    Client.get_entity.assert_awaited_once_with(peer)
    assert requests[0].offset_id == requests[0].offset_topic == 0
