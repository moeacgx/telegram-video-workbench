"""Shared Telegram application state. Personal sessions keep their own keyring."""
import asyncio
import os
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field

import psycopg
from fastapi import APIRouter, HTTPException, Request

LOCK = 7202612039
current = ContextVar('telegram_application', default=None)
loader = None


@dataclass(frozen=True)
class Application:
    revision: int = 0
    enabled: bool = False
    api_id: str = ''
    api_hash: str = field(default='', repr=False)
    relay: str = ''
    relay_name: str = ''
    relay_account: str = ''
    api_mode: str = 'default'
    default_configured: bool = False
    custom_api_id: str = ''
    custom_configured: bool = False


def environment():
    account=os.getenv('WVB_TELEGRAM_ACCOUNT_ID','')
    return Application(enabled=os.getenv('WVB_TELEGRAM_ENABLED')=='1', api_id=os.getenv('WVB_TELEGRAM_API_ID',''),
                       api_hash=os.getenv('WVB_TELEGRAM_API_HASH',''), relay=os.getenv('WVB_TELEGRAM_RELAY',''),
                       relay_account='user:'+account if account else '')


def get():
    value=current.get()
    return value if value is not None else loader() if loader is not None else environment()


def load(db, *, with_relay=True):
    from .connection_settings import crypt
    with db() as conn:
        row=conn.execute('SELECT * FROM telegram_application WHERE singleton').fetchone()
        if with_relay and row['relay'] is None:
            # Legacy receipts are authoritative if the deployment variable later changes.
            old=list(conn.execute("SELECT DISTINCT relay_chat_id FROM intake_receipts WHERE relay_chat_id IS NOT NULL LIMIT 2"))
            legacy=str(-1000000000000-abs(old[0]['relay_chat_id'])) if len(old)==1 else None
            if len(old)>1:
                raise HTTPException(409,'发现多组历史中转回执，需要明确迁移目标。')
        else:legacy=None
    base=environment()
    saved_mode=row.get('api_mode')
    mode=saved_mode or ('custom' if row['api_id'] or row['api_hash'] else 'default')
    custom_id=row['api_id'] or ''
    # Only legacy NULL-mode records keep their old inherited-hash semantics.
    custom_present=bool(row['api_hash']) or (saved_mode is None and mode=='custom' and bool(base.api_hash))
    custom_hash=(crypt('telegram_api_hash',row['api_hash'],seal=False) if row['api_hash'] and mode=='custom' else
                 base.api_hash if saved_mode is None and mode=='custom' else '')
    api_id,api_hash=(base.api_id,base.api_hash) if mode=='default' else (custom_id,custom_hash)
    return Application(row['revision'], row['enabled'] if row['enabled'] is not None else base.enabled,
                       api_id,api_hash,
                       row['relay'] if row['relay'] is not None else legacy or base.relay,row['relay_name'] or '',
                       row['relay_account'] if row['relay_account'] is not None else base.relay_account,mode,configured(base.api_id,base.api_hash),
                        custom_id,bool(custom_id and custom_id.isascii() and custom_id.isdecimal()
                                       and 0<int(custom_id)<2**31 and custom_present))


def configured(api_id,api_hash):
    return bool(api_id and api_id.isascii() and api_id.isdecimal() and 0<int(api_id)<2**31
                and api_hash and api_hash.isascii() and all(33<=ord(ch)<=126 for ch in api_hash))


def settings_error(status, code, message):
    return HTTPException(status,message,headers={'X-WVB-Telegram-Error':code,'Cache-Control':'no-store'})


