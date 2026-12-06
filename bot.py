import asyncio
import base64
import html
import io
import json
import logging
import os
import re
import sys
import time
import zipfile

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiohttp import web

import pdf_maker
import asyncpg

E = html.escape

# ============================================================
#   KONFIGURATSIYA
# ============================================================
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
REF_PERCENT = int(os.getenv("REF_PERCENT", "10"))
MIN_TOPUP = int(os.getenv("MIN_TOPUP", "5000"))

# 🎁 Har bir foydalanuvchi uchun BEPUL buyurtmalar soni
FREE_LIMIT = 10

# Boshlang'ich balans (odatda 0 — 10 ta bepul buyurtma kifoya)
WELCOME_DEFAULT = 0

DEFAULT_PRICES = {
    "nazorat": 5000, "slayd": 5000, "referat": 7000, "kurs": 25000,
    "essey": 4000, "glossariy": 3000, "test": 4000, "maqola": 5000,
    "insho": 4000, "tezis": 3000, "krossvord": 3000, "mustaqil": 7000,
}
DEFAULT_ROUTES = {
    "nazorat": "groq", "test": "groq", "glossariy": "groq", "krossvord": "groq",
    "tezis": "groq", "essey": "groq", "insho": "groq",
    "slayd": "openrouter", "referat": "openrouter", "kurs": "openrouter",
    "maqola": "openrouter", "mustaqil": "openrouter",
}

pool = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(uid BIGINT PRIMARY KEY, balance BIGINT NOT NULL DEFAULT 0,
  bonus BIGINT NOT NULL DEFAULT 0, ref_by BIGINT, ref_earned BIGINT NOT NULL DEFAULT 0,
  free_used BIGINT NOT NULL DEFAULT 0, created BIGINT);
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS free_used BIGINT NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS prices(tur TEXT PRIMARY KEY, summa BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(id BIGSERIAL PRIMARY KEY, uid BIGINT, tur TEXT, topic TEXT,
  price BIGINT, from_bal BIGINT, from_bonus BIGINT, is_free BOOLEAN DEFAULT FALSE,
  status TEXT DEFAULT 'ok', created BIGINT);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS is_free BOOLEAN DEFAULT FALSE;
CREATE TABLE IF NOT EXISTS payments(id BIGSERIAL PRIMARY KEY, uid BIGINT, amount BIGINT,
  status TEXT DEFAULT 'new', chek TEXT, created BIGINT);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS chek TEXT;
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT);
CREATE TABLE IF NOT EXISTS ai_route(tur TEXT PRIMARY KEY, provider TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending_ref(uid BIGINT PRIMARY KEY, amount BIGINT NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mandatory_channels(chat_id TEXT PRIMARY KEY, title TEXT NOT NULL,
  invite_link TEXT, added BIGINT NOT NULL);
"""


# ============================================================
#   DB LAYER
# ============================================================
async def init():
    global pool
    local = any(h in DATABASE_URL for h in ("localhost", "127.0.0.1"))
    pool = await asyncpg.create_pool(DATABASE_URL, ssl=None if local else "require",
                                     min_size=1, max_size=5, statement_cache_size=0)
    async with pool.acquire() as c:
        await c.execute(SCHEMA)
        for tur, summa in DEFAULT_PRICES.items():
            await c.execute("INSERT INTO prices(tur, summa) VALUES($1,$2) ON CONFLICT DO NOTHING",
                            tur, summa)
        await c.execute("INSERT INTO settings(key, val) VALUES('welcome',$1) "
                        "ON CONFLICT DO NOTHING", str(WELCOME_DEFAULT))
        logging.info("FREE_LIMIT=%d, WELCOME_DEFAULT=%d", FREE_LIMIT, WELCOME_DEFAULT)


async def ensure_account(uid, ref=None):
    if ref is not None and ref == uid:
        ref = None
    async with pool.acquire() as c, c.transaction():
        created = await c.fetchval(
            "INSERT INTO accounts(uid, ref_by, created) VALUES($1,$2,$3) "
            "ON CONFLICT DO NOTHING RETURNING uid", uid, ref, int(time.time()))
        if created is None:
            return False
        pending = await c.fetchval("SELECT amount FROM pending_ref WHERE uid=$1 FOR UPDATE", uid)
        if pending:
            await c.execute("DELETE FROM pending_ref WHERE uid=$1", uid)
            await c.execute("UPDATE accounts SET balance=balance+$1, ref_earned=ref_earned+$1 "
                            "WHERE uid=$2", pending, uid)
        return True


async def get_account(uid):
    return await pool.fetchrow("SELECT * FROM accounts WHERE uid=$1", uid)


async def get_free_remaining(uid):
    v = await pool.fetchval("SELECT free_used FROM accounts WHERE uid=$1", uid)
    if v is None:
        return FREE_LIMIT
    return max(0, FREE_LIMIT - int(v))


async def referral_count(uid):
    return await pool.fetchval("SELECT COUNT(*) FROM accounts WHERE ref_by=$1", uid)


async def credit(uid, amount, field="balance"):
    if field not in ("balance", "bonus"):
        raise ValueError(field)
    return await pool.fetchval(
        f"INSERT INTO accounts(uid,{field},created) VALUES($1,$2,$3) "
        f"ON CONFLICT(uid) DO UPDATE SET {field}=accounts.{field}+$2 RETURNING {field}",
        uid, amount, int(time.time()))


async def price(tur):
    v = await pool.fetchval("SELECT summa FROM prices WHERE tur=$1", tur)
    return DEFAULT_PRICES.get(tur, 0) if v is None else v


async def set_price(tur, summa):
    await pool.execute("INSERT INTO prices(tur,summa) VALUES($1,$2) "
                       "ON CONFLICT(tur) DO UPDATE SET summa=$2", tur, summa)


async def all_prices():
    rows = await pool.fetch("SELECT tur, summa FROM prices")
    d = dict(DEFAULT_PRICES)
    d.update({r["tur"]: r["summa"] for r in rows})
    return d


async def charge_or_free(uid, pr, tur, topic):
    """
    Atomar: avval BEPUL urinishni ishlatishga harakat qiladi.
    Bepul tugagan bo'lsa — balansdan yechadi.
    Returns: (order_id, was_free) yoki (None, False) agar mablag' ham, bepul ham yo'q.
    """
    async with pool.acquire() as c, c.transaction():
        r = await c.fetchrow(
            "SELECT balance, bonus, free_used FROM accounts WHERE uid=$1 FOR UPDATE", uid)
        if not r:
            return None, False

        # 1️⃣ Bepul urinish bormi?
        if r["free_used"] < FREE_LIMIT:
            await c.execute("UPDATE accounts SET free_used=free_used+1 WHERE uid=$1", uid)
            order_id = await c.fetchval(
                "INSERT INTO orders(uid,tur,topic,price,from_bal,from_bonus,is_free,created) "
                "VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
                uid, tur, topic[:200], 0, 0, 0, True, int(time.time()))
            return order_id, True

        # 2️⃣ Bepul tugagan — balansdan yechish
        if r["balance"] + r["bonus"] < pr:
            return None, False

        fb = min(r["balance"], pr)
        bn = pr - fb
        await c.execute("UPDATE accounts SET balance=balance-$1, bonus=bonus-$2 WHERE uid=$3",
                        fb, bn, uid)
        order_id = await c.fetchval(
            "INSERT INTO orders(uid,tur,topic,price,from_bal,from_bonus,is_free,created) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
            uid, tur, topic[:200], pr, fb, bn, False, int(time.time()))
        return order_id, False


async def refund(order_id):
    """Xatolik bo'lsa pulni yoki bepul urinishni qaytarish."""
    async with pool.acquire() as c, c.transaction():
        o = await c.fetchrow(
            "UPDATE orders SET status='refunded' WHERE id=$1 AND status='ok' "
            "RETURNING uid, from_bal, from_bonus, price, is_free", order_id)
        if not o:
            return False
        if o["is_free"] or o["price"] == 0:
            await c.execute(
                "UPDATE accounts SET free_used=GREATEST(free_used-1, 0) WHERE uid=$1",
                o["uid"])
        else:
            await c.execute("UPDATE accounts SET balance=balance+$1, bonus=bonus+$2 WHERE uid=$3",
                            o["from_bal"], o["from_bonus"], o["uid"])
        return True


async def pay_referrer(order_id):
    """Referal bonusi faqat pullik buyurtmalar uchun."""
    if REF_PERCENT <= 0:
        return None
    async with pool.acquire() as c, c.transaction():
        o = await c.fetchrow(
            "SELECT uid, price, is_free FROM orders WHERE id=$1", order_id)
        if not o or o["is_free"] or o["price"] <= 0:
            return None
        ref = await c.fetchval("SELECT ref_by FROM accounts WHERE uid=$1", o["uid"])
        bonus = o["price"] * REF_PERCENT // 100
        if not ref or bonus <= 0:
            return None
        exists = await c.fetchval("SELECT 1 FROM accounts WHERE uid=$1", ref)
        if exists:
            await c.execute("UPDATE accounts SET balance=balance+$1, ref_earned=ref_earned+$1 "
                            "WHERE uid=$2", bonus, ref)
        else:
            await c.execute("INSERT INTO pending_ref(uid,amount) VALUES($1,$2) "
                            "ON CONFLICT(uid) DO UPDATE SET amount=pending_ref.amount+$2",
                            ref, bonus)
        return ref, bonus


async def new_topup(uid, amount):
    return await pool.fetchval("INSERT INTO payments(uid,amount,created) VALUES($1,$2,$3) "
                               "RETURNING id", uid, amount, int(time.time()))


async def attach_chek(pid, uid, fid):
    r = await pool.fetchval("UPDATE payments SET status='pending', chek=$3 "
                            "WHERE id=$1 AND uid=$2 AND status='new' RETURNING id",
                            pid, uid, fid)
    return r is not None


async def resolve_topup(pid, approve):
    async with pool.acquire() as c, c.transaction():
        row = await c.fetchrow("UPDATE payments SET status=$2 WHERE id=$1 AND status='pending' "
                               "RETURNING uid, amount", pid, "paid" if approve else "rejected")
        if not row:
            return None
        bal = None
        if approve:
            bal = await c.fetchval(
                "INSERT INTO accounts(uid,balance,created) VALUES($1,$2,$3) "
                "ON CONFLICT(uid) DO UPDATE SET balance=accounts.balance+$2 RETURNING balance",
                row["uid"], row["amount"], int(time.time()))
        return row["uid"], row["amount"], bal


async def get_setting(key):
    return await pool.fetchval("SELECT val FROM settings WHERE key=$1", key)


async def set_setting(key, val):
    await pool.execute("INSERT INTO settings(key,val) VALUES($1,$2) "
                       "ON CONFLICT(key) DO UPDATE SET val=$2", key, val)


async def all_routes():
    rows = await pool.fetch("SELECT tur, provider FROM ai_route")
    d = dict(DEFAULT_ROUTES)
    d.update({r["tur"]: r["provider"] for r in rows})
    return d


async def get_route(tur):
    v = await pool.fetchval("SELECT provider FROM ai_route WHERE tur=$1", tur)
    return v or DEFAULT_ROUTES.get(tur, "openrouter")


async def set_route(tur, provider):
    await pool.execute("INSERT INTO ai_route(tur,provider) VALUES($1,$2) "
                       "ON CONFLICT(tur) DO UPDATE SET provider=$2", tur, provider)


async def stats():
    q = pool.fetchval
    today = int(time.time()) - 86400
    return {
        "users": await q("SELECT COUNT(*) FROM accounts"),
        "orders": await q("SELECT COUNT(*) FROM orders WHERE status='ok'"),
        "orders_today": await q("SELECT COUNT(*) FROM orders WHERE status='ok' AND created>$1", today),
        "free_orders": await q("SELECT COUNT(*) FROM orders WHERE status='ok' AND is_free=TRUE"),
        "paid_orders": await q("SELECT COUNT(*) FROM orders WHERE status='ok' AND is_free=FALSE"),
        "revenue": await q("SELECT COALESCE(SUM(price),0) FROM orders WHERE status='ok'"),
        "topups": await q("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid'"),
        "ref_total": await q("SELECT COALESCE(SUM(ref_earned),0) FROM accounts"),
        "topup_pending": await q("SELECT COUNT(*) FROM payments WHERE status='pending'"),
    }


async def mc_list():
    rows = await pool.fetch("SELECT chat_id, title, invite_link FROM mandatory_channels ORDER BY added")
    return [{"chat_id": r["chat_id"], "title": r["title"], "invite_link": r["invite_link"]}
            for r in rows]


async def mc_add(chat_id, title, invite_link):
    await pool.execute("INSERT INTO mandatory_channels(chat_id,title,invite_link,added) "
                       "VALUES($1,$2,$3,$4) "
                       "ON CONFLICT(chat_id) DO UPDATE SET title=$2, invite_link=$3",
                       chat_id, title, invite_link, int(time.time()))


async def mc_del(chat_id):
    r = await pool.fetchval("DELETE FROM mandatory_channels WHERE chat_id=$1 RETURNING chat_id",
                            chat_id)
    return r is not None


async def mc_clear():
    async with pool.acquire() as c:
        n = await c.fetchval("SELECT COUNT(*) FROM mandatory_channels")
        await c.execute("DELETE FROM mandatory_channels")
        return n or 0


db = sys.modules[__name__]

# ============================================================
#   AI KONFIGURATSIYA
# ============================================================
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                      or os.getenv("BOT_TOKEN", "").strip()
                      or os.getenv("TOKEN", "").strip())
GEMINI_KEYS = [k.strip() for k in os.getenv("GEMINI_API_KEY", "").split(",") if k.strip()]
_key_idx = 0
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-flash-lite-latest"
PORT = int(os.getenv("PORT", 10000))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


def _models(env, default):
    return [m.strip() for m in (os.getenv(env, "").strip() or default).split(",") if m.strip()]


GROQ_TEXT_MODELS = _models("GROQ_MODEL",
                           "openai/gpt-oss-120b,qwen/qwen3.8-27b,llama-3.3-70b-versatile")
GROQ_VISION_MODELS = _models("GROQ_VISION_MODEL",
                             "qwen/qwen3.8-27b,meta-llama/llama-4-scout-17b-16e-instruct")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS = _models("OPENROUTER_MODEL", "openrouter/free")

_missing = []
if not TELEGRAM_BOT_TOKEN:
    _missing.append("TELEGRAM_BOT_TOKEN")
if not (OPENROUTER_API_KEY or GROQ_API_KEY or GEMINI_KEYS):
    _missing.append("OPENROUTER_API_KEY yoki GROQ_API_KEY")
if not DATABASE_URL:
    _missing.append("DATABASE_URL")
if _missing:
    print("TOPILMADI:", ", ".join(_missing), flush=True)
    raise SystemExit("Majburiy o'zgaruvchilar yo'q: " + ", ".join(_missing))

TG_LIMIT = 4000
RETRY_STATUSES = {429, 500, 502, 503, 504}

ADMIN_IDS = {int(x) for x in (os.getenv("ADMIN_IDS", "").strip() or "6119649341")
             .replace(" ", "").split(",") if x.lstrip("-").isdigit()}

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

SYSTEM_INSTRUCTION = (
    "Siz tajribali o'qituvchi va o'quv materiallari tayyorlovchi mutaxassissiz. "
    "Faqat so'ralgan hujjat matnini yozing. O'zingizni tanishtirmang, sun'iy intellekt, model yoki yordamchi "
    "ekaningizni hech qachon aytmang. Kirish so'zlari, izohlar va oxirida taklif yoki savol yozmang. "
    "Matn so'ralgan tilda, tushunarli va to'g'ri bo'lsin."
)


class GeminiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"AI API xatosi ({status}): {body}")
        self.status = status


