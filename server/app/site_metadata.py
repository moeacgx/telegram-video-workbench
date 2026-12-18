"""Read the site script catalog; never send the operator's browser session upstream."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MachineKey = Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9_]{0,63}$')]
SiteId = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128, pattern=r'^\S+$')]
_LegacyId = Annotated[int, Field(strict=True, gt=0)]
IdList = Annotated[tuple[SiteId | _LegacyId, ...], Field(max_length=200)]
BUILTINS = {'category', 'tag', 'person', 'playstyle', 'outfit'}
SITE_USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'


class SiteMetadata(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    categoryIds: IdList | None = None
    tagIds: IdList | None = None
    personIds: IdList | None = None
    playstyleIds: IdList | None = None
    outfitIds: IdList | None = None
    auxiliary: dict[MachineKey, IdList] | None = Field(default=None, max_length=64)


class Option(BaseModel):
    id: SiteId
    name: str = Field(min_length=1, max_length=300)
    slug: str = ''
    isActive: bool = Field(strict=True)


class Dimension(BaseModel):
    key: MachineKey
    name: str = Field(min_length=1, max_length=300)
    source: Literal['builtin', 'custom']
    isActive: bool = Field(strict=True)
    options: list[Option]

    @model_validator(mode='after')
    def consistent(self):
        if (self.key in BUILTINS) != (self.source == 'builtin'):
            raise ValueError('invalid site dimension source')
        if len({item.id for item in self.options}) != len(self.options):
            raise ValueError('duplicate option IDs')
        return self


class Catalog(BaseModel):
    dimensions: list[Dimension]

    @model_validator(mode='after')
    def unique_dimensions(self):
        if len({item.key for item in self.dimensions}) != len(self.dimensions):
            raise ValueError('duplicate dimensions')
        return self

    def person_name(self, person: str) -> str | None:
        return next((o.name for d in self.dimensions if d.key == 'person' and d.isActive
                     for o in d.options if o.id == person and o.isActive), None)


def parse_catalog(result: object) -> Catalog:
    if not isinstance(result, dict) or type(result.get('code')) is not int or result['code'] != 0:
        raise ValueError('invalid site metadata envelope')
    return Catalog.model_validate(result.get('data'))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_catalog(base_url: str | None, script_token: str | None) -> Catalog:
    if not base_url:
        return parse_catalog(json.loads(Path(__file__).with_name('mock_metadata.json').read_bytes()))
    parsed = urlsplit(base_url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None or parsed.query
            or parsed.fragment or parsed.path not in ('', '/') or not script_token):
        raise ValueError('site metadata needs an HTTPS origin and a script token')
    request = Request(base_url.rstrip('/') + '/api/script/meta', headers={
        'Accept': 'application/json', 'X-Script-Token': script_token, 'User-Agent': SITE_USER_AGENT,
    })
    limit = 2 * 1024 * 1024
    with build_opener(NoRedirect()).open(request, timeout=6) as source:
        body = source.read(limit + 1)
    if len(body) > limit:
        raise ValueError('site metadata exceeds size limit')
    return parse_catalog(json.loads(body))
