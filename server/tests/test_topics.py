"""Forum-topic adapter: paging, dedupe, group isolation, refresh, and distinct failure classes.

Every test drives synthetic pages through ScriptedFetcher. Nothing here talks to Telegram, and
a passing test means the adapter handled a scripted answer — not that a real group was read.
"""
from __future__ import annotations

import pytest

from app.topics import (
    CACHE_TTL_SECONDS,
    Cursor,
    ForumTopic,
    NoPermission,
    RateLimited,
    Source,
    SourceConfigError,
    SourceRegistry,
    TopicError,
    TopicService,
    collect,
    dedupe,
    load_sources,
    sort_topics,
)
from tests.fake_forum import ScriptedFetcher, topic


def group(peer: int, source_id: str = 'g-winter', account: str | None = 'user:7200000001') -> Source:
    return Source(id=source_id, kind='group', name='冬日外景', peer=peer, account=account, forum=True)


def channel(peer: int = 100) -> Source:
    return Source(id='ch-north', kind='channel', name='北境频道', peer=peer)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------- pure paging


def test_two_groups_may_both_have_a_topic_called_snow_and_they_stay_separate():
    winter = [topic(11, '雪景'), topic(12, '建筑')]
    cut = [topic(11, '雪景'), topic(21, '成片评审')]
    left = [t.as_dict(7201) for t in winter]
    right = [t.as_dict(7202) for t in cut]
    assert [t['groupId'] for t in left] == ['7201', '7201']
    assert [t['groupId'] for t in right] == ['7202', '7202']
    # same thread id, same name, different group: the pair (group, thread) is what identifies a topic
    assert left[0]['id'] == right[0]['id'] == '11'
    assert left[0]['groupId'] != right[0]['groupId']


def test_a_topic_repeated_across_pages_appears_once_keeping_the_first_occurrence():
    first = [topic(1, '雪景'), topic(2, '建筑')]
    second = [topic(2, '建筑'), topic(3, '冰河')]
    assert [(t.id, t.name) for t in dedupe([first, second])] == [(1, '雪景'), (2, '建筑'), (3, '冰河')]


def test_a_page_that_only_repeats_earlier_topics_ends_the_walk():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')], [topic(1, '雪景'), topic(2, '建筑')]]})
    topics = asyncio.run(collect(fetcher, group(7001)))
    assert [t.id for t in topics] == [1, 2]
    assert len(fetcher.calls) == 2


def test_pinned_topics_sort_first_then_by_thread_id_so_refreshes_keep_the_same_order():
    topics = [topic(9, '冰河'), topic(4, '群公告', pinned=True), topic(2, '雪景'), topic(7, '建筑')]
    assert [t.id for t in sort_topics(topics)] == [4, 2, 7, 9]


def test_an_empty_group_reports_empty_not_a_failure():
    import asyncio

    service = TopicService(ScriptedFetcher({7001: [[]]}))
    result = asyncio.run(service.topics(group(7001)))
    assert result.status == 'empty'
    assert result.topics == []


# ---------------------------------------------------------------- service


def test_first_read_walks_every_page_and_dedupes_them():
    import asyncio

    pages = {7001: [[topic(1, '雪景'), topic(2, '建筑')], [topic(2, '建筑'), topic(3, '冰河')]]}
    fetcher = ScriptedFetcher(pages)
    result = asyncio.run(TopicService(fetcher).topics(group(7001)))
    assert result.status == 'ok'
    assert [t.name for t in result.topics] == ['雪景', '建筑', '冰河']
    assert len(fetcher.calls) == 2


def test_a_second_read_inside_the_window_is_served_from_cache_without_touching_telegram():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
    service = TopicService(fetcher)
    asyncio.run(service.topics(group(7001)))
    asyncio.run(service.topics(group(7001)))
    assert len(fetcher.calls) == 1