class NoVisionError(Exception):
    pass


def extract_text(res_json):
    candidates = res_json.get("candidates") or []
    if not candidates:
        reason = (res_json.get("promptFeedback") or {}).get("blockReason")
        if reason:
            return "Bu so'rovga javob bera olmayman. Savolni boshqacha yozib ko'ring."
        return "Javob olinmadi. Savolni qayta yuboring."
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    return text or "Javob olinmadi. Savolni qayta yuboring."


async def call_gemini_api(prompt_text, image_bytes=None):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    parts = [{"text": prompt_text}]
    if image_bytes:
        parts.append({"inline_data": {"mime_type": "image/jpeg",
                                      "data": base64.b64encode(image_bytes).decode("utf-8")}})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "generationConfig": {"temperature": 0.7},
    }
    timeout = aiohttp.ClientTimeout(total=60)
    global _key_idx
    last_error = None
    for attempt in range(3):
        retryable = False
        for offset in range(len(GEMINI_KEYS)):
            idx = (_key_idx + offset) % len(GEMINI_KEYS)
            headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_KEYS[idx]}
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, headers=headers, json=payload) as response:
                        res_json = await response.json(content_type=None)
                        if response.status == 200:
                            _key_idx = idx
                            return extract_text(res_json)
                        last_error = GeminiError(response.status, res_json)
                        logging.warning("Kalit #%s: status %s", idx + 1, response.status)
                        if response.status in (400, 401, 403, 429):
                            retryable = retryable or response.status == 429
                            continue
                        if response.status in RETRY_STATUSES:
                            retryable = True
                            break
                        raise last_error
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e
                retryable = True
                break
        if not retryable:
            break
        logging.warning("Gemini urinish %s muvaffaqiyatsiz: %s", attempt + 1, last_error)
        await asyncio.sleep(3 * (attempt + 1))
    raise last_error


async def call_openai_compatible(name, url, api_key, models, prompt_text,
                                 image_bytes=None, extra_headers=None, max_tokens=4096):
    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        user_content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt_text

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
               **(extra_headers or {})}
    timeout = aiohttp.ClientTimeout(total=180)
    last_error = None
    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_INSTRUCTION},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.7,
            "max_tokens": max_tokens,
        }
        for attempt in range(3):
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, headers=headers, json=payload) as response:
                        res_json = await response.json(content_type=None)
                        status = response.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e
                logging.warning("%s %s tarmoq xatosi: %s", name, model, e)
                await asyncio.sleep(3 * (attempt + 1))
                continue

            if status == 200 and isinstance(res_json, dict) and not res_json.get("error"):
                try:
                    text = (res_json["choices"][0]["message"].get("content") or "").strip()
                except (KeyError, IndexError, TypeError):
                    text = ""
                if text:
                    return text
                continue

            err = res_json.get("error") if isinstance(res_json, dict) else None
            code = (err or {}).get("code") if isinstance(err, dict) else None
            status = code if isinstance(code, int) and status == 200 else status
            last_error = GeminiError(status, res_json)
            logging.warning("%s %s: status %s", name, model, status)
            if status in (401, 402, 403):
                raise last_error
            if status in RETRY_STATUSES:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            break
    if last_error is None:
        return "Javob olinmadi. Savolni qayta yuboring."
    if image_bytes and isinstance(last_error, GeminiError) and last_error.status in (400, 404):
        raise NoVisionError()
    raise last_error


async def call_groq_api(prompt_text, image_bytes=None, max_tokens=4096):
    models = GROQ_VISION_MODELS if image_bytes else GROQ_TEXT_MODELS
    return await call_openai_compatible("Groq", GROQ_URL, GROQ_API_KEY, models,
                                        prompt_text, image_bytes, max_tokens=max_tokens)


async def call_openrouter_api(prompt_text, image_bytes=None, max_tokens=4096):
    return await call_openai_compatible(
        "OpenRouter", OPENROUTER_URL, OPENROUTER_API_KEY, OPENROUTER_MODELS,
        prompt_text, image_bytes,
        extra_headers={"X-Title": "homework-pro"}, max_tokens=max_tokens)


async def call_ai(prompt_text, image_bytes=None, max_tokens=4096, provider=None):
    fns = {"groq": call_groq_api, "openrouter": call_openrouter_api}
    have = {"groq": bool(GROQ_API_KEY), "openrouter": bool(OPENROUTER_API_KEY)}
    order = ["groq", "openrouter"] if provider == "groq" else ["openrouter", "groq"]
    order = [p for p in order if have[p]]
    last_error = None
    for p in order:
        try:
            return await fns[p](prompt_text, image_bytes, max_tokens=max_tokens)
        except Exception as e:
            last_error = e
            logging.warning("%s ishlamadi: %s", p, e)
    if GEMINI_KEYS:
        return await call_gemini_api(prompt_text, image_bytes)
    if last_error:
        raise last_error
    raise RuntimeError("AI kaliti sozlanmagan")


def user_error_text(e):
    if isinstance(e, NoVisionError):
        return "🖼 Hozircha rasmni o'qiy olmayapman. Savolni matnda yuboring."
    if isinstance(e, GeminiError) and e.status == 429:
        return "⏳ So'rovlar juda ko'p. 1 daqiqadan keyin urinib ko'ring."
    return "❌ Xatolik. Birozdan keyin qayta urinib ko'ring."


def clean_markdown(text):
    lines = []
    for line in text.replace("**", "").replace("__", "").splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            line = stripped.lstrip("#").strip()
        lines.append(line)
    return "\n".join(lines).strip()


async def send_long(message, text, reply_markup=None):
    text = clean_markdown(text) or "Javob olinmadi."
    chunks = []
    while len(text) > TG_LIMIT:
        cut = text.rfind("\n", 0, TG_LIMIT)
        if cut < TG_LIMIT // 2:
            cut = TG_LIMIT
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        await message.answer(chunk, reply_markup=reply_markup if last else None)


async def safe_delete(chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


def money(n):
    return f"{int(n):,}".replace(",", " ")

# ============================================================
#   ACL — OPEN rejim standart
# ============================================================
ACL_FILENAME = "homework_pro_users.json"
acl = {"mode": "open", "mode_explicit": False, "allowed": [], "blocked": [], "users": {}}
_last_request = {}
REQUEST_COOLDOWN = 6 * 3600
_acl_lock = asyncio.Lock()


def is_admin(user_id):
    return user_id in ADMIN_IDS


def has_access(user_id):
    if is_admin(user_id):
        return True
    if user_id in acl["blocked"]:
        return False
    if acl["mode"] == "closed":
        return user_id in acl["allowed"]
    return True


DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "users.json")
_backup_msg = {}
_backup_task = None
_backup_dirty = False


def _apply_acl(data):
    acl["allowed"] = [int(x) for x in data.get("allowed", [])]
    acl["blocked"] = [int(x) for x in data.get("blocked", [])]
    acl["users"] = {str(k): v for k, v in (data.get("users") or {}).items()}
    if data.get("mode_explicit"):
        acl["mode"], acl["mode_explicit"] = data.get("mode", "open"), True
        return False
    acl["mode"] = data.get("mode", "open")
    return False


async def load_acl():
    for admin_id in ADMIN_IDS:
        try:
            pm = (await bot.get_chat(admin_id)).pinned_message
            if pm and pm.document and pm.document.file_name == ACL_FILENAME:
                _backup_msg[admin_id] = pm.message_id
        except Exception as e:
            logging.warning("Admin chatini o'qib bo'lmadi (%s): %s", admin_id, e)

    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                _apply_acl(json.load(f))
            logging.info("Ro'yxat: %s ruxsat, %s blok", len(acl["allowed"]), len(acl["blocked"]))
            await _ensure_backup_pinned()
            return
        except Exception as e:
            logging.warning("users.json ni o'qib bo'lmadi: %s", e)

    for admin_id in list(_backup_msg.keys()):
        try:
            pm = (await bot.get_chat(admin_id)).pinned_message
            f = await bot.get_file(pm.document.file_id)
            data = json.loads((await bot.download_file(f.file_path)).read().decode("utf-8"))
            _apply_acl(data)
            _write_local()
            await _ensure_backup_pinned()
            return
        except Exception as e:
            logging.warning("Zaxiradan tiklab bo'lmadi: %s", e)

    await _ensure_backup_pinned()


