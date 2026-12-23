"""公共 API 组装：素材分页与筛选、操作员鉴权、按 UUID 取流预览、字段试跑与保存。

进程内 FastAPI + 进程内存储 + 合成收片事件（tests/test_intake_support 的模拟频道）。
不连数据库、不连 Telegram、不读任何真实凭据；令牌是测试里写死的假值。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.asset_fields import MemoryFieldStore
from app.assets_api import CacheDirLocator, memory_stores
from app.config import Settings
from app.intake import (
    Album, Asset, BotMessage, BotRef, IntakeService, Media, MemoryIntakeStore, NewAsset, RelayEvent, SourceMessage,
    SourceRef, policy_for, raw_chat_id,
)
from app.intake.store import AssetQuery, asset_album_key
from app.main import create_app
from app.topics import SourceConfigError, SourceRegistry, load_sources
from tests.test_intake_support import BOT, RELAY, Channel, FakeBot, FakeSource, video

DEAD = 'postgresql://workbench:not-a-real-password@127.0.0.1:1/workbench'
TOKEN = 'synthetic-operator-token-for-tests'
WINTER, CUT, NORTH, GONE = 7001, 7002, 100, 7999
SOURCES = [
    {'id': 'ch-north', 'kind': 'channel', 'name': '北境频道', 'peer': NORTH, 'account': 'user:7200000001'},
    # Bot API 形式的超级群 ID；服务端统一成 Telethon 原始 ID 7001
    {'id': 'g-winter', 'kind': 'group', 'name': '冬日外景', 'peer': -1000000007001, 'account': 'user:7200000001',
     'forum': True},
    {'id': 'g-cut', 'kind': 'group', 'name': '北地剪辑', 'peer': CUT, 'account': 'user:7200000001', 'forum': True,
     'allowCopy': True},
]
run = asyncio.run


class SpyLocator(CacheDirLocator):
    def __init__(self, root):
        super().__init__(root)
        self.calls: list[uuid.UUID] = []

    async def locate(self, asset):
        self.calls.append(asset.id)
        return await super().locate(asset)


class World:
    def __init__(self, tmp_path, monkeypatch, *, token: str | None = TOKEN, media: bool = True,
                 sources: list[dict] = SOURCES):
        monkeypatch.setenv('WVB_SOURCES', json.dumps(sources, ensure_ascii=False))
        monkeypatch.delenv('WVB_SOURCES_FILE', raising=False)
        self.registry = SourceRegistry(load_sources())
        self.intake = MemoryIntakeStore()
        self.fields = MemoryFieldStore()
        self.channel = Channel()
        self.source, self.bot = FakeSource(self.channel), FakeBot(self.channel)
        self.service = IntakeService(self.intake, relay_chat_id=RELAY, source=self.source, bot=self.bot)
        self.cache = tmp_path / 'cache'
        self.cache.mkdir(exist_ok=True)
        self.locator = SpyLocator(self.cache) if media else None
        settings = Settings(database_url=DEAD, attachment_dir=tmp_path / 'attachments', operator_token=token)
        self.app = create_app(settings, stores=memory_stores(self.intake, self.fields), media=self.locator)
        self.client = TestClient(self.app)

    def login(self) -> None:
        assert self.client.post('/api/session', json={'token': TOKEN}).status_code == 204

    def collect(self, source_id: str, *messages: SourceMessage):
        return run(self.service.collect(policy_for(self.registry.get(source_id)), list(messages)))

    def assets(self, **params) -> list[dict]:
        response = self.client.get('/api/assets', params=params)
        assert response.status_code == 200, response.text
        return response.json()['items']


def msg(chat: int, message_id: int, *, topic: int | None = None, album: Album | None = None,
        caption: str | None = None, name: str = 'clip.mp4', account: str | None = None) -> SourceMessage:
    media = Media(kind='video', file_name=name, size_bytes=1024, duration_ms=12_000, caption=caption)
    return SourceMessage(ref=SourceRef(chat, message_id, topic, account=account), media=media, album=album)


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.login()
    return w


# ---- 素材网格 --------------------------------------------------------------------------

def test_batch_never_falls_back_to_every_asset(world):
    world.collect('g-winter', msg(WINTER, 10, topic=5))
    assert world.client.get('/api/assets?batch=invalid').status_code == 422
    assert world.client.get('/api/assets?batch=00000000-0000-0000-0000-000000000001').status_code == 422


def test_repeated_intake_of_one_message_is_one_card(world):
    world.collect('g-winter', msg(WINTER, 10, topic=5))
    world.collect('g-winter', msg(WINTER, 10, topic=5))
    run(world.service.receive_dm(BotMessage(bot=BotRef(BOT, 4242, 3), media=video(), origin=SourceRef(WINTER, 10))))
    world.service.observe_relay(RelayEvent(RELAY, 501, video(), carries=SourceRef(WINTER, 10)))
    items = world.assets()
    assert len(items) == 1
    item = items[0]
    assert (item['sourceId'], item['groupId'], item['topicId']) == ('g-winter', '7001', '5')
    assert item['delivery'] == {'status': 'sent', 'lane': 'forward', 'relay': {'chatId': str(RELAY), 'messageId': 501}}
    assert len(world.source.forward_calls) == 1 and world.bot.copy_calls == []


def test_same_named_topics_in_two_groups_filter_separately(world):
    world.collect('g-winter', msg(WINTER, 10, topic=5, name='雪景.mp4'))
    world.collect('g-cut', msg(CUT, 10, topic=5, name='雪景.mp4'))
    winter = world.assets(dimension='group', source='g-winter', topic='5')
    cut = world.assets(dimension='group', source='g-cut', topic='5')
    assert [i['groupId'] for i in winter] == ['7001'] and [i['groupId'] for i in cut] == ['7002']
    assert winter[0]['id'] != cut[0]['id']
    assert world.assets(dimension='group', source='g-winter', topic='6') == []


def test_dimensions_split_channels_groups_and_unsourced_intake(world):
    world.collect('ch-north', msg(NORTH, 1))
    world.collect('g-winter', msg(WINTER, 10, topic=5))
    world.collect('g-cut', msg(CUT, 11))
    run(world.service.receive_dm(BotMessage(bot=BotRef(BOT, 4242, 3), media=video('私聊.mp4'))))
    world.service.observe_relay(RelayEvent(RELAY, 880, video('直接投递.mp4')))
    assert len(world.assets()) == 5
    assert [i['sourceId'] for i in world.assets(dimension='channel')] == ['ch-north']
    assert {i['sourceId'] for i in world.assets(dimension='group')} == {'g-winter', 'g-cut'}
    unsourced = [i for i in world.assets() if i['sourceId'] is None]
    assert sorted(i['origin'] for i in unsourced) == ['bot_dm', 'relay']


def test_pages_walk_every_asset_once_and_keep_albums_in_order(world):
    world.collect('g-winter', msg(WINTER, 1), msg(WINTER, 2))
    world.collect('g-winter', *[msg(WINTER, 20 + i, album=Album(77, i, 3)) for i in (3, 1, 2)])
    world.collect('g-winter', msg(WINTER, 30))
    seen, cursor = [], None
    while True:
        params = {'limit': 2, **({'cursor': cursor} if cursor else {})}
        body = world.client.get('/api/assets', params=params).json()
        seen += body['items']
        cursor = body['next']
        if not cursor:
            break
    assert len(seen) == 6 and len({i['id'] for i in seen}) == 6
    album = [i['album']['index'] for i in seen if i['album']]
    assert album == [1, 2, 3]
    start = next(n for n, i in enumerate(seen) if i['album'])
    assert [bool(i['album']) for i in seen[start:start + 3]] == [True, True, True]


def test_default_paging_still_splits_album_at_limit(world):
    world.collect('g-winter', *[msg(WINTER, 20 + i, album=Album(77, i, 4)) for i in (1, 2, 3, 4)])
    seen, cursor = [], None
    while True:
        params = {'limit': 2, **({'cursor': cursor} if cursor else {})}
        body = world.client.get('/api/assets', params=params).json()
        assert len(body['items']) <= 2
        seen += body['items']
        cursor = body['next']
        if not cursor:
            break
    assert len({i['id'] for i in seen}) == 4


def test_keep_albums_completes_album_at_page_tail_without_duplicates(world):
    world.collect('g-winter', msg(WINTER, 1))
    world.collect('g-winter', *[msg(WINTER, 20 + i, album=Album(55, i, 4), account='user:7200000001')
                                for i in (1, 2, 3, 4)])
    world.collect('g-winter', msg(WINTER, 30))
    seen, cursor, pages = [], None, []
    while True:
        params = {'limit': 2, 'keepAlbums': 'true', **({'cursor': cursor} if cursor else {})}
        body = world.client.get('/api/assets', params=params).json()
        pages.append(body['items'])
        seen += body['items']
        cursor = body['next']
        if not cursor:
            break
    assert len(seen) == 6 and len({i['id'] for i in seen}) == 6
    album_pages = [p for p in pages if any(i['album'] for i in p)]
    assert len(album_pages) == 1
    members = [i for i in album_pages[0] if i['album']]
    assert [i['album']['index'] for i in members] == [1, 2, 3, 4]
    assert {i['album']['key'] for i in members} == {'7001:user:7200000001:0:55'}
    assert album_pages[0][-1] in members  # 补齐遇到下一组素材即止，游标挂在最后一条相册成员上


def test_keep_albums_respects_extension_cap_and_tail_cursor(world):
    for i in range(1, 26):
        world.intake.register(
            NewAsset('source', Media('video'), ref=SourceRef(WINTER, 100 + i, account='user:7200000001'),
                     album=Album(66, i, 25)), 'forward', f'album-cap-{i}')
    first = world.client.get('/api/assets', params={'limit': 2, 'keepAlbums': 'true'}).json()
    assert len(first['items']) == 2 + 20
    assert first['next'] is not None
    second = world.client.get('/api/assets', params={'limit': 2, 'keepAlbums': 'true', 'cursor': first['next']}).json()
    seen = first['items'] + second['items']
    assert len({i['id'] for i in seen}) == 25
    assert [i['album']['index'] for i in seen] == list(range(1, 26))
    assert second['next'] is None


def test_album_key_isolates_chats_topics_and_accounts_same_group_id(world):
    world.collect('g-winter', msg(WINTER, 11, topic=5, album=Album(77, 1, 1)))
    world.collect('g-winter', msg(WINTER, 12, topic=6, album=Album(77, 1, 1)))
    world.collect('g-cut', msg(CUT, 11, topic=5, album=Album(77, 1, 1)))
    for index, account in enumerate(('user:7200000001', 'user:7200000002'), 13):
        world.intake.register(
            NewAsset('source', Media('video'), ref=SourceRef(WINTER, index, 5, account=account),
                     album=Album(77, 1, 1)), 'forward', f'album-key-isolation-{index}')
    items = [i for i in world.assets(limit=200) if i['album'] and i['album']['groupId'] == '77']
    keys = {i['album']['key'] for i in items}
    assert keys == {
        '7001::5:77',
        '7001::6:77',
        '7002::5:77',
        '7001:user:7200000001:5:77',
        '7001:user:7200000002:5:77',
    }


def test_album_key_ignores_generation_and_missing_identity(world):
    ref = SourceRef(WINTER, 5, 5, account='user:7')
    album = Album(77, 2, 3)
    first = Asset(uuid.uuid4(), 'source', Media('video'), ref=ref, album=album, generation=1)
    second = replace(first, id=uuid.uuid4(), generation=9)
    assert asset_album_key(first.ref, first.album) == asset_album_key(second.ref, second.album) == '7001:user:7:5:77'
    assert asset_album_key(SourceRef(WINTER, 5, 5), album) == '7001::5:77'
    assert asset_album_key(None, album) is None
    assert asset_album_key(ref, None) is None


def test_legacy_v2_cursor_continues_paging_without_duplicates(world):
    world.collect('g-winter', msg(WINTER, 1))
    world.collect('g-winter', *[msg(WINTER, 20 + i, album=Album(77, i, 4)) for i in (1, 2, 3, 4)])
    world.collect('g-winter', msg(WINTER, 30))
    first = world.client.get('/api/assets', params={'limit': 2}).json()
    assert first['next'].startswith('3|')
    _, kind, value, album_key, rank, last = first['next'].split('|')
    album_id = int(album_key.rsplit(':', 1)[1]) if album_key else 0
    legacy = f'2|{kind}|{value}|{album_id}|{rank}|{last}'
    assert album_id == 77  # 首屏尾部落在相册成员上，覆盖旧版相册游标分支
    seen = list(first['items'])
    cursor = legacy
    while cursor:
        body = world.client.get('/api/assets', params={'limit': 2, 'cursor': cursor}).json()
        seen += body['items']
        cursor = body['next']
        assert cursor is None or cursor.startswith('2|')
    assert len(seen) == 6 and len({i['id'] for i in seen}) == 6
    assert [i['album']['index'] for i in seen if i['album']] == [1, 2, 3, 4]


@pytest.mark.parametrize('params, status', [
    ({'source': 'g-unknown'}, 404),
    ({'source': 'ch-north', 'topic': '5'}, 422),
    ({'topic': '5'}, 422),
    ({'dimension': 'channel', 'source': 'g-winter'}, 422),
    ({'cursor': 'not-a-cursor'}, 422),
    ({'topic': '0', 'source': 'g-winter'}, 422),
])
def test_bad_filters_are_refused_not_silently_widened(world, params, status):
    assert world.client.get('/api/assets', params=params).status_code == status


def test_asset_detail_lists_every_receipt(world):
    world.source.forward_plan[(CUT, 10)] = ['unsupported_form']
    world.collect('g-cut', msg(CUT, 10))
    asset_id = world.assets()[0]['id']
    body = world.client.get(f'/api/assets/{asset_id}').json()
    assert [(r['lane'], r['status']) for r in body['receipts']] == [('forward', 'unsupported_form'), ('resend', 'sent')]
    assert world.client.get(f'/api/assets/{uuid.uuid4()}').status_code == 404


# ---- 来源配置：允许复制缺省为否 ---------------------------------------------------------

def test_allow_copy_defaults_to_no_and_only_cut_allows_it(world):
    by_id = {s['id']: s for s in world.client.get('/api/sources').json()['sources']}
    assert {k: v['allowCopy'] for k, v in by_id.items()} == {'ch-north': False, 'g-winter': False, 'g-cut': True}
    assert 'peer' not in by_id['g-winter']


def test_without_allow_copy_an_unsupported_form_is_not_resent(world):
    world.source.forward_plan[(WINTER, 10)] = ['unsupported_form']
    result = world.collect('g-winter', msg(WINTER, 10))[0]
    assert result.decision == 'stop_unsupported' and world.source.resend_calls == []


@pytest.mark.parametrize('outcome', ['permission_denied', 'content_protected'])
def test_restricted_or_denied_content_is_never_resent_even_when_copy_is_allowed(world, outcome):
    world.source.forward_plan[(CUT, 10)] = [outcome]
    result = world.collect('g-cut', msg(CUT, 10))[0]
    assert result.receipt.status == outcome and world.source.resend_calls == []


def test_allow_copy_must_be_a_real_boolean(monkeypatch):
    monkeypatch.setenv('WVB_SOURCES', json.dumps([{**SOURCES[2], 'allowCopy': 'yes'}]))
    with pytest.raises(SourceConfigError, match='allowCopy'):
        load_sources()


@pytest.mark.parametrize('peer, raw', [(-1001234567890, 1234567890), (-42, 42), (7001, 7001)])
def test_bot_api_peers_are_normalised_to_raw_ids(peer, raw):
    assert raw_chat_id(peer) == raw


# ---- 鉴权与状态 ------------------------------------------------------------------------

def test_without_a_configured_admin_password_assets_and_preview_stay_closed(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, token=None)
    w.collect('g-winter', msg(WINTER, 10))
    asset_id = w.intake.list_assets(AssetQuery()).items[0].asset.id
    for response in (w.client.get('/api/assets'), w.client.get(f'/api/assets/{asset_id}/preview')):
        assert response.status_code == 401
        assert response.headers['x-wvb-auth'] == 'setup_required'
    # 首次设置之前没有任何登录入口，旧令牌登录已不存在。
    assert w.client.post('/api/session', json={'token': TOKEN}).status_code == 404
    assert w.client.get('/api/session').status_code == 404
    assert w.locator.calls == []


def test_login_sets_an_httponly_cookie_and_logout_closes_access(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    response = w.client.get('/api/assets')
    assert response.status_code == 401 and response.headers['x-wvb-auth'] == 'required'
    assert w.client.post('/api/session', json={'token': 'wrong-token-wrong-token'}).status_code == 401
    login = w.client.post('/api/session', json={'token': TOKEN})
    cookie = login.headers['set-cookie']
    assert login.status_code == 204 and 'HttpOnly' in cookie and 'SameSite=strict' in cookie
    assert TOKEN not in cookie
    assert w.client.get('/api/assets').status_code == 200
    assert w.client.get('/api/session').json() == {'configured': True, 'authenticated': True}
    w.client.delete('/api/session')
    w.client.cookies.clear()
    assert w.client.get('/api/assets').status_code == 401
    assert TestClient(w.app).get('/api/assets', headers={'Authorization': f'Bearer {TOKEN}'}).status_code == 200


def test_a_short_operator_token_is_refused_at_startup(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match='太短'):
        World(tmp_path, monkeypatch, token='short')


def test_status_says_which_data_and_transport_sources_are_live(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, media=False)
    w.login()
    assert w.client.get('/api/intake/status').json() == {
        'store': 'memory',
        'sources': {'configured': 3, 'channels': 1, 'groups': 2, 'withAccount': 3, 'allowCopy': 1},
        'transports': {'source': 'not_configured', 'bot': 'not_configured', 'topics': 'not_configured'},
        'preview': 'not_configured',
        'auth': 'configured',
    }


# ---- 预览 ------------------------------------------------------------------------------

def cached(world: World, asset_id: str, body: bytes = bytes(range(16)), ext: str = '.mp4') -> bytes:
    (world.cache / f'{asset_id}{ext}').write_bytes(body)
    return body


def test_authorization_runs_before_any_range_read(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.collect('g-winter', msg(WINTER, 10))
    w.login()
    asset_id = w.assets()[0]['id']
    cached(w, asset_id)
    w.client.cookies.clear()
    response = w.client.get(f'/api/assets/{asset_id}/preview', headers={'Range': 'bytes=0-3'})
    assert response.status_code == 401 and 'content-range' not in response.headers
    assert response.headers['cache-control'] == 'private, no-store'
    assert w.locator.calls == []


def test_an_authorized_range_streams_the_server_copy(world):
    world.collect('g-winter', msg(WINTER, 10))
    asset_id = world.assets()[0]['id']
    body = cached(world, asset_id)
    response = world.client.get(f'/api/assets/{asset_id}/preview', headers={'Range': 'bytes=2-5'})
    assert response.status_code == 206
    assert response.headers['content-range'] == f'bytes 2-5/{len(body)}'
    assert response.headers['content-type'] == 'video/mp4'
    assert response.content == body[2:6]
    head = world.client.head(f'/api/assets/{asset_id}/preview')
    assert head.status_code == 200 and head.headers['content-length'] == str(len(body))
    assert world.client.get(f'/api/assets/{asset_id}/preview', headers={'Range': 'bytes=99-'}).status_code == 416


def test_preview_never_falls_back_to_anything_but_the_server_copy(world):
    world.collect('g-winter', msg(WINTER, 10))
    asset_id = world.assets()[0]['id']
    missing = world.client.get(f'/api/assets/{asset_id}/preview')
    assert missing.status_code == 503 and '还没有缓存' in missing.json()['detail']
    assert world.client.get(f'/api/assets/{uuid.uuid4()}/preview').status_code == 404


def test_without_a_media_source_preview_says_so(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, media=False)
    w.login()
    w.collect('g-winter', msg(WINTER, 10))
    response = w.client.get(f'/api/assets/{w.assets()[0]["id"]}/preview')
    assert response.status_code == 503 and 'WVB_MEDIA_CACHE_DIR' in response.json()['detail']


def test_media_from_a_source_no_longer_configured_is_refused(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.login()
    run(IntakeService(w.intake, relay_chat_id=RELAY, source=w.source).collect(
        policy_for(SourceRegistry(load_sources({'WVB_SOURCES': json.dumps(
            [{'id': 'g-gone', 'kind': 'group', 'name': '已移除', 'peer': -GONE,
              'account': 'user:1'}])})).get('g-gone')),
        [msg(GONE, 10, account='user:1')]))
    asset_id = w.assets()[0]['id']
    cached(w, asset_id)
    response = w.client.get(f'/api/assets/{asset_id}/preview')
    assert response.status_code == 403 and '授权配置' in response.json()['detail']
    assert w.locator.calls == []


# ---- 字段：试跑、应用、人工修改 ---------------------------------------------------------

CATEGORY = {'kind': 'enum', 'multiple': True, 'options': [{'id': 'snow', 'label': '雪景', 'aliases': ['雪']}]}
RULES = [
    {'id': 'kw-snow', 'fieldKey': 'category', 'kind': 'keyword', 'pattern': '雪景'},
    {'id': 'day', 'fieldKey': 'source_updated_on', 'kind': 'regex',
     'pattern': r'(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日\s*更新'},
]


@pytest.fixture
def asset(world):
    world.collect('g-winter', msg(WINTER, 10, caption='【阿禾】雪景外景｜2026年12月06日更新'))
    return world.assets()[0]['id']


def fields(world, asset_id):
    return world.client.get(f'/api/assets/{asset_id}/fields').json()


def apply(world, asset_id, base):
    return world.client.post(f'/api/assets/{asset_id}/fields/apply',
                             json={'baseRevision': base, 'rules': RULES, 'fields': {'category': CATEGORY}})


def test_a_trial_run_reads_the_latest_state_and_writes_nothing(world, asset):
    response = world.client.post(f'/api/assets/{asset}/fields/preview',
                                 json={'rules': RULES, 'fields': {'category': CATEGORY}})
    body = response.json()
    assert response.status_code == 200, body
    assert body['revision'] == 0
    assert body['candidates']['category']['value'] == ['snow']
    assert body['candidates']['source_updated_on']['value'] == '2026-12-06'
    assert body['candidates']['source_updated_on']['evidence'][0]['matchedText'] == '2026年12月06日更新'
    assert fields(world, asset) == {'revision': 0, 'fields': {}}


def test_apply_saves_the_patch_against_the_same_revision(world, asset):
    body = apply(world, asset, 0).json()
    assert body['revision'] == 1 and body['applied'] == ['category', 'source_updated_on']
    assert body['fields']['source_updated_on'] == {
        'value': '2026-12-06', 'locked': False, 'evidence': body['fields']['source_updated_on']['evidence']}
    again = apply(world, asset, 1).json()  # 同样的规则、没有变化：不升修订号
    assert again['revision'] == 1 and again['applied'] == []


def test_an_old_trial_run_cannot_overwrite_a_later_manual_edit(world, asset):
    trial = world.client.post(f'/api/assets/{asset}/fields/preview', json={'rules': RULES}).json()
    manual = world.client.put(f'/api/assets/{asset}/fields/source_updated_on',
                              json={'baseRevision': trial['revision'], 'value': '2026-12-01'})
    assert manual.json()['revision'] == 1
    stale = apply(world, asset, trial['revision'])
    assert stale.status_code == 409 and stale.json()['currentRevision'] == 1
    fresh = apply(world, asset, 1).json()
    assert fresh['fields']['source_updated_on'] == {'value': '2026-12-01', 'locked': True, 'evidence': []}
    assert 'source_updated_on' not in fresh['applied']
    assert fresh['fields']['category']['value'] == ['snow']


def test_a_manual_clear_stays_cleared(world, asset):
    apply(world, asset, 0)
    cleared = world.client.put(f'/api/assets/{asset}/fields/category', json={'baseRevision': 1, 'value': None})
    assert cleared.json()['fields']['category'] == {'value': None, 'locked': True, 'evidence': []}
    after = apply(world, asset, 2).json()
    assert after['fields']['category']['value'] is None and 'category' not in after['applied']


def test_two_applies_from_the_same_revision_save_once(world, asset):
    assert apply(world, asset, 0).status_code == 200
    assert apply(world, asset, 0).status_code == 409


def test_unlocking_lets_rules_fill_the_field_again(world, asset):
    world.client.put(f'/api/assets/{asset}/fields/category', json={'baseRevision': 0, 'value': None})
    world.client.put(f'/api/assets/{asset}/fields/category', json={'baseRevision': 1, 'value': None, 'locked': False})
    assert apply(world, asset, 2).json()['fields']['category']['value'] == ['snow']


@pytest.mark.parametrize('path, body, status', [
    ('fields/Bad-Key', {'baseRevision': 0, 'value': 'x'}, 422),
    ('fields/category', {'baseRevision': 0, 'value': [1, 2]}, 422),
    ('fields/category', {'baseRevision': -1, 'value': 'x'}, 422),
])
def test_bad_manual_edits_are_refused(world, asset, path, body, status):
    assert world.client.put(f'/api/assets/{asset}/{path}', json=body).status_code == status


def test_fields_of_an_unknown_asset_are_404_and_need_login(world):
    assert world.client.get(f'/api/assets/{uuid.uuid4()}/fields').status_code == 404
    world.client.cookies.clear()
    assert world.client.post(f'/api/assets/{uuid.uuid4()}/fields/preview', json={'rules': []}).status_code == 401