def test_refresh_bypasses_the_cache_and_picks_up_a_renamed_topic():
    import asyncio

    clock = Clock()
    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
    service = TopicService(fetcher, clock=clock)
    asyncio.run(service.topics(group(7001)))
    fetcher._pages[7001] = [[topic(1, '雪景合集')]]
    result = asyncio.run(service.topics(group(7001), refresh=True))
    assert [t.name for t in result.topics] == ['雪景合集']
    assert len(fetcher.calls) == 2


def test_the_cache_expires_after_its_window():
    import asyncio

    clock = Clock()
    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
    service = TopicService(fetcher, clock=clock)
    asyncio.run(service.topics(group(7001)))
    clock.now += CACHE_TTL_SECONDS + 1
    asyncio.run(service.topics(group(7001)))
    assert len(fetcher.calls) == 2


def test_switching_groups_never_returns_the_other_group_topics():
    import asyncio

    pages = {7001: [[topic(1, '雪景')]], 7002: [[topic(1, '雪景'), topic(2, '成片评审')]]}
    service = TopicService(ScriptedFetcher(pages))
    asyncio.run(service.topics(group(7001)))
    other = asyncio.run(service.topics(group(7002, source_id='g-cut')))
    assert [t.name for t in other.topics] == ['雪景', '成片评审']
    back = asyncio.run(service.topics(group(7001)))
    assert [t.name for t in back.topics] == ['雪景']


def test_losing_permission_evicts_the_cache_so_stale_topics_are_never_served():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景'), topic(2, '建筑')]]})
    service = TopicService(fetcher)
    first = asyncio.run(service.topics(group(7001)))
    assert first.status == 'ok'

    fetcher._errors[7001] = NoPermission('当前账号不再有读取该群话题的权限。')
    second = asyncio.run(service.topics(group(7001), refresh=True))
    assert second.status == 'no_permission'
    assert second.topics == []          # the earlier list is gone, not handed back
    assert second.stale is False

    # the eviction is real: a later read goes back to Telegram rather than to the old cache
    del fetcher._errors[7001]
    third = asyncio.run(service.topics(group(7001)))
    assert third.status == 'ok'
    assert len(fetcher.calls) == 3


def test_permission_loss_is_never_reported_as_an_empty_group():
    import asyncio

    service = TopicService(ScriptedFetcher({}, errors={7001: NoPermission('没有权限。')}))
    result = asyncio.run(service.topics(group(7001)))
    assert result.status == 'no_permission'
    assert result.status != 'empty'
    assert '没有权限' in result.message


def test_a_retryable_failure_keeps_the_last_good_list_but_marks_it_stale():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
    service = TopicService(fetcher)
    asyncio.run(service.topics(group(7001)))
    fetcher._errors[7001] = TopicError('读取话题失败：TimeoutError.')
    result = asyncio.run(service.topics(group(7001), refresh=True))
    assert result.status == 'error'
    assert result.stale is True
    assert [t.name for t in result.topics] == ['雪景']
    assert result.as_dict(group(7001))['stale'] is True


def test_a_retryable_failure_with_nothing_cached_returns_no_topics_and_a_retry_hint():
    import asyncio

    service = TopicService(ScriptedFetcher({}, errors={7001: RateLimited('限流。', retry_after=42)}))
    result = asyncio.run(service.topics(group(7001)))
    assert result.status == 'rate_limited'
    assert result.topics == []
    body = result.as_dict(group(7001))
    assert body['retryAfter'] == 42
    assert body['topics'] == []


def test_a_group_without_an_authorized_account_says_so_instead_of_showing_an_empty_list():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
    result = asyncio.run(TopicService(fetcher).topics(group(7001, account=None)))
    assert result.status == 'no_account'
    assert result.as_dict(group(7001))['status'] == 'no_account'
    assert fetcher.calls == []          # nothing was read without an account