async def _ensure_backup_pinned():
    for admin_id in ADMIN_IDS:
        if admin_id in _backup_msg:
            continue
        try:
            raw = json.dumps(acl, ensure_ascii=False, indent=1).encode("utf-8")
            msg = await bot.send_document(
                admin_id, types.BufferedInputFile(raw, filename=ACL_FILENAME),
                caption="🗂 Zaxira nusxa (bot o'zi yangilab turadi, o'chirmang)")
            await bot.pin_chat_message(admin_id, msg.message_id)
            _backup_msg[admin_id] = msg.message_id
        except Exception as e:
            logging.warning("Zaxira pin xatosi: %s", e)


def _write_local():
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(acl, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


async def _update_backup():
    global _backup_dirty
    while _backup_dirty:
        await asyncio.sleep(5)
        _backup_dirty = False
        await _push_backup()


async def _push_backup():
    raw = json.dumps(acl, ensure_ascii=False, indent=1).encode("utf-8")
    for admin_id, msg_id in list(_backup_msg.items()):
        try:
            await bot.edit_message_media(
                media=types.InputMediaDocument(
                    media=types.BufferedInputFile(raw, filename=ACL_FILENAME),
                    caption="🗂 Zaxira nusxa"),
                chat_id=admin_id, message_id=msg_id)
        except Exception as e:
            if "not modified" not in str(e).lower():
                logging.warning("Zaxira yangilash xatosi: %s", e)


async def save_acl():
    global _backup_task, _backup_dirty
    try:
        _write_local()
    except Exception as e:
        logging.warning("users.json ga yozib bo'lmadi: %s", e)
    _backup_dirty = True
    if _backup_msg and (_backup_task is None or _backup_task.done()):
        _backup_task = asyncio.create_task(_update_backup())


def user_label(user_id):
    info = acl["users"].get(str(user_id)) or {}
    name = info.get("name") or "nomsiz"
    username = f" @{info['username']}" if info.get("username") else ""
    return f"{name}{username} (ID: {user_id})"


def acl_buttons(user_id):
    return types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text="✅ Ruxsat berish", callback_data=f"acl:allow:{user_id}"),
        types.InlineKeyboardButton(text="⛔ Bloklash", callback_data=f"acl:block:{user_id}"),
    ]])


async def notify_admins(text, user_id=None, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text,
                                   reply_markup=markup or (acl_buttons(user_id) if user_id else None))
        except Exception as e:
            logging.warning("Adminga xabar yuborilmadi: %s", e)

# ============================================================
#   TILLAR
# ============================================================
LANGS = {
    "uz": ("🇺🇿 O'zbekcha", "o'zbek tilida (lotin yozuvida)", "Savollar", "Javoblar", "harf"),
    "uzk": ("🇺🇿 Ўзбекча", "o'zbek tilida (kirill yozuvida)", "Саволлар", "Жавоблар", "ҳарф"),
    "ru": ("🇷🇺 Русский", "rus tilida", "Вопросы", "Ответы", "букв"),
    "en": ("🇬🇧 English", "ingliz tilida", "Questions", "Answers", "letters"),
    "kk": ("🇰🇿 Қазақша", "qozoq tilida", "Сұрақтар", "Жауаптар", "әріп"),
    "ky": ("🇰🇬 Кыргызча", "qirg'iz tilida", "Суроолор", "Жооптор", "тамга"),
    "tg": ("🇹🇯 Тоҷикӣ", "tojik tilida (kirill yozuvida)", "Саволҳо", "Ҷавобҳо", "ҳарф"),
    "tk": ("🇹🇲 Türkmençe", "turkman tilida (lotin yozuvida)", "Soraglar", "Jogaplar", "harp"),
    "tr": ("🇹🇷 Türkçe", "turk tilida", "Sorular", "Cevaplar", "harf"),
    "de": ("🇩🇪 Deutsch", "nemis tilida", "Fragen", "Antworten", "Buchstaben"),
    "fr": ("🇫🇷 Français", "fransuz tilida", "Questions", "Réponses", "lettres"),
    "es": ("🇪🇸 Español", "ispan tilida", "Preguntas", "Respuestas", "letras"),
    "it": ("🇮🇹 Italiano", "italyan tilida", "Domande", "Risposte", "lettere"),
}


