import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.media_preview import PreviewMedia, create_preview_router


ASSET_ID = UUID('734a46f1-9322-4c88-a5e0-b66a34df9681')
URL = f'/api/assets/{ASSET_ID}/preview'
MEDIA = bytes(range(97))


class Source:
    def __init__(self, data=MEDIA):
        self.data = data
        self.events = []
        self.pending_read = None
        self.short_read = False

    async def authorize(self, request, asset_id):
        self.events.append(('authorize', asset_id))
        session = request.cookies.get('session')
        if session is None:
            raise HTTPException(401, headers={'WWW-Authenticate': 'Bearer'})
        return session == 'allowed' and asset_id == ASSET_ID

    async def resolve(self, asset_id):
        self.events.append(('resolve', asset_id))
        return PreviewMedia(len(self.data), 'video/mp4', self.open_reader)

    @asynccontextmanager
    async def open_reader(self, start, length):
        self.events.append(('open', start, length))
        cursor = start

        async def read(limit):
            nonlocal cursor
            assert 0 < limit <= min(8, start + length - cursor)
            self.events.append(('read', cursor, limit))
            if self.pending_read is not None:
                self.pending_read.set()
                await asyncio.Future()
            if self.short_read:
                return b''
            chunk = self.data[cursor:cursor + limit]
            cursor += len(chunk)
            return chunk

        try:
            yield SimpleNamespace(read=read)
        finally:
            await asyncio.sleep(0)  # Cleanup itself must be able to await after a disconnect.
            self.events.append(('close',))


def app_for(source, resolver=None):
    app = FastAPI()
    app.include_router(create_preview_router(
        authorize=source.authorize, resolve_media=resolver or source.resolve, chunk_size=8,
    ))
    return app


def request(app, method='GET', headers=None, session='allowed', url=URL):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
            cookies={'session': session} if session is not None else None,
        ) as client:
            return await client.request(method, url, headers=headers)

    return asyncio.run(run())


def range_scope():
    return {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'scheme': 'http', 'http_version': '1.1', 'method': 'GET',
        'path': URL, 'query_string': b'',
        'headers': [(b'cookie', b'session=allowed'), (b'range', b'bytes=31-48')],
    }


def test_seek_only_opens_and_reads_requested_middle_span():
    source = Source()
    response = request(app_for(source), headers={'Range': 'bytes=31-48'})

    assert response.status_code == 206
    assert response.headers['content-range'] == 'bytes 31-48/97'
    assert response.headers['accept-ranges'] == 'bytes'
    assert response.headers['content-length'] == '18'
    assert response.headers['content-type'] == 'video/mp4'
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.content == MEDIA[31:49]
    assert source.events == [
        ('authorize', ASSET_ID), ('resolve', ASSET_ID), ('open', 31, 18),
        ('read', 31, 8), ('read', 39, 8), ('read', 47, 2), ('close',),
    ]


@pytest.mark.parametrize(('range_header', 'start', 'end'), [
    ('bytes=90-', 90, 96),
    ('bytes=-5', 92, 96),
    ('bytes=95-140', 95, 96),
    ('BYTES=96-96', 96, 96),
    ('bytes=-999', 0, 96),
    ('bytes=95-' + '9' * 4500, 95, 96),
])
def test_tail_ranges_have_correct_length(range_header, start, end):
    source = Source()
    response = request(app_for(source), headers={'Range': range_header})

    assert response.status_code == 206
    assert response.headers['content-range'] == f'bytes {start}-{end}/97'
    assert response.headers['content-length'] == str(end - start + 1)
    assert response.content == MEDIA[start:end + 1]
    assert source.events[2] == ('open', start, end - start + 1)


@pytest.mark.parametrize('headers', [
    {'Range': 'bytes=97-'}, {'Range': 'bytes=100-110'}, {'Range': 'bytes=-0'},
    {'Range': 'bytes=6-2'}, {'Range': 'bytes=bad'}, {'Range': 'bytes=0-2,4-6'},
    {'Range': 'bytes=' + '9' * 4500 + '-'},
    [('Range', 'bytes=0-2'), ('Range', 'bytes=4-6')],
])
def test_unusable_range_reports_total_without_opening_reader(headers):
    source = Source()
    response = request(app_for(source), headers=headers)

    assert response.status_code == 416
    assert response.headers['content-range'] == 'bytes */97'
    assert response.headers['content-length'] == '0'
    assert response.headers['accept-ranges'] == 'bytes'
    assert response.content == b''
    assert source.events == [('authorize', ASSET_ID), ('resolve', ASSET_ID)]


@pytest.mark.parametrize('headers', [
    None, {'Range': 'items=3-8'}, {'Range': 'bytes=3-8', 'If-Range': '"unknown-version"'},
])
def test_full_get_uses_bounded_reads(headers):
    source = Source()
    response = request(app_for(source), headers=headers)

    assert response.status_code == 200
    assert 'content-range' not in response.headers
    assert response.headers['content-length'] == '97'
    assert response.content == MEDIA
    assert source.events[2] == ('open', 0, 97)
    assert source.events[-2:] == [('read', 96, 1), ('close',)]


