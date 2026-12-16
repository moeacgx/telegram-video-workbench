"""素材字段的保存：字段值、人工锁定与修订号。

规则引擎（app.field_rules）只算补丁；这里负责「按同一修订原子保存」：
在一个事务里锁住该素材的字段集，核对客户端基于的修订号，再用库里最新的字段和锁定状态
现算补丁并写入。因此旧的试跑结果永远盖不住之后的人工修改或人工清空。
"""
from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

import psycopg
from psycopg.types.json import Jsonb

from .field_rules import Evidence, FieldState

FIELD_KEY = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
Patch = Mapping[str, FieldState]


class RevisionConflict(Exception):
    """客户端基于的修订号已不是最新：期间有人改过字段。"""

    def __init__(self, current: int):
        super().__init__(f'字段已被修改（当前第 {current} 版）')
        self.current = current


@dataclass(frozen=True)
class FieldSet:
    revision: int
    fields: dict[str, FieldState]


def check_key(key: str) -> str:
    if not isinstance(key, str) or not FIELD_KEY.match(key):
        raise ValueError(f'字段键 {key!r} 无效：须为小写字母开头的 1-64 位字母、数字或下划线')
    return key


# ---- JSON 编解码 -----------------------------------------------------------------------

def value_to_json(value: str | tuple[str, ...] | None) -> Any:
    return list(value) if isinstance(value, tuple) else value


def value_from_json(raw: Any) -> str | tuple[str, ...] | None:
    if raw is None or isinstance(raw, str):
        return raw
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return tuple(raw)
    raise ValueError(f'字段值须为字符串、字符串数组或 null，收到 {raw!r}')


def evidence_to_json(evidence: tuple[Evidence, ...]) -> list[dict]:
    return [{'ruleId': e.rule_id, 'input': e.input, 'sourceId': e.source_id, 'ruleSourceId': e.rule_source_id,
             'matchedText': e.matched_text, 'span': list(e.span)} for e in evidence]


def evidence_from_json(raw: list[dict]) -> tuple[Evidence, ...]:
    return tuple(Evidence(e['ruleId'], e['input'], e.get('sourceId'), e.get('ruleSourceId'), e['matchedText'],
                          (int(e['span'][0]), int(e['span'][1]))) for e in raw or [])


def state_to_json(state: FieldState) -> dict:
    return {'value': value_to_json(state.value), 'locked': state.locked, 'evidence': evidence_to_json(state.evidence)}


# ---- 存储 ------------------------------------------------------------------------------

class FieldStore(Protocol):
    def load(self, asset_id: uuid.UUID) -> FieldSet:
        """从没写过的素材返回 FieldSet(0, {})。"""

    def commit(self, asset_id: uuid.UUID, base_revision: int,
               compute: Callable[[FieldSet], Patch]) -> tuple[FieldSet, Patch]:
        """在锁内核对修订号，用最新状态算补丁并写入。补丁为空时不升修订号。

        base_revision 不是当前修订号时抛 RevisionConflict，compute 不会被调用。
        """


def _apply(current: FieldSet, patch: Patch) -> FieldSet:
    if not patch:
        return current
    fields = dict(current.fields)
    for key, state in patch.items():
        fields[check_key(key)] = state
    return FieldSet(current.revision + 1, fields)


class MemoryFieldStore:
    """进程内实现，规则与 PgFieldStore 相同；用于离线用例与 Demo，不持久。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sets: dict[uuid.UUID, FieldSet] = {}

    def load(self, asset_id: uuid.UUID) -> FieldSet:
        with self._lock:
            found = self._sets.get(asset_id, FieldSet(0, {}))
            return FieldSet(found.revision, dict(found.fields))

    def commit(self, asset_id: uuid.UUID, base_revision: int,
               compute: Callable[[FieldSet], Patch]) -> tuple[FieldSet, Patch]:
        with self._lock:
            current = self._sets.get(asset_id, FieldSet(0, {}))
            if current.revision != base_revision:
                raise RevisionConflict(current.revision)
            patch = dict(compute(FieldSet(current.revision, dict(current.fields))))
            saved = _apply(current, patch)
            self._sets[asset_id] = saved
            return FieldSet(saved.revision, dict(saved.fields)), patch


class PgFieldStore:
    """PostgreSQL 实现（migrations/0005_asset_fields.sql）。连接约定同 app.db.connect。"""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn

    def _read(self, asset_id: uuid.UUID, revision: int) -> FieldSet:
        rows = self.conn.execute(
            'SELECT field_key, value, locked, evidence FROM asset_fields WHERE asset_id = %s ORDER BY field_key',
            (asset_id,)).fetchall()
        return FieldSet(revision, {r['field_key']: FieldState(value_from_json(r['value']), r['locked'],
                                                             evidence_from_json(r['evidence'])) for r in rows})

    def load(self, asset_id: uuid.UUID) -> FieldSet:
        row = self.conn.execute('SELECT revision FROM asset_field_sets WHERE asset_id = %s', (asset_id,)).fetchone()
        return self._read(asset_id, row['revision'] if row else 0)

    def commit(self, asset_id: uuid.UUID, base_revision: int,
               compute: Callable[[FieldSet], Patch]) -> tuple[FieldSet, Patch]:
        with self.conn.transaction():
            self.conn.execute('INSERT INTO asset_field_sets (asset_id, revision) VALUES (%s, 0) '
                              'ON CONFLICT (asset_id) DO NOTHING', (asset_id,))
            revision = self.conn.execute('SELECT revision FROM asset_field_sets WHERE asset_id = %s FOR UPDATE',
                                         (asset_id,)).fetchone()['revision']
            if revision != base_revision:
                raise RevisionConflict(revision)
            current = self._read(asset_id, revision)
            patch = dict(compute(current))
            if not patch:
                return current, patch
            nxt = revision + 1
            for key, state in patch.items():
                check_key(key)
                self.conn.execute(
                    'INSERT INTO asset_fields (asset_id, field_key, value, locked, evidence, revision) '
                    'VALUES (%s, %s, %s, %s, %s, %s) '
                    'ON CONFLICT (asset_id, field_key) DO UPDATE SET value = EXCLUDED.value, '
                    '  locked = EXCLUDED.locked, evidence = EXCLUDED.evidence, revision = EXCLUDED.revision',
                    (asset_id, key, None if state.value is None else Jsonb(value_to_json(state.value)), state.locked,
                     Jsonb(evidence_to_json(state.evidence)), nxt))
            self.conn.execute('UPDATE asset_field_sets SET revision = %s, updated_at = now() WHERE asset_id = %s',
                              (nxt, asset_id))
            return _apply(current, patch), patch
