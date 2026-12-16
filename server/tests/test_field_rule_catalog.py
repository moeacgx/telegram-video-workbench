"""用进程内 HTTP 和模拟收件资料覆盖共用字段、作用域、批次和人工锁。"""
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.asset_fields import MemoryFieldStore
from app.assets_api import AssetsWiring, OperatorAuth, create_assets_router, memory_stores
from app.field_rules.catalog import CatalogConflict, CatalogIn, PgCatalog
from app.intake import Media, MemoryIntakeStore, NewAsset, SourceRef, forward_key
from app.migrate import discover
from app.topics import Source, SourceRegistry

TOKEN = 'synthetic-rules-operator-token'
BASE = '/api/field-rules'
DATE = r'(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日更新'


def rule(identifier, field='scene', pattern='外景', **extra):
    return {'id': identifier, 'fieldKey': field, 'kind': 'keyword', 'pattern': pattern, **extra}


def config():
    return {'baseRevision': 0, 'fields': {
        'scene': {'label': '场景', 'kind': 'text'},
        'person': {'label': '博主', 'kind': 'enum', 'multiple': True, 'options': [
            {'id': 'p01', 'label': '阿禾', 'aliases': ['禾子']},
        ]},
    }, 'rules': [
        rule('global', value='通用外景', priority=5),
        rule('winter', value='冬日外景', sourceId='winter', priority=5),
        rule('forest', value='森林外景', sourceId='forest', priority=50),
        rule('person', 'person', r'【(?P<value>[^】]+)】', kind='regex', input='source_title'),
        rule('date', 'source_updated_on', DATE, kind='regex'),
    ]}


@pytest.fixture
def world():
    intake, fields = MemoryIntakeStore(), MemoryFieldStore()
    sources = SourceRegistry([Source('winter', 'group', '模拟冬日', 8201), Source('forest', 'group', '模拟森林', 8202)])
    app = FastAPI()
    operator = OperatorAuth(TOKEN)
    app.include_router(create_assets_router(AssetsWiring(memory_stores(intake, fields), 'memory', sources,
                                                       operator, None, {}, legacy=operator)))
    with TestClient(app) as client:
        def register(chat, mid=1, text='【禾子】外景\n2026年12月06日更新'):
            ref = SourceRef(chat, mid)
            media = Media('video', '模拟素材.mp4', caption=text)
            return str(intake.register(NewAsset('source', media, ref), 'forward', forward_key(ref)).asset.id)

        yield client, fields, register


def login(client):
    assert client.post('/api/session', json={'token': TOKEN}).status_code == 204


def save(client, body=None):
    return client.put(BASE, json=body if body is not None else config())


def trial(client, *ids):
    response = client.post(f'{BASE}/batch/preview', json={'assetIds': ids})
    assert response.status_code == 200, response.text
    return response.json()


def apply(client, preview, rows=None):
    rows = preview['items'] if rows is None else rows
    return client.post(f'{BASE}/batch/apply', json={'catalogRevision': preview['catalogRevision'], 'items': [
        {'assetId': row['assetId'], 'baseRevision': row['revision'], 'proof': row['proof']} for row in rows
    ]})


def test_catalog_reloads_across_sessions_and_rejects_stale_config(world):
    client, _, _ = world
    assert client.get(BASE).status_code == 401
    login(client)
    empty = client.get(BASE).json()
    assert empty['revision'] == 0 and empty['fields']['source_updated_on']['kind'] == 'date'
    assert {source['id'] for source in empty['sources']} == {'winter', 'forest'}
    saved = save(client)
    assert saved.status_code == 200, saved.text
    assert saved.json()['revision'] == 1
    client.cookies.clear()
    login(client)
    assert client.get(BASE).json() == saved.json()
    assert save(client).status_code == 409
    accepted = save(client, {**config(), 'baseRevision': 1})
    assert accepted.json()['revision'] == 1
    changed_type = config()
    changed_type['baseRevision'] = 1
    changed_type['fields']['scene']['multiple'] = True
    assert save(client, changed_type).status_code == 422


