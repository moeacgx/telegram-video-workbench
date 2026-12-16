from dataclasses import replace

import pytest

from app.field_rules import (
    SOURCE_UPDATED_ON, Budget, FieldSpec, FieldState, MaterialText, Option, Rule,
    apply_rules, preview_rules,
)


DATE = Rule(
    'update-day', SOURCE_UPDATED_ON, 'regex',
    r'(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日\s*更新',
)


def test_source_update_date_is_a_candidate_with_evidence():
    source = '【阿禾】冬日外景｜风衣｜2026年12月06日更新'
    material = MaterialText(source_text=source, source_title='2026年01月01日更新')
    result = preview_rules(material, [DATE])

    candidate = result.candidates[SOURCE_UPDATED_ON]
    assert candidate.value == '2026-12-06'
    assert not candidate.locked
    evidence, = candidate.evidence
    assert (evidence.rule_id, evidence.input, evidence.source_id) == ('update-day', 'source_text', None)
    start, end = evidence.span
    assert source[start:end] == evidence.matched_text == '2026年12月06日更新'
    assert result.diagnostics == ()


@pytest.mark.parametrize('locked', [False, True])
def test_impossible_date_yields_diagnostic_and_no_update(locked):
    current = {SOURCE_UPDATED_ON: FieldState('2026-12-01', locked=locked)}
    result = apply_rules(MaterialText(source_text='2026年02月30日更新'), [DATE], current=current)

    assert result.preview.candidates == {}
    assert result.updates == {}
    diagnostic, = result.preview.diagnostics
    assert (diagnostic.code, diagnostic.rule_id, diagnostic.field_key, diagnostic.input) == (
        'invalid_date', 'update-day', SOURCE_UPDATED_ON, 'source_text',
    )
    assert diagnostic.evidence.matched_text == '2026年02月30日更新'
    assert diagnostic.locked is locked


def test_same_material_before_and_after_manual_edit_and_clear():
    material = MaterialText(source_text='2026年12月06日更新')
    first = apply_rules(material, [DATE], current={})
    assert first.updates[SOURCE_UPDATED_ON].value == '2026-12-06'
    assert first.updates[SOURCE_UPDATED_ON].evidence == first.preview.candidates[SOURCE_UPDATED_ON].evidence
    assert apply_rules(material, [DATE], current=first.updates).updates == {}

    for edited_value in ('2026-12-05', None):
        current = {SOURCE_UPDATED_ON: FieldState(edited_value, locked=True)}
        preview = preview_rules(material, [DATE], current=current)
        result = apply_rules(material, [DATE], current=current)
        assert preview == result.preview
        assert preview.candidates[SOURCE_UPDATED_ON].value == '2026-12-06'
        assert preview.candidates[SOURCE_UPDATED_ON].locked
        assert result.updates == {}
        assert current[SOURCE_UPDATED_ON] == FieldState(edited_value, locked=True)


def test_source_scope_priority_and_tiebreaker_are_deterministic():
    material = MaterialText(source_text='外景', source_id='channel-a')
    fields = {'scene': FieldSpec('text')}
    global_rule = Rule('a-global', 'scene', 'keyword', '外景', value='通用', priority=5)
    source_rule = replace(global_rule, id='z-source', source_id='channel-a', value='本频道')
    same_rank = replace(source_rule, id='zz-source', value='排序靠后')
    foreign = replace(source_rule, id='foreign', source_id='channel-b', priority=100)
    rules = [foreign, global_rule, same_rank, source_rule]

    run = preview_rules(material, rules, fields=fields)
    assert run == preview_rules(material, rules[::-1], fields=fields)
    assert run.candidates['scene'].value == '本频道'
    assert [hit.evidence.rule_id for hit in run.hits] == ['z-source', 'zz-source', 'a-global']
    assert run.candidates['scene'].evidence[0].source_id == 'channel-a'
    assert preview_rules(replace(material, source_id=None), rules, fields=fields).candidates['scene'].value == '通用'
    rules[1] = replace(global_rule, priority=6)
    assert preview_rules(material, rules, fields=fields).candidates['scene'].value == '通用'