def lang_keyboard():
    rows, row = [], []
    for code, v in LANGS.items():
        row.append(types.InlineKeyboardButton(text=v[0], callback_data=f"lng:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([types.InlineKeyboardButton(text="✖️ Bekor qilish", callback_data="lng:cancel")])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


LANG_KB = lang_keyboard()


def format_rules(lang, plain=False):
    ai = LANGS[lang][1]
    if plain:
        return f"Javobni faqat {ai} yoz."
    return (f"Javobni faqat {ai} yoz; bo'lim sarlavhalarini ham shu tilga tarjima qil. "
            "Markdown ishlat: sarlavhalar \"## \" bilan, ro'yxat \"- \" bilan. "
            "Jadval, emoji, kirish so'zlari ishlatma.")


def build_crossword(text, lang):
    _, _, h_q, h_a, h_l = LANGS[lang]
    items = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        word, clue = line.split("|", 1)
        word = re.sub(r"^[\s\-•*\d.)]+", "", word)
        word = re.sub(r"[^\w]", "", word, flags=re.UNICODE).upper()
        clue = clue.strip()
        if word and clue:
            items.append((word, clue))
    if len(items) < 5:
        raise RuntimeError("Krossvord uchun yetarli so'z yo'q")
    out = [f"## {h_q}"]
    out += [f"{i}. {c} ({len(w)} {h_l})" for i, (w, c) in enumerate(items, 1)]
    out += ["", f"## {h_a}"]
    out += [f"{i}. {w}" for i, (w, _) in enumerate(items, 1)]
    return "\n".join(out)

# ============================================================
#   MENYU VA TASKS
# ============================================================
BTN_STOP = "✖️ Bekor qilish"
BTN_TOOLS = "🛠 PDF / ZIP (bepul)"
BTN_HISOB = "💰 Hisobim"
BTN_REFERAL = "👥 Referal"
BTN_ALIASES = {
    "📊 Slayd (Gamma)": "🎞 Slayd",
    "📚 Referat / Mustaqil ish": "📚 Referat",
    "🛑 To'xtatish": BTN_STOP,
}

TASKS = {
    "📝 Nazorat ishi": {
        "id": "nazorat", "name": "Nazorat ishi", "icon": "📝",
        "about": "10 ta test, 3 ta ochiq savol va javoblar bilan",
        "example": "Kvadrat tenglamalar", "max_tokens": 6000,
        "prompt": ("Quyidagi mavzu bo'yicha nazorat ishi tayyorla: \"{topic}\".\n"
                   "Tuzilishi: \"## Test savollari\" — 10 ta test (A), B), C), D) variantlari); "
                   "\"## Ochiq savollar\" — 3 ta; \"## Javoblar\" — test va ochiq savollarning yechimlari.\n"),
    },
    "🎞 Slayd": {
        "id": "slayd", "name": "Slayd", "icon": "🎞",
        "about": "8-10 ta slayd, har biri alohida sahifada",
        "example": "Quyosh sistemasi sayyoralari", "slides": True, "max_tokens": 4000,
        "prompt": (
            "Quyidagi mavzu bo'yicha taqdimot tayyorla: \"{topic}\".\n\n"
            "FAQAT quyidagi formatda yoz, boshqa hech narsa qo'shma:\n\n"
            "## Slayd 1: Kirish\n"
            "- birinchi band\n"
            "- ikkinchi band\n"
            "- uchinchi band\n"
            "---\n"
            "## Slayd 2: Asosiy qism\n"
            "- band\n"
            "- band\n"
            "---\n"
            "## Slayd 3: Xulosa\n"
            "- band\n"
            "- band\n\n"
            "QAT'IY QOIDALAR:\n"
            "1. Har bir slayd \"## Slayd N: sarlavha\" bilan boshlanadi (N = 1, 2, 3...)\n"
            "2. Har bir slayd ostida 3-5 ta band \"- \" belgisi bilan\n"
            "3. Slaydlar orasida albatta \"---\" qatori\n"
            "4. Jami 8-10 ta slayd\n"
            "5. Birinchi slayd — kirish, oxirgisi — xulosa\n"
            "6. Boshqa matn, kirish so'zlari, izoh yozma\n"
        ),
    },
    "📚 Referat": {
        "id": "referat", "name": "Referat", "icon": "📚",
        "about": "Reja, kirish, asosiy qism, xulosa va adabiyotlar",
        "example": "Amir Temur davlati", "max_tokens": 8000,
        "prompt": ("Referat: \"{topic}\".\n"
                   "\"## Reja\", \"## Kirish\", 3-4 ta asosiy bo'lim, \"## Xulosa\", "
                   "\"## Foydalanilgan adabiyotlar\". 1500-2000 so'z.\n"),
    },
    "🎓 Kurs ishi": {
        "id": "kurs", "name": "Kurs ishi", "icon": "🎓",
        "about": "Mundarija, kirish, 2 bob, xulosa va adabiyotlar",
        "example": "Raqamli iqtisodiyotning rivojlanishi", "max_tokens": 12000,
        "prompt": ("Kurs ishi: \"{topic}\".\n"
                   "\"## Mundarija\", \"## Kirish\" (dolzarblik, maqsad, vazifalar), "
                   "\"## I bob. Nazariy asoslar\", \"## II bob. Amaliy tahlil\", "
                   "\"## Xulosa va takliflar\", \"## Foydalanilgan adabiyotlar\". 3500-4500 so'z.\n"),
    },
    "✍️ Essey": {
        "id": "essey", "name": "Essey", "icon": "✍️",
        "about": "Erkin fikr, dalillar va shaxsiy xulosa",
        "example": "Texnologiya va inson kelajagi", "max_tokens": 3000,
        "prompt": ("Essey: \"{topic}\".\n"
                   "Sarlavha, kirish, 3 ta fikr (misol bilan), shaxsiy xulosa. 400-600 so'z.\n"),
    },
    "📖 Glossariy": {
        "id": "glossariy", "name": "Glossariy", "icon": "📖",
        "about": "30 ta atama va ularning izohi",
        "example": "Marketing asoslari", "max_tokens": 4000,
        "prompt": ("Glossariy: \"{topic}\".\n"
                   "\"## Glossariy\" — 30 ta atama alifbo tartibida, \"- Atama: izoh\".\n"),
    },
    "✅ Test": {
        "id": "test", "name": "Test", "icon": "✅",
        "about": "30 ta test savoli va javoblar kaliti",
        "example": "Jahon tarixi", "max_tokens": 6000,
        "prompt": ("30 ta test savoli: \"{topic}\".\n"
                   "Har biri A), B), C), D). Oxirida \"## Javoblar kaliti\" (1-A, 2-C).\n"),
    },
    "📰 Maqola": {
        "id": "maqola", "name": "Maqola", "icon": "📰",
        "about": "Annotatsiya, kalit so'zlar va asosiy matn",
        "example": "Sun'iy intellektning ta'limdagi o'rni", "max_tokens": 5000,
        "prompt": ("Ilmiy maqola: \"{topic}\".\n"
                   "Sarlavha, \"## Annotatsiya\", \"## Kalit so'zlar\", \"## Kirish\", "
                   "\"## Asosiy qism\", \"## Xulosa\", \"## Adabiyotlar\". 700-1000 so'z.\n"),
    },
    "🖋 Insho": {
        "id": "insho", "name": "Insho", "icon": "🖋",
        "about": "Kirish, asosiy qism va xulosa",
        "example": "Vatan tuyg'usi", "max_tokens": 3000,
        "prompt": ("Insho: \"{topic}\".\n"
                   "Sarlavha, kirish, 2-3 abzats, xulosa. 300-500 so'z.\n"),
    },
    "📑 Tezis": {
        "id": "tezis", "name": "Tezis", "icon": "📑",
        "about": "Konferensiya tezisi: annotatsiya va matn",
        "example": "Yoshlar orasida kitobxonlik madaniyati", "max_tokens": 3000,
        "prompt": ("Tezis: \"{topic}\".\n"
                   "Sarlavha, \"## Annotatsiya\", \"## Kalit so'zlar\", \"## Matn\" (250-400 so'z), "
                   "\"## Adabiyotlar\".\n"),
    },
    "🧩 Krossvord": {
        "id": "krossvord", "name": "Krossvord", "icon": "🧩",
        "about": "15 ta savol va javoblar (harf soni bilan)",
        "plain": True, "crossword": True,
        "example": "Kimyo elementlari", "max_tokens": 2500,
        "prompt": ("Krossvord: \"{topic}\".\n"
                   "15 ta qator: SO'Z | ta'rif. So'z bitta so'z, faqat harflar. "
                   "Boshqa hech narsa yozma.\n"),
    },
    "📘 Mustaqil ish": {
        "id": "mustaqil", "name": "Mustaqil ish", "icon": "📘",
        "about": "Reja, kirish, asosiy qism, xulosa va adabiyotlar",
        "example": "Fotosintez jarayoni", "max_tokens": 5000,
        "prompt": ("Mustaqil ish: \"{topic}\".\n"
                   "\"## Reja\", \"## Kirish\", 2-3 bo'lim, \"## Xulosa\", "
                   "\"## Foydalanilgan adabiyotlar\". 800-1200 so'z.\n"),
    },
}
TASK_ALIAS_KEYS = {k for k, v in BTN_ALIASES.items() if v in TASKS}
STOP_KEYS = {BTN_STOP} | {k for k, v in BTN_ALIASES.items() if v == BTN_STOP}
MENU_TEXTS = set(TASKS) | TASK_ALIAS_KEYS | STOP_KEYS | {BTN_TOOLS, BTN_HISOB, BTN_REFERAL}


def build_menu():
    names = list(TASKS)
    rows = [[types.KeyboardButton(text=n) for n in names[i:i + 2]]
            for i in range(0, len(names), 2)]
    rows.append([types.KeyboardButton(text=BTN_TOOLS)])
    rows.append([types.KeyboardButton(text=BTN_HISOB), types.KeyboardButton(text=BTN_REFERAL)])
    rows.append([types.KeyboardButton(text=BTN_STOP)])
    return types.ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True,
                                     is_persistent=True,
                                     input_field_placeholder="Bo'limni tanlang 👇")


MAIN_MENU = build_menu()
MENU_HINT = "Pastdagi menyudan bo'limni tanlang 👇"


class Task(StatesGroup):
    topic = State()
    lang = State()
    fmt = State()


class Tool(StatesGroup):
    pdf = State()
    zip = State()


class Topup(StatesGroup):
    amount = State()
    chek = State()


class AdminPrice(StatesGroup):
    value = State()


_busy = set()
_tool_locks = {}
_bot_username = None


async def bot_username():
    global _bot_username
    if _bot_username is None:
        _bot_username = (await bot.me()).username
    return _bot_username


async def prices_text():
    pr = await db.all_prices()
    lines = [f"{t['icon']} {t['name']}: <b>{money(pr.get(t['id'], 0))}</b> so'm"
             for t in TASKS.values()]
    return ("💲 <b>Narxlar</b>\n\n" + "\n".join(lines)
            + f"\n\n🎁 <b>Birinchi {FREE_LIMIT} ta buyurtma BEPUL!</b>"
            + "\n🛠 PDF va ZIP vositalari: <b>bepul</b>")

# ============================================================
#   MAJBURIY KANALLAR — KESH VA TEKSHIRISH
# ============================================================
SUB_CACHE_TTL = 300
_sub_cache = {}
_mc_cache = {"data": None, "ts": 0}
MC_CACHE_TTL = 60


async def _mc_get():
    now = time.monotonic()
    if _mc_cache["data"] is not None and now - _mc_cache["ts"] < MC_CACHE_TTL:
        return _mc_cache["data"]
    data = await db.mc_list()
    _mc_cache["data"] = data
    _mc_cache["ts"] = now
    return data


def _mc_invalidate():
    _mc_cache["data"] = None
    _mc_cache["ts"] = 0


async def check_subs(user_id):
    channels = await _mc_get()
    if not channels:
        return []
    now = time.monotonic()
    cached = _sub_cache.get(user_id)
    if cached and now - cached[0] < SUB_CACHE_TTL:
        return [c for c in channels if not cached[1].get(c["chat_id"], False)]

    states = {}
    missing = []
    for ch in channels:
        try:
            member = await bot.get_chat_member(ch["chat_id"], user_id)
            ok = member.status in ("creator", "administrator", "member")
            states[ch["chat_id"]] = ok
            if not ok:
                missing.append(ch)
        except Exception as e:
            logging.warning("Obuna tekshirish xatosi (%s): %s", ch["chat_id"], e)
            states[ch["chat_id"]] = True
    _sub_cache[user_id] = (now, states)
    return missing


def sub_keyboard(missing):
    rows = []
    for ch in missing:
        link = ch["invite_link"]
        if not link and str(ch["chat_id"]).startswith("@"):
            link = f"https://t.me/{ch['chat_id'].lstrip('@')}"
        if link:
            rows.append([types.InlineKeyboardButton(
                text=f"📢 {ch['title']}", url=link)])
    rows.append([types.InlineKeyboardButton(
        text="✅ Tekshirish", callback_data="subcheck")])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


def sub_text(missing):
    names = "\n".join(f"• <b>{E(ch['title'])}</b>" for ch in missing)
    return ("📢 <b>Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:</b>\n\n"
            f"{names}\n\n"
            "<i>Obuna bo'lgach, \"✅ Tekshirish\" tugmasini bosing.</i>")


# ============================================================
#   MIDDLEWARE
# ============================================================
async def account_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is not None:
        ref = None
        if isinstance(event, types.Message) and (event.text or "").startswith("/start"):
            parts = event.text.split()
            if len(parts) > 1 and parts[1].startswith("ref_") and parts[1][4:].isdigit():
                ref = int(parts[1][4:])
        try:
            created = await db.ensure_account(user.id, ref)
            if created:
                welcome = WELCOME_DEFAULT
                try:
                    raw = await db.get_setting("welcome")
                    welcome = int(raw) if raw is not None else WELCOME_DEFAULT
                except (ValueError, TypeError):
                    welcome = WELCOME_DEFAULT
                if welcome > 0:
                    await db.credit(user.id, welcome, "balance")
        except Exception:
            logging.exception("Hisob ochib bo'lmadi")
    return await handler(event, data)


async def access_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is None or is_admin(user.id):
        return await handler(event, data)

    new_user = str(user.id) not in acl["users"]
    acl["users"][str(user.id)] = {"name": user.full_name, "username": user.username}
    if new_user and ADMIN_IDS:
        async with _acl_lock:
            await save_acl()
        if acl["mode"] == "closed" and not has_access(user.id):
            _last_request[user.id] = time.monotonic()
            await notify_admins(
                f"🆕 Yangi foydalanuvchi ruxsat so'ramoqda:\n{user_label(user.id)}", user.id)
        else:
            await notify_admins(
                f"🆕 Yangi foydalanuvchi botdan foydalanishni boshladi:\n{user_label(user.id)}",
                user.id)

    if isinstance(event, types.Message) and (event.text or "").startswith("/myid"):
        return await handler(event, data)

    if has_access(user.id):
        return await handler(event, data)

    if isinstance(event, types.CallbackQuery):
        await event.answer("Sizga ruxsat berilmagan", show_alert=True)
    elif user.id in acl["blocked"]:
        await event.answer("⛔ Siz bloklangansiz. Admin bilan bog'laning.",
                           reply_markup=types.ReplyKeyboardRemove())
    else:
        now = time.monotonic()
        if (not new_user and ADMIN_IDS
                and now - _last_request.get(user.id, -REQUEST_COOLDOWN) >= REQUEST_COOLDOWN):
            _last_request[user.id] = now
            await notify_admins(
                f"🔔 Foydalanuvchi hali ham ruxsat kutmoqda:\n{user_label(user.id)}", user.id)
        await event.answer(
            "⏳ Botdan foydalanish uchun admin ruxsati kerak.\n"
            "So'rovingiz adminga yuborildi.",
            reply_markup=types.ReplyKeyboardRemove())
    return None


async def subscription_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is None or is_admin(user.id):
        return await handler(event, data)

    if isinstance(event, types.Message):
        txt = event.text or ""
        if txt.startswith(("/start", "/myid", "/cancel")):
            return await handler(event, data)
    if isinstance(event, types.CallbackQuery):
        if event.data == "subcheck":
            return await handler(event, data)

    missing = await check_subs(user.id)
    if not missing:
        return await handler(event, data)

    try:
        fsm = data.get("state")
        if fsm is not None:
            await fsm.clear()
    except Exception:
        pass

    if isinstance(event, types.CallbackQuery):
        await event.answer("Avval kanallarga obuna bo'ling!", show_alert=True)
        try:
            await event.message.answer(sub_text(missing), parse_mode="HTML",
                                       reply_markup=sub_keyboard(missing))
        except Exception:
            pass
    else:
        await event.answer(sub_text(missing), parse_mode="HTML",
                           reply_markup=sub_keyboard(missing))
    return None


dp.message.outer_middleware(account_middleware)
dp.callback_query.outer_middleware(account_middleware)
dp.message.outer_middleware(access_middleware)
dp.callback_query.outer_middleware(access_middleware)
dp.message.outer_middleware(subscription_middleware)
dp.callback_query.outer_middleware(subscription_middleware)


# ============================================================
#   ACL YORDAMCHI
# ============================================================
def parse_target(message):
    parts = (message.text or "").split()
    if len(parts) > 1 and parts[1].lstrip("-").isdigit():
        return int(parts[1])
    r = message.reply_to_message
    if r is not None:
        if r.forward_from:
            return r.forward_from.id
        for token in (r.text or "").replace(")", " ").split():
            if token.isdigit() and len(token) >= 5:
                return int(token)
    return None


async def set_access(user_id, allow):
    async with _acl_lock:
        if allow:
            if user_id in acl["blocked"]:
                acl["blocked"].remove(user_id)
            if user_id not in acl["allowed"]:
                acl["allowed"].append(user_id)
        else:
            if user_id in acl["allowed"]:
                acl["allowed"].remove(user_id)
            if user_id not in acl["blocked"]:
                acl["blocked"].append(user_id)
        await save_acl()
    try:
        if allow:
            await bot.send_message(
                user_id, "✅ Sizga ruxsat berildi!\n" + MENU_HINT,
                reply_markup=MAIN_MENU)
        else:
            await bot.send_message(user_id, "⛔ Siz bloklandingiz.",
                                   reply_markup=types.ReplyKeyboardRemove())
    except Exception:
        pass
    return ("✅ Ruxsat berildi: " if allow else "⛔ Bloklandi: ") + user_label(user_id)

# ============================================================
#   HANDLERS
# ============================================================
@dp.message(Command("myid"))
async def myid_handler(message):
    await message.answer(f"🆔 Telegram ID:\n<code>{message.from_user.id}</code>",
                         parse_mode="HTML")


@dp.message(Command("allow", "block"))
async def allow_block_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    cmd = message.text.split()[0].lstrip("/").split("@")[0]
    target = parse_target(message)
    if target is None:
        return await message.answer(
            f"Foydalanish: /{cmd} &lt;ID&gt;\n"
            f"Yoki xabarga javob qilib /{cmd}")
    if is_admin(target):
        return await message.answer("Adminni bloklab bo'lmaydi.")
    await message.answer(await set_access(target, cmd == "allow"))


@dp.callback_query(F.data.startswith("acl:"))
async def acl_callback(call):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, action, uid = call.data.split(":")
    result = await set_access(int(uid), action == "allow")
    await call.answer("✅ Bajarildi")
    try:
        await call.message.edit_text(f"{call.message.text}\n\n{result}",
                                     reply_markup=acl_buttons(int(uid)))
    except Exception:
        pass


@dp.message(Command("users"))
async def users_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    mode = ("🔒 yopiq" if acl["mode"] == "closed" else "🔓 ochiq")
    lines = [f"⚙️ Rejim: {mode}",
             f"👥 Jami: {len(acl['users'])}", ""]
    lines.append(f"✅ Ruxsat ({len(acl['allowed'])}):")
    lines += [f"• {user_label(u)}" for u in acl["allowed"]] or ["—"]
    lines.append(f"\n⛔ Blok ({len(acl['blocked'])}):")
    lines += [f"• {user_label(u)}" for u in acl["blocked"]] or ["—"]
    await send_long(message, "\n".join(lines))


@dp.message(Command("mode"))
async def mode_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    parts = message.text.split()
    if len(parts) < 2 or parts[1] not in ("open", "closed"):
        return await message.answer(
            f"Hozirgi rejim: <b>{acl['mode']}</b>\n\n"
            "/mode open — bloklanganlardan tashqari hamma\n"
            "/mode closed — faqat /allow qilinganlar",
            parse_mode="HTML")
    async with _acl_lock:
        acl["mode"], acl["mode_explicit"] = parts[1], True
        await save_acl()
    await message.answer(f"✅ Rejim: <b>{parts[1]}</b>", parse_mode="HTML")

# ============================================================
#   START / STOP
# ============================================================
@dp.message(Command("start"))
async def start_handler(message, state):
    await state.clear()
    name = E(message.from_user.first_name or "")
    greeting = f", <b>{name}</b>" if name else ""

    free_left = await db.get_free_remaining(message.from_user.id)
    welcome = (
        f"👋 <b>Assalomu alaykum{greeting}!</b>\n\n"
        "🤖 <b>Homework pro</b> — 13 tilda o'quv hujjatlarini tayyorlaydi\n\n"
        "📚 <b>Vazifalar:</b>\n"
        "├ Kurs ishi, referat, mustaqil ish\n"
        "├ Essey, insho, maqola, tezis\n"
        "├ Slayd, nazorat ishi, test\n"
        "└ Glossariy, krossvord\n\n"
        "✨ <b>Qo'shimcha:</b>\n"
        "├ 🛠 Rasmlarni PDF, fayllarni ZIP qilish (bepul)\n"
        "├ 👥 Referal dasturi (har bir ish uchun bonus)\n"
        "└ 💳 Hisobni to'ldirish\n\n"
    )
    if free_left > 0:
        welcome += (f"🎁 <b>Sizga {FREE_LIMIT} ta BEPUL buyurtma berildi!</b>\n"
                    f"├ Qoldi: <b>{free_left} ta</b>\n"
                    f"└ Istalgan hujjatni bepul tayyorlang\n\n")
    else:
        welcome += (f"🎁 Bepul buyurtmalar tugagan.\n"
                    f"💳 Hisobni to'ldirib davom eting.\n\n")

    welcome += "🚀 <i>Boshlash uchun menyudan bo'limni tanlang</i>"

    missing = await check_subs(message.from_user.id)
    if missing:
        return await message.answer(welcome + "\n\n" + sub_text(missing),
                                    parse_mode="HTML", reply_markup=sub_keyboard(missing))
    await message.answer(welcome, parse_mode="HTML", reply_markup=MAIN_MENU)


@dp.message(F.text.in_(STOP_KEYS))
@dp.message(Command("cancel"))
async def stop_handler(message, state):
    await state.clear()
    await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)


