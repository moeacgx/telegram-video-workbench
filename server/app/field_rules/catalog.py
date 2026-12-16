"""共用字段和规则定义，以及目录的并发保存约定。"""
from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .engine import BUILTIN_FIELDS, Budget, FieldSpec, MaterialText, Option, Rule

MAX_BATCH = 16
BUILTIN_LABELS = {
    'category': '分类', 'tag': '标签', 'person': '博主', 'playstyle': '玩法', 'outfit': '服装',
    'source_updated_on': '源内容更新日',
}
REVISION = Annotated[int, Field(ge=0, strict=True)]
InputText = Annotated[str, Field(max_length=8192)]
Name = Annotated[str, Field(min_length=1, max_length=100)]
Key = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')]
Id = Annotated[str, Field(min_length=1, max_length=64)]


class SourceScopeError(ValueError):
    pass


class CatalogConflict(Exception):
    def __init__(self, revision: int):
        self.revision = revision


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CatalogOption(_Strict):
    id: Id
    label: Name
    aliases: list[Name] = Field(default_factory=list, max_length=20)


class CatalogField(_Strict):
    label: Name
    kind: Literal['text', 'enum', 'date']
    multiple: bool = Field(default=False, strict=True)
    options: list[CatalogOption] = Field(default_factory=list, max_length=200)

    def spec(self) -> FieldSpec:
        return FieldSpec(self.kind, tuple(Option(o.id, o.label, tuple(o.aliases)) for o in self.options), self.multiple)


class CatalogRule(_Strict):
    id: Id
    fieldKey: Key
    kind: Literal['keyword', 'regex']
    pattern: str = Field(min_length=1, max_length=512)
    input: Literal['source_text', 'source_title', 'current_title'] = 'source_text'
    sourceId: Id | None = None
    priority: int = Field(default=0, ge=-1000000, le=1000000, strict=True)
    value: str | None = Field(default=None, min_length=1, max_length=300)

    def rule(self) -> Rule:
        return Rule(self.id, self.fieldKey, self.kind, self.pattern, self.input, self.sourceId, self.priority,
                    self.value)


def _check_text(value: str, location: str, *, trim: bool = False) -> None:
    if not value.strip() or (trim and value != value.strip()) or any(
        char == '\x00' or 0xD800 <= ord(char) <= 0xDFFF for char in value
    ):
        raise ValueError(f'{location}含空值、首尾空白或无效字符。' if trim else f'{location}含空值或无效字符。')


def check_date(value: str) -> None:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return
    except ValueError:
        pass
    raise ValueError('日期须为有效的 YYYY-MM-DD 日历日期。')