@pytest.mark.parametrize('change, status, expected', [
    (lambda body: body['rules'].append(rule('bad', sourceId='forged')), 403, '未在服务端授权'),
    (lambda body: body['rules'].append(rule('bad', pattern='[', kind='regex')), 422, '正则无效'),
    (lambda body: body['rules'].append(rule('bad', pattern='    ')), 422, '空值'),
    (lambda body: body['rules'].append(rule('bad', field='missing')), 422, '目标字段不存在'),
    (lambda body: body['rules'].append(rule('global')), 422, 'ID 重复'),
    (lambda body: body['rules'].append(rule('bad', 'source_updated_on', value='2026-02-30')), 422, '日历日期'),
    (lambda body: body['rules'].append(rule('bad', 'person', value='不存在')), 422, '已配置选项'),
    (lambda body: body['fields']['person']['options'].append({'id': 'p02', 'label': '禾子'}), 422, '别名'),
    (lambda body: body['fields'].update({'source_updated_on': {'label': '源日期', 'kind': 'text'}}), 422, '内置字段'),
    (lambda body: body['rules'].extend(rule(f'extra-{n}') for n in range(64)), 422, '合计最多'),
])
def test_configuration_validation_is_read_only_on_failure(world, change, status, expected):
    client, _, _ = world
    login(client)
    body = config()
    change(body)
    response = save(client, body)
    assert response.status_code == status, response.text
    assert expected in response.json()['detail']
    assert client.get(BASE).json()['revision'] == 0


def test_sample_uses_configured_input_and_reports_evidence_and_bad_dates(world):
    client, _, _ = world
    login(client)
    assert save(client).status_code == 200
    assert client.post(f'{BASE}/sample', json={'sourceId': 'forged', 'sourceText': '外景'}).status_code == 403
    assert client.post(f'{BASE}/sample', json={'sourceText': ' '}).status_code == 422
    assert client.post(f'{BASE}/sample', json={'sourceText': '甲' * 8193}).status_code == 422
    response = client.post(f'{BASE}/sample', json={'sourceText': '外景 2026年02月30日更新',
                                                  'sourceTitle': '【禾子】', 'sourceId': 'winter'}).json()
    assert response['candidates']['scene']['value'] == '冬日外景'
    assert response['candidates']['person']['value'] == ['p01']
    assert response['candidates']['person']['evidence'][0]['input'] == 'source_title'
    assert [hit['evidence']['ruleId'] for hit in response['hits'] if hit['fieldKey'] == 'scene'] == ['winter', 'global']
    invalid, = response['diagnostics']
    assert invalid['code'] == 'invalid_date' and invalid['evidence']['matchedText'] == '2026年02月30日更新'


def test_batch_uses_server_material_and_refuses_unreadable_sources(world):
    client, fields, register = world
    winter, forest, denied, missing = register(8201), register(8202), register(8203), str(uuid4())
    assert client.post(f'{BASE}/batch/preview', json={'assetIds': [winter]}).status_code == 401
    login(client)
    assert save(client).status_code == 200
    assert client.put(f'/api/assets/{winter}/title', json={'baseRevision': 0, 'title': '当前标题'}).status_code == 200
    preview = trial(client, winter, denied, missing, forest)
    a, b, c, d = preview['items']
    assert [item['assetId'] for item in preview['items']] == [winter, denied, missing, forest]
    assert [item['status'] for item in (a, b, c, d)] == ['previewed', 'forbidden', 'missing', 'previewed']
    assert 'proof' not in b and 'title' not in b
    assert a['title'] == '当前标题' and a['candidates']['person']['value'] == ['p01']
    assert a['candidates']['scene']['value'] == '冬日外景' and d['candidates']['scene']['value'] == '森林外景'
    legacy = client.post(f'/api/assets/{winter}/fields/preview', json={
        'fields': {'scene': {'kind': 'text'}},
        'rules': [rule('filename', pattern='模拟素材', input='source_title')],
    })
    assert legacy.json()['candidates']['scene']['value'] == '模拟素材'
    assert fields.load(UUID(winter)).revision == 0
    assert client.get(f'/api/assets/{denied}/fields').status_code == 403
    assert client.post(f'/api/assets/{denied}/fields/preview', json={'rules': []}).status_code == 403
    assert client.put(f'/api/assets/{denied}/fields/scene', json={'baseRevision': 0, 'value': None}).status_code == 403
    response = apply(client, preview, [d, a, {**a, 'assetId': denied}])
    assert response.status_code == 200, response.text
    assert [(item['assetId'], item['status']) for item in response.json()['items']] == [
        (forest, 'applied'), (winter, 'applied'), (denied, 'forbidden')]
    picked = fields.load(UUID(winter)).fields
    assert picked['source_updated_on'].value == '2026-12-06'
    assert picked['source_updated_on'].evidence[0].matched_text == '2026年12月06日更新'
    assert picked['source_updated_on'].locked is False
    assert fields.load(UUID(denied)).revision == 0
    retry = trial(client, winter)
    assert apply(client, retry).json()['items'][0]['status'] == 'unchanged'
    assert fields.load(UUID(winter)).revision == 1


