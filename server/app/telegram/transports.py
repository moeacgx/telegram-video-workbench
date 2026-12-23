from secrets import token_hex
from tempfile import TemporaryDirectory
from pathlib import Path

from telethon import types, utils

from ..intake.model import Lookup, Sent, same_chat_identity
from ..intake.transport import classify
from .protection import CONTENT_PROTECTED, media_rejection
from .runtime import source_topic
from .source_copies import copy_evidence, copy_identity, media_identity, prepare_member, send_copies


def failure(exc):
    outcome = classify(exc)
    if outcome == 'content_protected':
        return Sent(outcome, error=CONTENT_PROTECTED)
    delay = getattr(exc, 'seconds', None)
    message = f'Telegram 限流，请等待 {delay} 秒。' if delay is not None else type(exc).__name__
    return Sent(outcome, error=message)


def source_marker(ref):
    return f'wvbsource{ref.chat_id}m{ref.message_id}'


async def find_marker(client, relay, marker):
    rejection = None
    hits = []
    async for message in client.iter_messages(relay, search=marker, limit=50):
        if media_identity(message) and (message.raw_text or '').splitlines()[-1:] == [marker]:
            rejection = media_rejection(message)
            if not rejection and not getattr(message, 'fwd_from', None) and not getattr(message, 'reply_to', None):
                hits.append(message.id)
    if len(hits) == 1:
        return Lookup(True, hits[0])
    if len(hits) > 1:
        raise LookupError('核对标记对应多条中转消息，保留未知结果。')
    if rejection:
        raise LookupError(rejection)
    return Lookup(False)


