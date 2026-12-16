"""Opt-in, request-local diagnostics. Never pass request objects to the logger."""
import json
import logging
import re
from contextvars import ContextVar
from time import monotonic

_current = ContextVar('playback_trace', default=None)
_log = logging.getLogger('uvicorn.error')
_routes = {
    'preflight': re.compile(r'/api/assets/[^/]+/preview'),
    'cache': re.compile(r'/api/assets/[^/]+/original-cache'),
    'compatibility': re.compile(r'/api/assets/[^/]+/preview/compatibility'),
    'thumb': re.compile(r'/api/telegram/thumbnails/assets/[^/]+'),
}


def record(event):
    state = _current.get()
    if state is not None and event in ('acquired', 'busy', 'receipt', 'first-block'):
        state.setdefault(event, round((monotonic() - state['start']) * 1000))


class PlaybackTrace:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        trace = next((v for k, v in scope['headers'] if k == b'x-wvb-trace'), b'')
        if not re.fullmatch(rb'[a-f0-9]{32}', trace):
            return await self.app(scope, receive, send)
        phase = next((name for name, pattern in _routes.items() if pattern.fullmatch(scope['path'])), None)
        if not phase:
            return await self.app(scope, receive, send)
        state = {'start': monotonic()}
        token = _current.set(state)
        status = None
        outcome = 'cancel'

        def elapsed():
            return round((monotonic() - state['start']) * 1000)

        async def forward(message):
            nonlocal status, outcome
            if message['type'] == 'http.response.start':
                status = message['status']
                headers = list(message.get('headers', ()))
                headers.append((b'x-wvb-server-ms', str(elapsed()).encode()))
                locks = ','.join(k for k in state if k in ('acquired', 'busy'))
                if locks:
                    headers.append((b'x-wvb-lock', locks.encode()))
                if 'receipt' in state and status >= 400:
                    headers.append((b'x-wvb-gate', b'receipt'))
                if 'first-block' in state:
                    headers.append((b'x-wvb-first-block', b'ready'))
                message = {**message, 'headers': headers}
            await send(message)
            if message['type'] == 'http.response.body':
                if message.get('body') and status in (200, 206) and phase == 'preflight':
                    state.setdefault('first-send', elapsed())
                if not message.get('more_body'):
                    outcome = 'end' if status < 400 else 'http-error'

        try:
            await self.app(scope, receive, forward)
        except Exception:
            outcome = 'failed'
            raise
        finally:
            _current.reset(token)
            _log.info('%s', json.dumps({'trace': trace.decode(), 'phase': phase, 'status': status,
                                        'outcome': outcome, 'duration_ms': elapsed(),
                                        'events_ms': {k: v for k, v in state.items() if k != 'start'}}))
