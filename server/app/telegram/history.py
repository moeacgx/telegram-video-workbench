from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from .runtime import resolve_source, source_topic

MAX_MESSAGE_ID = 2**31 - 1
HISTORY_SCAN_LIMIT = 300
ALBUM_TAIL_LIMIT = 10


class HistoryAlbumBoundaryError(ValueError):
    pass


async def history_page(tg, source, *, read_media, limit, before=None, after=None, order='desc',
                       first=None, last=None, start=None, end=None, topic=None, thumbnail_ticket=None):
    peer = await resolve_source(tg, source)
    ascending = order == 'asc'
    if ascending:
        min_bound = max(after or 0, (first - 1) if first else 0)
        offset = None
        if last is not None and min_bound >= last:
            return {'source': source.id, 'topic': str(topic) if topic else '', 'items': [], 'next': None,
                    'scan': {'messages': 0, 'videos': 0, 'media': 0, 'first': None, 'last': None, 'complete': True}}
        params = {'min_id': min_bound, 'reverse': True, 'limit': HISTORY_SCAN_LIMIT + ALBUM_TAIL_LIMIT + 1}
        if topic is not None:
            params['reply_to'] = topic
        if last is not None:
            params['max_id'] = last + 1
        if after is None and first is None and start is not None:
            params['offset_date'] = start.astimezone(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    else:
        min_bound = None
        offset = min(before or MAX_MESSAGE_ID + 1, (last or MAX_MESSAGE_ID) + 1)
        if first is not None and offset <= first:
            return {'source': source.id, 'topic': str(topic) if topic else '', 'items': [], 'next': None,
                    'scan': {'messages': 0, 'videos': 0, 'media': 0, 'first': None, 'last': None, 'complete': True}}
        # Telegram 的时间偏移为秒级。发送上界的下一秒并在本地核对精确范围。
        offset_date = end.astimezone(timezone.utc).replace(microsecond=0) + timedelta(seconds=1) if end else None
        # A page may finish the last album, within the same applied scope only.
        params = {'min_id': (first - 1) if first else 0, 'limit': HISTORY_SCAN_LIMIT + ALBUM_TAIL_LIMIT + 1}
        if topic is not None:
            # Ask Telegram for this topic thread. Failures must not fall back to full-chat history.
            params['reply_to'] = topic
        if offset <= MAX_MESSAGE_ID:
            params['offset_id'] = offset
        elif offset_date is not None:
            params['offset_date'] = offset_date
    items, last_scanned, scanned = [], None, 0
    first_scanned = None
    tail_group = None
    stopping = False
    captions = {}
    def result(next_id):
        for item in items:
            key = (item['albumGroupId'], item['topicId'])
            item['albumCaption'] = captions.get(key, (0, None))[1] if item['albumGroupId'] else None
        return {'source': source.id, 'topic': str(topic) if topic else '', 'items': items, 'next': next_id,
                'scan': {'messages': scanned, 'videos': sum(item['media']['kind'] == 'video' for item in items),
                         'media': len(items), 'first': first_scanned, 'last': last_scanned,
                         'complete': next_id is None}}
    async for message in tg.iter_messages(peer, **params):
        if ascending:
            if message.id <= min_bound:
                continue
            if (end is not None and message.date > end) or (last is not None and message.id > last):
                break
        else:
            if message.id >= offset:
                continue
            if (start is not None and message.date < start) or (first is not None and message.id < first):
                break
        group = (getattr(message, 'grouped_id', None), source_topic(source, message))
        if stopping and (not tail_group or not tail_group[0] or group != tail_group):
            return result(last_scanned)
        if scanned >= HISTORY_SCAN_LIMIT + ALBUM_TAIL_LIMIT:
            raise HistoryAlbumBoundaryError('相册跨页补齐达到读取上限，请缩小消息范围后重读，未返回不完整相册。')
        in_window = (start is None or message.date >= start) if ascending else (end is None or message.date <= end)
        if in_window:
            media = read_media(message)
            actual_topic=source_topic(source,message)
            if group[0] and (topic is None or actual_topic == topic):
                text = getattr(message, 'raw_text', None) or ''
                line = next((line.strip() for line in text.splitlines() if line.strip()), None)
                key = (str(group[0]), actual_topic)
                if line and (key not in captions or message.id < captions[key][0]):
                    captions[key] = (message.id, line)
            if media is not None and media.kind in ('video', 'photo') and (topic is None or actual_topic==topic):
                if len(items) >= limit and (not tail_group or not group[0] or group != tail_group):
                    return result(last_scanned)
                item = {'messageId': message.id, 'date': message.date, 'media': asdict(media),
                        'topicId': actual_topic,
                        'albumGroupId': str(message.grouped_id) if message.grouped_id else None}
                if thumbnail_ticket is not None:
                    ticket = thumbnail_ticket(message)
                    if ticket:
                        item['thumbnailKey'] = ticket
                items.append(item)
        scanned += 1
        if first_scanned is None:first_scanned=message.id
        last_scanned = message.id
        tail_group = group
        stopping = len(items) >= limit or scanned >= HISTORY_SCAN_LIMIT
    return result(None)


def valid_history_dates(start: datetime | None, end: datetime | None):
    return all(value is None or (value.utcoffset() is not None and 1970 <= value.year < 2100)
               for value in (start, end)) and (start is None or end is None or start <= end)