@dp.callback_query(F.data == "subcheck")
async def subcheck_handler(call):
    _sub_cache.pop(call.from_user.id, None)
    missing = await check_subs(call.from_user.id)
    if not missing:
        await call.answer("✅ Obuna tasdiqlandi!", show_alert=True)
        try:
            await call.message.delete()
        except Exception:
            pass
        await call.message.answer(
            "✅ <b>Rahmat! Endi botdan foydalanishingiz mumkin.</b>\n\n" + MENU_HINT,
            parse_mode="HTML", reply_markup=MAIN_MENU)
    else:
        await call.answer("❌ Hali ham obuna bo'lmagan kanallar bor", show_alert=True)
        try:
            await call.message.edit_text(sub_text(missing), parse_mode="HTML",
                                         reply_markup=sub_keyboard(missing))
        except Exception:
            await call.message.answer(sub_text(missing), parse_mode="HTML",
                                      reply_markup=sub_keyboard(missing))

# ============================================================
#   HISOB / TO'LOV / REFERAL
# ============================================================
@dp.message(F.text == BTN_HISOB)
@dp.message(Command("hisob"))
async def account_handler(message, state):
    await state.clear()
    uid = message.from_user.id
    acc = await db.get_account(uid)
    balance = acc["balance"] if acc else 0
    bonus = acc["bonus"] if acc else 0
    total = balance + bonus
    free_left = await db.get_free_remaining(uid)

    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="➕ Hisobni to'ldirish", callback_data="topup")],
        [types.InlineKeyboardButton(text="💲 Narxlar", callback_data="prices")],
    ])

    free_line = (f"├ 🎁 Bepul: <b>{free_left}/{FREE_LIMIT}</b> ta qoldi\n"
                 if free_left > 0 else
                 f"├ 🎁 Bepul: <b>tugagan</b>\n")

    await message.answer(
        f"💰 <b>Hisobingiz</b>\n\n"
        f"{free_line}"
        f"├ Balans: <b>{money(total)}</b> so'm\n"
        f"└ Sarflash uchun tayyor\n\n"
        f"<i>Bepul urinishlar avtomatik ishlatiladi. Tugagach, balansdan yechiladi.</i>",
        parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "prices")
async def prices_cb(call):
    await call.answer()
    await call.message.answer(await prices_text(), parse_mode="HTML")


@dp.callback_query(F.data == "topup")
async def topup_cb(call, state):
    await call.answer()
    await state.set_state(Topup.amount)
    await call.message.answer(
        f"➕ <b>Hisobni to'ldirish</b>\n\n"
        f"Qancha summa? (kamida {money(db.MIN_TOPUP)} so'm)",
        parse_mode="HTML")