def router(db,authorize):
    from .connection_settings import crypt,keyring
    from .session_crypto import SessionCipher,SessionKeyError
    result=APIRouter(prefix='/api/settings/telegram-application')

    @result.get('')
    def read(request:Request):
        authorize(request)
        value=load(db,with_relay=False)
        try:
            SessionCipher.from_env()
            encrypted=True
        except SessionKeyError:
            encrypted=False
        return dict(revision=value.revision,enabled=value.enabled,mode=value.api_mode,apiId=value.custom_api_id,
                    hashConfigured=value.custom_configured,defaultConfigured=value.default_configured,
                    selectedConfigured=configured(value.api_id,value.api_hash),
                    writable=bool(keyring()),sessionEncryption=encrypted,
                    ready=value.enabled and configured(value.api_id,value.api_hash) and encrypted)

    @result.put('')
    async def save(request:Request):
        authorize(request)
        try:
            body=await request.json()
            if not isinstance(body,dict) or set(body)-{'revision','enabled','mode','apiId','apiHash'}:
                raise ValueError
            revision=body['revision']
            if type(revision) is not int or type(body['enabled']) is not bool:
                raise ValueError
            api_id=body['apiId']
            digest=body.get('apiHash','')
            mode=body.get('mode')
            if mode not in (None,'default','custom'):
                raise ValueError
            if not isinstance(api_id,str) or (api_id and (not api_id.isascii() or not api_id.isdecimal() or not 0<int(api_id)<2**31)):
                raise ValueError
            if not isinstance(digest,str) or len(digest)>256 or digest and (not digest.isascii() or not digest.isalnum()):
                raise ValueError
        except (ValueError,KeyError,TypeError):
            raise settings_error(422,'invalid_input','请检查应用编号、启用状态和应用密钥格式。') from None
        if not keyring():
            raise settings_error(503,'storage_key_missing','独立服务配置密钥未配置，无法保存应用。')
        old=load(db,with_relay=False)
        mode=mode or old.api_mode
        if old.revision!=revision:
            raise settings_error(409,'revision_changed','应用配置已变化，请刷新。')
        # Mode switches preserve the saved custom pair. No implicit fallback.
        if mode=='default':
            api_id=old.custom_api_id
            digest=''
        elif api_id!=old.custom_api_id and not digest:
            raise settings_error(422,'custom_hash_required','更换自定义应用编号时需重新输入对应应用密钥。')
        if body['enabled'] and mode=='default' and not old.default_configured:
            raise settings_error(422,'default_missing','本部署未预置可用的默认应用，请选择自定义并填写自己的 API。')
        if body['enabled'] and mode=='custom' and not (api_id and (digest or old.custom_configured)):
            raise settings_error(422,'custom_missing','启用前需配置完整的自定义 API ID 和 API Hash。')
        if body['enabled'] and mode=='custom' and not digest and old.api_mode!='custom':
            with db() as conn:
                saved=conn.execute('SELECT api_hash FROM telegram_application WHERE singleton').fetchone()
            if saved['api_hash']:
                crypt('telegram_api_hash',saved['api_hash'],seal=False)
        if body['enabled']:
            try:SessionCipher.from_env()
            except SessionKeyError:raise settings_error(503,'session_key_missing','Telegram 会话加密尚未配置，不能启用。') from None
        sealed=crypt('telegram_api_hash',digest,seal=True) if digest else None
        if not sealed and old.api_mode=='custom' and old.custom_configured:
            # Preserve inherited 0029 values explicitly before recording the mode.
            with db() as conn:
                stored=conn.execute('SELECT api_mode,api_hash FROM telegram_application WHERE singleton').fetchone()
            if stored['api_mode'] is None and not stored['api_hash']:
                sealed=crypt('telegram_api_hash',old.api_hash,seal=True)
        with db() as conn:
            if not conn.execute('UPDATE telegram_application SET revision=revision+1, enabled=%s,api_mode=%s,api_id=%s,api_hash=COALESCE(%s,api_hash) '
                                'WHERE singleton AND revision=%s',(body['enabled'],mode,api_id,sealed,revision)).rowcount:
                raise settings_error(409,'revision_changed','应用配置已变化，请刷新。')
        return read(request)
    return result


async def supervise(run,stop,*,role='agent'):
    """Reload shared application revisions only after the previous run has stopped."""
    global loader
    from .config import Settings
    from .db import connect
    db=lambda:closing(connect(Settings.from_env().database_url))
    loader=lambda:load(db)
    while not stop.is_set():
        task=None
        token=None
        bot_context=None
        local=asyncio.Event()
        try:
            value=await asyncio.to_thread(load,db)
            if value.enabled and value.api_id and value.api_hash and value.relay:
                # A live worker pins the relay. Target changes require this lock exclusively.
                with db() as lock:
                    lock.execute('SELECT pg_advisory_lock_shared(%s)',(LOCK,))
                    try:
                        latest=await asyncio.to_thread(load,db)
                        token=current.set(latest)
                        bot_revision=None
                        if role=='bot':
                            from .telegram_bot_settings import current as bot_current,runtime_config
                            bot_value=await asyncio.to_thread(runtime_config,db)
                            bot_revision=bot_value.revision
                            bot_context=bot_current.set(bot_value)
                        if latest.enabled:
                            task=asyncio.create_task(run(local))
                            while not stop.is_set() and not task.done():
                                await asyncio.sleep(3)
                                if (await asyncio.to_thread(load,db)).revision!=latest.revision:
                                    break
                                if role=='bot' and (await asyncio.to_thread(runtime_config,db)).revision!=bot_revision:
                                    break
                            local.set()
                            await task
                    finally:
                        # Keep the old target locked until every run task is settled.
                        if task and not task.done():
                            local.set()
                            await task
        except (psycopg.Error,HTTPException,RuntimeError):
            if task:
                local.set()
                await task
        finally:
            if token is not None:
                current.reset(token)
            if bot_context is not None:
                bot_current.reset(bot_context)
        if not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(),5)
            except TimeoutError:
                pass
