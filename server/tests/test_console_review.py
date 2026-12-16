import os
import re
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app.migrate import MIGRATIONS_DIR, discover, migrate, validate_schema

ROOT = Path(__file__).resolve().parents[2]
GRANTS = ROOT / 'deploy/test-env/postgres-grants.sql'


def test_publisher_schema_only_access_survives_upgrade():
    migrations = discover()
    hashes = {v: digest for v, digest, _ in migrations}
    assert hashes['0025_service_connections'] == '58358d0c4540a475a7df809278624b7bca569df8765e3f6bba0ebed39c34339f'
    assert hashes['0026_console_sources'] == '37b3377181e47627e2e4c8b4ee71e5c0afb006fe7e3b307c5d8bfebdc2d7f1fd'
    for script in ('\n'.join(text for version, _, text in migrations if version[:4] > '0026'), GRANTS.read_text('utf8')):
        grants = re.findall(r'GRANT\s+(.+?)\s+ON\s+([^;]+?)\s+TO wvb_publish;',script,re.I)
        for table in ('service_secrets','console_sources'):
            assert [kind for kind,tables in grants if table in re.split(r',\s*',tables)] == ['REFERENCES']


@pytest.mark.parametrize('prior',[0,24,26])
def test_pg_publisher_schema_and_heartbeat(prior,tmp_path,monkeypatch):
    from app.connection_settings import ServiceStore, run_checks
    from app.publish_pg.repository import PostgresPublishStore
    from app.publish_capability import PublishCapability, PublishTarget
    from app.config import Settings
    dsn=os.getenv('WVB_TEST_DATABASE_URL')
    if not dsn:
        pytest.skip('WVB_TEST_DATABASE_URL not set')
    name='review_'+uuid4().hex
    schema=sql.Identifier(name)
    with psycopg.connect(dsn,autocommit=True) as admin:
        if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname='wvb_publish'").fetchone():
            pytest.skip('requires isolated wvb_publish role')
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(schema))
        try:
            isolated=make_conninfo(dsn,options=f'-c search_path={name}')
            if prior:
                for path in MIGRATIONS_DIR.glob('*.sql'):
                    if int(path.name[:4])<=prior:
                        (tmp_path/path.name).write_bytes(path.read_bytes())
                migrate(isolated,tmp_path)
            migrate(isolated)
            assert migrate(isolated)==[]
            with psycopg.connect(isolated,autocommit=True,row_factory=dict_row) as conn:
                conn.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO wvb_publish').format(schema))
                grants=GRANTS.read_text('utf8')
                for stmt in re.findall(r'GRANT [^;]+ TO wvb_publish;',grants):
                    if not any(t in stmt for t in ('service_secrets','console_sources')):conn.execute(stmt)
                conn.execute("UPDATE service_config SET checks='{\"original\":\"pending\"}'")
                conn.execute('SET ROLE wvb_publish')
                validate_schema(conn)
                for table in ('service_secrets','console_sources'):
                    assert not conn.execute("SELECT has_any_column_privilege(%s,'SELECT') AS readable",(table,)).fetchone()['readable']
                settings=Settings('offline',tmp_path)
                worker=ServiceStore(lambda:nullcontext(conn),'publish')
                assert worker.read()[0]==0
                store=PostgresPublishStore(conn)
                key=uuid4()
                cap=PublishCapability(target=PublishTarget.from_settings(settings),configured=False,draft=False,
                                      download=False,publication=False,url_routes=[])
                store.start_capability(key,cap,45)
                assert store.renew_capability(key,cap,45)
                monkeypatch.setattr('app.connection_settings.read_probe',lambda *_:'readable')
                run_checks(worker,settings)
                assert worker.check(0)['original']=='readable'
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))


@pytest.mark.parametrize('path',['server/compose.yaml','deploy/test-env/docker-compose.test.yml'])
def test_compose_limits_service_keyring_to_api_and_publish(path):
    yaml=pytest.importorskip('yaml')
    services=yaml.safe_load((ROOT/path).read_text('utf8'))['services']
    key='WVB_SERVICE_CONFIG_KEYS'
    assert {name:s['environment'][key] for name,s in services.items() if key in s.get('environment',{})}=={
        role:'${WVB_SERVICE_CONFIG_KEYS:-}' for role in ('api','publish')}
