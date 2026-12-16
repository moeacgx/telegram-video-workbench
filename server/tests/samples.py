"""The confirmed acceptance case, shared by the pure-codec tests and the database tests.

3 episodes holding 2 / 1 / 3 screenshots (six frames on the original timeline, integer ms),
plus one hand-uploaded poster used as the cover.
"""
from __future__ import annotations

import uuid

from app.drafts import Cover, Draft, Episode, Frame, Route, Routes, attachment_url


def _att(media_type: str = 'image/png') -> tuple[uuid.UUID, str]:
    att = uuid.uuid4()
    return att, attachment_url(att, media_type)


def sample_draft(*, with_routes: bool = True) -> tuple[Draft, dict[uuid.UUID, str]]:
    """Return the draft and the attachment id → media type map the reader needs."""
    types: dict[uuid.UUID, str] = {}
    ep1, ep2, ep3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def shot() -> str:
        att, url = _att()
        types[att] = 'image/png'
        return url

    frames = [
        Frame(id=uuid.uuid4(), episode=ep1, asset='a01', ms=1200, image=shot()),
        Frame(id=uuid.uuid4(), episode=ep1, asset='a01', ms=3400, image=shot()),
        Frame(id=uuid.uuid4(), episode=ep2, asset='a02', ms=800, image=shot()),
        Frame(id=uuid.uuid4(), episode=ep3, asset='a03', ms=0, image=shot()),
        Frame(id=uuid.uuid4(), episode=ep3, asset='a03', ms=41_000, image=shot()),
        Frame(id=uuid.uuid4(), episode=ep3, asset='a03', ms=99_999, image=shot()),
    ]
    poster, poster_url = _att('image/jpeg')
    types[poster] = 'image/jpeg'

    routes = Routes(
        cover=Route(mode='r2', path='winter/2026/cover', directory='custom'),
        shots=Route(mode='site', path='/uploads/shots'),
    ) if with_routes else None

    draft = Draft(
        id=uuid.uuid4(),
        revision='2026-12-10 第 3 版',
        routes=routes,
        title='冬日外景·三条成片（长标题用于检查换行与截断是否正常显示）',
        note='第一集两帧，第二集一帧，第三集三帧；封面是手动上传的海报。',
        date='2026-12-09',
        permission='会员',
        episodes=[
            Episode(id=ep1, asset='a01', title='清晨的雪原'),
            Episode(id=ep2, asset='a02', title='木屋内外'),
            Episode(id=ep3, asset='a03', title='河面日落'),
        ],
        frames=frames,
        fixedGalleryOrder=False,
        cover=Cover(id=uuid.uuid4(), name='poster.jpg', image=poster_url),
    )
    return draft, types
