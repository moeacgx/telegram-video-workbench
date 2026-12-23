"""通过现有 Bot 会话同步已登记工作副本的说明文字。"""
from __future__ import annotations

import asyncio
import json
import os
from urllib.request import ProxyHandler, Request, build_opener

from telethon import errors, types, utils

from ..intake import IntakeConflict
from ..site_metadata import NoRedirect
from .protection import media_rejection
from .runtime import forwarded_source, relay_peer
from .source_copies import copy_identity

EDIT_DENIED = (errors.MessageAuthorRequiredError, errors.MessageEditTimeExpiredError,
               errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError)
COPY_DENIED = (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError,
               errors.ChatSendMediaForbiddenError, errors.ChannelPrivateError)
COPY_REJECTED = (errors.MessageIdInvalidError, errors.MediaInvalidError, errors.FileReferenceExpiredError,
                 errors.FileReferenceInvalidError, errors.FileReferenceEmptyError, errors.FilerefUpgradeNeededError,
                 errors.FloodWaitError)


async def read_title_policy(asset_id, token):
    def fetch():
        base = os.getenv('WVB_INTERNAL_API', 'http://api:8787').rstrip('/')
        request = Request(f'{base}/internal/asset-titles/{asset_id}/policy',
                          headers={'Authorization': f'Bearer {token}'})
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
            policy = json.load(response)
        if not isinstance(policy, dict):
            raise ValueError('素材标题授权接口返回无效数据。')
        return policy

    return await asyncio.to_thread(fetch)