@pytest.mark.parametrize('headers', [None, {'Range': 'bytes=97-'}])
def test_head_ignores_range_and_returns_metadata_without_opening_reader(headers):
    source = Source()
    response = request(app_for(source), method='HEAD', headers=headers)

    assert response.status_code == 200
    assert response.headers['content-length'] == '97'
    assert response.headers['accept-ranges'] == 'bytes'
    assert response.headers['content-type'] == 'video/mp4'
    assert 'content-range' not in response.headers
    assert response.content == b''
    assert source.events == [('authorize', ASSET_ID), ('resolve', ASSET_ID)]


@pytest.mark.parametrize(('headers', 'status'), [(None, 200), ({'Range': 'bytes=0-'}, 416)])
def test_empty_media_never_opens_reader(headers, status):
    source = Source(b'')
    response = request(app_for(source), headers=headers)

    assert response.status_code == status
    assert response.headers.get('content-range') == ('bytes */0' if status == 416 else None)
    assert response.headers['content-length'] == '0'
    assert response.content == b''
    assert source.events == [('authorize', ASSET_ID), ('resolve', ASSET_ID)]


@pytest.mark.parametrize(('method', 'session', 'status'), [('GET', None, 401), ('HEAD', 'denied', 403)])
def test_every_request_authorizes_before_resolving_source_or_range(method, session, status):
    source = Source()
    app = app_for(source)
    assert request(app, headers={'Range': 'bytes=20-25'}).status_code == 206
    source.events.clear()

    response = request(app, method=method, session=session, headers={
        'Range': 'bytes=999-', 'If-None-Match': '*',
    })

    assert response.status_code == status
    assert response.headers['cache-control'] == 'private, no-store'
    assert 'content-range' not in response.headers
    assert source.events == [('authorize', ASSET_ID)]
    if status == 401:
        assert response.headers['www-authenticate'] == 'Bearer'


def test_authenticated_session_cannot_resolve_another_asset():
    other_id = UUID('c95ac917-3c43-4cb4-a71d-1b7033ca9910')
    source = Source()
    response = request(app_for(source), url=f'/api/assets/{other_id}/preview')

    assert response.status_code == 403
    assert source.events == [('authorize', other_id)]


@pytest.mark.parametrize('identifier', ['C:%5Cmedia.mp4', 'http:%2F%2Fexample.org'])
def test_path_rejects_non_uuid_before_resolving_media(identifier):
    source = Source()
    response = request(app_for(source), url=f'/api/assets/{identifier}/preview')

    assert response.status_code == 404
    assert source.events == []


def test_unavailable_authorized_media_is_not_cacheable():
    async def missing(_asset_id):
        return None

    source = Source()
    response = request(app_for(source, missing))

    assert response.status_code == 404
    assert response.headers['cache-control'] == 'private, no-store'
    assert source.events == [('authorize', ASSET_ID)]


def test_premature_source_eof_aborts_response_and_closes_reader():
    async def run():
        source = Source()
        source.short_read = True
        messages = []

        async def receive():
            await asyncio.Future()

        async def send(message):
            messages.append(message)

        # AnyIO can wrap the source error in an exception group. The HTTP
        # contract is that an incomplete body is not reported as finished.
        with pytest.raises((OSError, ExceptionGroup)) as error:
            await asyncio.wait_for(app_for(source)(range_scope(), receive, send), timeout=2)
        cause = error.value
        while isinstance(cause, ExceptionGroup) and len(cause.exceptions) == 1:
            cause = cause.exceptions[0]

        assert isinstance(cause, OSError) and 'ended before' in str(cause)
        assert messages[0]['status'] == 206
        assert [message['type'] for message in messages] == ['http.response.start']
        assert source.events[-2:] == [('read', 31, 8), ('close',)]

    asyncio.run(run())


@pytest.mark.parametrize('disconnect_during_read', [True, False])
def test_disconnect_cancels_pending_io_and_awaits_reader_cleanup(disconnect_during_read):
    async def run():
        source = Source()
        blocked = asyncio.Event()
        if disconnect_during_read:
            source.pending_read = blocked
        app = app_for(source)
        messages = []

        async def receive():
            await blocked.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            messages.append(message)
            if not disconnect_during_read and message['type'] == 'http.response.body':
                blocked.set()
                await asyncio.Future()

        await asyncio.wait_for(app(range_scope(), receive, send), timeout=2)

        assert messages[0]['status'] == 206
        assert source.events == [
            ('authorize', ASSET_ID), ('resolve', ASSET_ID), ('open', 31, 18),
            ('read', 31, 8), ('close',),
        ]

    asyncio.run(run())
