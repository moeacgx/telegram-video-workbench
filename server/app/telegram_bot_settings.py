"""Bot token is write-only at the administrator API and readable only by the Bot process."""
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass,field

from fastapi import APIRouter,Request,HTTPException

current=ContextVar('telegram_bot_config',default=None)


@dataclass(frozen=True)
class BotConfig:
    revision:int
    token:str=field(repr=False)


def runtime_config(db):
    from .connection_settings import crypt
    with db() as conn:
        row=conn.execute('SELECT revision,sealed_token FROM telegram_bot_settings WHERE singleton').fetchone()
    return BotConfig(row['revision'],crypt('telegram_bot_token',row['sealed_token'],seal=False)
                     if row['sealed_token'] else os.getenv('WVB_TELEGRAM_BOT_TOKEN',''))


def bot_status(conn,app,authenticated):
    from .telegram.jobs import WORKER_PRESENCE_SECONDS
    from .telegram_application import configured
    row=conn.execute('SELECT revision,saved FROM telegram_bot_settings_status').fetchone()
    heartbeat=conn.execute('SELECT seen_at,config_revision,seen_at>clock_timestamp()-make_interval(secs => %s) AS online '
                           "FROM telegram_worker_presence WHERE role='bot'",(WORKER_PRESENCE_SECONDS,)).fetchone()
    missing=[]
    if not app.enabled:
        state='disabled'
    elif not row['saved'] and os.getenv('WVB_HAS_BOT_TOKEN')=='':
        state='not_configured'
    else:
        if not configured(app.api_id,app.api_hash):missing.append('Telegram 应用参数')
        if not app.relay:missing.append('中转频道')
        if not authenticated:missing.append('Bot 内部进程鉴权')
        if os.getenv('WVB_HAS_BOT_SENDERS')=='':missing.append('投稿人白名单')
        if os.getenv('WVB_HAS_BOT_SESSION')=='':missing.append('Bot 专用会话密钥')
        if missing:state='incomplete'
        elif not heartbeat or not heartbeat['online']:state='offline'
        elif heartbeat['config_revision']!=row['revision']:state='stale'
        else:state='online'
    messages={'disabled':'Telegram 应用未启用，Bot 暂停。','not_configured':'Bot 未启用。如需收件，请先保存 Bot Token。',
              'incomplete':'Bot 配置未齐。','offline':'Bot 无近期心跳，请核对进程、令牌和部署配置。',
              'stale':'Bot 尚未确认最新令牌修订。','online':'当前配置已有 Bot 心跳，中转权限需单独核验。'}
    return dict(revision=row['revision'],saved=row['saved'],source='settings' if row['saved'] else 'deployment',
                state=state,running=state=='online',lastSeen=heartbeat['seen_at'] if heartbeat else None,
                missing=missing,message=messages[state])


def router(db,authorize):
    from .connection_settings import crypt,keyring
    from .telegram.worker_api import worker_tokens
    from .telegram_application import current as application,load
    result=APIRouter(prefix='/api/settings/telegram-bot')

    @result.get('')
    def read(request:Request):
        authorize(request)
        app=load(db)
        token=application.set(app)
        try:
            with db() as conn:
                status=bot_status(conn,app,'bot' in worker_tokens())
        finally:
            application.reset(token)
        return dict(**status,writable=bool(keyring()),permissions='unverified',whitelist='deployment')

    @result.put('')
    async def save(request:Request):
        authorize(request)
        try:
            body=await request.json()
            if not isinstance(body,dict) or set(body)-{'revision','token'} or type(body.get('revision')) is not int:
                raise ValueError
            token=body.get('token','')
            if not isinstance(token,str) or (token and not re.fullmatch(r'[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,200}',token)):
                raise ValueError
        except (ValueError,TypeError):
            raise HTTPException(422,'请检查 Bot Token 格式。') from None
        if not keyring():raise HTTPException(503,'独立服务配置密钥未就绪，当前只读。')
        if not token:
            data=read(request)
            if body['revision']!=data['revision']:raise HTTPException(409,'Bot 配置已变化，请重读。')
            return data
        sealed=crypt('telegram_bot_token',token,seal=True)
        with db() as conn:
            if not conn.execute('UPDATE telegram_bot_settings SET revision=revision+1,sealed_token=%s '
                                'WHERE singleton AND revision=%s',(sealed,body['revision'])).rowcount:
                raise HTTPException(409,'Bot 配置已变化，请重读。')
        return read(request)
    return result
