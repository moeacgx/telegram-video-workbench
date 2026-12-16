"""统一判断 Telegram 消息是否允许复制或保留。"""

CONTENT_PROTECTED = 'Telegram 已启用内容保护，禁止复制或保留该媒体。'
TIMED_MEDIA = 'Telegram 媒体有保留期限，禁止复制或长期保留。'


def media_rejection(message, peer=None):
    if (getattr(message, 'noforwards', False) or getattr(peer, 'noforwards', False)
            or getattr(getattr(message, 'chat', None), 'noforwards', False)):
        return CONTENT_PROTECTED
    if getattr(message, 'ttl_period', None) or timed_media(getattr(message, 'media', None)):
        return TIMED_MEDIA
    return None


def timed_media(media) -> bool:
    return bool(getattr(media, 'ttl_seconds', None))


def inbox_rejection(payload):
    # 较早的私聊队列只记录了布尔标志。
    return payload.get('rejection') or (CONTENT_PROTECTED if payload.get('protected') else None)
