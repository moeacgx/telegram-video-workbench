from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPException as RemoteProtocolError
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from . import store
from .bunny import (BunnyStream, MockBunny, bind_collection, collection_name, creation_candidates, finish_creation,
                    list_mock_collections, lock_collections, lock_stream_collections, read_creations, read_mappings,
                    resolve_and_bind, start_creation)
from .drafts import SLOT
from .site_metadata import SiteId, read_catalog


class MappingIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    collectionId: UUID


class UploadIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(strict=True, ge=1)


def push_router(settings, db, authorize):
    router = APIRouter(prefix='/api/push', dependencies=[Depends(authorize)])
    bunny = MockBunny()
    def directory():
        return settings.bunny_library, BunnyStream(settings.bunny_access_key) if settings.bunny_access_key else None

    def catalog():
        if not settings.operator_token and not (settings.site_base_url and settings.site_script_token):
            raise HTTPException(503, '未连接站点目录，请检查服务连接。')
        try:
            return read_catalog(settings.site_base_url, settings.site_script_token)
        except (ValueError, OSError):
            raise HTTPException(502, '站点目录读取失败，请重试。') from None

    @router.get('/metadata')
    def metadata(response: Response):
        response.headers['Cache-Control'] = 'private, no-store'
        return catalog()

    def collections():
        library,stream=directory()
        if not settings.operator_token and (stream is None or not library.isdecimal()):
            raise HTTPException(503, '未连接 Bunny 目录，请检查服务连接。')
        if stream is None:
            with db() as conn:
                return list_mock_collections(conn, library)
        try:
            return stream.list_collections(library)
        except (ValueError, OSError, RemoteProtocolError):
            raise HTTPException(502, 'Bunny 目录读取失败，请重试。') from None

    @router.get('/bunny/collections')
    def list_collections(response: Response, editor: bool = False):
        response.headers['Cache-Control'] = 'private, no-store'
        rows = collections()
        if not editor:
            return {'collections': rows}
        library = settings.bunny_library
        with db() as conn:
            mappings = read_mappings(conn, library)
        return {'collections': rows, 'library': library, 'mappings': mappings}

    def person_name(person_id):
        if not (name := catalog().person_name(person_id)):
            raise HTTPException(422, '目录中没有这位可用的网红。')
        return name

    def resolve(conn, rows, person_id, name):
        return resolve_and_bind(conn, settings.bunny_library, person_id, name, rows)

    @contextmanager
    def directory_session():
        library,stream=directory()
        if not settings.operator_token and (stream is None or not library.isdecimal()):
            raise HTTPException(503, '未连接 Bunny 目录，请检查服务连接。')
        with db() as conn:
            if stream is not None:
                lock_stream_collections(conn, library)
                yield conn, collections()
            else:
                with conn.transaction():
                    lock_collections(conn, library)
                    yield conn, list_mock_collections(conn, library)

    @router.post('/bunny/collections/match/{person_id}')
    def pull_and_match(person_id: SiteId, editor: bool = False):
        library=settings.bunny_library
        name = person_name(person_id)
        with directory_session() as (conn, rows), conn.transaction():
            match = resolve(conn, rows, person_id, name)
            result = {'collections': rows, 'state': match.state, 'collectionId': match.collection_id}
            if editor:
                result.update(library=library, mappings=read_mappings(conn, library))
            if match.state == 'reconcile':
                own = next((row for row in read_creations(conn, library, person_id, name)
                            if row['person_id'] == person_id and row['collection_id'] is None), None)
                result['candidateIds'] = sorted(creation_candidates(own, rows) - set(read_mappings(conn, library).values())) if own else []
        return result

    @router.put('/bunny/collections/{person_id}')
    def set_mapping(person_id: SiteId, body: MappingIn):
        library=settings.bunny_library
        name = person_name(person_id)
        target = str(body.collectionId)
        with directory_session() as (conn, rows), conn.transaction():
            selected = next((row for row in rows if row['id'] == target), None)
            if selected is None:
                raise HTTPException(422, '请从已拉取的 Bunny 目录中指定。')
            match = resolve(conn, rows, person_id, name)
            if match.collection_id and match.collection_id != target:
                raise HTTPException(409, '已有有效目录，请重新拉取。')
            if any(key != person_id and value == target for key, value in read_mappings(conn, library).items()):
                raise HTTPException(409, '该 Bunny 目录已绑定到另一位网红。')
            creations = [row for row in read_creations(conn, library, person_id, selected['name']) if row['collection_id'] is None]
            if any(row['person_id'] != person_id and target in creation_candidates(row, rows) for row in creations):
                raise HTTPException(409, '该目录仍在与另一位网红的创建回执核对，请重新拉取。')
            for creation in creations:
                if creation['person_id'] == person_id:
                    if target not in creation_candidates(creation, rows):
                        raise HTTPException(409, '创建回执待核对，请选择该次创建后出现的同名目录。')
                    finish_creation(conn, library, person_id, target)
                    return {'collectionId': target}
            bind_collection(conn, library, person_id, target)
        return {'collectionId': target}

    @router.post('/bunny/collections/{person_id}')
    def create_mapping(person_id: SiteId):
        library,stream=directory()
        name = person_name(person_id)
        with directory_session() as (conn, rows):
            with conn.transaction():
                match = resolve(conn, rows, person_id, name)
                if match.collection_id:
                    return {'collectionId': match.collection_id, 'name': name, 'created': False}
                if match.state == 'ambiguous':
                    raise HTTPException(409, '已有多个同名目录，请手动指定。')
                if match.state == 'reconcile':
                    raise HTTPException(409, 'Bunny 创建结果待核对，请重新拉取目录。')
                if stream is None:
                    target = bunny.create_collection(library, person_id, name)
                    conn.execute('INSERT INTO bunny_mock_collections (library, collection_id, name) VALUES (%s, %s, %s) '
                                 'ON CONFLICT (library, collection_id) DO NOTHING', (library, target, name))
                    bind_collection(conn, library, person_id, target)
                    return {'collectionId': target, 'name': name, 'created': True}
                # 提交意图后才发送 POST。进程中断时，下一次操作只根据目录读回核对。
                start_creation(conn, library, person_id, name, rows)
            try:
                created = stream.create_collection(library, name)
                if collection_name(created['name']) != collection_name(name) or any(row['id'] == created['id'] for row in rows):
                    raise ValueError('Bunny 创建回执无法核验。')
            except (ValueError, OSError, RemoteProtocolError):
                raise HTTPException(409, '无法确认 Bunny 目录创建结果。请重新拉取目录以核对回执。') from None
            with conn.transaction():
                if created['id'] in read_mappings(conn, library).values():
                    raise HTTPException(409, 'Bunny 创建返回了已有绑定，请重新拉取目录以核对。')
                finish_creation(conn, library, person_id, created['id'])
            return {'collectionId': created['id'], 'name': name, 'created': True}

    @router.post('/bunny/simulate/{slot}')
    def simulate(slot: str, body: UploadIn):
        library=settings.bunny_library
        if not SLOT.fullmatch(slot):
            raise HTTPException(404, '没有这个草稿槽位。')
        with db() as conn, conn.transaction():
            conn.execute('SELECT id FROM drafts WHERE slot = %s FOR SHARE', (slot,))
            saved = store.load_draft(conn, slot)
        if saved is None or saved[0] != body.version:
            raise HTTPException(409, '草稿版本已变化，请保存后重试。')
        draft = saved[2]
        try:
            collection = draft.direct_collection(library)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if not collection and not draft.bunnyPersonId:
            raise HTTPException(422, '请在「发布选项」选择 Bunny 合集。')
        name = person_name(draft.bunnyPersonId) if draft.bunnyPersonId else None
        with directory_session() as (conn, rows), conn.transaction():
            current = conn.execute('SELECT id, version FROM drafts WHERE slot = %s FOR SHARE', (slot,)).fetchone()
            if current is None or current['id'] != draft.id or current['version'] != body.version:
                raise HTTPException(409, '草稿版本已变化，请保存后重试。')
            if collection and not any(row['id'] == collection for row in rows):
                raise HTTPException(422, '所选 Bunny 合集已失效，请重新选择。')
            if draft.bunnyPersonId:
                collection = resolve(conn, rows, draft.bunnyPersonId, name).collection_id
            if collection is None:
                raise HTTPException(422, '没有可用的 Bunny 目录绑定；请拉取目录或手动指定。')
        uploaded = [bunny.upload_episode(library, collection, str(e.id), e.asset) for e in draft.episodes]
        return {'mode': 'mock', 'collectionId': collection, 'payload': {
            **(draft.metadata.model_dump(exclude_none=True, mode='json') if draft.metadata else {}),
            'episodes': [{'sourceEpisodeKey': str(e.id), 'episodeNumber': i, 'title': e.title if e.title.strip() or draft.mode != 'single' else draft.title, 'bunnyVideoId': row['videoId']}
                         for i, (e, row) in enumerate(zip(draft.episodes, uploaded), 1)],
        }}

    return router
