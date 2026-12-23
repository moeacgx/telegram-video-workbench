"""Display labels from the current user's Telegram profile, never from another account."""
import asyncio
from datetime import datetime, timezone, timedelta
import re
import psycopg

from fastapi import HTTPException
from telethon import errors

from .runtime import authorized_user, AccountBusy, AccountUnavailable, enabled

_locks={}


def save_profile(conn,user):
    raw=str(getattr(user,'phone','') or '').strip()
    phone='+'+raw.lstrip('+') if re.fullmatch(r'\+?[0-9]{5,20}',raw) else None
    name=' '.join(str(getattr(user,field,'') or '').strip() for field in ('first_name','last_name')).strip()
    name=''.join(c for c in name if c.isprintable())[:256] or None
    username=str(getattr(user,'username','') or '').strip()
    username=username if re.fullmatch('[A-Za-z0-9_]{1,64}',username) else None
    conn.execute("UPDATE account_sessions SET phone=%s,display_name=%s,username=%s,profile_checked_at=now() "
                 "WHERE kind='user' AND telegram_id=%s",(phone,name,username,user.id))


async def read_profiles(db):
    """Backfill missing old profiles at most once per 15 minutes per account."""
    with db() as conn:
        rows=list(conn.execute("SELECT account_key,telegram_id,phone,display_name,username,profile_checked_at "
                               "FROM account_sessions WHERE kind='user' ORDER BY telegram_id"))
    if enabled():
        from .listen import flood_wait_remaining, record_flood_wait
        threshold=datetime.now(timezone.utc)-timedelta(minutes=15)
        deadline=asyncio.get_running_loop().time()+10
        for row in rows:
            remaining=deadline-asyncio.get_running_loop().time()
            if remaining<1:
                break
            if (row['phone'] and row['display_name']) or (row['profile_checked_at'] and row['profile_checked_at']>threshold):
                continue
            if flood_wait_remaining(row['account_key'], db=db) > 0:
                continue
            lock=_locks.setdefault(row['account_key'],asyncio.Lock())
            if lock.locked():
                continue
            try:
                async with lock:
                    if flood_wait_remaining(row['account_key'], db=db) > 0:
                        continue
                    # Claim refresh before network access; failed reads are also throttled.
                    with db() as conn:
                        claimed=conn.execute("UPDATE account_sessions SET profile_checked_at=now() WHERE account_key=%s "
                                             "AND (profile_checked_at IS NULL OR profile_checked_at<%s) RETURNING account_key",
                                             (row['account_key'],threshold)).fetchone()
                    if not claimed:
                        continue
                    async with asyncio.timeout(min(8,remaining)),authorized_user(db,row['account_key']) as tg:
                        user=await tg.get_me()
                        if not user or user.bot or user.id!=row['telegram_id']:
                            continue
                        with db() as conn:
                            save_profile(conn,user)
            except errors.FloodWaitError as exc:
                record_flood_wait(row['account_key'], exc.seconds, db=db)
            except (AccountBusy,AccountUnavailable,HTTPException,psycopg.Error,errors.RPCError,TimeoutError,OSError):
                # Keep the existing profile and stable-key fallback, with no personal data in errors/logs.
                continue
    with db() as conn:
        return [dict(account=r['account_key'],phone=r['phone'],displayName=r['display_name'],username=r['username'])
                for r in conn.execute("SELECT account_key,phone,display_name,username FROM account_sessions "
                                      "WHERE kind='user' ORDER BY telegram_id")]
