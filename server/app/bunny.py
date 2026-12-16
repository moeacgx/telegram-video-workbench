"""Explicit per-person Bunny routing and an offline Bunny client."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg.types.json import Jsonb

from .site_metadata import NoRedirect


class MissingCollection(ValueError):
    pass


@dataclass(frozen=True)
class CollectionMatch:
    state: str
    collection_id: str | None = None


def collection_name(name: str) -> str:
    return normalize('NFC', name.strip())


def match_collection(name: str, rows: Sequence[dict], mappings: Mapping[str, str], *,
                     person_id: str | None = None) -> CollectionMatch:
    saved = mappings.get(person_id) if person_id is not None else None
    if saved and any(row['id'] == saved for row in rows):
        return CollectionMatch('bound', saved)
    exact = [row['id'] for row in rows if collection_name(row['name']) == collection_name(name)]
    if not exact:
        return CollectionMatch('missing')
    if len(exact) != 1:
        return CollectionMatch('ambiguous')
    if exact[0] in mappings.values():
        return CollectionMatch('occupied')
    return CollectionMatch('matched', exact[0])


def route_collection(person_id: str | None, mappings: Mapping[str, str]) -> str:
    if not person_id:
        raise MissingCollection('请选择本作品的 Bunny 路由网红。')
    collection = mappings.get(person_id, '').strip()
    if not collection:
        raise MissingCollection('所选网红未配置 Bunny 目录；请拉取目录以自动匹配，或按网红名创建 / 手动指定。')
    return collection


class MockBunny:
    def list_collections(self, library: str, created: Sequence[dict] = ()) -> list[dict]:
        seeded = json.loads(Path(__file__).with_name('mock_bunny_collections.json').read_bytes())
        return [*seeded, *created]

    def create_collection(self, library: str, person_id: str, name: str) -> str:
        if not name.strip():
            raise ValueError('网红名不能为空。')
        return str(uuid5(NAMESPACE_URL, f'wvb-mock-collection:{library}:{person_id}'))

    def upload_episode(self, library: str, collection_id: str, episode_id: str, original_version: str):
        if not collection_id.strip():
            raise MissingCollection('未配置 Bunny 目录。')
        video_id = str(uuid5(NAMESPACE_URL, f'wvb-mock-video:{library}:{collection_id}:{episode_id}:{original_version}'))
        return {'collectionId': collection_id, 'videoId': video_id}


class BunnyStream:
    """Server-only Stream collections adapter. No network access until explicitly configured."""

    def __init__(self, access_key: str):
        self.access_key = access_key

    def _request(self, library: str, *, query=None, data=None):
        if not library.isascii() or not library.isdecimal():
            raise ValueError('invalid Bunny Stream library ID')
        url = f'https://video.bunnycdn.com/library/{library}/collections'
        if query:
            url += '?' + urlencode(query)
        req = Request(url, data=data, headers={'AccessKey': self.access_key, 'Accept': 'application/json',
                                               'Content-Type': 'application/json'})
        with build_opener(NoRedirect()).open(req, timeout=6) as response:
            payload = response.read(2 * 1024 * 1024 + 1)
        if len(payload) > 2 * 1024 * 1024:
            raise ValueError('Bunny collections response is too large')
        return json.loads(payload)

    @staticmethod
    def _collection(row) -> dict:
        if not isinstance(row, dict) or not isinstance(row.get('guid'), str) or not isinstance(row.get('name'), str) or not row['name'].strip():
            raise ValueError('invalid Bunny collection')
        return {'id': str(UUID(row['guid'])), 'name': row['name']}

    def list_collections(self, library: str) -> list[dict]:
        rows: dict[str, dict] = {}
        for page in range(1, 101):
            result = self._request(library, query={'page': page, 'itemsPerPage': 100})
            if not isinstance(result, dict) or not isinstance(result.get('items'), list) or type(result.get('totalItems')) is not int or result['totalItems'] < 0:
                raise ValueError('invalid Bunny collection page')
            for item in result['items']:
                row = self._collection(item)
                rows[row['id']] = row
            if len(rows) >= result['totalItems']:
                return list(rows.values())
            if not result['items']:
                break
        raise ValueError('Bunny collection listing did not complete')

    def create_collection(self, library: str, name: str) -> dict:
        return self._collection(self._request(library, data=json.dumps({'name': name}).encode('utf-8')))


def read_mappings(conn, library: str) -> dict[str, str]:
    return {row['person_id']: row['collection_id'] for row in conn.execute(
        'SELECT person_id, collection_id FROM bunny_person_collections WHERE library = %s', (library,))}


def list_mock_collections(conn, library: str) -> list[dict]:
    created = list(conn.execute('SELECT collection_id AS id, name FROM bunny_mock_collections WHERE library = %s ORDER BY name, collection_id', (library,)))
    return MockBunny().list_collections(library, created)


def bind_collection(conn, library: str, person_id: str, collection_id: str) -> None:
    conn.execute('INSERT INTO bunny_person_collections (library, person_id, collection_id) VALUES (%s, %s, %s) '
                 'ON CONFLICT (library, person_id) DO UPDATE SET collection_id = EXCLUDED.collection_id',
                 (library, person_id, collection_id))


def lock_collections(conn, library: str) -> None:
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ('wvb:bunny:' + library,))


def lock_stream_collections(conn, library: str) -> None:
    # 外层使用专用连接，会话锁覆盖拉取、意图提交及远端创建，关闭连接即释放。
    conn.execute('SELECT pg_advisory_lock(hashtextextended(%s, 0))', ('wvb:bunny:' + library,))


def read_creations(conn, library: str, person_id: str, name: str):
    return conn.execute(
        'SELECT person_id, name, previous_ids, collection_id FROM bunny_collection_creations '
        'WHERE library = %s AND (person_id = %s OR (name = %s AND collection_id IS NULL)) '
        'ORDER BY (person_id = %s) DESC', (library, person_id, collection_name(name), person_id)).fetchall()


def creation_candidates(creation, rows):
    return {row['id'] for row in rows
            if collection_name(row['name']) == creation['name'] and row['id'] not in creation['previous_ids']}


def start_creation(conn, library: str, person_id: str, name: str, rows) -> None:
    name = collection_name(name)
    previous_ids = [row['id'] for row in rows]
    row = conn.execute('INSERT INTO bunny_collection_creations (library, person_id, name, previous_ids) '
                       'VALUES (%s, %s, %s, %s) ON CONFLICT (library, person_id) DO UPDATE '
                       'SET name = EXCLUDED.name, previous_ids = EXCLUDED.previous_ids, collection_id = NULL '
                       'WHERE bunny_collection_creations.collection_id IS NOT NULL RETURNING person_id',
                       (library, person_id, name, Jsonb(previous_ids))).fetchone()
    if row is None:
        raise ValueError('Bunny 目录创建意图已存在。')


def finish_creation(conn, library: str, person_id: str, collection_id: str) -> None:
    conn.execute("UPDATE bunny_collection_creations SET collection_id = %s, previous_ids = '[]'::jsonb "
                 'WHERE library = %s AND person_id = %s AND collection_id IS NULL',
                 (collection_id, library, person_id))
    bind_collection(conn, library, person_id, collection_id)


def resolve_and_bind(conn, library: str, person_id: str, name: str, rows: Sequence[dict]) -> CollectionMatch:
    """Call in a transaction, with a successfully fetched complete collection list."""
    lock_collections(conn, library)
    mappings = read_mappings(conn, library)
    match = match_collection(name, rows, mappings, person_id=person_id)
    if match.state == 'bound':
        return match
    for creation in read_creations(conn, library, person_id, name):
        if creation['person_id'] != person_id:
            return CollectionMatch('reconcile')
        if creation['collection_id'] is None:
            candidates = creation_candidates(creation, rows)
            if len(candidates) == 1 and (target := next(iter(candidates))) not in mappings.values():
                finish_creation(conn, library, person_id, target)
                return CollectionMatch('matched', target)
            return CollectionMatch('reconcile')
        if creation['collection_id'] == mappings.get(person_id):
            return CollectionMatch('reconcile')  # 已确认的绑定可能暂时未出现在 Bunny 列表中。
    if match.state == 'matched':
        bind_collection(conn, library, person_id, match.collection_id)
    return match
