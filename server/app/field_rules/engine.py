from __future__ import annotations

import json
import math
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Literal

Input = Literal['source_text', 'source_title', 'current_title']
FieldValue = str | tuple[str, ...]
DiagnosticCode = Literal[
    'invalid_rule', 'invalid_field', 'invalid_date', 'invalid_value', 'ambiguous_option',
    'unknown_option', 'budget_exceeded', 'regex_unavailable',
]
SOURCE_UPDATED_ON = 'source_updated_on'
_INPUTS = ('source_text', 'source_title', 'current_title')
_DATE_GROUPS = ('year', 'month', 'day')
_REGEX_WORKER = str(Path(__file__).with_name('_regex.py').resolve())


@dataclass(frozen=True)
class MaterialText:
    source_text: str | None = None
    source_title: str | None = None
    current_title: str | None = None
    source_id: str | None = None


@dataclass(frozen=True)
class Option:
    id: str
    label: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class FieldSpec:
    kind: Literal['text', 'enum', 'date']
    options: tuple[Option, ...] = ()
    multiple: bool = False


BUILTIN_FIELDS = MappingProxyType({
    **{key: FieldSpec('enum', multiple=True) for key in ('category', 'tag', 'person', 'playstyle', 'outfit')},
    SOURCE_UPDATED_ON: FieldSpec('date'),
})


@dataclass(frozen=True)
class Rule:
    """Case-sensitive keyword or Python regex with an optional fixed output.

    With no fixed output, use the named `value` group or the whole match.
    Date fields accept YYYY-MM-DD or named `year`, `month`, `day` groups.
    """

    id: str
    field_key: str
    kind: Literal['keyword', 'regex']
    pattern: str
    input: Input = 'source_text'
    source_id: str | None = None
    priority: int = 0
    value: str | None = None


@dataclass(frozen=True)
class Budget:
    max_rules: int = 64
    max_pattern_chars: int = 512
    max_input_chars: int = 8192
    regex_seconds: float = 0.75

    def __post_init__(self) -> None:
        limits = (self.max_rules, self.max_pattern_chars, self.max_input_chars)
        if any(type(n) is not int or n < 0 for n in limits):
            raise ValueError('字符和规则预算必须为非负整数。')
        if not math.isfinite(self.regex_seconds) or not 0 <= self.regex_seconds:
            raise ValueError('正则时间预算必须为有限的非负秒数。')


@dataclass(frozen=True)
class Evidence:
    rule_id: str
    input: Input
    source_id: str | None
    rule_source_id: str | None
    matched_text: str
    span: tuple[int, int]


@dataclass(frozen=True)
class FieldState:
    value: FieldValue | None
    locked: bool = False
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True)
class Hit:
    field_key: str
    value: str
    evidence: Evidence


@dataclass(frozen=True)
class Candidate:
    value: FieldValue
    locked: bool
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class Diagnostic:
    code: DiagnosticCode
    message: str
    rule_id: str | None = None
    field_key: str | None = None
    input: Input | None = None
    evidence: Evidence | None = None
    locked: bool = False


@dataclass(frozen=True)
class PreviewResult:
    candidates: dict[str, Candidate]
    hits: tuple[Hit, ...]
    diagnostics: tuple[Diagnostic, ...]
    incomplete_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplyResult:
    preview: PreviewResult
    updates: dict[str, FieldState]


def _valid_rule(rule: Rule) -> bool:
    return (
        isinstance(rule.id, str) and bool(rule.id.strip())
        and isinstance(rule.field_key, str) and bool(rule.field_key.strip())
        and rule.kind in ('keyword', 'regex') and rule.input in _INPUTS
        and type(rule.priority) is int
        and (rule.source_id is None or isinstance(rule.source_id, str) and bool(rule.source_id.strip()))
        and isinstance(rule.pattern, str) and bool(rule.pattern) and not rule.pattern.isspace()
        and (rule.value is None or isinstance(rule.value, str) and bool(rule.value.strip()))
    )


def _option_index(field: FieldSpec) -> dict[str, set[str]]:
    """Configured local option IDs take precedence over labels and aliases."""
    names: dict[str, set[str]] = {}
    ids: set[str] = set()
    for option in field.options:
        if not option.id or option.id in ids:
            raise ValueError('选项 ID 不能为空或重复。')
        ids.add(option.id)
        for name in (option.label, *option.aliases):
            if name.strip():
                names.setdefault(name.strip(), set()).add(option.id)
    names.update((id_, {id_}) for id_ in ids)
    return names