def test_input_selection_builtin_catalog_and_custom_multi_enum():
    fields = {
        'person': FieldSpec('enum', (Option('p1', '阿禾', ('禾子',)),)),
        'scene': FieldSpec('enum', (Option('s1', '外景', ('户外',)), Option('s2', '室内')), multiple=True),
    }
    rules = [
        Rule('person', 'person', 'regex', r'【(?P<value>[^】]+)】', input='source_title'),
        Rule('high', 'scene', 'keyword', '户外', input='current_title', priority=5),
        Rule('duplicate', 'scene', 'keyword', '现标题', input='current_title', value='s1'),
        Rule('another', 'scene', 'keyword', '室内'),
    ]
    material = MaterialText(source_text='室内', source_title='【禾子】', current_title='现标题｜户外')
    result = preview_rules(material, rules, fields=fields)

    assert result.candidates['person'].value == 'p1'
    assert result.candidates['person'].evidence[0].input == 'source_title'
    assert result.candidates['scene'].value == ('s1', 's2')
    assert [ev.rule_id for ev in result.candidates['scene'].evidence] == ['high', 'another']
    assert preview_rules(replace(material, source_title=None), rules, fields=fields).candidates.get('person') is None


def test_invalid_rules_and_bad_alias_are_diagnosed_without_dropping_good_rule():
    fields = {'scene': FieldSpec('enum', (Option('s1', '外景', ('外',)), Option('s2', '室内', ('外',))))}
    rules = [
        Rule('syntax', 'scene', 'regex', '['),
        Rule('empty', 'scene', 'keyword', ''),
        Rule('unknown-field', 'missing', 'keyword', '外'),
        Rule('ambiguous', 'scene', 'keyword', '外'),
        Rule('unknown-option', 'scene', 'keyword', '外', value='不存在'),
        Rule('good', 'scene', 'keyword', '外景'),
        Rule('same-id', 'scene', 'keyword', '外', value='s1'),
        Rule('same-id', 'scene', 'keyword', '外', value='s2'),
    ]
    result = preview_rules(MaterialText(source_text='外景'), rules, fields=fields)
    assert result.candidates['scene'].value == 's1'
    assert {d.rule_id: d.code for d in result.diagnostics} == {
        'syntax': 'invalid_rule', 'empty': 'invalid_rule', 'unknown-field': 'invalid_rule',
        'ambiguous': 'ambiguous_option', 'unknown-option': 'unknown_option', 'same-id': 'invalid_rule',
    }


def test_budget_exhaustion_cannot_turn_a_partial_scan_into_a_save():
    fields = {'scene': FieldSpec('text'), 'wardrobe': FieldSpec('text')}
    rules = [
        Rule('higher', 'scene', 'regex', '外景', priority=10),
        Rule('lower', 'scene', 'keyword', '外景', value='通用'),
        Rule('independent', 'wardrobe', 'keyword', '风衣'),
    ]
    result = apply_rules(MaterialText(source_text='外景｜风衣'), rules, current={}, fields=fields,
                         budget=Budget(regex_seconds=0))
    assert {d.rule_id: d.code for d in result.preview.diagnostics} == {'higher': 'budget_exceeded'}
    assert result.preview.incomplete_fields == ('scene',)
    assert result.preview.candidates['scene'].value == '通用'
    assert set(result.updates) == {'wardrobe'}


def test_regex_time_limit_handles_slow_local_match_and_next_run():
    field = {'scene': FieldSpec('text')}
    rule = Rule('slow', 'scene', 'regex', r'^(a+)+b$')
    result = preview_rules(MaterialText(source_text='a' * 64), [rule], fields=field,
                           budget=Budget(regex_seconds=0.5))
    assert result.candidates == {}
    assert result.incomplete_fields == ('scene',)
    assert [(d.code, d.rule_id) for d in result.diagnostics] == [('budget_exceeded', 'slow')]
    assert preview_rules(MaterialText(source_text='ab'), [rule], fields=field).candidates['scene'].value == 'ab'


@pytest.mark.parametrize('budget, rule_id', [
    (Budget(max_rules=0), None),
    (Budget(max_pattern_chars=1), 'rule'),
    (Budget(max_input_chars=1), 'rule'),
])
def test_count_pattern_and_input_limits_report_without_truncating(budget, rule_id):
    rule = Rule('rule', 'category', 'keyword', '后缀', value='c1')
    result = preview_rules(MaterialText(source_text='前缀后缀'), [rule], budget=budget)
    diagnostic, = result.diagnostics
    assert (diagnostic.code, diagnostic.rule_id) == ('budget_exceeded', rule_id)
    assert result.candidates == {}
