"""试跑凭据绑定到已核对的输入、候选补丁和修订。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from uuid import UUID

from pydantic import Field, model_validator

from .catalog import MAX_BATCH, REVISION, CatalogIn, Id, InputText, _Strict
from .engine import ApplyResult, MaterialText


class SaveCatalogIn(CatalogIn):
    baseRevision: REVISION

    def configuration(self) -> CatalogIn:
        return CatalogIn(fields=self.fields, rules=self.rules)


class SampleIn(_Strict):
    sourceId: Id | None = None
    sourceText: InputText | None = None
    sourceTitle: InputText | None = None
    currentTitle: InputText | None = None

    def material(self) -> MaterialText:
        inputs = (self.sourceText, self.sourceTitle, self.currentTitle)
        if not any(text and text.strip() for text in inputs):
            raise ValueError('请填写至少一项样例输入。')
        if any(char == '\x00' or 0xD800 <= ord(char) <= 0xDFFF for text in inputs if text for char in text):
            raise ValueError('样例含有无效字符。')
        return MaterialText(*inputs, self.sourceId)


class BatchPreviewIn(_Strict):
    assetIds: list[UUID] = Field(min_length=1, max_length=MAX_BATCH)

    @model_validator(mode='after')
    def unique_assets(self):
        if len(set(self.assetIds)) != len(self.assetIds):
            raise ValueError('批次的素材 ID 须唯一。')
        return self


class ApplyItem(_Strict):
    assetId: UUID
    baseRevision: REVISION
    proof: str = Field(pattern=r'^[0-9a-f]{64}$')


class BatchApplyIn(_Strict):
    catalogRevision: REVISION
    items: list[ApplyItem] = Field(min_length=1, max_length=MAX_BATCH)

    @model_validator(mode='after')
    def unique_assets(self):
        if len({item.assetId for item in self.items}) != len(self.items):
            raise ValueError('批次的素材 ID 须唯一。')
        return self


class StalePreview(Exception):
    pass


def preview_digest(asset_id: UUID, catalog_revision: int, field_revision: int,
                   material: MaterialText, result: ApplyResult) -> bytes:
    payload = [str(asset_id), catalog_revision, field_revision, asdict(material), asdict(result)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode('ascii')).digest()