def _date_value(raw: str | None, groups: dict[str, str | None]) -> str:
    if raw is not None:
        parsed = date.fromisoformat(raw)
        if parsed.isoformat() != raw:
            raise ValueError('Expected YYYY-MM-DD')
        return raw
    pieces = [groups.get(name) or '' for name in _DATE_GROUPS]
    if (len(pieces[0]) != 4 or any(len(x) not in (1, 2) for x in pieces[1:])
            or not all(x.isdecimal() for x in pieces)):
        raise ValueError('Expected decimal year/month/day capture groups')
    return date(*(int(piece) for piece in pieces)).isoformat()


def _regex_matches(jobs: list[tuple[str, str | None]], seconds: float) -> list[dict]:
    if seconds <= 0:
        raise TimeoutError
    # re has no cancellable timeout. A dedicated child bounds the whole regex
    # batch; subprocess.run kills and reaps it on timeout, even off the main thread.
    child = subprocess.run(
        [sys.executable, '-ISB', _REGEX_WORKER],
        input=json.dumps(jobs).encode('ascii'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=seconds,
    )
    return json.loads(child.stdout)


def preview_rules(
    material: MaterialText,
    rules: Iterable[Rule],
    *,
    fields: Mapping[str, FieldSpec] | None = None,
    current: Mapping[str, FieldState] | None = None,
    budget: Budget = Budget(),
) -> PreviewResult:
    """Return read-only suggestions for one material. It is safe to call per batch item.

    Order: higher numerical priority, then source-specific, then lexical rule
    ID. Each rule searches only its selected input and uses its first match.
    Single-value fields take the first valid hit; multi-value fields collect
    unique values in rank order. Locked values remain visible as candidates.
    """
    configured = dict(BUILTIN_FIELDS)
    configured.update(fields or {})
    configured[SOURCE_UPDATED_ON] = BUILTIN_FIELDS[SOURCE_UPDATED_ON]
    current = current or {}
    limited = list(islice(rules, budget.max_rules + 1))
    if len(limited) > budget.max_rules:
        return PreviewResult({}, (), (Diagnostic('budget_exceeded', '规则数量超出单次试跑预算。'),))

    diagnostics: list[Diagnostic] = []
    incomplete: set[str] = set()

    def locked(key: str) -> bool:
        state = current.get(key)
        return bool(state and state.locked)

    def report(rule: Rule, code: DiagnosticCode, message: str, evidence: Evidence | None = None) -> None:
        key = rule.field_key if isinstance(rule.field_key, str) else None
        diagnostics.append(Diagnostic(
            code, message, rule.id if isinstance(rule.id, str) else None, key,
            rule.input if rule.input in _INPUTS else None, evidence, key is not None and locked(key),
        ))
        if key is not None and code in ('budget_exceeded', 'regex_unavailable'):
            incomplete.add(key)

    applicable = [rule for rule in limited if rule.source_id in (None, material.source_id)
                  or not isinstance(rule.source_id, str)]
    counts = Counter(rule.id for rule in applicable if isinstance(rule.id, str))
    active: list[Rule] = []
    seen_duplicates: set[str] = set()
    for rule in applicable:
        if not _valid_rule(rule):
            report(rule, 'invalid_rule', '规则 ID、目标字段、类型、输入、优先级、来源、模式或固定值无效。')
        elif counts[rule.id] > 1:
            if rule.id not in seen_duplicates:
                seen_duplicates.add(rule.id)
                diagnostics.append(Diagnostic('invalid_rule', '适用规则 ID 重复。', rule.id))
        else:
            active.append(rule)
    active.sort(key=lambda rule: (-rule.priority, rule.source_id is None, rule.id))

    option_indexes: dict[str, dict[str, set[str]]] = {}
    checked: list[tuple[Rule, str | None]] = []
    for rule in active:
        field = configured.get(rule.field_key)
        if field is None:
            report(rule, 'invalid_rule', '目标字段未配置。')
            continue
        if (field.kind not in ('enum', 'text', 'date') or (field.multiple and field.kind == 'date')
                or (field.options and field.kind != 'enum')):
            report(rule, 'invalid_field', '字段类型、多值设置或选项配置无效。')
            continue
        text = getattr(material, rule.input)
        if (len(rule.pattern) > budget.max_pattern_chars
                or rule.value is not None and len(rule.value) > budget.max_input_chars
                or text is not None and len(text) > budget.max_input_chars):
            report(rule, 'budget_exceeded', '模式、固定值或所选输入超出字符预算。')
            continue
        if field.kind == 'enum' and rule.field_key not in option_indexes:
            try:
                option_indexes[rule.field_key] = _option_index(field)
            except ValueError as exc:
                report(rule, 'invalid_field', str(exc))
                continue
        checked.append((rule, text))

    regex_rules = [(rule, text) for rule, text in checked if rule.kind == 'regex']
    matches: dict[str, dict] = {}
    if regex_rules:
        try:
            replies = _regex_matches([(rule.pattern, text) for rule, text in regex_rules], budget.regex_seconds)
            matches = {rule.id: reply for (rule, _), reply in zip(regex_rules, replies, strict=True)}
        except (TimeoutError, subprocess.TimeoutExpired):
            for rule, _ in regex_rules:
                report(rule, 'budget_exceeded', '本素材的正则批次超出时间预算。')
        except (OSError, subprocess.CalledProcessError, ValueError):
            for rule, _ in regex_rules:
                report(rule, 'regex_unavailable', '正则执行失败，请重试。')

    hits: list[Hit] = []
    values: dict[str, dict[str, Evidence]] = {}
    for rule, text in checked:
        groups: dict[str, str | None] = {}
        if rule.kind == 'regex':
            match = matches.get(rule.id, {})
            if 'error' in match:
                report(rule, 'invalid_rule', f"无效正则：{match['error']}")
            if 'span' not in match or text is None:
                continue
            start, end = match['span']
            groups = match['groups']
        else:
            if text is None or (start := text.find(rule.pattern)) < 0:
                continue
            end = start + len(rule.pattern)

        evidence = Evidence(rule.id, rule.input, material.source_id, rule.source_id, text[start:end], (start, end))
        if start == end:
            report(rule, 'invalid_rule', '正则匹配为空；请匹配实际原文。', evidence)
            continue
        field = configured[rule.field_key]
        raw = rule.value
        if raw is None and not (field.kind == 'date' and any(name in groups for name in _DATE_GROUPS)):
            raw = groups.get('value', evidence.matched_text)
        if field.kind == 'date':
            try:
                value = _date_value(raw, groups)
            except ValueError:
                report(rule, 'invalid_date', '命中内容不能转换为有效的日历日期。', evidence)
                continue
        elif raw is None or not raw.strip():
            report(rule, 'invalid_value', '命中规则，但未提取到非空字段值。', evidence)
            continue
        else:
            value = raw.strip()
            if field.kind == 'enum':
                options = option_indexes[rule.field_key].get(value, set())
                if len(options) != 1:
                    if options:
                        report(rule, 'ambiguous_option', '值匹配多个选项，请使用稳定选项 ID 或修改别名。', evidence)
                    else:
                        report(rule, 'unknown_option', '值未匹配已配置的选项 ID、名称或别名。', evidence)
                    continue
                value = next(iter(options))

        hits.append(Hit(rule.field_key, value, evidence))
        chosen = values.setdefault(rule.field_key, {})
        if field.multiple or not chosen:
            chosen.setdefault(value, evidence)

    candidates = {
        key: Candidate(tuple(chosen) if configured[key].multiple else next(iter(chosen)),
                       locked(key), tuple(chosen.values()))
        for key, chosen in values.items()
    }
    return PreviewResult(candidates, tuple(hits), tuple(diagnostics), tuple(sorted(incomplete)))


def apply_rules(
    material: MaterialText,
    rules: Iterable[Rule],
    *,
    current: Mapping[str, FieldState],
    fields: Mapping[str, FieldSpec] | None = None,
    budget: Budget = Budget(),
) -> ApplyResult:
    """Re-evaluate using the latest state; persist only the returned patch.

    The caller must commit against the same revision/lock state used here.
    Unmatched, locked, and budget-incomplete fields produce no update. A
    manual clear should be stored as FieldState(None, locked=True).
    """
    preview = preview_rules(material, rules, fields=fields, current=current, budget=budget)
    incomplete = set(preview.incomplete_fields)
    updates: dict[str, FieldState] = {}
    for key, candidate in preview.candidates.items():
        if not candidate.locked and key not in incomplete:
            proposed = FieldState(candidate.value, evidence=candidate.evidence)
            if proposed != current.get(key):
                updates[key] = proposed
    return ApplyResult(preview, updates)