def test_a_plain_channel_never_reports_topics():
    import asyncio

    fetcher = ScriptedFetcher({100: [[topic(1, '不该出现')]]})
    result = asyncio.run(TopicService(fetcher).topics(channel()))
    assert result.status == 'empty'
    assert result.topics == []
    assert fetcher.calls == []


def test_a_group_where_forum_topics_are_off_reports_empty_without_a_read():
    import asyncio

    plain = Source(id='g-archive', kind='group', name='归档群', peer=7003, account='user:1', forum=False)
    fetcher = ScriptedFetcher({7003: [[topic(1, '不该出现')]]})
    assert asyncio.run(TopicService(fetcher).topics(plain)).status == 'empty'
    assert fetcher.calls == []


def test_an_unconfigured_source_is_refused_rather_than_read():
    import asyncio

    fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]], 7009: [[topic(1, '雪景')]]})
    registry = SourceRegistry([group(7001)])
    service = TopicService(fetcher)
    assert registry.get('g-stranger') is None          # the client cannot name a peer we did not configure
    assert registry.get('g-winter') is not None
    assert asyncio.run(service.topics(registry.get('g-winter'))).status == 'ok'
    assert [gid for gid, _ in fetcher.calls] == [7001]  # the stranger's group was never read


def test_two_concurrent_reads_of_one_group_share_a_single_fetch():
    import asyncio

    async def scenario():
        fetcher = ScriptedFetcher({7001: [[topic(1, '雪景')]]})
        service = TopicService(fetcher)
        await asyncio.gather(service.topics(group(7001)), service.topics(group(7001)))
        return len(fetcher.calls)

    assert asyncio.run(scenario()) == 1


# ---------------------------------------------------------------- source config


def test_sources_are_read_from_the_servers_own_configuration():
    raw = ('[{"id":"g-winter","kind":"group","name":"冬日外景","peer":-1001234567890,'
           '"account":"user:7200000001","forum":true},'
           '{"id":"ch-north","kind":"channel","name":"北境频道","peer":-1009876543210}]')
    sources = load_sources({'WVB_SOURCES': raw})
    assert [s.id for s in sources] == ['g-winter', 'ch-north']
    assert sources[0].peer == -1001234567890
    assert sources[0].can_have_topics is True
    assert sources[1].can_have_topics is False


def test_positive_non_forum_group_peers_are_rejected_as_ambiguous():
    with pytest.raises(SourceConfigError):
        load_sources({'WVB_SOURCES': '[{"id":"g","kind":"group","peer":123}]'})
    assert load_sources({'WVB_SOURCES': '[{"id":"g","kind":"group","peer":-123}]'})[0].peer == -123
    forum = load_sources({'WVB_SOURCES': '[{"id":"f","kind":"group","peer":123,"forum":true}]'})
    assert forum[0].peer == 123


def test_no_configuration_means_no_sources_and_no_reading():
    assert load_sources({}) == []


def test_a_malformed_source_list_fails_loudly_instead_of_silently_reading_nothing():
    with pytest.raises(SourceConfigError):
        load_sources({'WVB_SOURCES': '{not json'})
    with pytest.raises(SourceConfigError):
        load_sources({'WVB_SOURCES': '[{"id":"g","kind":"dm","peer":1}]'})
    with pytest.raises(SourceConfigError):
        load_sources({'WVB_SOURCES': '[{"id":"g","kind":"group"}]'})
    with pytest.raises(SourceConfigError):
        load_sources({'WVB_SOURCES': '[{"id":"g","kind":"group","peer":1},{"id":"g","kind":"group","peer":2}]'})


def test_the_public_source_list_reveals_identity_and_readiness_but_no_peer_or_session():
    registry = SourceRegistry([group(7001), channel()])
    public = registry.public()
    assert public[0]['topics'] == 'forum' and public[0]['account'] == 'ready'
    assert public[1]['topics'] == 'none'
    exposed = repr(public)
    assert '7001' not in exposed and 'session' not in exposed.lower()