@dp.message(StateFilter(Topup.amount), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def topup_amount(message, state):
    digits = re.sub(r"\D", "", message.text)
    if not digits or not (db.MIN_TOPUP <= int(digits) <= 50_000_000):
        return await message.answer(
            f"⚠️ Summani raqam bilan yozing (kamida {money(db.MIN_TOPUP)} so'm).")
    amount = int(digits)
    pid = await db.new_topup(message.from_user.id, amount)
    await state.update_data(pid=pid)
    await state.set_state(Topup.chek)
    card = await db.get_setting("card") or "Karta kiritilmagan, admin bilan bog'laning."
    await message.answer(
        f"💳 <b>{money(amount)} so'm</b> o'tkazing:\n\n"
        f"<code>{E(card)}</code>\n\n"
        "O'tkazgach chek rasmini yuboring. Admin tasdiqlagach balans to'ladi.",
        parse_mode="HTML")


@dp.message(StateFilter(Topup.chek), F.photo | F.document)
async def topup_chek(message, state):
    pid = (await state.get_data()).get("pid")
    fid = message.photo[-1].file_id if message.photo else message.document.file_id
    ok = pid and await db.attach_chek(pid, message.from_user.id, fid)
    await state.clear()
    if not ok:
        return await message.answer("So'rov eskirgan. Qaytadan boshlang.",
                                    reply_markup=MAIN_MENU)
    await message.answer("✅ Chek yuborildi. Admin tasdiqlashini kuting.",
                         reply_markup=MAIN_MENU)
    row = await db.pool.fetchrow("SELECT amount FROM payments WHERE id=$1", pid)
    kb = types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"tp:ok:{pid}"),
        types.InlineKeyboardButton(text="❌ Rad etish", callback_data=f"tp:no:{pid}"),
    ]])
    caption = (f"💳 <b>To'lov #{pid}</b>\n"
               f"{E(user_label(message.from_user.id))}\n"
               f"Summa: <b>{money(row['amount'])} so'm</b>")
    for admin_id in ADMIN_IDS:
        try:
            if message.photo:
                await bot.send_photo(admin_id, fid, caption=caption,
                                     parse_mode="HTML", reply_markup=kb)
            else:
                await bot.send_document(admin_id, fid, caption=caption,
                                        parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logging.warning("Chek adminga yuborilmadi: %s", e)


@dp.message(StateFilter(Topup.chek), ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def topup_chek_reminder(message):
    await message.answer("📸 Chek rasmini yuboring yoki \"✖️ Bekor qilish\" ni bosing.")


@dp.callback_query(F.data.startswith("tp:"))
async def topup_resolve(call):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, act, pid = call.data.split(":")
    res = await db.resolve_topup(int(pid), act == "ok")
    if not res:
        return await call.answer("Allaqachon hal qilingan", show_alert=True)
    uid, amount, bal = res
    await call.answer("✅ Bajarildi")
    ok = act == "ok"
    verdict = f"✅ Tasdiqlandi (balans: {money(bal)} so'm)" if ok else "❌ Rad etildi"
    try:
        old = call.message.caption or ""
        await call.message.edit_caption(caption=f"{old}\n\n{verdict}", reply_markup=None)
    except Exception:
        pass
    try:
        if ok:
            await bot.send_message(
                uid, f"✅ To'lov: <b>+{money(amount)} so'm</b>\n"
                     f"Balans: {money(bal)} so'm", parse_mode="HTML")
        else:
            await bot.send_message(
                uid, f"❌ {money(amount)} so'mlik to'lov tasdiqlanmadi.")
    except Exception:
        pass


@dp.message(F.text == BTN_REFERAL)
@dp.message(Command("referal"))
async def referral_handler(message, state):
    await state.clear()
    uid = message.from_user.id
    acc = await db.get_account(uid)
    count = await db.referral_count(uid)
    link = f"https://t.me/{await bot_username()}?start=ref_{uid}"
    total = ((acc["balance"] if acc else 0) + (acc["bonus"] if acc else 0))
    free_left = await db.get_free_remaining(uid)
    await message.answer(
        "👥 <b>Referal dasturi</b>\n\n"
        f"Sizning havolangiz:\n<code>{link}</code>\n\n"
        f"Har bir do'stingiz tayyorlagan <b>pullik</b> ish uchun sizga "
        f"<b>{db.REF_PERCENT}%</b> balansga qo'shiladi.\n\n"
        f"├ 👤 Taklif qilinganlar: <b>{count}</b>\n"
        f"├ 💵 Jami ishlagan: <b>{money(acc['ref_earned'] if acc else 0)}</b> so'm\n"
        f"├ 💰 Hozirgi balans: <b>{money(total)}</b> so'm\n"
        f"└ 🎁 Bepul: <b>{free_left}/{FREE_LIMIT}</b> ta qoldi",
        parse_mode="HTML", reply_markup=MAIN_MENU)

# ============================================================
#   ADMIN
# ============================================================
@dp.message(Command("stat"))
async def stat_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    s = await db.stats()
    await message.answer(
        "📊 <b>Statistika</b>\n\n"
        f"👤 Hisoblar: <b>{s['users']}</b>\n"
        f"📄 Buyurtmalar: <b>{s['orders']}</b> (24 soat: {s['orders_today']})\n"
        f"├ 🎁 Bepul: <b>{s['free_orders']}</b>\n"
        f"└ 💰 Pullik: <b>{s['paid_orders']}</b>\n"
        f"💵 Summa: <b>{money(s['revenue'])}</b> so'm\n"
        f"💳 To'ldirilgan: <b>{money(s['topups'])}</b> so'm (kutayotgan: {s['topup_pending']})\n"
        f"👥 Referal: <b>{money(s['ref_total'])}</b> so'm",
        parse_mode="HTML")


@dp.message(Command("balans"))
async def balance_check_handler(message):
    """/balans — barcha foydalanuvchilar balans holati."""
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")

    parts = message.text.split()
    if len(parts) == 2 and parts[1].isdigit():
        uid = int(parts[1])
        acc = await db.get_account(uid)
        if not acc:
            return await message.answer(f"❌ {uid} topilmadi.")
        free_left = await db.get_free_remaining(uid)
        return await message.answer(
            f"👤 <b>{uid}</b>\n"
            f"├ Balans: <b>{money(acc['balance'])}</b> so'm\n"
            f"├ Bonus: <b>{money(acc['bonus'])}</b> so'm\n"
            f"├ 🎁 Bepul: <b>{free_left}/{FREE_LIMIT}</b>\n"
            f"├ Jami: <b>{money(acc['balance'] + acc['bonus'])}</b> so'm\n"
            f"├ Ref by: {acc['ref_by'] or '—'}\n"
            f"└ Ref earned: {money(acc['ref_earned'])} so'm",
            parse_mode="HTML")

    row = await db.pool.fetchrow(
        "SELECT COUNT(*) AS n, "
        "COALESCE(SUM(balance),0) AS b, "
        "COALESCE(SUM(bonus),0) AS bn, "
        "COALESCE(SUM(balance + bonus),0) AS t, "
        "COALESCE(SUM(free_used),0) AS fu, "
        "COUNT(*) FILTER (WHERE free_used < $1) AS free_active, "
        "COUNT(*) FILTER (WHERE balance + bonus = 0 AND free_used >= $1) AS zero_broke "
        "FROM accounts", FREE_LIMIT)
    await message.answer(
        f"📊 <b>Balanslar holati</b>\n\n"
        f"👥 Jami hisoblar: <b>{row['n']}</b>\n"
        f"├ Balans summasi: <b>{money(row['b'])}</b> so'm\n"
        f"├ Bonus summasi: <b>{money(row['bn'])}</b> so'm\n"
        f"└ Jami pul: <b>{money(row['t'])}</b> so'm\n\n"
        f"🎁 <b>Bepul buyurtmalar:</b>\n"
        f"├ Ishlatilgan (jami): <b>{row['fu']}</b>\n"
        f"├ Hali bepul bor: <b>{row['free_active']}</b> ta foydalanuvchi\n"
        f"└ Bepul+pul tugagan: <b>{row['zero_broke']}</b> ta\n\n"
        f"<i>Tekshirish: /balans &lt;ID&gt;</i>",
        parse_mode="HTML")


@dp.message(Command("resetfree"))
async def resetfree_handler(message):
    """/resetfree <ID> — foydalanuvchi bepul hisoblagichini 0 ga tushirish."""
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer(
            "Foydalanish: /resetfree &lt;ID&gt;\n"
            f"Bu foydalanuvchiga yana {FREE_LIMIT} ta bepul buyurtma beradi.",
            parse_mode="HTML")
    uid = int(parts[1])
    acc = await db.get_account(uid)
    if not acc:
        return await message.answer(f"❌ {uid} topilmadi.")
    await db.pool.execute("UPDATE accounts SET free_used=0 WHERE uid=$1", uid)
    await message.answer(
        f"✅ {uid} uchun bepul hisoblagich <b>0</b> ga tushirildi.\n"
        f"Endi u yana <b>{FREE_LIMIT}</b> ta bepul buyurtma qila oladi.",
        parse_mode="HTML")


async def price_panel():
    pr = await db.all_prices()
    rows = [[types.InlineKeyboardButton(
        text=f"{t['icon']} {t['name']}: {money(pr.get(t['id'], 0))} so'm",
        callback_data=f"np:{t['id']}")] for t in TASKS.values()]
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("narx"))
async def price_handler(message, state):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    await state.clear()
    parts = message.text.split()
    ids = {t["id"]: t["name"] for t in TASKS.values()}
    if len(parts) == 3 and parts[1] in ids and parts[2].isdigit():
        await db.set_price(parts[1], int(parts[2]))
        return await message.answer(
            f"✅ {ids[parts[1]]}: <b>{money(int(parts[2]))}</b> so'm",
            parse_mode="HTML")
    await message.answer("💲 Narxini o'zgartirish uchun vazifani tanlang:",
                         reply_markup=await price_panel())


@dp.callback_query(F.data.startswith("np:"))
async def price_pick(call, state):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    tur = call.data.split(":", 1)[1]
    task = next((t for t in TASKS.values() if t["id"] == tur), None)
    if not task:
        return await call.answer("Topilmadi", show_alert=True)
    await call.answer()
    await state.set_state(AdminPrice.value)
    await state.update_data(tur=tur)
    await call.message.answer(
        f"{task['icon']} {task['name']} uchun yangi narxni yozing (masalan 8000).\n"
        "Bekor: /cancel")


@dp.message(StateFilter(AdminPrice.value), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def price_value(message, state):
    if not is_admin(message.from_user.id):
        return await state.clear()
    digits = re.sub(r"\D", "", message.text)
    if not digits or int(digits) > 100_000_000:
        return await message.answer("⚠️ Narxni raqam bilan yozing yoki /cancel.")
    tur = (await state.get_data()).get("tur")
    await db.set_price(tur, int(digits))
    await state.clear()
    await message.answer(f"✅ Narx: <b>{money(int(digits))}</b> so'm",
                         parse_mode="HTML", reply_markup=MAIN_MENU)
    await message.answer("💲 Boshqa vazifa narxi:", reply_markup=await price_panel())


async def route_panel():
    routes = await db.all_routes()
    names = {"groq": "⚡ Groq", "openrouter": "🌐 OpenRouter"}
    rows = [[types.InlineKeyboardButton(
        text=f"{t['icon']} {t['name']}: {names.get(routes.get(t['id']), 'OpenRouter')}",
        callback_data=f"ai:{t['id']}")] for t in TASKS.values()]
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("ai"))
async def route_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    await message.answer(
        "🤖 Vazifa → AI tanlash. Tugma bosganda Groq/OpenRouter almashadi.",
        reply_markup=await route_panel())


@dp.callback_query(F.data.startswith("ai:"))
async def route_toggle(call):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    tur = call.data.split(":", 1)[1]
    if not any(t["id"] == tur for t in TASKS.values()):
        return await call.answer("Topilmadi", show_alert=True)
    new = "openrouter" if await db.get_route(tur) == "groq" else "groq"
    await db.set_route(tur, new)
    await call.answer(f"Endi: {'⚡ Groq' if new == 'groq' else '🌐 OpenRouter'}")
    try:
        await call.message.edit_reply_markup(reply_markup=await route_panel())
    except Exception:
        pass


@dp.message(Command("karta"))
async def card_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        cur = await db.get_setting("card")
        return await message.answer(
            f"Hozirgi: <code>{E(cur or 'kiritilmagan')}</code>\n\n"
            "O'zgartirish: <code>/karta 8600 1234 5678 9012, Ism Familiya</code>",
            parse_mode="HTML")
    await db.set_setting("card", parts[1].strip()[:300])
    await message.answer("✅ Saqlandi.")


def _id_from_reply(message):
    r = message.reply_to_message
    if r is None:
        return None
    if r.forward_from:
        return r.forward_from.id
    for token in (r.text or r.caption or "").replace(")", " ").split():
        if token.isdigit() and len(token) >= 5:
            return int(token)
    return None


@dp.message(Command("add", "pul"))
async def add_money_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    parts = message.text.split()
    field = "balance"
    if parts and parts[-1].lower() in ("bonus", "balance"):
        field = parts.pop().lower()
    isnum = lambda x: x.lstrip("-").isdigit()
    uid = amount = None
    if len(parts) == 3 and isnum(parts[1]) and isnum(parts[2]):
        uid, amount = int(parts[1]), int(parts[2])
    elif len(parts) == 2 and isnum(parts[1]):
        uid, amount = _id_from_reply(message), int(parts[1])
    if uid is None or amount is None:
        return await message.answer(
            "/add ID summa — balansga\n"
            "/add ID summa bonus — bonusga\n"
            "Yoki xabarga javob: /add summa\n\n"
            "Masalan: <code>/add 123456789 5000</code>", parse_mode="HTML")
    if amount < 0:
        acc = await db.get_account(uid)
        current = (acc[field] if acc else 0)
        if current + amount < 0:
            return await message.answer(
                f"⚠️ {field} manfiy bo'ladi (hozir: {money(current)})")
    bal = await db.credit(uid, amount, field)
    sign = "+" if amount >= 0 else ""
    await message.answer(
        f"✅ {uid}: <b>{sign}{money(amount)}</b> so'm ({field})\n"
        f"Yangi: <b>{money(bal)}</b> so'm", parse_mode="HTML")
    if amount > 0:
        try:
            await bot.send_message(
                uid, f"🎁 Hisobingizga <b>{money(amount)} so'm</b> qo'shildi.\n"
                     f"Balans: {money(bal)} so'm", parse_mode="HTML")
        except Exception:
            pass


@dp.message(Command("bonus"))
async def welcome_bonus_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")
    parts = message.text.split()
    if len(parts) == 2 and parts[1].lstrip("-").isdigit():
        val = max(0, int(parts[1]))
        if val == 0:
            kb = types.InlineKeyboardMarkup(inline_keyboard=[[
                types.InlineKeyboardButton(
                    text="⚠️ Ha, 0 ga tushirish", callback_data="welcome_zero_yes"),
                types.InlineKeyboardButton(
                    text="✖️ Bekor qilish", callback_data="welcome_zero_no"),
            ]])
            return await message.answer(
                "⚠️ <b>DIQQAT!</b>\n\n"
                "Boshlang'ich balansni <b>0</b> ga tushirmoqchisiz.\n\n"
                "Tasdiqlaysizmi?",
                parse_mode="HTML", reply_markup=kb)
        await db.set_setting("welcome", str(val))
        return await message.answer(
            f"✅ Yangi foydalanuvchilarga <b>{money(val)} so'm</b> qo'shimcha "
            f"boshlang'ich balans beriladi (ustiga {FREE_LIMIT} ta bepul).",
            parse_mode="HTML")

    cur = WELCOME_DEFAULT
    try:
        raw = await db.get_setting("welcome")
        cur = int(raw) if raw is not None else WELCOME_DEFAULT
    except (ValueError, TypeError):
        cur = WELCOME_DEFAULT
    await message.answer(
        f"🎁 <b>Boshlang'ich sozlamalar</b>\n\n"
        f"├ Bepul buyurtmalar: <b>{FREE_LIMIT}</b> (kod ichida)\n"
        f"└ Boshlang'ich balans: <b>{money(cur)} so'm</b>\n\n"
        f"O'zgartirish: <code>/bonus 50000</code>\n"
        f"O'chirish: <code>/bonus 0</code>", parse_mode="HTML")


@dp.callback_query(F.data == "welcome_zero_yes")
async def welcome_zero_confirm(call):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    await db.set_setting("welcome", "0")
    await call.answer("✅ 0 ga tushirildi", show_alert=True)
    try:
        await call.message.edit_text(
            "⚠️ Boshlang'ich balans <b>0</b> ga tushirildi.",
            parse_mode="HTML")
    except Exception:
        pass


@dp.callback_query(F.data == "welcome_zero_no")
async def welcome_zero_cancel(call):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    await call.answer("✖️ Bekor qilindi")
    try:
        await call.message.delete()
    except Exception:
        pass

# ============================================================
#   MAJBURIY KANALLAR — ADMIN
# ============================================================
def _normalize_chat_id(target):
    target = target.strip()
    if target.startswith(("@", "-")):
        return target
    return "@" + target


@dp.message(Command("kanal"))
async def channel_handler(message):
    if not is_admin(message.from_user.id):
        return await message.answer("Faqat admin uchun.")

    parts = message.text.split()
    cmd = parts[1].lower() if len(parts) > 1 else ""

    if cmd == "clear":
        n = await db.mc_clear()
        _mc_invalidate()
        _sub_cache.clear()
        return await message.answer(f"✅ {n} ta kanal o'chirildi.")

    if cmd == "list" or not cmd:
        return await _channel_show_list(message)

    if cmd in ("add", "del"):
        target = None
        if len(parts) >= 3:
            target = _normalize_chat_id(parts[2])
        elif message.reply_to_message and message.reply_to_message.forward_from_chat:
            target = str(message.reply_to_message.forward_from_chat.id)

        if not target:
            return await message.answer(
                "/kanal add @username\n"
                "/kanal add -1001234567890\n"
                "Yoki kanaldan uzatilgan xabarga javob qilib /kanal add",
                parse_mode="HTML")

        if cmd == "add":
            return await _channel_add(message, target)
        return await _channel_del(message, target)

    await message.answer(
        "📢 <b>Majburiy kanallar</b>\n\n"
        "/kanal list — ro'yxat\n"
        "/kanal add @username — qo'shish\n"
        "/kanal del @username — o'chirish\n"
        "/kanal clear — hammasi\n\n"
        "⚠️ Bot kanalda admin bo'lishi shart!",
        parse_mode="HTML")


async def _channel_show_list(message):
    channels = await db.mc_list()
    if not channels:
        return await message.answer(
            "📭 Kanallar yo'q.\n\nQo'shish: <code>/kanal add @username</code>",
            parse_mode="HTML")
    me = await bot.me()
    lines = ["📋 <b>Majburiy kanallar:</b>\n"]
    for i, c in enumerate(channels, 1):
        try:
            m = await bot.get_chat_member(c["chat_id"], me.id)
            bot_status = ("✅ admin" if m.status in ("creator", "administrator")
                          else f"⚠️ {m.status}")
        except Exception:
            bot_status = "❌ xato"
        lines.append(
            f"{i}. <b>{E(c['title'])}</b>\n"
            f"   ├ <code>{c['chat_id']}</code>\n"
            f"   ├ {E(c['invite_link'] or '—')}\n"
            f"   └ {bot_status}")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _channel_add(message, target):
    try:
        chat = await bot.get_chat(target)
    except Exception as e:
        return await message.answer(f"❌ Topilmadi: <code>{E(str(e))}</code>",
                                    parse_mode="HTML")
    try:
        me = await bot.me()
        m = await bot.get_chat_member(chat.id, me.id)
        if m.status not in ("creator", "administrator"):
            return await message.answer(
                "⚠️ <b>Bot bu kanalda admin emas!</b>\n"
                "Avval botni kanalga admin qiling.", parse_mode="HTML")
    except Exception as e:
        return await message.answer(f"⚠️ Tekshirib bo'lmadi: <code>{E(str(e))}</code>",
                                    parse_mode="HTML")

    invite = None
    if chat.username:
        invite = f"https://t.me/{chat.username}"
    else:
        try:
            invite = await bot.export_chat_invite_link(chat.id)
        except Exception as e:
            return await message.answer(
                "⚠️ Invite havola olib bo'lmadi.\n"
                "Botga \"Foydalanuvchilarni taklif qilish\" huquqini bering.\n\n"
                f"<code>{E(str(e))}</code>", parse_mode="HTML")

    await db.mc_add(str(chat.id), chat.title or str(chat.id), invite)
    _mc_invalidate()
    _sub_cache.clear()
    await message.answer(
        f"✅ <b>Qo'shildi</b>\n\n"
        f"📢 <b>{E(chat.title or str(chat.id))}</b>\n"
        f"├ <code>{chat.id}</code>\n"
        f"└ {E(invite)}", parse_mode="HTML")


async def _channel_del(message, target):
    chat_id = target
    if not target.startswith("-"):
        channels = await db.mc_list()
        found = None
        for c in channels:
            if c["chat_id"].lstrip("@").lower() == target.lstrip("@").lower():
                found = c["chat_id"]
                break
        if found:
            chat_id = found
    ok = await db.mc_del(chat_id)
    if ok:
        _mc_invalidate()
        _sub_cache.clear()
        await message.answer(f"✅ O'chirildi: <code>{E(chat_id)}</code>",
                             parse_mode="HTML")
    else:
        await message.answer(
            f"⚠️ Topilmadi: <code>{E(target)}</code>\n"
            "Aniq ID: /kanal list", parse_mode="HTML")

# ============================================================
#   BEPUL VOSITALAR
# ============================================================
MAX_FILES = 20
MAX_FILE = 20 * 1024 * 1024
MAX_TOTAL = 45 * 1024 * 1024
TOOL_KB = types.InlineKeyboardMarkup(inline_keyboard=[[
    types.InlineKeyboardButton(text="✅ Tayyor", callback_data="tl:done"),
    types.InlineKeyboardButton(text="✖️ Bekor", callback_data="tl:cancel"),
]])


@dp.message(F.text == BTN_TOOLS)
async def tools_menu(message, state):
    await state.clear()
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🖼 Rasmlarni PDF qilish", callback_data="tool:pdf")],
        [types.InlineKeyboardButton(text="🗜 Fayllarni ZIP qilish", callback_data="tool:zip")],
    ])
    await message.answer("🛠 <b>Bepul vositalar</b>\nNimani qilamiz?",
                         parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("tool:"))
