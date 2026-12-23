"""Independent Telegram media sends and evidence shared by send/reconciliation."""
import re
from secrets import randbits

from telethon import functions, types, utils

from ..intake.model import Sent
from .protection import media_rejection


COPY_TICKET = re.compile(r'wvbsource([1-9][0-9]*)m([1-9][0-9]*)c([0-9a-f]{16})d([1-9][0-9]*)'
                         r'b([0-9a-f]{24})n(10|[1-9])p(10|[1-9])\Z')


def copy_identity(ticket):
    match = COPY_TICKET.fullmatch(ticket or '')
    if not match or int(match[7]) > int(match[6]):
        return None
    return (int(match[1]), int(match[2]), int(match[3], 16), int(match[4]),
            match[5], int(match[6]), int(match[7]))


def copy_evidence(message, ticket):
    identity = copy_identity(ticket)
    return bool(identity and media_identity(message) == identity[3]
                and (getattr(message, 'raw_text', '') or '').splitlines()[-1:] == [ticket]
                and not getattr(message, 'fwd_from', None)
                and not getattr(message, 'reply_to', None)
                and not media_rejection(message))


def media_identity(message):
    media = getattr(message, 'document', None) or getattr(message, 'photo', None)
    return getattr(media, 'id', None)


def prepare_member(ref, message, batch, count, position):
    media_id = media_identity(message)
    if type(media_id) is not int or media_id <= 0:
        raise ValueError('来源消息缺少可重用的媒体身份。')
    random_id = randbits(63) or 1
    ticket = f'wvbsource{ref.chat_id}m{ref.message_id}c{random_id:016x}d{media_id}b{batch}n{count}p{position}'
    caption = (message.raw_text or '') + '\n' + ticket
    # Appending leaves all existing UTF-16 entity offsets unchanged. Never truncate
    # captions or entities to make room for delivery evidence.
    media = utils.get_input_media(message.media)
    if not isinstance(media, (types.InputMediaDocument, types.InputMediaPhoto)) or media.id.id != media_id:
        raise ValueError('来源媒体引用与文档身份不符。')
    return ticket, types.InputSingleMedia(media=media, random_id=random_id,
                                         message=caption, entities=message.entities or [])


async def send_copies(client, relay, members):
    """SendMedia creates authored messages. No forward/reply header is requested.

    ForwardMessages(drop_author=True) still uses the forwarding operation and does
    not establish caption editability. Reusing InputMediaDocument preserves the
    server document, including video attributes, without downloading or reuploading.
    """
    peer = await client.get_input_entity(relay)
    if not isinstance(peer, types.InputPeerChannel) or utils.get_peer_id(peer) != utils.get_peer_id(relay):
        raise ValueError('目标中转频道与授权定位不符。')
    media = [member for _, member in members]
    if len(media) == 1:
        item = media[0]
        request = functions.messages.SendMediaRequest(peer=peer, media=item.media,
            message=item.message, random_id=item.random_id, entities=item.entities)
    else:
        request = functions.messages.SendMultiMediaRequest(peer=peer, multi_media=media)
    updates = await client(request)
    # After the send returns, even a readback RPC rejection is an unknown
    # delivery, not a rejected send that may enter the resend lane.
    try:
        return await _receipts(client, peer, members, media, updates)
    except Exception as exc:
        if type(exc).__name__ == 'FloodWaitError':
            exc.post_send = True
            raise
        return [Sent('unknown', error=f'独立副本回执核对失败：{type(exc).__name__}', ticket=ticket)
                for ticket, _ in members]


async def _receipts(client, peer, members, media, updates):
    ids, messages = {}, {}
    for update in getattr(updates, 'updates', []):
        if isinstance(update, types.UpdateMessageID):
            if update.random_id in ids:
                raise ValueError('Telegram 返回重复随机发送身份，等待核对。')
            ids[update.random_id] = update.id
        elif isinstance(update, (types.UpdateNewMessage, types.UpdateNewChannelMessage)):
            message = update.message
            if utils.get_peer_id(message.peer_id) != utils.get_peer_id(peer):
                continue  # A different channel can have exactly the same message number.
            if message.id in messages:
                raise ValueError('同一中转消息返回多份证据，等待核对。')
            messages[message.id] = message
    # Some responses contain the random-id mapping but not the corresponding
    # channel update. Read only those exact IDs; never infer album neighbours.
    missing = [ids[item.random_id] for item in media if item.random_id in ids and ids[item.random_id] not in messages]
    if missing and all(0 < mid < 2**31 for mid in missing):
        for message in await client.get_messages(peer, ids=missing):
            if message and message.id in missing and message.chat_id == utils.get_peer_id(peer):
                messages[message.id] = message
    selected = [messages.get(ids.get(item.random_id)) for item in media]
    valid = (all(selected) and len({m.id for m in selected}) == len(members)
             and all(0 < m.id < 2**31 and utils.get_peer_id(m.peer_id) == utils.get_peer_id(peer)
                     and copy_evidence(m, ticket) for m, (ticket, _) in zip(selected, members)))
    if valid and len(selected) > 1:
        group = selected[0].grouped_id
        valid = bool(group and all(m.grouped_id == group for m in selected)
                     and [m.id for m in selected] == sorted(m.id for m in selected))
    elif valid:
        valid = not selected[0].grouped_id
    if not valid:
        return [Sent('unknown', error='独立副本缺少逐成员随机身份、媒体或相册回执，等待核对。', ticket=ticket)
                for ticket, _ in members]
    return [Sent('sent', message.id, ticket=ticket) for message, (ticket, _) in zip(selected, members)]