class CatalogIn(_Strict):
    fields: dict[Key, CatalogField] = Field(default_factory=dict, max_length=64)
    rules: list[CatalogRule] = Field(default_factory=list, max_length=256)

    def definitions(self) -> dict[str, CatalogField]:
        return {**{key: CatalogField(label=BUILTIN_LABELS[key], kind=spec.kind, multiple=spec.multiple)
                   for key, spec in BUILTIN_FIELDS.items()}, **self.fields}

    def validate_config(self, source_ids: set[str], budget: Budget) -> None:
        definitions = self.definitions()
        if len(definitions) > 64:
            raise ValueError('内置与自定义字段合计最多 64 个。')
        for key, field in definitions.items():
            builtin = BUILTIN_FIELDS.get(key)
            if builtin and (field.kind, field.multiple) != (builtin.kind, builtin.multiple):
                raise ValueError(f'内置字段「{key}」的类型和多值设置固定。')
            _check_text(field.label, f'字段「{key}」的名称', trim=True)
            if (field.options and field.kind != 'enum') or (field.multiple and field.kind == 'date'):
                raise ValueError(f'字段「{key}」的选项或多值设置无效。')
            ids = {option.id for option in field.options}
            if len(ids) != len(field.options):
                raise ValueError(f'字段「{key}」的选项 ID 重复。')
            names = {identifier: identifier for identifier in ids}
            for option in field.options:
                _check_text(option.id, f'字段「{key}」的选项 ID', trim=True)
                for name in (option.label, *option.aliases):
                    _check_text(name, f'字段「{key}」的选项名称或别名', trim=True)
                    if names.setdefault(name, option.id) != option.id:
                        raise ValueError(f'字段「{key}」的选项名称或别名「{name}」重复。')

        counts: dict[str | None, int] = {}
        seen: set[str] = set()
        for rule in self.rules:
            location = f'规则「{rule.id}」'
            _check_text(rule.id, '规则 ID', trim=True)
            if rule.id in seen:
                raise ValueError(f'{location}的 ID 重复。')
            seen.add(rule.id)
            if rule.sourceId is not None and rule.sourceId not in source_ids:
                raise SourceScopeError(f'{location}引用的来源未在服务端授权。')
            field = definitions.get(rule.fieldKey)
            if field is None:
                raise ValueError(f'{location}的目标字段不存在。')
            _check_text(rule.pattern, f'{location}的匹配内容')
            if len(rule.pattern) > budget.max_pattern_chars:
                raise ValueError(f'{location}的匹配内容超过 {budget.max_pattern_chars} 字。')
            if rule.kind == 'regex':
                try:
                    re.compile(rule.pattern)
                except (re.error, OverflowError, RecursionError) as exc:
                    raise ValueError(f'{location}的正则无效（{exc}）。') from None
            if rule.value is not None:
                _check_text(rule.value, f'{location}的固定值', trim=True)
                if len(rule.value) > budget.max_input_chars:
                    raise ValueError(f'{location}的固定值超过 {budget.max_input_chars} 字。')
                if field.kind == 'date':
                    try:
                        check_date(rule.value)
                    except ValueError as exc:
                        raise ValueError(f'{location}的固定值无效。{exc}') from None
                if field.kind == 'enum' and not any(rule.value in (o.id, o.label, *o.aliases) for o in field.options):
                    raise ValueError(f'{location}的固定值须指向目标字段的已配置选项。')
            counts[rule.sourceId] = counts.get(rule.sourceId, 0) + 1
        if counts.get(None, 0) + max((count for source, count in counts.items() if source is not None),
                                     default=0) > budget.max_rules:
            raise ValueError(f'全局规则与同一来源的规则合计最多 {budget.max_rules} 条。')

    def matching(self, material: MaterialText) -> tuple[dict[str, FieldSpec], list[Rule]]:
        return ({key: value.spec() for key, value in self.definitions().items()},
                [rule.rule() for rule in self.rules if rule.sourceId in (None, material.source_id)])


@dataclass(frozen=True)
class CatalogSnapshot:
    revision: int
    configuration: CatalogIn


def _replacement(current: CatalogSnapshot, revision: int, configuration: CatalogIn) -> CatalogSnapshot:
    if revision != current.revision:
        raise CatalogConflict(current.revision)
    if current.configuration == configuration:
        return current
    for key, field in current.configuration.definitions().items():
        new = configuration.definitions().get(key)
        if not new or (new.kind, new.multiple) != (field.kind, field.multiple):
            raise ValueError(f'已保存字段「{key}」的机器键、类型和多值设置固定。')
    return CatalogSnapshot(revision + 1, configuration)


class MemoryCatalog:
    def __init__(self):
        self._lock = threading.RLock()
        self._current = CatalogSnapshot(0, CatalogIn())

    @contextmanager
    def locked(self):
        with self._lock:
            yield self.load()

    def load(self) -> CatalogSnapshot:
        with self._lock:
            return CatalogSnapshot(self._current.revision, self._current.configuration.model_copy(deep=True))

    def save(self, revision: int, configuration: CatalogIn) -> CatalogSnapshot:
        with self._lock:
            self._current = _replacement(self._current, revision, configuration.model_copy(deep=True))
            return self.load()


class PgCatalog:
    def __init__(self, conn):
        self.conn = conn

    def _load(self, lock: Literal['', 'FOR SHARE', 'FOR UPDATE'] = '') -> CatalogSnapshot:
        row = self.conn.execute(f'SELECT revision, configuration FROM asset_rule_catalog WHERE singleton {lock}').fetchone()
        return CatalogSnapshot(row['revision'], CatalogIn.model_validate(row['configuration']))

    def load(self) -> CatalogSnapshot:
        return self._load()

    @contextmanager
    def locked(self):
        with self.conn.transaction():
            yield self._load('FOR SHARE')

    def save(self, revision: int, configuration: CatalogIn) -> CatalogSnapshot:
        with self.conn.transaction():
            current = self._load('FOR UPDATE')
            saved = _replacement(current, revision, configuration)
            if saved is not current:
                self.conn.execute('UPDATE asset_rule_catalog SET revision = %s, configuration = %s WHERE singleton',
                                  (saved.revision, Jsonb(saved.configuration.model_dump(mode='json'))))
            return saved
