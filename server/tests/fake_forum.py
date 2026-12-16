"""Tests' stand-in for Telegram: scripted paged responses, no network, no account."""
from __future__ import annotations

from collections.abc import Sequence

from app.topics import Cursor, ForumTopic, Page, RateLimited, Source, TopicError


class ScriptedFetcher:
    """Serves a fixed page sequence per group and records every call it received."""

    def __init__(self, pages: dict[int, Sequence[Sequence[ForumTopic]]], *,
                 errors: dict[int, Exception] | None = None):
        self._pages = {gid: list(seq) for gid, seq in pages.items()}
        self._errors = dict(errors or {})
        self.calls: list[tuple[int, Cursor | None]] = []

    async def page(self, source: Source, cursor: Cursor | None, limit: int) -> Page:
        self.calls.append((source.group_id, cursor))
        failure = self._errors.get(source.group_id)
        if failure is not None:
            raise failure
        seq = self._pages.get(source.group_id, [])
        index = 0 if cursor is None else cursor.offset_id
        if index >= len(seq):
            return Page([], None)
        topics = list(seq[index])
        has_more = index + 1 < len(seq)
        return Page(topics, Cursor(offset_id=index + 1) if has_more else None)


def topic(thread_id: int, name: str, *, pinned: bool = False, closed: bool = False) -> ForumTopic:
    return ForumTopic(id=thread_id, name=name, pinned=pinned, closed=closed)


__all__ = ['ScriptedFetcher', 'topic', 'RateLimited', 'TopicError']