async def tool_select(call, state):
    await call.answer()
    kind = call.data.split(":", 1)[1]
    await state.set_state(Tool.pdf if kind == "pdf" else Tool.zip)
    await state.update_data(files=[], last_group=None)
    what = "rasmlarni" if kind == "pdf" else "fayllarni"
    await call.message.answer(
        f"Menga {what} yuboring. Tugagach \"✅ Tayyor\" ni bosing.\n"
        f"Eng ko'pi {MAX_FILES} ta, har biri 20 MB.", reply_markup=TOOL_KB)


@dp.message(StateFilter(Tool.pdf, Tool.zip), F.photo | F.document)
async def tool_file(message, state):
    is_pdf = await state.get_state() == Tool.pdf.state
    if message.photo:
        ph = message.photo[-1]
        fid, size, name = ph.file_id, ph.file_size or 0, f"rasm_{message.message_id}.jpg"
    else:
        d = message.document
        fid, size, name = d.file_id, d.file_size or 0, d.file_name or f"fayl_{message.message_id}"
        if is_pdf and not (d.mime_type or "").startswith("image/"):
            return await message.answer("⚠️ PDF uchun faqat rasm.")
    if size > MAX_FILE:
        return await message.answer("⚠️ Fayl 20 MB dan katta.")
    uid = message.from_user.id
    lock = _tool_locks.setdefault(uid, asyncio.Lock())
    async with lock:
        data = await state.get_data()
        files = data.get("files", [])
        if len(files) >= MAX_FILES:
            return await message.answer(f"⚠️ Eng ko'pi {MAX_FILES} ta.", reply_markup=TOOL_KB)
        if sum(f["size"] for f in files) + size > MAX_TOTAL:
            return await message.answer("⚠️ Umumiy hajm katta.", reply_markup=TOOL_KB)
        files.append({"id": fid, "name": name, "size": size})
        gid = message.media_group_id
        notify = gid is None or gid != data.get("last_group")
        await state.update_data(files=files, last_group=gid)
        n = len(files)
    if notify:
        await message.answer(f"📎 {n} ta qabul qilindi.", reply_markup=TOOL_KB)


def images_to_pdf(blobs):
    import fitz
    doc = fitz.open()
    skipped = 0
    for name, raw in blobs:
        try:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else "jpg"
            img = fitz.open(stream=raw, filetype=ext)
            page_pdf = fitz.open("pdf", img.convert_to_pdf())
            img.close()
            doc.insert_pdf(page_pdf)
            page_pdf.close()
        except Exception:
            logging.exception("Rasm xato: %s", name)
            skipped += 1
    if len(doc) == 0:
        doc.close()
        raise RuntimeError("Rasm o'qilmadi")
    out = doc.tobytes()
    doc.close()
    return out, skipped


def make_zip(blobs):
    buf = io.BytesIO()
    seen = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, raw in blobs:
            name = os.path.basename(name) or "fayl"
            seen[name] = seen.get(name, 0) + 1
            if seen[name] > 1:
                base, dot, ext = name.rpartition(".")
                name = f"{base}_{seen[name]}.{ext}" if dot else f"{name}_{seen[name]}"
            z.writestr(name, raw)
    return buf.getvalue()


@dp.callback_query(StateFilter(Tool.pdf, Tool.zip), F.data.startswith("tl:"))
async def tool_done(call, state):
    await call.answer()
    act = call.data.split(":", 1)[1]
    is_pdf = await state.get_state() == Tool.pdf.state
    files = (await state.get_data()).get("files", [])
    message = call.message
    if act == "cancel":
        await state.clear()
        return await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)
    if not files:
        return await message.answer("Avval fayl yuboring.")
    uid = call.from_user.id
    if uid in _busy:
        return await message.answer("⏳ Oldingi vazifa tugamagan.")
    _busy.add(uid)
    note = None
    try:
        await state.clear()
        note = await message.answer("⏳ <b>Tayyorlanmoqda...</b>", parse_mode="HTML")
        blobs = []
        for f in files:
            buf = await bot.download(f["id"])
            blobs.append((f["name"], buf.read()))
        if is_pdf:
            pdf, skipped = await asyncio.to_thread(images_to_pdf, blobs)
            cap = "🖼➡️📄 <b>PDF tayyor!</b>"
            if skipped:
                cap += f"\n⚠️ {skipped} ta o'qilmadi."
            await message.answer_document(
                types.BufferedInputFile(pdf, filename="rasmlar.pdf"),
                caption=cap, parse_mode="HTML", reply_markup=MAIN_MENU)
        else:
            raw = await asyncio.to_thread(make_zip, blobs)
            if len(raw) > 49 * 1024 * 1024:
                raise RuntimeError("ZIP 50 MB dan katta")
            await message.answer_document(
                types.BufferedInputFile(raw, filename="fayllar.zip"),
                caption="🗜 <b>ZIP tayyor!</b>", parse_mode="HTML", reply_markup=MAIN_MENU)
    except Exception:
        logging.exception("Vosita xatosi")
        await message.answer("❌ Tayyorlab bo'lmadi.", reply_markup=MAIN_MENU)
    finally:
        _busy.discard(uid)
        if note is not None:
            await safe_delete(message.chat.id, note.message_id)

# ============================================================
#   HUJJAT TAYYORLASH
# ============================================================
@dp.message(F.text.in_(set(TASKS) | TASK_ALIAS_KEYS))
async def task_menu(message, state):
    key = BTN_ALIASES.get(message.text, message.text)
    task = TASKS[key]
    pr = await db.price(task["id"])
    free_left = await db.get_free_remaining(message.from_user.id)

    if free_left > 0:
        price_line = (f"💰 Narxi: <b>{money(pr)}</b> so'm\n"
                      f"🎁 <b>BEPUL!</b> — {free_left}/{FREE_LIMIT} ta qoldi")
    else:
        price_line = f"💰 Narxi: <b>{money(pr)}</b> so'm"

    await state.set_state(Task.topic)
    await state.update_data(task=key)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"<i>{task['about']}</i>\n\n"
        f"{price_line}\n\n"
        f"✍️ Mavzuni yozing. Masalan: <code>{task['example']}</code>",
        parse_mode="HTML", reply_markup=MAIN_MENU)


FORMATS = {"pdf": "📄 PDF", "img": "🖼 Rasm", "txt": "💬 Matn"}
FORMAT_KB = types.InlineKeyboardMarkup(inline_keyboard=[
    [types.InlineKeyboardButton(text="📄 PDF", callback_data="fmt:pdf"),
     types.InlineKeyboardButton(text="🖼 Rasm", callback_data="fmt:img")],
    [types.InlineKeyboardButton(text="💬 Faqat matn", callback_data="fmt:txt")],
    [types.InlineKeyboardButton(text="✖️ Bekor qilish", callback_data="fmt:cancel")],
])


@dp.message(StateFilter(Task.topic), F.text, ~F.text.startswith("/"))
async def task_topic(message, state):
    topic = " ".join(message.text.split())
    if len(topic) < 3:
        return await message.answer("⚠️ Kamida 3 ta belgi.")
    if len(topic) > 200:
        return await message.answer("⚠️ 200 belgigacha.")
    data = await state.get_data()
    task = TASKS.get(data.get("task"))
    if not task:
        await state.clear()
        return await message.answer(MENU_HINT, reply_markup=MAIN_MENU)
    await state.update_data(topic=topic)
    await state.set_state(Task.lang)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"📌 Mavzu: <b>{E(topic)}</b>\n\n🌐 Qaysi tilda?",
        parse_mode="HTML", reply_markup=LANG_KB)


@dp.message(StateFilter(Task.lang))
async def task_lang_reminder(message):
    await message.answer("👆 Tilni tanlang", reply_markup=LANG_KB)