class TelethonSourceTransport:
    def __init__(self, client, relay, account):
        self.client, self.relay, self.account = client, relay, account
        self.peers = {}
        self.source = None
        self.source_media = {}
        self.resend_markers = {}
        self.copies = {}
        self.original_captions = {}

    async def prepare_forward(self, account, refs):
        """Read and validate authorized media before persisting delivery evidence."""
        self._require(account)
        if not refs or len(refs) > 10 or any((r.chat_id, r.topic_id) != (refs[0].chat_id, refs[0].topic_id) for r in refs):
            raise ValueError('副本必须为同来源同话题的 1 至 10 个成员。')
        peer = self.peers.get(refs[0].chat_id, refs[0].chat_id)
        channel = await self.client.get_entity(peer)
        messages = await self.client.get_messages(peer, ids=[r.message_id for r in refs])
        by_id = {m.id: m for m in messages if m}
        selected = [by_id.get(r.message_id) for r in refs]
        if any(not m or not m.media for m in selected):
            raise ValueError('无法读取所有指定来源消息，未发送。')
        if any(media_rejection(m, channel) for m in selected):
            from telethon.errors import ChatForwardsRestrictedError
            raise ChatForwardsRestrictedError(None)
        if self.source and any(m.chat_id != utils.get_peer_id(peer) or source_topic(self.source, m) != ref.topic_id
                               or self.source_media.get(ref) != (media_identity(m), m.grouped_id)
                               for ref, m in zip(refs, selected)):
            raise ValueError('来源消息的聊天、话题、文档或相册已改变，未发送。')
        if len(refs) > 1 and (not selected[0].grouped_id or any(m.grouped_id != selected[0].grouped_id for m in selected)):
            raise ValueError('所选消息不属于同一原相册，未发送。')
        batch = token_hex(12)
        prepared = {}
        for index, (ref, message) in enumerate(zip(refs, selected), 1):
            ticket, member = prepare_member(ref, message, batch, len(refs), index)
            prepared[ref] = (ticket, member)
            self.original_captions[ticket] = (message.raw_text or '', message.entities or [])
        self.copies.update(prepared)
        return {ref: value[0] for ref, value in prepared.items()}

    def prepare_resend(self, ref):
        marker = source_marker(ref) + 'r' + token_hex(12)
        self.resend_markers[ref] = marker
        return marker

    def _require(self, account):
        if account != self.account:
            raise ValueError('Wrong Telegram account')

    async def forward(self, account, refs):
        self._require(account)
        if not refs:
            return []
        peer = refs[0].chat_id
        if any((ref.chat_id, ref.topic_id) != (peer, refs[0].topic_id) for ref in refs):
            raise ValueError('Forward batch must share a source')
        try:
            if any(ref not in self.copies for ref in refs):
                raise ValueError('独立副本未在发送前准备并持久化核对身份。')
            members = [self.copies.pop(ref) for ref in refs]
            return await send_copies(self.client, self.relay, members)
        except Exception as exc:
            if type(exc).__name__ == 'FloodWaitError':
                raise
            return [failure(exc) for _ in refs]

    async def resend_batch(self, account, members):
        self._require(account)
        refs = [ref for ref, _ in members]
        if not 2 <= len(refs) <= 10 or any((r.chat_id, r.topic_id) != (refs[0].chat_id, refs[0].topic_id) for r in refs):
            raise ValueError('补发必须为同来源同话题的 2 至 10 个原相册成员。')
        markers = [self.resend_markers.pop(ref, None) or source_marker(ref) for ref in refs]
        try:
            peer = self.peers.get(refs[0].chat_id, refs[0].chat_id)
            channel = await self.client.get_entity(peer)
            messages = await self.client.get_messages(peer, ids=[ref.message_id for ref in refs])
            by_id = {m.id: m for m in messages if m}
            selected = [by_id.get(ref.message_id) for ref in refs]
            if any(not m or not m.media for m in selected):
                return [Sent('unknown', error='原相册所选成员不可用，未拆开发送。') for _ in refs]
            group = selected[0].grouped_id
            if not group or any(m.grouped_id != group for m in selected):
                return [Sent('unknown', error='原相册身份变化，未发送。') for _ in refs]
            if any(media_rejection(m, channel) for m in selected):
                return [Sent('content_protected', error=CONTENT_PROTECTED) for _ in refs]
            for message, marker in zip(selected, markers):
                self.original_captions[marker] = (message.raw_text or '', message.entities or [])
            with TemporaryDirectory(prefix='wvb-telegram-album-') as folder:
                files = []
                for index, message in enumerate(selected):
                    # A separate directory prevents equal filenames overwriting
                    # another selected member before the album is uploaded.
                    member_dir = Path(folder) / str(index)
                    member_dir.mkdir()
                    file = await self.client.download_media(message, file=str(member_dir) + '/')
                    if not file:
                        return [Sent('unknown', error='原相册下载未完成，未发送。') for _ in refs]
                    files.append(file)
                sent = await self.client.send_file(self.relay, files,
                    caption=[f'{message.raw_text or ""}\n{marker}' for message, marker in zip(selected, markers)],
                    formatting_entities=[message.entities or [] for message in selected],
                    parse_mode=None)
                if (len(sent) != len(refs) or not all(sent) or len({m.id for m in sent}) != len(refs)
                        or not sent[0].grouped_id or any(m.grouped_id != sent[0].grouped_id for m in sent)
                        or [m.id for m in sent] != sorted(m.id for m in sent)
                        or any(not media_identity(m)
                               or (m.raw_text or '').splitlines()[-1:] != [marker]
                               or getattr(m, 'fwd_from', None) or getattr(m, 'reply_to', None)
                               for m, original, marker in zip(sent, selected, markers))):
                    return [Sent('unknown', error='补发相册送达结果不完整，需逐条核对。', ticket=marker) for marker in markers]
                return [Sent('sent', message.id) for message in sent]
        except Exception as exc:
            if type(exc).__name__ == 'FloodWaitError':
                raise
            result = failure(exc)
            return [Sent(result.outcome, error=result.error, ticket=marker) for marker in markers]

    async def resend(self, account, ref, media):
        self._require(account)
        marker = self.resend_markers.pop(ref, None) or source_marker(ref)
        try:
            peer = self.peers.get(ref.chat_id, ref.chat_id)
            channel = await self.client.get_entity(peer)
            message = await self.client.get_messages(peer, ids=ref.message_id)
            if not message or message.id != ref.message_id or not message.media:
                return Sent('unknown', error='无法读取指定的来源媒体。')
            if rejection := media_rejection(message, channel):
                return Sent('content_protected', error=rejection)
            self.original_captions[marker] = (message.raw_text or '', message.entities or [])
            with TemporaryDirectory(prefix='wvb-telegram-') as folder:
                file = await self.client.download_media(message, file=folder + '/')
                if not file:
                    return Sent('unknown', error='未能下载来源媒体', ticket=marker)
                sent = await self.client.send_file(self.relay, file, caption=f'{message.raw_text or ""}\n{marker}',
                    formatting_entities=message.entities or [], parse_mode=None)
                if (not media_identity(sent)
                        or (sent.raw_text or '').splitlines()[-1:] != [marker]
                        or getattr(sent, 'fwd_from', None) or getattr(sent, 'reply_to', None)
                        or getattr(sent, 'grouped_id', None)):
                    return Sent('unknown', error='补发副本未取得独立消息的媒体回执。', ticket=marker)
                return Sent('sent', sent.id)
        except Exception as exc:
            if type(exc).__name__ == 'FloodWaitError':
                raise
            failed = failure(exc)
            return Sent(failed.outcome, error=failed.error, ticket=marker)

    async def clear_copy_marker(self, account, delivered):
        """Remove the temporary tracking suffix after the receipt is committed."""
        self._require(account)
        if not delivered:
            return
        try:
            peer = await self.client.get_input_entity(self.relay)
        except Exception:
            return
        for relay_message_id, ticket in delivered:
            original = self.original_captions.pop(ticket, None) if ticket else None
            if original is None:
                continue
            text, entities = original
            try:
                message = await self.client.get_messages(peer, ids=relay_message_id)
                caption = getattr(message, 'raw_text', '') or '' if message is not None else ''
                if not message or message.id != relay_message_id:
                    continue
                if caption != ticket and not caption.endswith('\n' + ticket):
                    continue
                await self.client.edit_message(
                    peer, relay_message_id, text,
                    formatting_entities=entities or None, parse_mode=None,
                )
            except Exception:
                continue

    async def lookup(self, account, ref, receipt):
        self._require(account)
        if not receipt.attempt_started:
            raise LookupError('未开始投递，不能认领其他中转消息。')
        if receipt.lane == 'forward' and receipt.ticket:
            identity = copy_identity(receipt.ticket)
            if (not identity or identity[1] != ref.message_id
                    or not same_chat_identity(identity[0], ref.chat_id, ref.account)):
                raise LookupError('独立副本回执身份无效。')
            hits = []
            async for message in self.client.iter_messages(self.relay, search=receipt.ticket, limit=50):
                if (message.chat_id == utils.get_peer_id(self.relay) and 0 < message.id < 2**31
                        and copy_evidence(message, receipt.ticket)):
                    hits.append(message)
            if len(hits) == 1:
                message = hits[0]
                group = message.grouped_id
                if identity[5] == 1 and not group:
                    return Lookup(True, message.id)
                if identity[5] > 1 and group:
                    # Other confirmed members may already have edited captions.
                    # Read actual album membership, never require their old markers
                    # and never derive their receipt IDs from this member's ID.
                    nearby = []
                    async for member in self.client.iter_messages(self.relay,
                            min_id=max(0, message.id - 30), max_id=message.id + 31, limit=60):
                        if (member.chat_id == message.chat_id and member.grouped_id == group and media_identity(member)
                                and not getattr(member, 'fwd_from', None) and not getattr(member, 'reply_to', None)
                                and not media_rejection(member)):
                            nearby.append(member)
                    nearby.sort(key=lambda member: member.id)
                    if (len(nearby) == identity[5] and len({m.id for m in nearby}) == len(nearby)
                            and nearby[identity[6] - 1].id == message.id):
                        return Lookup(True, message.id)
            raise LookupError('独立副本搜索无唯一媒体回执，保留未知结果，禁止盲目重发。')
        if receipt.lane == 'resend':
            hit = await find_marker(self.client, self.relay, receipt.ticket or source_marker(ref))
            if hit.found:
                return hit
            raise LookupError('Resend delivery cannot be ruled out from Telegram search')
        # Native forwarding may expose only an author or an earlier channel. Never
        # substitute either for the exact peer + post selected by this account.
        peer = self.peers.get(ref.chat_id)
        evidence = self.source_media.get(ref)
        if not peer or not evidence or not evidence[0] or receipt.lane != 'forward':
            raise LookupError('旧转发缺少当前授权来源的消息和文档证据。')
        hits = []
        async for msg in self.client.iter_messages(self.relay, limit=200):
            head = msg.fwd_from
            if (head and isinstance(head.from_id, (types.PeerChannel, types.PeerChat))
                    and utils.get_peer_id(head.from_id) == utils.get_peer_id(peer)
                    and head.channel_post == ref.message_id and msg.chat_id == utils.get_peer_id(self.relay)):
                hits.append(msg)
        if len(hits) == 1:
            msg = hits[0]
            if (msg.out and not media_rejection(msg) and media_identity(msg) == evidence[0]
                    and 0 < msg.id < 2**31):
                return Lookup(True, msg.id)
        raise LookupError('最近 200 条中转消息中未能唯一核实旧转发来源、发送者及文档，保留未知结果。')