def test_batch_skips_a_later_manual_change_and_fresh_trial_preserves_lock(world):
    client, fields, register = world
    first, second = register(8201), register(8202)
    login(client)
    assert save(client).status_code == 200
    preview = trial(client, first, second)
    assert client.put(f'/api/assets/{first}/fields/scene', json={'baseRevision': 0, 'value': None}).status_code == 200
    assert client.put(f'/api/assets/{first}/fields/source_updated_on',
                      json={'baseRevision': 1, 'value': '2026-12-03'}).status_code == 200
    response = apply(client, preview)
    assert response.status_code == 200, response.text
    assert [row['status'] for row in response.json()['items']] == ['conflict', 'applied']
    next_preview = trial(client, first)
    item, = next_preview['items']
    assert item['candidates']['scene']['locked'] and item['candidates']['source_updated_on']['locked']
    assert item['current']['scene']['value'] is None and item['applicable'] == ['person']
    assert apply(client, next_preview).json()['items'][0]['applied'] == ['person']
    assert fields.load(UUID(first)).fields['source_updated_on'].value == '2026-12-03'
    assert fields.load(UUID(first)).fields['scene'].locked


def test_batch_rejects_substituted_proofs_changed_title_and_stale_catalog(world):
    client, fields, register = world
    first, second = register(8201), register(8202)
    login(client)
    assert save(client).status_code == 200
    previous = trial(client, first, second)
    a, b = previous['items']
    assert apply(client, previous, [{**a, 'proof': b['proof']}]).json()['items'][0]['status'] == 'conflict'
    assert client.put(f'/api/assets/{first}/title', json={'baseRevision': 0, 'title': '已修改的标题'}).status_code == 200
    assert apply(client, previous, [a]).json()['items'][0]['status'] == 'conflict'
    revised = config()
    revised.update(baseRevision=1)
    revised['rules'][0]['value'] = '调整后的规则'
    assert save(client, revised).status_code == 200
    assert apply(client, previous, [b]).status_code == 409
    assert fields.load(UUID(first)).revision == fields.load(UUID(second)).revision == 0


def test_batch_identity_bounds_and_manual_value_types(world):
    client, _, register = world
    aid = register(8201)
    login(client)
    assert save(client).status_code == 200
    for ids in [[], [aid, aid], ['bad-id'], [str(uuid4()) for _ in range(17)]]:
        assert client.post(f'{BASE}/batch/preview', json={'assetIds': ids}).status_code == 422
    preview = trial(client, aid)
    row, = preview['items']
    assert apply(client, preview, [row, row]).status_code == 422
    assert client.post(f'{BASE}/batch/apply', json={'catalogRevision': 1, 'items': [
        {'assetId': aid, 'baseRevision': True, 'proof': row['proof']},
    ]}).status_code == 422
    for key, value in [('person', ['unconfigured']), ('person', 'p01'), ('scene', ['外景']),
                       ('source_updated_on', '2026-02-30'), ('scene', '\x00')]:
        assert client.put(f'/api/assets/{aid}/fields/{key}', json={'baseRevision': 0, 'value': value}).status_code == 422


def test_postgres_catalog_contract_with_simulated_connection():
    class Connection:
        def __init__(self):
            self.row = {'revision': 0, 'configuration': {'fields': {}, 'rules': []}}
            self.calls = []

        def transaction(self):
            from contextlib import nullcontext
            return nullcontext()

        def execute(self, query, params=()):
            self.calls.append(query)
            if query.startswith('UPDATE'):
                self.row = {'revision': params[0], 'configuration': params[1].obj}
            return self

        def fetchone(self):
            return self.row

    conn = Connection()
    configuration = CatalogIn.model_validate({key: value for key, value in config().items() if key != 'baseRevision'})
    assert PgCatalog(conn).save(0, configuration).revision == 1
    assert any('FOR UPDATE' in command for command in conn.calls)
    with PgCatalog(conn).locked() as snapshot:
        assert snapshot.configuration == configuration
    assert conn.calls[-1].endswith('FOR SHARE')
    with pytest.raises(CatalogConflict):
        PgCatalog(conn).save(0, CatalogIn())
    sql = {version: content for version, _, content in discover(Path(__file__).resolve().parents[1] / 'migrations')}
    migration = sql['0018_asset_rule_catalog']
    assert 'CREATE TABLE asset_rule_catalog' in migration
    assert 'INSERT INTO asset_rule_catalog' in migration and 'GRANT SELECT ON asset_rule_catalog TO wvb_api' in migration
    assert 'GRANT REFERENCES ON asset_rule_catalog TO wvb_publish' in migration