class TitleBot:
    def __init__(self, flow, client, bot_id, relay, *, policy):
        self.flow, self.client, self.bot_id = flow, client, bot_id
        self.relay, self.chat_id, self.policy = relay, utils.resolve_id(relay)[0], policy

    async def _peer(self):
        peer = await relay_peer(self.client, self.relay)
        if not isinstance(peer, types.InputPeerChannel) or peer.channel_id != self.chat_id:
            raise ValueError('Bot 返回的聊天与授权中转频道不一致。')
        return peer

    async def _message(self, peer, message_id, asset, *, document_id=None):
        message = await self.client.get_messages(peer, ids=message_id)
        document = getattr(message, 'document', None)
        doc_id = getattr(document, 'id', None)
        if (not message or message.id != message_id or message.chat_id != self.relay or type(doc_id) is not int
                or (document_id is not None and doc_id != document_id)
                or asset.media.size_bytes not in (None, 0, getattr(document, 'size', None))):
            raise ValueError('中转消息已失联、媒体已变更或与回执不符。')
        if asset.ref is not None and (ref := forwarded_source(message)) is not None and (
            ref.chat_id != asset.ref.chat_id or ref.message_id != asset.ref.message_id
        ):
            raise ValueError('中转消息的转发来源与已登记素材不符。')
        return message

    async def process(self, asset_id):
        with self.flow.exclusive(self.chat_id, asset_id) as locked:
            if locked:
                await self._process(asset_id)

    async def _process(self, asset_id):
        row = self.flow.storage.get(asset_id)
        asset = self.flow.intake.asset(asset_id)
        if not asset or asset.trashed or not row or not row.queued:
            return
        if row.state == 'needs_reconcile':
            await self._reconcile(asset, row.attempt)
            return
        if row.state != 'pending':
            return
        try:
            receipt = self.flow.target(asset, self.chat_id)
            async with asyncio.timeout(15):
                policy = await self.policy(asset_id)
                if policy.get('relayChatId') != str(self.chat_id) or not policy.get('allowed'):
                    raise ValueError('工作台的中转或来源授权已变更。')
                peer = await self._peer()
                identity = copy_identity(receipt.ticket)
                from ..intake import same_chat_identity
                if identity and (asset.ref is None or identity[1] != asset.ref.message_id
                                 or not same_chat_identity(identity[0], asset.ref.chat_id, asset.ref.account)):
                    raise ValueError('工作副本回执的来源与素材不符。')
                message = await self._message(peer, receipt.relay[1], asset,
                                              document_id=identity[3] if identity else None)
                if identity and (getattr(message, 'fwd_from', None) or getattr(message, 'reply_to', None)):
                    raise ValueError('工作副本带有意外的转发或回复头。')
        except IntakeConflict as exc:
            self.flow.wait(asset_id, row.revision, str(exc))
            return
        except (errors.RPCError, OSError, ValueError):
            self.flow.wait(asset_id, row.revision, '无法读取已绑定中转消息，请检查 Bot 或中转后重试。')
            return
        if message.raw_text == row.title:
            self.flow.already_synced(asset_id, row.revision)
            return
        attempt = self.flow.begin_edit(asset_id, row.revision, self.bot_id, self.chat_id,
                                       message.id, message.document.id)
        if not attempt:
            return
        try:
            async with asyncio.timeout(15):
                edited = await self.client.edit_message(peer, message.id, attempt.title, parse_mode=None)
        except errors.MessageNotModifiedError:
            self.flow.finish(asset_id, attempt, synced=True)
        except EDIT_DENIED:
            denied = self.flow.edit_denied(asset_id, attempt)
            if denied:
                await self._copy(asset, receipt, peer, message, denied.attempt)
        except (errors.MessageIdInvalidError, errors.ChatForwardsRestrictedError, errors.FloodWaitError,
                errors.ChannelPrivateError, errors.MediaCaptionTooLongError) as exc:
            self.flow.finish(asset_id, attempt, error=f'Telegram 拒绝编辑，请检查后重试（{type(exc).__name__}）。')
        except (errors.RPCError, OSError, ValueError):
            self.flow.finish(asset_id, attempt, unknown=True, error='标题修改回执未确认，请核对中转消息。')
        else:
            confirmed = (getattr(edited, 'id', None) == message.id and getattr(edited, 'chat_id', None) == self.relay
                         and getattr(edited, 'raw_text', None) == attempt.title
                         and getattr(getattr(edited, 'document', None), 'id', None) == attempt.document_id)
            self.flow.finish(asset_id, attempt, synced=confirmed, unknown=not confirmed,
                             error=None if confirmed else '标题修改未取得可核验的回执。')

    async def _copy(self, asset, receipt, peer, message, attempt):
        error = 'Bot 没有编辑权限，未取得安全复制工作副本所需的授权。'
        try:
            async with asyncio.timeout(12):
                channel = await self.client.get_entity(peer)
                rights = getattr(channel, 'admin_rights', None)
                policy = await self.policy(asset.id)
                permitted = (receipt.lane != 'titlecopy' and getattr(channel, 'id', None) == self.chat_id
                             and getattr(channel, 'broadcast', False) and not getattr(channel, 'left', False)
                             and not media_rejection(message, channel)
                             and (asset.ref is not None or not getattr(message, 'fwd_from', None))
                             and (getattr(channel, 'creator', False) or getattr(rights, 'post_messages', False))
                             and policy.get('relayChatId') == str(self.chat_id) and policy.get('copyAllowed') is True)
                if not permitted:
                    self.flow.finish(asset.id, attempt, error=error)
                    return
                media = utils.get_input_media(message.media)
                if not isinstance(media, types.InputMediaDocument) or media.id.id != attempt.document_id:
                    raise ValueError('原消息缺少可核验的媒体引用。')
        except (errors.RPCError, OSError, TypeError, ValueError):
            self.flow.finish(asset.id, attempt, error=error)
            return
        copy = self.flow.begin_copy(asset.id, attempt)
        if copy is None:
            return
        try:
            async with asyncio.timeout(20):
                sent = await self.client.send_file(peer, media, caption=copy.marker, parse_mode=None)
        except errors.ChatForwardsRestrictedError:
            self.flow.copy_rejected(asset.id, copy, 'content_protected', 'Telegram 禁止复制这条中转消息。')
        except COPY_DENIED:
            self.flow.copy_rejected(asset.id, copy, 'permission_denied', 'Bot 没有向中转频道创建工作副本的权限。')
        except COPY_REJECTED as exc:
            self.flow.copy_rejected(asset.id, copy, 'absent', f'Telegram 拒绝创建副本（{type(exc).__name__}）。')
        except (errors.RPCError, OSError, ValueError):
            self.flow.copy_unknown(asset.id, copy, '工作副本投递结果未知，请核对中转回执。')
        else:
            confirmed = None
            if (getattr(sent, 'chat_id', None) == self.relay and getattr(sent, 'raw_text', None) == copy.marker
                    and type(getattr(sent, 'id', None)) is int):
                document_id = getattr(getattr(sent, 'document', None), 'id', None)
                confirmed = self.flow.observe_copy(self.chat_id, sent.id, copy.marker,
                                                   document_id=document_id, receipt_from_send=True)
            if not confirmed:
                self.flow.copy_unknown(asset.id, copy, '工作副本未取得可核验的发送回执。')

    async def _reconcile(self, asset, attempt):
        if attempt.relay != self.chat_id:
            return
        if attempt.kind == 'copy':
            self.flow.finish(asset.id, attempt, unknown=True, error='等待中转历史或频道监听确认工作副本。')
            return
        try:
            async with asyncio.timeout(15):
                policy = await self.policy(asset.id)
                if policy.get('relayChatId') != str(self.chat_id) or not policy.get('allowed'):
                    raise ValueError('工作台的中转或来源授权已变更。')
                self.flow.target(asset, self.chat_id, pinned=attempt.message_id)
                peer = await self._peer()
                readback = await self._message(peer, attempt.message_id, asset, document_id=attempt.document_id)
            if readback.raw_text == attempt.title:
                self.flow.finish(asset.id, attempt, synced=True)
                return
        except (IntakeConflict, errors.RPCError, OSError, ValueError):
            pass
        # 只读核对无法证明未送达。保留原尝试，避免迟到的旧编辑覆盖新标题。
        self.flow.finish(asset.id, attempt, unknown=True, error='尚未核对到这次操作的回执，可再次核对。')
