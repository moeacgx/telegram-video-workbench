"""素材字段试跑和保存补丁；调用方负责读写草稿及规则配置。"""

from .engine import (
    BUILTIN_FIELDS, SOURCE_UPDATED_ON, ApplyResult, Budget, Candidate, Diagnostic,
    Evidence, FieldSpec, FieldState, Hit, MaterialText, Option, PreviewResult, Rule,
    apply_rules, preview_rules,
)

__all__ = [
    'BUILTIN_FIELDS', 'SOURCE_UPDATED_ON', 'ApplyResult', 'Budget', 'Candidate',
    'Diagnostic', 'Evidence', 'FieldSpec', 'FieldState', 'Hit', 'MaterialText',
    'Option', 'PreviewResult', 'Rule', 'apply_rules', 'preview_rules',
]