@dp.callback_query(StateFilter(Task.lang), F.data.startswith("lng:"))
async def task_lang(call, state):
    await call.answer()
    code = call.data.split(":", 1)[1]
    message = call.message
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if code == "cancel":
        await state.clear()
        return await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)
    data = await state.get_data()
    task = TASKS.get(data.get("task"))
    if code not in LANGS or not task or not data.get("topic"):
        await state.clear()
        return await message.answer(MENU_HINT, reply_markup=MAIN_MENU)
    await state.update_data(lang=code)
    await state.set_state(Task.fmt)
    pr = await db.price(task["id"])
    free_left = await db.get_free_remaining(call.from_user.id)

    if free_left > 0:
        price_line = (f"💰 Narxi: <b>{money(pr)}</b> so'm\n"
                      f"🎁 <b>BEPUL!</b> — {free_left}/{FREE_LIMIT} ta qoldi")
    else:
        price_line = f"💰 Narxi: <b>{money(pr)}</b> so'm"

    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"📌 Mavzu: <b>{E(data['topic'])}</b>\n"
        f"🌐 Til: <b>{LANGS[code][0]}</b>\n"
        f"{price_line}\n\n"
        "Ko'rinishni tanlang:",
        parse_mode="HTML", reply_markup=FORMAT_KB)


@dp.message(StateFilter(Task.fmt))
async def task_fmt_reminder(message):
    await message.answer("👆 Ko'rinishni tanlang", reply_markup=FORMAT_KB)


def render_images(pdf_bytes):
    import fitz
    images = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            images.append(page.get_pixmap(dpi=120).tobytes("png"))
    return images


async def send_images(message, images, caption):
    for start in range(0, len(images), 10):
        batch = images[start:start + 10]
        media = [
            types.InputMediaPhoto(
                media=types.BufferedInputFile(img, filename=f"sahifa_{start + i + 1}.png"),
                caption=caption if start == 0 and i == 0 else None,
            )
            for i, img in enumerate(batch)
        ]
        if len(media) == 1:
            await message.answer_photo(media[0].media, caption=media[0].caption)
        else:
            await message.answer_media_group(media)


def _progress(task, topic, fmt, step, is_free=False):
    steps = ["✍️ Matn yozilmoqda", "🎨 Fayl bezatilmoqda", "📤 Yuborilmoqda"]
    if fmt == "txt":
        steps = ["✍️ Matn yozilmoqda", "📤 Yuborilmoqda"]
    icons = {i: ("✅" if i < step else ("⏳" if i == step else "▫️"))
             for i in range(len(steps))}
    lines = [f"{icons[i]} {name}" for i, name in enumerate(steps)]
    bar = "🟩" * step + ("🟨" if step < len(steps) else "") + "⬜" * max(0, len(steps) - step - 1)
    free_badge = " · 🎁 <b>BEPUL</b>" if is_free else ""
    return (
        f"{task['icon']} <b>{task['name']}</b> · {FORMATS[fmt]}{free_badge}\n"
        f"📌 <b>{E(topic)}</b>\n\n" + "\n".join(lines) + f"\n\n{bar}\n\n<i>⏱ Odatda 1-3 daqiqa</i>")


async def _edit(msg, text):
    try:
        await msg.edit_text(text, parse_mode="HTML")
    except Exception:
        pass


@dp.callback_query(StateFilter(Task.fmt), F.data.startswith("fmt:"))
async def task_format(call, state):
    fmt = call.data.split(":", 1)[1]
    data = await state.get_data()
    task, topic = TASKS.get(data.get("task")), data.get("topic")
    lang = data.get("lang") if data.get("lang") in LANGS else "uz"
    await state.clear()
    await call.answer()
    message = call.message
    try:
        await message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if fmt == "cancel":
        return await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)
    if fmt not in FORMATS or not task or not topic:
        return await message.answer(MENU_HINT, reply_markup=MAIN_MENU)
    uid = call.from_user.id
    if uid in _busy:
        return await message.answer("⏳ Oldingi vazifa tugamagan.")

    _busy.add(uid)
    order = None
    progress = None
    delivered = False
    pr = 0
    is_free = False
    try:
        pr = await db.price(task["id"])
        order, is_free = await db.charge_or_free(uid, pr, task["id"], topic)

        if order is None:
            acc = await db.get_account(uid)
            have = (acc["balance"] + acc["bonus"]) if acc else 0
            free_left = await db.get_free_remaining(uid)
            kb = types.InlineKeyboardMarkup(inline_keyboard=[[
                types.InlineKeyboardButton(text="➕ Hisobni to'ldirish",
                                           callback_data="topup")]])
            await message.answer(
                f"💰 Mablag' yetarli emas.\n\n"
                f"├ Bepul: <b>{free_left}/{FREE_LIMIT}</b> ta qoldi\n"
                f"├ Balans: <b>{money(have)}</b> so'm\n"
                f"└ Narxi: <b>{money(pr)}</b> so'm\n\n"
                f"<i>Bepul urinishlar tugagan. Hisobni to'ldiring.</i>",
                parse_mode="HTML", reply_markup=kb)
            return

        progress = await message.answer(
            _progress(task, topic, fmt, 0, is_free), parse_mode="HTML")
        caption = (
            f"{task['icon']} <b>{task['name']}</b> tayyor!"
            + (" 🎁 <b>BEPUL</b>" if is_free else "") + "\n"
            f"📌 <b>{E(topic)}</b>\n\n"
            "<i>Topshirishdan oldin o'qib chiqing va tekshiring.</i>")

        await bot.send_chat_action(message.chat.id, "typing")
        prompt = task["prompt"].format(topic=topic) + format_rules(lang, task.get("plain", False))
        route = await db.get_route(task["id"])
        text = await call_ai(prompt, max_tokens=task["max_tokens"], provider=route)
        if task.get("crossword"):
            text = await asyncio.to_thread(build_crossword, text, lang)
        if len(text.strip()) < 200:
            raise RuntimeError(f"Juda qisqa: {text[:200]!r}")

        if fmt == "txt":
            await _edit(progress, _progress(task, topic, fmt, 1, is_free))
            await send_long(message, text)
            await safe_delete(message.chat.id, progress.message_id)
            await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
            delivered = True
        else:
            await _edit(progress, _progress(task, topic, fmt, 1, is_free))
            pdf_bytes = await asyncio.to_thread(
                pdf_maker.build_pdf, task["name"], topic, text, task.get("slides", False))
            if fmt == "img":
                try:
                    images = await asyncio.to_thread(render_images, pdf_bytes)
                    await _edit(progress, _progress(task, topic, fmt, 2, is_free))
                    await bot.send_chat_action(message.chat.id, "upload_photo")
                    await send_images(message, images, None)
                    await safe_delete(message.chat.id, progress.message_id)
                    await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
                    delivered = True
                except Exception:
                    logging.exception("Rasm xatosi, PDF yuboriladi")
                    caption += "\n\n⚠️ Rasm tayyorlanmadi, PDF yuborildi."
            if not delivered:
                await _edit(progress, _progress(task, topic, fmt, 2, is_free))
                await bot.send_chat_action(message.chat.id, "upload_document")
                await message.answer_document(
                    types.BufferedInputFile(
                        pdf_bytes, filename=pdf_maker.safe_filename(topic, task["name"])),
                    caption=caption, parse_mode="HTML", reply_markup=MAIN_MENU)
                await safe_delete(message.chat.id, progress.message_id)
                delivered = True
    except Exception as e:
        logging.exception("%s xatosi", task["name"])
        if progress is not None:
            await safe_delete(message.chat.id, progress.message_id)
        text_err = user_error_text(e)
        if order is not None and await db.refund(order):
            if is_free:
                text_err += "\n🎁 Bepul urinishingiz qaytarildi."
            else:
                text_err += f"\n💰 {money(pr)} so'm qaytarildi."
        await message.answer(text_err, reply_markup=MAIN_MENU)
    finally:
        _busy.discard(uid)

    if delivered and order is not None and not is_free:
        try:
            res = await db.pay_referrer(order)
            if res:
                ref_uid, bonus = res
                await bot.send_message(
                    ref_uid, f"🎁 Do'stingiz ish tayyorladi: <b>+{money(bonus)} so'm</b> bonus!",
                    parse_mode="HTML")
        except Exception:
            logging.exception("Referal xatosi")

# ============================================================
#   STALE / FALLBACK
# ============================================================
@dp.callback_query(F.data.startswith("fmt:"))
async def stale_format(call):
    await call.answer("Bu tugma eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.callback_query(F.data.startswith("lng:"))
async def stale_lang(call):
    await call.answer("Bu tugma eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.callback_query()
async def cb_fallback(call):
    await call.answer("Bu tugma eskirgan.", show_alert=True)


@dp.message()
async def handle_other(message, state):
    if (message.text or "").startswith("/"):
        return await message.answer("Bunday buyruq yo'q. " + MENU_HINT,
                                    reply_markup=MAIN_MENU)
    cur = await state.get_state()
    if cur is not None:
        await state.clear()
    await message.answer(MENU_HINT, reply_markup=MAIN_MENU)

# ============================================================
#   VEB / BACKGROUND
# ============================================================
async def handle_ping(request):
    return web.Response(text="✅ Homework pro ishlayapti!")


async def web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_awake():
    if not SELF_URL:
        logging.warning("RENDER_EXTERNAL_URL yo'q")
        return
    logging.info("keep_awake: %s", SELF_URL)
    await asyncio.sleep(30)
    while True:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                async with s.get(SELF_URL) as r:
                    if r.status != 200:
                        logging.warning("keep_awake: %s", r.status)
        except Exception as e:
            logging.warning("keep_awake: %s", e)
        await asyncio.sleep(240)


async def cleanup_caches():
    while True:
        await asyncio.sleep(3600)
        cutoff = time.monotonic() - REQUEST_COOLDOWN * 2
        r1 = 0
        for uid in list(_last_request):
            if _last_request[uid] < cutoff:
                del _last_request[uid]
                r1 += 1
        r2 = 0
        for uid in list(_tool_locks):
            if not _tool_locks[uid].locked():
                del _tool_locks[uid]
                r2 += 1
        now = time.monotonic()
        r3 = 0
        for uid in list(_sub_cache):
            ts, _ = _sub_cache[uid]
            if now - ts > SUB_CACHE_TTL * 10:
                del _sub_cache[uid]
                r3 += 1
        logging.info("Cleanup: %d req, %d locks, %d subs", r1, r2, r3)


async def set_commands():
    user_cmds = [
        types.BotCommand(command="start", description="Asosiy menyu"),
        types.BotCommand(command="hisob", description="Hisobim va bepul urinishlar"),
        types.BotCommand(command="referal", description="Referal havolam"),
        types.BotCommand(command="cancel", description="Bekor qilish"),
        types.BotCommand(command="myid", description="Telegram ID"),
    ]
    admin_cmds = user_cmds + [
        types.BotCommand(command="stat", description="Statistika"),
        types.BotCommand(command="balans", description="Balans holati"),
        types.BotCommand(command="resetfree", description="Bepul: /resetfree ID"),
        types.BotCommand(command="narx", description="Narxlar"),
        types.BotCommand(command="add", description="Balans: /add ID summa"),
        types.BotCommand(command="bonus", description="Boshlang'ich balans"),
        types.BotCommand(command="ai", description="AI routing"),
        types.BotCommand(command="karta", description="To'lov kartasi"),
        types.BotCommand(command="kanal", description="Majburiy kanallar"),
        types.BotCommand(command="allow", description="Ruxsat: /allow ID"),
        types.BotCommand(command="block", description="Bloklash: /block ID"),
        types.BotCommand(command="users", description="Foydalanuvchilar"),
        types.BotCommand(command="mode", description="Rejim: open/closed"),
    ]
    try:
        await bot.set_my_commands(user_cmds)
        for admin_id in ADMIN_IDS:
            await bot.set_my_commands(admin_cmds,
                                      scope=types.BotCommandScopeChat(chat_id=admin_id))
    except Exception as e:
        logging.warning("Buyruqlar xatosi: %s", e)


async def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    print(f"🤖 Homework pro bot ishga tushdi... FREE_LIMIT={FREE_LIMIT}", flush=True)

    await db.init()
    if not (GROQ_API_KEY and OPENROUTER_API_KEY):
        logging.warning("Bitta AI kalit: zaxira avtomatik ishlaydi")

    background = [
        asyncio.create_task(web_server()),
        asyncio.create_task(keep_awake()),
        asyncio.create_task(cleanup_caches()),
    ]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        if ADMIN_IDS:
            await load_acl()
        await set_commands()
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(main())