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

# ============================================================
#          HISOB, TO'LOV, NARX, REFERAL (DB LAYER)
# ============================================================

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
REF_PERCENT = int(os.getenv("REF_PERCENT", "10"))
MIN_WITHDRAW = int(os.getenv("MIN_WITHDRAW", "20000"))
MIN_TOPUP = int(os.getenv("MIN_TOPUP", "5000"))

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
  bonus BIGINT NOT NULL DEFAULT 0, ref_by BIGINT, ref_earned BIGINT NOT NULL DEFAULT 0, created BIGINT);
CREATE TABLE IF NOT EXISTS prices(tur TEXT PRIMARY KEY, summa BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(id BIGSERIAL PRIMARY KEY, uid BIGINT, tur TEXT, topic TEXT,
  price BIGINT, from_bal BIGINT, from_bonus BIGINT, status TEXT DEFAULT 'ok', created BIGINT);
CREATE TABLE IF NOT EXISTS payments(id BIGSERIAL PRIMARY KEY, uid BIGINT, amount BIGINT,
  status TEXT DEFAULT 'new', chek TEXT, created BIGINT);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS chek TEXT;
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT);
CREATE TABLE IF NOT EXISTS ai_route(tur TEXT PRIMARY KEY, provider TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS withdrawals(id BIGSERIAL PRIMARY KEY, uid BIGINT, amount BIGINT,
  card TEXT, status TEXT DEFAULT 'pending', created BIGINT);
CREATE TABLE IF NOT EXISTS pending_ref(uid BIGINT PRIMARY KEY, amount BIGINT NOT NULL DEFAULT 0);
"""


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


async def ensure_account(uid: int, ref=None) -> bool:
    """
    Hisob ochadi. Agar referrer mavjud bo'lmasa (fantom), ref_by baribir yoziladi —
    pay_referrer pending_ref jadvaliga bonusni yozib qo'yadi. Foydalanuvchi keyin
    ro'yxatdan o'tsa, bonus avtomatik qo'shiladi.
    """
    if ref is not None and ref == uid:
        ref = None
    async with pool.acquire() as c, c.transaction():
        created = await c.fetchval(
            "INSERT INTO accounts(uid, ref_by, created) VALUES($1, $2, $3) "
            "ON CONFLICT DO NOTHING RETURNING uid", uid, ref, int(time.time()))
        if created is None:
            return False
        # Pending referal bonusini qo'shish
        pending = await c.fetchval(
            "SELECT amount FROM pending_ref WHERE uid=$1 FOR UPDATE", uid)
        if pending:
            await c.execute("DELETE FROM pending_ref WHERE uid=$1", uid)
            await c.execute(
                "UPDATE accounts SET bonus=bonus+$1, ref_earned=ref_earned+$1 WHERE uid=$2",
                pending, uid)
        return True


async def get_account(uid: int):
    return await pool.fetchrow("SELECT * FROM accounts WHERE uid=$1", uid)


async def referral_count(uid: int) -> int:
    return await pool.fetchval("SELECT COUNT(*) FROM accounts WHERE ref_by=$1", uid)


async def credit(uid: int, amount: int, field: str = "balance") -> int:
    if field not in ("balance", "bonus"):
        raise ValueError(field)
    return await pool.fetchval(
        f"INSERT INTO accounts(uid, {field}, created) VALUES($1,$2,$3) "
        f"ON CONFLICT(uid) DO UPDATE SET {field}=accounts.{field}+$2 RETURNING {field}",
        uid, amount, int(time.time()))


async def price(tur: str) -> int:
    v = await pool.fetchval("SELECT summa FROM prices WHERE tur=$1", tur)
    return DEFAULT_PRICES.get(tur, 0) if v is None else v


async def set_price(tur: str, summa: int):
    await pool.execute(
        "INSERT INTO prices(tur, summa) VALUES($1,$2) "
        "ON CONFLICT(tur) DO UPDATE SET summa=$2", tur, summa)


async def all_prices() -> dict:
    rows = await pool.fetch("SELECT tur, summa FROM prices")
    d = dict(DEFAULT_PRICES)
    d.update({r["tur"]: r["summa"] for r in rows})
    return d


async def charge(uid: int, amount: int, tur: str, topic: str):
    async with pool.acquire() as c, c.transaction():
        r = await c.fetchrow(
            "SELECT balance, bonus FROM accounts WHERE uid=$1 FOR UPDATE", uid)
        if not r or r["balance"] + r["bonus"] < amount:
            return None
        from_bal = min(r["balance"], amount)
        from_bonus = amount - from_bal
        await c.execute(
            "UPDATE accounts SET balance=balance-$1, bonus=bonus-$2 WHERE uid=$3",
            from_bal, from_bonus, uid)
        return await c.fetchval(
            "INSERT INTO orders(uid,tur,topic,price,from_bal,from_bonus,created) "
            "VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id",
            uid, tur, topic[:200], amount, from_bal, from_bonus, int(time.time()))


async def refund(order_id: int) -> bool:
    async with pool.acquire() as c, c.transaction():
        o = await c.fetchrow(
            "UPDATE orders SET status='refunded' WHERE id=$1 AND status='ok' "
            "RETURNING uid, from_bal, from_bonus", order_id)
        if not o:
            return False
        await c.execute(
            "UPDATE accounts SET balance=balance+$1, bonus=bonus+$2 WHERE uid=$3",
            o["from_bal"], o["from_bonus"], o["uid"])
        return True


async def pay_referrer(order_id: int):
    if REF_PERCENT <= 0:
        return None
    async with pool.acquire() as c, c.transaction():
        o = await c.fetchrow("SELECT uid, price FROM orders WHERE id=$1", order_id)
        if not o:
            return None
        ref = await c.fetchval("SELECT ref_by FROM accounts WHERE uid=$1", o["uid"])
        bonus = o["price"] * REF_PERCENT // 100
        if not ref or bonus <= 0:
            return None
        exists = await c.fetchval("SELECT 1 FROM accounts WHERE uid=$1", ref)
        if exists:
            await c.execute(
                "UPDATE accounts SET bonus=bonus+$1, ref_earned=ref_earned+$1 WHERE uid=$2",
                bonus, ref)
        else:
            # Referrer hali ro'yxatdan o'tmagan — keyinroq qo'shamiz
            await c.execute(
                "INSERT INTO pending_ref(uid, amount) VALUES($1,$2) "
                "ON CONFLICT(uid) DO UPDATE SET amount=pending_ref.amount+$2", ref, bonus)
        return ref, bonus


async def request_withdraw(uid: int, card: str):
    async with pool.acquire() as c, c.transaction():
        bonus = await c.fetchval(
            "SELECT bonus FROM accounts WHERE uid=$1 FOR UPDATE", uid)
        if not bonus or bonus < MIN_WITHDRAW:
            return None
        await c.execute("UPDATE accounts SET bonus=0 WHERE uid=$1", uid)
        wid = await c.fetchval(
            "INSERT INTO withdrawals(uid, amount, card, created) "
            "VALUES($1,$2,$3,$4) RETURNING id",
            uid, bonus, card, int(time.time()))
        return wid, bonus


async def resolve_withdraw(wid: int, approve: bool):
    async with pool.acquire() as c, c.transaction():
        row = await c.fetchrow(
            "SELECT * FROM withdrawals WHERE id=$1 AND status='pending' FOR UPDATE", wid)
        if not row:
            return None
        if approve:
            await c.execute("UPDATE withdrawals SET status='paid' WHERE id=$1", wid)
        else:
            await c.execute("UPDATE withdrawals SET status='rejected' WHERE id=$1", wid)
            await c.execute("UPDATE accounts SET bonus=bonus+$1 WHERE uid=$2",
                            row["amount"], row["uid"])
        return row


async def new_topup(uid: int, amount: int) -> int:
    return await pool.fetchval(
        "INSERT INTO payments(uid, amount, created) VALUES($1,$2,$3) RETURNING id",
        uid, amount, int(time.time()))


async def attach_chek(pid: int, uid: int, file_id: str) -> bool:
    r = await pool.fetchval(
        "UPDATE payments SET status='pending', chek=$3 "
        "WHERE id=$1 AND uid=$2 AND status='new' RETURNING id", pid, uid, file_id)
    return r is not None


async def resolve_topup(pid: int, approve: bool):
    async with pool.acquire() as c, c.transaction():
        row = await c.fetchrow(
            "UPDATE payments SET status=$2 WHERE id=$1 AND status='pending' "
            "RETURNING uid, amount",
            pid, "paid" if approve else "rejected")
        if not row:
            return None
        bal = None
        if approve:
            bal = await c.fetchval(
                "INSERT INTO accounts(uid, balance, created) VALUES($1,$2,$3) "
                "ON CONFLICT(uid) DO UPDATE SET balance=accounts.balance+$2 RETURNING balance",
                row["uid"], row["amount"], int(time.time()))
        return row["uid"], row["amount"], bal


async def get_setting(key: str):
    return await pool.fetchval("SELECT val FROM settings WHERE key=$1", key)


async def set_setting(key: str, val: str):
    await pool.execute(
        "INSERT INTO settings(key, val) VALUES($1,$2) "
        "ON CONFLICT(key) DO UPDATE SET val=$2", key, val)


async def all_routes() -> dict:
    rows = await pool.fetch("SELECT tur, provider FROM ai_route")
    d = dict(DEFAULT_ROUTES)
    d.update({r["tur"]: r["provider"] for r in rows})
    return d


async def get_route(tur: str) -> str:
    v = await pool.fetchval("SELECT provider FROM ai_route WHERE tur=$1", tur)
    return v or DEFAULT_ROUTES.get(tur, "openrouter")


async def set_route(tur: str, provider: str):
    await pool.execute(
        "INSERT INTO ai_route(tur, provider) VALUES($1,$2) "
        "ON CONFLICT(tur) DO UPDATE SET provider=$2", tur, provider)


async def stats() -> dict:
    q = pool.fetchval
    today = int(time.time()) - 86400
    return {
        "users": await q("SELECT COUNT(*) FROM accounts"),
        "orders": await q("SELECT COUNT(*) FROM orders WHERE status='ok'"),
        "orders_today": await q("SELECT COUNT(*) FROM orders WHERE status='ok' AND created>$1", today),
        "revenue": await q("SELECT COALESCE(SUM(price),0) FROM orders WHERE status='ok'"),
        "topups": await q("SELECT COALESCE(SUM(amount),0) FROM payments WHERE status='paid'"),
        "ref_total": await q("SELECT COALESCE(SUM(ref_earned),0) FROM accounts"),
        "topup_pending": await q("SELECT COUNT(*) FROM payments WHERE status='pending'"),
        "wd_pending": await q("SELECT COUNT(*) FROM withdrawals WHERE status='pending'"),
        "wd_paid": await q("SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status='paid'"),
    }


db = sys.modules[__name__]


# ============================================================
#          AI KONFIGURATSIYA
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


def _models(env: str, default: str) -> list:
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
    print("Render bergan o'zgaruvchi nomlari (qiymatsiz):",
          sorted(k for k in os.environ
                 if any(w in k.upper() for w in ("TOKEN", "KEY", "DATABASE", "GROQ", "OPENROUTER"))),
          flush=True)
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
    def __init__(self, status: int, body):
        super().__init__(f"AI API xatosi ({status}): {body}")
        self.status = status


class NoVisionError(Exception):
    pass


def extract_text(res_json: dict) -> str:
    candidates = res_json.get("candidates") or []
    if not candidates:
        reason = (res_json.get("promptFeedback") or {}).get("blockReason")
        if reason:
            return "Bu so'rovga javob bera olmayman. Savolni boshqacha yozib ko'ring."
        return "Javob olinmadi. Savolni qayta yuboring."
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    return text or "Javob olinmadi. Savolni qayta yuboring."


async def call_gemini_api(prompt_text: str, image_bytes: bytes = None) -> str:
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


async def call_openai_compatible(name: str, url: str, api_key: str, models: list,
                                 prompt_text: str, image_bytes: bytes = None,
                                 extra_headers: dict = None,
                                 max_tokens: int = 4096) -> str:
    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        user_content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt_text

    headers = {"Authorization": f"Bearer {api_key}",
               "Content-Type": "application/json",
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
                logging.warning("%s %s: bo'sh javob, qayta urinilmoqda", name, model)
                continue

            err = res_json.get("error") if isinstance(res_json, dict) else None
            code = (err or {}).get("code") if isinstance(err, dict) else None
            status = code if isinstance(code, int) and status == 200 else status
            last_error = GeminiError(status, res_json)
            logging.warning("%s %s: status %s: %s", name, model, status, res_json)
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


async def call_groq_api(prompt_text: str, image_bytes: bytes = None,
                        max_tokens: int = 4096) -> str:
    models = GROQ_VISION_MODELS if image_bytes else GROQ_TEXT_MODELS
    return await call_openai_compatible(
        "Groq", GROQ_URL, GROQ_API_KEY, models, prompt_text, image_bytes,
        max_tokens=max_tokens)


async def call_openrouter_api(prompt_text: str, image_bytes: bytes = None,
                              max_tokens: int = 4096) -> str:
    return await call_openai_compatible(
        "OpenRouter", OPENROUTER_URL, OPENROUTER_API_KEY, OPENROUTER_MODELS,
        prompt_text, image_bytes,
        extra_headers={"X-Title": "talim-bot"}, max_tokens=max_tokens)


async def call_ai(prompt_text: str, image_bytes: bytes = None,
                  max_tokens: int = 4096, provider: str = None) -> str:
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
            logging.warning("%s ishlamadi, keyingisiga o'tilmoqda: %s", p, e)
    if GEMINI_KEYS:
        return await call_gemini_api(prompt_text, image_bytes)
    if last_error:
        raise last_error
    raise RuntimeError("AI kaliti sozlanmagan")


def user_error_text(e: Exception) -> str:
    if isinstance(e, NoVisionError):
        return "🖼 Hozircha rasmni o'qiy olmayapman. Savolni matn ko'rinishida yozib yuboring."
    if isinstance(e, GeminiError) and e.status == 429:
        return "⏳ Hozir so'rovlar juda ko'p. 1 daqiqadan keyin qayta yozing."
    return "❌ Xatolik yuz berdi. Birozdan keyin qayta urinib ko'ring."


def clean_markdown(text: str) -> str:
    lines = []
    for line in text.replace("**", "").replace("__", "").splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            line = stripped.lstrip("#").strip()
        lines.append(line)
    return "\n".join(lines).strip()


async def send_long(message: types.Message, text: str, reply_markup=None):
    text = clean_markdown(text) or "Javob olinmadi. Savolni qayta yuboring."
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


async def safe_delete(chat_id: int, message_id: int):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


def money(n) -> str:
    return f"{int(n):,}".replace(",", " ")


# ============================================================
#          ACL (FOYDALANUVCHILAR RUXSATI)
# ============================================================

ACL_FILENAME = "talim_bot_users.json"
acl = {"mode": "closed", "mode_explicit": False, "allowed": [], "blocked": [], "users": {}}
_last_request = {}
REQUEST_COOLDOWN = 6 * 3600
_acl_lock = asyncio.Lock()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def has_access(user_id: int) -> bool:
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


def _apply_acl(data: dict) -> bool:
    acl["allowed"] = [int(x) for x in data.get("allowed", [])]
    acl["blocked"] = [int(x) for x in data.get("blocked", [])]
    acl["users"] = {str(k): v for k, v in (data.get("users") or {}).items()}
    if data.get("mode_explicit"):
        acl["mode"], acl["mode_explicit"] = data.get("mode", "closed"), True
        return False
    if data.get("mode", "open") == "open":
        for uid in acl["users"]:
            if int(uid) not in acl["blocked"] and int(uid) not in acl["allowed"]:
                acl["allowed"].append(int(uid))
        acl["mode"] = "closed"
        return True
    acl["mode"] = "closed"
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
                migrated = _apply_acl(json.load(f))
            logging.info("Ro'yxat fayldan yuklandi: %s ruxsat, %s blok",
                         len(acl["allowed"]), len(acl["blocked"]))
            if migrated:
                await save_acl()
            await _ensure_backup_pinned()
            return
        except Exception as e:
            logging.warning("users.json ni o'qib bo'lmadi: %s", e)

    for admin_id, _ in list(_backup_msg.items()):
        try:
            pm = (await bot.get_chat(admin_id)).pinned_message
            f = await bot.get_file(pm.document.file_id)
            data = json.loads((await bot.download_file(f.file_path)).read().decode("utf-8"))
            migrated = _apply_acl(data)
            _write_local()
            logging.info("Ro'yxat zaxiradan tiklandi: %s ruxsat, %s blok",
                         len(acl["allowed"]), len(acl["blocked"]))
            if migrated:
                await save_acl()
            await _ensure_backup_pinned()
            return
        except Exception as e:
            logging.warning("Zaxiradan tiklab bo'lmadi (admin %s): %s", admin_id, e)

    await _ensure_backup_pinned()


async def _ensure_backup_pinned():
    """Agar admin hali zaxira faylini pin qilmagan bo'lsa — yaratib pin qilamiz."""
    for admin_id in ADMIN_IDS:
        if admin_id in _backup_msg:
            continue
        try:
            raw = json.dumps(acl, ensure_ascii=False, indent=1).encode("utf-8")
            msg = await bot.send_document(
                admin_id,
                types.BufferedInputFile(raw, filename=ACL_FILENAME),
                caption="🗂 Zaxira nusxa (bot o'zi yangilab turadi, o'chirmang)",
            )
            await bot.pin_chat_message(admin_id, msg.message_id)
            _backup_msg[admin_id] = msg.message_id
            logging.info("Zaxira fayli pin qilindi (admin %s)", admin_id)
        except Exception as e:
            logging.warning("Zaxira nusxasini pin qilib bo'lmadi (admin %s): %s", admin_id, e)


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
                    caption="🗂 Zaxira nusxa (bot o'zi yangilab turadi, o'chirmang)",
                ),
                chat_id=admin_id, message_id=msg_id,
            )
        except Exception as e:
            if "not modified" not in str(e).lower():
                logging.warning("Zaxirani yangilab bo'lmadi (admin %s): %s", admin_id, e)


async def save_acl():
    global _backup_task, _backup_dirty
    try:
        _write_local()
    except Exception as e:
        logging.warning("users.json ga yozib bo'lmadi: %s", e)
    _backup_dirty = True
    if _backup_msg and (_backup_task is None or _backup_task.done()):
        _backup_task = asyncio.create_task(_update_backup())


def user_label(user_id: int) -> str:
    info = acl["users"].get(str(user_id)) or {}
    name = info.get("name") or "nomsiz"
    username = f" @{info['username']}" if info.get("username") else ""
    return f"{name}{username} (ID: {user_id})"


def acl_buttons(user_id: int) -> types.InlineKeyboardMarkup:
    return types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text="✅ Ruxsat berish", callback_data=f"acl:allow:{user_id}"),
        types.InlineKeyboardButton(text="⛔ Bloklash", callback_data=f"acl:block:{user_id}"),
    ]])


async def notify_admins(text: str, user_id: int = None, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id, text,
                reply_markup=markup or (acl_buttons(user_id) if user_id else None))
        except Exception as e:
            logging.warning("Adminga xabar yuborilmadi: %s", e)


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
                welcome = 0
                try:
                    welcome = int(await db.get_setting("welcome") or 0)
                except (ValueError, TypeError):
                    welcome = 0
                if welcome > 0:
                    await db.credit(user.id, welcome)
                    try:
                        await bot.send_message(
                            user.id,
                            f"🎁 <b>Xush kelibsiz!</b>\n"
                            f"Hisobingizga <b>{money(welcome)} so'm</b> bonus berildi.",
                            parse_mode="HTML")
                    except Exception:
                        pass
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
        await event.answer(
            "⛔ Siz bloklangansiz. Admin bilan bog'laning.",
            reply_markup=types.ReplyKeyboardRemove())
    else:
        now = time.monotonic()
        if not new_user and ADMIN_IDS and now - _last_request.get(user.id, -REQUEST_COOLDOWN) >= REQUEST_COOLDOWN:
            _last_request[user.id] = now
            await notify_admins(
                f"🔔 Foydalanuvchi hali ham ruxsat kutmoqda:\n{user_label(user.id)}", user.id)
        await event.answer(
            "⏳ Botdan foydalanish uchun admin ruxsati kerak.\n"
            "So'rovingiz adminga yuborildi. Ruxsat berilgach, sizga shu yerda xabar keladi.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    return None


dp.message.outer_middleware(account_middleware)
dp.callback_query.outer_middleware(account_middleware)
dp.message.outer_middleware(access_middleware)
dp.callback_query.outer_middleware(access_middleware)


def parse_target(message: types.Message):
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


async def set_access(user_id: int, allow: bool) -> str:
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
                user_id,
                "✅ Sizga botdan foydalanishga ruxsat berildi!\n"
                "Pastdagi menyudan bo'limni tanlang 👇",
                reply_markup=MAIN_MENU)
        else:
            await bot.send_message(user_id, "⛔ Siz bloklandingiz.",
                                   reply_markup=types.ReplyKeyboardRemove())
    except Exception:
        pass
    return ("✅ Ruxsat berildi: " if allow else "⛔ Bloklandi: ") + user_label(user_id)


# ============================================================
#          TILLAR
# ============================================================

LANGS = {
    "uz": ("🇺🇿 O'zbekcha", "o'zbek tilida (lotin yozuvida)", "Savollar", "Javoblar", "harf"),
    "uzk": ("🇺🇿 Ўзбекча", "o'zbek tilida (kirill yozuvida)", "Саволлар", "Жавоблар", "ҳарф"),
    "ru": ("🇷🇺 Русский", "rus tilida", "Вопросы", "Ответы", "букв"),
    "en": ("🇬🇧 English", "ingliz tilida", "Questions", "Answers", "letters"),
    "kk": ("🇰🇿 Қазақша", "qozoq tilida", "Сұрақтар", "Жауаптар", "әріп"),
    "ky": ("🇰🇬 Кыргызча", "qirg'iz tilida", "Суроолор", "Жооптар", "тамга"),
    "tg": ("🇹🇯 Тоҷикӣ", "tojik tilida (kirill yozuvida)", "Саволҳо", "Ҷавобҳо", "ҳарф"),
    "tk": ("🇹🇲 Türkmençe", "turkman tilida (lotin yozuvida)", "Soraglar", "Jogaplar", "harp"),
    "tr": ("🇹🇷 Türkçe", "turk tilida", "Sorular", "Cevaplar", "harf"),
    "de": ("🇩🇪 Deutsch", "nemis tilida", "Fragen", "Antworten", "Buchstaben"),
    "fr": ("🇫🇷 Français", "fransuz tilida", "Questions", "Réponses", "lettres"),
    "es": ("🇪🇸 Español", "ispan tilida", "Preguntas", "Respuestas", "letras"),
    "it": ("🇮🇹 Italiano", "italyan tilida", "Domande", "Risposte", "lettere"),
}


def lang_keyboard() -> types.InlineKeyboardMarkup:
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


def format_rules(lang: str, plain: bool = False) -> str:
    ai = LANGS[lang][1]
    if plain:
        return f"Javobni faqat {ai} yoz."
    return (
        f"Javobni faqat {ai} yoz; bo'lim sarlavhalarini ham shu tilga tarjima qil. "
        "Markdown ishlat: bo'lim sarlavhalari \"## \" bilan, ro'yxat bandlari \"- \" bilan boshlansin. "
        "Jadval, emoji va kirish so'zlari ishlatma, oxirida qo'shimcha savol yoki taklif yozma."
    )


def build_crossword(text: str, lang: str) -> str:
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
        raise RuntimeError("Krossvord uchun yetarli so'z olinmadi")
    out = [f"## {h_q}"]
    out += [f"{i}. {c} ({len(w)} {h_l})" for i, (w, c) in enumerate(items, 1)]
    out += ["", f"## {h_a}"]
    out += [f"{i}. {w}" for i, (w, _) in enumerate(items, 1)]
    return "\n".join(out)


# ============================================================
#          MENYU VA TASKS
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
        "prompt": (
            "Quyidagi mavzu bo'yicha nazorat ishi tayyorla: \"{topic}\".\n"
            "Tuzilishi: \"## Test savollari\" bo'limida 10 ta test savoli (har birida A), B), C), D) variantlari alohida qatorda); "
            "\"## Ochiq savollar\" bo'limida 3 ta ochiq savol yoki masala; "
            "\"## Javoblar\" bo'limida test javoblari va ochiq savollarning qisqa, bosqichma-bosqich yechimlari.\n"
        ),
    },
    "🎞 Slayd": {
        "id": "slayd", "name": "Slayd", "icon": "🎞",
        "about": "8-10 ta slayd, har biri alohida sahifada",
        "example": "Quyosh sistemasi sayyoralari", "slides": True, "max_tokens": 4000,
        "prompt": (
            "Quyidagi mavzu bo'yicha taqdimot slaydlari matnini tayyorla: \"{topic}\".\n"
            "8-10 ta slayd. Har bir slayd \"## Slayd N: sarlavha\" qatori bilan boshlansin, so'ng 3-5 ta qisqa band (\"- \" bilan). "
            "Birinchi slayd reja, oxirgisi xulosa bo'lsin. Slaydlar orasiga \"---\" qatorini qo'y.\n"
        ),
    },
    "📚 Referat": {
        "id": "referat", "name": "Referat", "icon": "📚",
        "about": "Reja, kirish, asosiy qism, xulosa va adabiyotlar",
        "example": "Amir Temur davlati", "max_tokens": 8000,
        "prompt": (
            "Quyidagi mavzu bo'yicha referat yoz: \"{topic}\".\n"
            "Bo'limlar: \"## Reja\", \"## Kirish\", 3-4 ta asosiy bo'lim (har biri bir necha to'liq abzats), "
            "\"## Xulosa\", \"## Foydalanilgan adabiyotlar\" (faqat mavjudligi aniq ma'lum manbalar). "
            "Ilmiy uslubda, taxminan 1500-2000 so'z.\n"
        ),
    },
    "🎓 Kurs ishi": {
        "id": "kurs", "name": "Kurs ishi", "icon": "🎓",
        "about": "Mundarija, kirish, 2 bob, xulosa va adabiyotlar",
        "example": "Raqamli iqtisodiyotning rivojlanishi", "max_tokens": 12000,
        "prompt": (
            "Quyidagi mavzu bo'yicha kurs ishi matnini yoz: \"{topic}\".\n"
            "Bo'limlar: \"## Mundarija\", \"## Kirish\" (mavzuning dolzarbligi, maqsad va vazifalar, ob'ekt va predmet, usullar), "
            "\"## I bob. Nazariy asoslar\" (3 ta paragraf), \"## II bob. Amaliy tahlil\" (3 ta paragraf), "
            "\"## Xulosa va takliflar\", \"## Foydalanilgan adabiyotlar\" (faqat mavjudligi aniq ma'lum manbalar). "
            "Ilmiy uslubda, taxminan 3500-4500 so'z.\n"
        ),
    },
    "✍️ Essey": {
        "id": "essey", "name": "Essey", "icon": "✍️",
        "about": "Erkin fikr, dalillar va shaxsiy xulosa",
        "example": "Texnologiya va inson kelajagi", "max_tokens": 3000,
        "prompt": (
            "Quyidagi mavzu bo'yicha essey yoz: \"{topic}\".\n"
            "Sarlavha (\"## \" bilan), qisqa kirish, 3 ta fikr yoki dalil (har biri alohida abzats, misol bilan), "
            "shaxsiy xulosa. 400-600 so'z, erkin va jonli uslubda.\n"
        ),
    },
    "📖 Glossariy": {
        "id": "glossariy", "name": "Glossariy", "icon": "📖",
        "about": "30 ta atama va ularning izohi",
        "example": "Marketing asoslari", "max_tokens": 4000,
        "prompt": (
            "Quyidagi mavzu bo'yicha glossariy tuz: \"{topic}\".\n"
            "\"## Glossariy\" sarlavhasi ostida 30 ta atama alifbo tartibida. Har biri \"- Atama: izoh\" ko'rinishida, "
            "izoh 1-2 gap bo'lsin.\n"
        ),
    },
    "✅ Test": {
        "id": "test", "name": "Test", "icon": "✅",
        "about": "30 ta test savoli va javoblar kaliti",
        "example": "Jahon tarixi", "max_tokens": 6000,
        "prompt": (
            "Quyidagi mavzu bo'yicha 30 ta test savoli tuz: \"{topic}\".\n"
            "\"## Test savollari\" bo'limida har bir savol raqamlangan, A), B), C), D) variantlari alohida qatorda, bitta to'g'ri javob. "
            "Oxirida \"## Javoblar kaliti\" bo'limida javoblar (masalan: 1-A, 2-C).\n"
        ),
    },
    "📰 Maqola": {
        "id": "maqola", "name": "Maqola", "icon": "📰",
        "about": "Annotatsiya, kalit so'zlar va asosiy matn",
        "example": "Sun'iy intellektning ta'limdagi o'rni", "max_tokens": 5000,
        "prompt": (
            "Quyidagi mavzu bo'yicha ilmiy-ommabop maqola yoz: \"{topic}\".\n"
            "Tuzilishi: sarlavha (\"## \" bilan), \"## Annotatsiya\" (3-4 gap), \"## Kalit so'zlar\" (5-7 ta), \"## Kirish\", "
            "\"## Asosiy qism\" (bir necha abzats), \"## Xulosa\", \"## Adabiyotlar\" (faqat mavjudligi aniq ma'lum manbalar). "
            "700-1000 so'z.\n"
        ),
    },
    "🖋 Insho": {
        "id": "insho", "name": "Insho", "icon": "🖋",
        "about": "Kirish, asosiy qism va xulosa",
        "example": "Vatan tuyg'usi", "max_tokens": 3000,
        "prompt": (
            "Quyidagi mavzu bo'yicha insho yoz: \"{topic}\".\n"
            "Sarlavha (\"## \" bilan), kirish, asosiy qism (2-3 abzats), xulosa. 300-500 so'z, ravon badiiy-publitsistik uslubda.\n"
        ),
    },
    "📑 Tezis": {
        "id": "tezis", "name": "Tezis", "icon": "📑",
        "about": "Konferensiya tezisi: annotatsiya va matn",
        "example": "Yoshlar orasida kitobxonlik madaniyati", "max_tokens": 3000,
        "prompt": (
            "Quyidagi mavzu bo'yicha ilmiy anjuman tezisini yoz: \"{topic}\".\n"
            "Tuzilishi: sarlavha (\"## \" bilan), \"## Annotatsiya\" (3-4 gap), \"## Kalit so'zlar\" (4-6 ta), "
            "\"## Matn\" (250-400 so'z), \"## Adabiyotlar\" (3-5 ta, faqat mavjudligi aniq ma'lum manbalar).\n"
        ),
    },
    "🧩 Krossvord": {
        "id": "krossvord", "name": "Krossvord", "icon": "🧩",
        "about": "15 ta savol va javoblar (harf soni bilan)",
        "plain": True, "crossword": True,
        "example": "Kimyo elementlari", "max_tokens": 2500,
        "prompt": (
            "Quyidagi mavzu bo'yicha krossvord uchun 15 ta so'z va ta'rif tuz: \"{topic}\".\n"
            "Har bir qatorda faqat bitta yozuv: SO'Z | ta'rif. So'z bitta so'zdan iborat, faqat harflar bo'lsin. "
            "Boshqa hech narsa (raqam, sarlavha, izoh) yozma.\n"
        ),
    },
    "📘 Mustaqil ish": {
        "id": "mustaqil", "name": "Mustaqil ish", "icon": "📘",
        "about": "Reja, kirish, asosiy qism, xulosa va adabiyotlar",
        "example": "Fotosintez jarayoni", "max_tokens": 5000,
        "prompt": (
            "Quyidagi mavzu bo'yicha mustaqil ish yoz: \"{topic}\".\n"
            "Bo'limlar: \"## Reja\", \"## Kirish\", 2-3 ta asosiy bo'lim, \"## Xulosa\", "
            "\"## Foydalanilgan adabiyotlar\" (faqat mavjudligi aniq ma'lum manbalar). 800-1200 so'z.\n"
        ),
    },
}
TASK_ALIAS_KEYS = {k for k, v in BTN_ALIASES.items() if v in TASKS}
STOP_KEYS = {BTN_STOP} | {k for k, v in BTN_ALIASES.items() if v == BTN_STOP}
MENU_TEXTS = set(TASKS) | TASK_ALIAS_KEYS | STOP_KEYS | {BTN_TOOLS, BTN_HISOB, BTN_REFERAL}


def build_menu() -> types.ReplyKeyboardMarkup:
    names = list(TASKS)
    rows = [[types.KeyboardButton(text=n) for n in names[i:i + 2]]
            for i in range(0, len(names), 2)]
    rows.append([types.KeyboardButton(text=BTN_TOOLS)])
    rows.append([types.KeyboardButton(text=BTN_HISOB), types.KeyboardButton(text=BTN_REFERAL)])
    rows.append([types.KeyboardButton(text=BTN_STOP)])
    return types.ReplyKeyboardMarkup(
        keyboard=rows, resize_keyboard=True, is_persistent=True,
        input_field_placeholder="Bo'limni tanlang 👇")


MAIN_MENU = build_menu()
MENU_HINT = "Pastdagi menyudan bo'limni tanlang 👇"
E = html.escape


class Task(StatesGroup):
    topic = State()
    lang = State()
    fmt = State()


class Tool(StatesGroup):
    pdf = State()
    zip = State()


class Wd(StatesGroup):
    card = State()


class Topup(StatesGroup):
    amount = State()
    chek = State()


class AdminPrice(StatesGroup):
    value = State()


_busy = set()
_tool_locks = {}
_bot_username = None


async def bot_username() -> str:
    global _bot_username
    if _bot_username is None:
        _bot_username = (await bot.me()).username
    return _bot_username


async def prices_text() -> str:
    pr = await db.all_prices()
    lines = [f"{t['icon']} {t['name']}: <b>{money(pr.get(t['id'], 0))}</b> so'm"
             for t in TASKS.values()]
    return ("💲 <b>Narxlar</b>\n\n"
            + "\n".join(lines)
            + "\n\n🛠 PDF va ZIP vositalari: <b>bepul</b>")


# ============================================================
#          HANDLERS
# ============================================================

@dp.message(Command("myid"))
async def myid_handler(message: types.Message):
    await message.answer(
        f"🆔 Sizning Telegram ID ingiz:\n<code>{message.from_user.id}</code>",
        parse_mode="HTML")


@dp.message(Command("allow", "block"))
async def allow_block_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    cmd = message.text.split()[0].lstrip("/").split("@")[0]
    target = parse_target(message)
    if target is None:
        return await message.answer(
            f"Foydalanish: /{cmd} &lt;ID&gt;\n"
            "Yoki foydalanuvchi haqidagi xabarga javob qilib /{cmd} yozing.".replace("{cmd}", cmd))
    if is_admin(target):
        return await message.answer("Adminni bloklab bo'lmaydi.")
    await message.answer(await set_access(target, cmd == "allow"))


@dp.callback_query(F.data.startswith("acl:"))
async def acl_callback(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, action, uid = call.data.split(":")
    result = await set_access(int(uid), action == "allow")
    await call.answer("✅ Bajarildi")
    try:
        await call.message.edit_text(
            f"{call.message.text}\n\n{result}", reply_markup=acl_buttons(int(uid)))
    except Exception:
        pass


@dp.message(Command("users"))
async def users_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    mode = ("🔒 yopiq (faqat ruxsat berilganlar)" if acl["mode"] == "closed"
            else "🔓 ochiq (bloklanganlardan tashqari hamma)")
    lines = [f"⚙️ Rejim: {mode}",
             f"👥 Jami foydalanuvchilar: {len(acl['users'])}", ""]
    lines.append(f"✅ Ruxsat berilganlar ({len(acl['allowed'])}):")
    lines += [f"• {user_label(u)}" for u in acl["allowed"]] or ["—"]
    lines.append(f"\n⛔ Bloklanganlar ({len(acl['blocked'])}):")
    lines += [f"• {user_label(u)}" for u in acl["blocked"]] or ["—"]
    await send_long(message, "\n".join(lines))


@dp.message(Command("mode"))
async def mode_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    parts = message.text.split()
    if len(parts) < 2 or parts[1] not in ("open", "closed"):
        return await message.answer(
            f"Hozirgi rejim: <b>{acl['mode']}</b>\n\n"
            "/mode open — bloklanganlardan tashqari hamma foydalanadi\n"
            "/mode closed — faqat /allow qilinganlar foydalanadi",
            parse_mode="HTML")
    async with _acl_lock:
        acl["mode"], acl["mode_explicit"] = parts[1], True
        await save_acl()
    await message.answer(f"✅ Rejim: <b>{parts[1]}</b>", parse_mode="HTML")


# ---------------- START / STOP ----------------

@dp.message(Command("start"))
async def start_handler(message: types.Message, state: FSMContext):
    await state.clear()
    name = E(message.from_user.first_name or "")
    greeting = f", <b>{name}</b>" if name else ""
    await message.answer(
        f"👋 <b>Assalomu alaykum{greeting}!</b>\n\n"
        "🤖 <b>Ziyokor talaba</b> — 13 tilda o'quv hujjatlarini tayyorlaydi\n\n"
        "📚 <b>Vazifalar:</b>\n"
        "├ Kurs ishi, referat, mustaqil ish\n"
        "├ Essey, insho, maqola, tezis\n"
        "├ Slayd, nazorat ishi, test\n"
        "└ Glossariy, krossvord\n\n"
        "✨ <b>Qo'shimcha:</b>\n"
        "├ 🛠 Rasmlarni PDF, fayllarni ZIP qilish (bepul)\n"
        "├ 👥 Referal dasturi (har bir ish uchun bonus)\n"
        "└ 💳 Hisobni to'ldirish va bonus yechish\n\n"
        "🚀 <i>Boshlash uchun quyidagi menyudan bo'limni tanlang</i>",
        parse_mode="HTML",
        reply_markup=MAIN_MENU,
    )


@dp.message(F.text.in_(STOP_KEYS))
@dp.message(Command("cancel"))
async def stop_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)


# ---------------- HISOB / TO'LOV / REFERAL ----------------

@dp.message(F.text == BTN_HISOB)
@dp.message(Command("hisob"))
async def account_handler(message: types.Message, state: FSMContext):
    await state.clear()
    acc = await db.get_account(message.from_user.id)
    balance, bonus = (acc["balance"], acc["bonus"]) if acc else (0, 0)
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="➕ Hisobni to'ldirish", callback_data="topup")],
        [types.InlineKeyboardButton(text="💲 Narxlar", callback_data="prices"),
         types.InlineKeyboardButton(text="💸 Bonusni yechish", callback_data="wd")],
    ])
    await message.answer(
        f"💰 <b>Hisobingiz</b>\n\n"
        f"├ Asosiy balans: <b>{money(balance)}</b> so'm\n"
        f"├ Referal bonusi: <b>{money(bonus)}</b> so'm\n"
        f"└ Jami: <b>{money(balance + bonus)}</b> so'm",
        parse_mode="HTML", reply_markup=kb,
    )


@dp.callback_query(F.data == "prices")
async def prices_cb(call: types.CallbackQuery):
    await call.answer()
    await call.message.answer(await prices_text(), parse_mode="HTML")


@dp.callback_query(F.data == "topup")
async def topup_cb(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(Topup.amount)
    await call.message.answer(
        "➕ <b>Hisobni to'ldirish</b>\n\n"
        f"Qancha summa o'tkazmoqchisiz?\n"
        f"<i>(kamida {money(db.MIN_TOPUP)} so'm)</i>",
        parse_mode="HTML")


@dp.message(StateFilter(Topup.amount), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def topup_amount(message: types.Message, state: FSMContext):
    digits = re.sub(r"\D", "", message.text)
    if not digits or not (db.MIN_TOPUP <= int(digits) <= 50_000_000):
        return await message.answer(
            f"⚠️ Summani raqam bilan yozing (kamida {money(db.MIN_TOPUP)} so'm).")
    amount = int(digits)
    pid = await db.new_topup(message.from_user.id, amount)
    await state.update_data(pid=pid)
    await state.set_state(Topup.chek)
    card = await db.get_setting("card") or "Karta raqami hali kiritilmagan. Admin bilan bog'laning."
    await message.answer(
        f"💳 <b>{money(amount)} so'm</b> o'tkazing:\n\n"
        f"<code>{E(card)}</code>\n\n"
        "O'tkazgach, to'lov chekining rasmini (skrinshot) shu yerga yuboring.\n"
        "Admin tasdiqlagach, hisobingiz to'ldiriladi.",
        parse_mode="HTML")


@dp.message(StateFilter(Topup.chek), F.photo | F.document)
async def topup_chek(message: types.Message, state: FSMContext):
    pid = (await state.get_data()).get("pid")
    fid = message.photo[-1].file_id if message.photo else message.document.file_id
    ok = pid and await db.attach_chek(pid, message.from_user.id, fid)
    await state.clear()
    if not ok:
        return await message.answer("Bu to'lov so'rovi eskirgan. Qaytadan boshlang.",
                                    reply_markup=MAIN_MENU)
    await message.answer(
        "✅ Chek yuborildi.\n"
        "Admin tasdiqlagach, hisobingiz to'ldiriladi va sizga xabar keladi.",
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
async def topup_chek_reminder(message: types.Message):
    await message.answer("📸 Chek rasmini (skrinshot) yuboring yoki \"✖️ Bekor qilish\" ni bosing.")


@dp.callback_query(F.data.startswith("tp:"))
async def topup_resolve(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, act, pid = call.data.split(":")
    res = await db.resolve_topup(int(pid), act == "ok")
    if not res:
        return await call.answer("Bu to'lov allaqachon hal qilingan", show_alert=True)
    uid, amount, bal = res
    await call.answer("✅ Bajarildi")
    ok = act == "ok"
    verdict = f"✅ Tasdiqlandi (balans: {money(bal)} so'm)" if ok else "❌ Rad etildi"
    try:
        await call.message.edit_caption(caption=f"{call.message.caption}\n\n{verdict}",
                                        reply_markup=None)
    except Exception:
        pass
    try:
        if ok:
            await bot.send_message(
                uid,
                f"✅ To'lov tasdiqlandi: <b>+{money(amount)} so'm</b>\n"
                f"Asosiy balans: {money(bal)} so'm",
                parse_mode="HTML")
        else:
            await bot.send_message(
                uid,
                f"❌ {money(amount)} so'mlik to'lovingiz tasdiqlanmadi.\n"
                "Savol bo'lsa admin bilan bog'laning.")
    except Exception:
        pass


@dp.message(F.text == BTN_REFERAL)
@dp.message(Command("referal"))
async def referral_handler(message: types.Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    acc = await db.get_account(uid)
    count = await db.referral_count(uid)
    link = f"https://t.me/{await bot_username()}?start=ref_{uid}"
    await message.answer(
        "👥 <b>Referal dasturi</b>\n\n"
        f"Sizning havolangiz:\n"
        f"<code>{link}</code>\n\n"
        f"Har bir do'stingiz tayyorlagan ish uchun sizga <b>{db.REF_PERCENT}%</b> bonus tushadi.\n\n"
        f"├ 👤 Taklif qilinganlar: <b>{count}</b>\n"
        f"├ 💵 Jami ishlagan: <b>{money(acc['ref_earned'] if acc else 0)}</b> so'm\n"
        f"└ 🎁 Hozirgi bonus: <b>{money(acc['bonus'] if acc else 0)}</b> so'm\n\n"
        f"<i>Bonusni ish buyurtmasiga ishlatish yoki {money(db.MIN_WITHDRAW)} so'mdan yechib olish mumkin.</i>",
        parse_mode="HTML", reply_markup=MAIN_MENU,
    )


@dp.callback_query(F.data == "wd")
async def withdraw_start(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    acc = await db.get_account(call.from_user.id)
    bonus = acc["bonus"] if acc else 0
    if bonus < db.MIN_WITHDRAW:
        return await call.message.answer(
            f"Yechish uchun bonus kamida <b>{money(db.MIN_WITHDRAW)} so'm</b> bo'lishi kerak.\n"
            f"Hozir: {money(bonus)} so'm.", parse_mode="HTML")
    await state.set_state(Wd.card)
    await call.message.answer(
        f"💸 <b>{money(bonus)} so'm</b> yechiladi.\n"
        "Karta raqamingizni yuboring (16 xona):", parse_mode="HTML")


@dp.message(StateFilter(Wd.card), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def withdraw_card(message: types.Message, state: FSMContext):
    card = re.sub(r"\D", "", message.text)
    if len(card) != 16:
        return await message.answer("⚠️ Karta raqami 16 ta raqamdan iborat bo'lishi kerak.")
    res = await db.request_withdraw(message.from_user.id, card)
    await state.clear()
    if not res:
        return await message.answer("Bonus yetarli emas.", reply_markup=MAIN_MENU)
    wid, amount = res
    await message.answer(
        f"✅ So'rov #{wid} yuborildi ({money(amount)} so'm).\n"
        "Admin tasdiqlagach, kartaga o'tkaziladi.",
        reply_markup=MAIN_MENU)
    kb = types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text="✅ To'landi", callback_data=f"wdr:ok:{wid}"),
        types.InlineKeyboardButton(text="❌ Rad etish", callback_data=f"wdr:no:{wid}"),
    ]])
    await notify_admins(
        f"💸 <b>Yechish so'rovi #{wid}</b>\n"
        f"{E(user_label(message.from_user.id))}\n"
        f"Summa: <b>{money(amount)} so'm</b>\n"
        f"Karta: <code>{card}</code>",
        markup=kb)


@dp.callback_query(F.data.startswith("wdr:"))
async def withdraw_resolve(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, act, wid = call.data.split(":")
    row = await db.resolve_withdraw(int(wid), act == "ok")
    if not row:
        return await call.answer("Bu so'rov allaqachon hal qilingan", show_alert=True)
    await call.answer("✅ Bajarildi")
    ok = act == "ok"
    try:
        verdict = "✅ To'landi" if ok else "❌ Rad etildi (bonus qaytarildi)"
        await call.message.edit_text(f"{call.message.text}\n\n{verdict}")
    except Exception:
        pass
    try:
        await bot.send_message(
            row["uid"],
            (f"✅ <b>{money(row['amount'])} so'm</b> kartangizga o'tkazildi." if ok else
             f"❌ Yechish so'rovi rad etildi.\n"
             f"<b>{money(row['amount'])} so'm</b> bonusingizga qaytarildi."),
            parse_mode="HTML")
    except Exception:
        pass


# ---------------- ADMIN: STATISTIKA, NARX, BONUS ----------------

@dp.message(Command("stat"))
async def stat_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    s = await db.stats()
    await message.answer(
        "📊 <b>Statistika</b>\n\n"
        f"👤 Hisoblar: <b>{s['users']}</b>\n"
        f"📄 Buyurtmalar: <b>{s['orders']}</b> (24 soatda: {s['orders_today']})\n"
        f"💵 Buyurtmalar summasi: <b>{money(s['revenue'])}</b> so'm\n"
        f"💳 To'ldirilgan: <b>{money(s['topups'])}</b> so'm (kutayotgan: {s['topup_pending']})\n"
        f"👥 Referal bonuslari: <b>{money(s['ref_total'])}</b> so'm\n"
        f"💸 Yechilgan: <b>{money(s['wd_paid'])}</b> so'm (kutayotgan: {s['wd_pending']})",
        parse_mode="HTML")


async def price_panel():
    pr = await db.all_prices()
    rows = [[types.InlineKeyboardButton(
        text=f"{t['icon']} {t['name']}: {money(pr.get(t['id'], 0))} so'm",
        callback_data=f"np:{t['id']}")] for t in TASKS.values()]
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("narx"))
async def price_handler(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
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
async def price_pick(call: types.CallbackQuery, state: FSMContext):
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
        f"{task['icon']} {task['name']} uchun yangi narxni yozing (so'mda, masalan 8000).\n"
        "Bekor qilish: /cancel")


@dp.message(StateFilter(AdminPrice.value), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def price_value(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return await state.clear()
    digits = re.sub(r"\D", "", message.text)
    if not digits or int(digits) > 100_000_000:
        return await message.answer("⚠️ Narxni raqam bilan yozing (masalan 8000) yoki /cancel.")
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
async def route_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    await message.answer(
        "🤖 Har bir vazifa qaysi AI orqali tayyorlanishini tanlang.\n"
        "Tugmani bossangiz, Groq va OpenRouter almashadi.\n\n"
        "<i>Tanlangani ishlamasa, ikkinchisi zaxira sifatida avtomatik ishlaydi.</i>",
        parse_mode="HTML", reply_markup=await route_panel())


@dp.callback_query(F.data.startswith("ai:"))
async def route_toggle(call: types.CallbackQuery):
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
async def card_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    parts = message.text.split(None, 1)
    if len(parts) < 2:
        cur = await db.get_setting("card")
        return await message.answer(
            f"Hozirgi to'lov ma'lumoti:\n<code>{E(cur or 'kiritilmagan')}</code>\n\n"
            "O'zgartirish: <code>/karta 8600 1234 5678 9012, Ism Familiya</code>",
            parse_mode="HTML")
    await db.set_setting("card", parts[1].strip()[:300])
    await message.answer("✅ Saqlandi.")


def _id_from_reply(message: types.Message):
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
async def add_money_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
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
            "Foydalanish:\n"
            "/add ID summa  — asosiy balansga\n"
            "/add ID summa bonus  — bonus balansiga\n"
            "Yoki foydalanuvchi xabariga javob qilib: /add summa\n\n"
            "Masalan: <code>/add 123456789 5000</code>", parse_mode="HTML")
    # Manfiy balansni to'sish
    if amount < 0:
        acc = await db.get_account(uid)
        current = (acc[field] if acc else 0)
        if current + amount < 0:
            return await message.answer(
                f"⚠️ {field.capitalize()} manfiy bo'lib qoladi "
                f"(hozir: {money(current)}, ayirilmoqda: {money(-amount)}).")
    bal = await db.credit(uid, amount, field)
    nom = "bonus" if field == "bonus" else "asosiy balans"
    sign = "+" if amount >= 0 else ""
    await message.answer(
        f"✅ {uid}: <b>{sign}{money(amount)}</b> so'm ({nom})\n"
        f"Yangi {nom}: <b>{money(bal)}</b> so'm",
        parse_mode="HTML")
    if amount > 0:
        try:
            await bot.send_message(
                uid,
                f"🎁 Hisobingizga <b>{money(amount)} so'm</b> qo'shildi.\n"
                f"{nom.capitalize()}: {money(bal)} so'm",
                parse_mode="HTML")
        except Exception:
            pass


@dp.message(Command("bonus"))
async def welcome_bonus_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    parts = message.text.split()
    if len(parts) == 2 and parts[1].lstrip("-").isdigit():
        val = max(0, int(parts[1]))
        await db.set_setting("welcome", str(val))
        if val > 0:
            return await message.answer(
                f"✅ Yangi foydalanuvchilarga <b>{money(val)} so'm</b> beriladi.",
                parse_mode="HTML")
        return await message.answer("✅ Xush kelibsiz bonusi o'chirildi.")
    cur = 0
    try:
        cur = int(await db.get_setting("welcome") or 0)
    except (ValueError, TypeError):
        cur = 0
    await message.answer(
        f"Hozirgi xush kelibsiz bonusi: <b>{money(cur)}</b> so'm\n"
        "O'zgartirish: <code>/bonus 5000</code> (0 = o'chirish)",
        parse_mode="HTML")


# ---------------- BEPUL VOSITALAR ----------------

MAX_FILES = 20
MAX_FILE = 20 * 1024 * 1024
MAX_TOTAL = 45 * 1024 * 1024
TOOL_KB = types.InlineKeyboardMarkup(inline_keyboard=[[
    types.InlineKeyboardButton(text="✅ Tayyor", callback_data="tl:done"),
    types.InlineKeyboardButton(text="✖️ Bekor", callback_data="tl:cancel"),
]])


@dp.message(F.text == BTN_TOOLS)
async def tools_menu(message: types.Message, state: FSMContext):
    await state.clear()
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🖼 Rasmlarni PDF qilish", callback_data="tool:pdf")],
        [types.InlineKeyboardButton(text="🗜 Fayllarni ZIP qilish", callback_data="tool:zip")],
    ])
    await message.answer(
        "🛠 <b>Bepul vositalar</b>\nNimani qilamiz?", parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("tool:"))
async def tool_select(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    kind = call.data.split(":", 1)[1]
    await state.set_state(Tool.pdf if kind == "pdf" else Tool.zip)
    await state.update_data(files=[], last_group=None)
    what = "rasmlarni (bir nechta bo'lishi mumkin)" if kind == "pdf" else "fayllarni"
    await call.message.answer(
        f"Menga {what} yuboring.\n"
        f"Tugagach \"✅ Tayyor\" tugmasini bosing.\n\n"
        f"<i>Eng ko'pi {MAX_FILES} ta fayl, har biri 20 MB gacha.</i>",
        parse_mode="HTML", reply_markup=TOOL_KB)


@dp.message(StateFilter(Tool.pdf, Tool.zip), F.photo | F.document)
async def tool_file(message: types.Message, state: FSMContext):
    is_pdf = await state.get_state() == Tool.pdf.state
    if message.photo:
        ph = message.photo[-1]
        fid, size, name = ph.file_id, ph.file_size or 0, f"rasm_{message.message_id}.jpg"
    else:
        d = message.document
        fid, size, name = d.file_id, d.file_size or 0, d.file_name or f"fayl_{message.message_id}"
        if is_pdf and not (d.mime_type or "").startswith("image/"):
            return await message.answer("⚠️ PDF uchun faqat rasm yuboring.")
    if size > MAX_FILE:
        return await message.answer("⚠️ Fayl 20 MB dan katta, uni qabul qila olmayman.")
    uid = message.from_user.id
    lock = _tool_locks.setdefault(uid, asyncio.Lock())
    async with lock:
        data = await state.get_data()
        files = data.get("files", [])
        if len(files) >= MAX_FILES:
            return await message.answer(
                f"⚠️ Eng ko'pi {MAX_FILES} ta fayl. \"✅ Tayyor\" tugmasini bosing.",
                reply_markup=TOOL_KB)
        if sum(f["size"] for f in files) + size > MAX_TOTAL:
            return await message.answer(
                "⚠️ Umumiy hajm juda katta. \"✅ Tayyor\" tugmasini bosing.",
                reply_markup=TOOL_KB)
        files.append({"id": fid, "name": name, "size": size})
        gid = message.media_group_id
        notify = gid is None or gid != data.get("last_group")
        await state.update_data(files=files, last_group=gid)
        n = len(files)
    if notify:
        await message.answer(
            f"📎 {n} ta fayl qabul qilindi. Yana yuboring yoki \"✅ Tayyor\" ni bosing.",
            reply_markup=TOOL_KB)


def images_to_pdf(blobs: list):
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
            logging.exception("Rasmni PDF ga qo'shib bo'lmadi: %s", name)
            skipped += 1
    if len(doc) == 0:
        doc.close()
        raise RuntimeError("Birorta rasm o'qilmadi")
    out = doc.tobytes()
    doc.close()
    return out, skipped


def make_zip(blobs: list) -> bytes:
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
async def tool_done(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    act = call.data.split(":", 1)[1]
    is_pdf = await state.get_state() == Tool.pdf.state
    files = (await state.get_data()).get("files", [])
    message = call.message
    if act == "cancel":
        await state.clear()
        return await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)
    if not files:
        return await message.answer("Avval kamida bitta fayl yuboring.")
    uid = call.from_user.id
    if uid in _busy:
        return await message.answer("⏳ Oldingi buyurtmangiz hali tayyorlanmoqda, biroz kuting.")
    _busy.add(uid)  # sync — race yo'q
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
                cap += f"\n⚠️ {skipped} ta rasm o'qilmadi."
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
        logging.exception("Vositada xatolik")
        await message.answer("❌ Fayllarni tayyorlab bo'lmadi. Qayta urinib ko'ring.",
                             reply_markup=MAIN_MENU)
    finally:
        _busy.discard(uid)
        if note is not None:
            await safe_delete(message.chat.id, note.message_id)


# ---------------- HUJJAT TAYYORLASH ----------------

@dp.message(F.text.in_(set(TASKS) | TASK_ALIAS_KEYS))
async def task_menu(message: types.Message, state: FSMContext):
    key = BTN_ALIASES.get(message.text, message.text)
    task = TASKS[key]
    pr = await db.price(task["id"])
    await state.set_state(Task.topic)
    await state.update_data(task=key)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"<i>{task['about']}</i>\n\n"
        f"💰 Narxi: <b>{money(pr)}</b> so'm\n\n"
        f"✍️ <b>Qaysi mavzuda tayyorlamoqchisiz?</b>\n"
        f"Masalan: <code>{task['example']}</code>",
        parse_mode="HTML",
        reply_markup=MAIN_MENU,
    )


FORMATS = {"pdf": "📄 PDF", "img": "🖼 Rasm", "txt": "💬 Matn"}
FORMAT_KB = types.InlineKeyboardMarkup(inline_keyboard=[
    [types.InlineKeyboardButton(text="📄 PDF", callback_data="fmt:pdf"),
     types.InlineKeyboardButton(text="🖼 Rasm", callback_data="fmt:img")],
    [types.InlineKeyboardButton(text="💬 Faqat matn", callback_data="fmt:txt")],
    [types.InlineKeyboardButton(text="✖️ Bekor qilish", callback_data="fmt:cancel")],
])


@dp.message(StateFilter(Task.topic), F.text, ~F.text.startswith("/"))
async def task_topic(message: types.Message, state: FSMContext):
    topic = " ".join(message.text.split())
    if len(topic) < 3:
        return await message.answer("⚠️ Mavzuni to'liqroq yozing (kamida 3 ta belgi).")
    if len(topic) > 200:
        return await message.answer("⚠️ Mavzu juda uzun. 200 belgigacha qisqaroq yozing.")
    data = await state.get_data()
    task = TASKS.get(data.get("task"))
    if not task:
        await state.clear()
        return await message.answer(MENU_HINT, reply_markup=MAIN_MENU)
    await state.update_data(topic=topic)
    await state.set_state(Task.lang)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"📌 Mavzu: <b>{E(topic)}</b>\n\n"
        "🌐 Qaysi tilda tayyorlansin?",
        parse_mode="HTML", reply_markup=LANG_KB,
    )


@dp.message(StateFilter(Task.lang))
async def task_lang_reminder(message: types.Message):
    await message.answer("👆 Yuqoridagi tugmalardan tilni tanlang", reply_markup=LANG_KB)


@dp.callback_query(StateFilter(Task.lang), F.data.startswith("lng:"))
async def task_lang(call: types.CallbackQuery, state: FSMContext):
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
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"📌 Mavzu: <b>{E(data['topic'])}</b>\n"
        f"🌐 Til: <b>{LANGS[code][0]}</b>\n"
        f"💰 Narxi: <b>{money(pr)}</b> so'm\n\n"
        "Qaysi ko'rinishda olmoqchisiz?",
        parse_mode="HTML", reply_markup=FORMAT_KB,
    )


@dp.message(StateFilter(Task.fmt))
async def task_fmt_reminder(message: types.Message):
    await message.answer("👆 Yuqoridagi tugmalardan ko'rinishni tanlang", reply_markup=FORMAT_KB)


def render_images(pdf_bytes: bytes) -> list:
    import fitz
    images = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            images.append(page.get_pixmap(dpi=120).tobytes("png"))
    return images


async def send_images(message: types.Message, images: list, caption: str):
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


def _progress(task: dict, topic: str, fmt: str, step: int) -> str:
    steps = ["✍️ Matn yozilmoqda", "🎨 Fayl bezatilmoqda", "📤 Yuborilmoqda"]
    if fmt == "txt":
        steps = ["✍️ Matn yozilmoqda", "📤 Yuborilmoqda"]
    icons = {i: ("✅" if i < step else ("⏳" if i == step else "▫️"))
             for i in range(len(steps))}
    lines = [f"{icons[i]} {name}" for i, name in enumerate(steps)]
    bar = "🟩" * step
    if step < len(steps):
        bar += "🟨"
    bar += "⬜" * max(0, len(steps) - step - 1)
    return (
        f"{task['icon']} <b>{task['name']}</b> · {FORMATS[fmt]}\n"
        f"📌 <b>{E(topic)}</b>\n\n"
        + "\n".join(lines)
        + f"\n\n{bar}\n\n<i>⏱ Odatda 1-3 daqiqa</i>"
    )


async def _edit(msg, text: str):
    try:
        await msg.edit_text(text, parse_mode="HTML")
    except Exception:
        pass


@dp.callback_query(StateFilter(Task.fmt), F.data.startswith("fmt:"))
async def task_format(call: types.CallbackQuery, state: FSMContext):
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
        return await message.answer("⏳ Oldingi buyurtmangiz hali tayyorlanmoqda, biroz kuting.")

    # RACE HIMOYASI: sync add, keyin try/finally
    _busy.add(uid)
    order = None
    progress = None
    delivered = False
    pr = 0
    try:
        pr = await db.price(task["id"])
        if pr > 0:
            order = await db.charge(uid, pr, task["id"], topic)
            if order is None:
                acc = await db.get_account(uid)
                have = (acc["balance"] + acc["bonus"]) if acc else 0
                kb = types.InlineKeyboardMarkup(inline_keyboard=[[
                    types.InlineKeyboardButton(text="➕ Hisobni to'ldirish",
                                               callback_data="topup")]])
                await message.answer(
                    f"💰 Hisobingizda mablag' yetarli emas.\n"
                    f"Narxi: <b>{money(pr)}</b> so'm, "
                    f"hisobingiz: <b>{money(have)}</b> so'm.",
                    parse_mode="HTML", reply_markup=kb)
                return

        progress = await message.answer(
            _progress(task, topic, fmt, 0), parse_mode="HTML")
        caption = (
            f"{task['icon']} <b>{task['name']}</b> tayyor!\n"
            f"📌 <b>{E(topic)}</b>\n\n"
            "<i>Topshirishdan oldin o'qib chiqing va faktlarni tekshiring.</i>"
        )

        await bot.send_chat_action(message.chat.id, "typing")
        prompt = task["prompt"].format(topic=topic) + format_rules(
            lang, task.get("plain", False))
        route = await db.get_route(task["id"])
        text = await call_ai(prompt, max_tokens=task["max_tokens"], provider=route)
        if task.get("crossword"):
            text = await asyncio.to_thread(build_crossword, text, lang)
        if len(text.strip()) < 200:
            raise RuntimeError(f"AI juda qisqa javob qaytardi: {text[:200]!r}")

        if fmt == "txt":
            await _edit(progress, _progress(task, topic, fmt, 1))
            await send_long(message, text)
            await safe_delete(message.chat.id, progress.message_id)
            await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
            delivered = True
        else:
            await _edit(progress, _progress(task, topic, fmt, 1))
            pdf_bytes = await asyncio.to_thread(
                pdf_maker.build_pdf, task["name"], topic, text, task.get("slides", False))
            if fmt == "img":
                try:
                    images = await asyncio.to_thread(render_images, pdf_bytes)
                    await _edit(progress, _progress(task, topic, fmt, 2))
                    await bot.send_chat_action(message.chat.id, "upload_photo")
                    await send_images(message, images, None)
                    await safe_delete(message.chat.id, progress.message_id)
                    await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
                    delivered = True
                except Exception:
                    logging.exception("Rasmga aylantirishda xatolik, PDF yuboriladi")
                    caption += "\n\n⚠️ Rasm tayyorlab bo'lmadi, PDF ko'rinishida yuborildi."
            if not delivered:
                await _edit(progress, _progress(task, topic, fmt, 2))
                await bot.send_chat_action(message.chat.id, "upload_document")
                await message.answer_document(
                    types.BufferedInputFile(
                        pdf_bytes,
                        filename=pdf_maker.safe_filename(topic, task["name"])),
                    caption=caption, parse_mode="HTML", reply_markup=MAIN_MENU,
                )
                await safe_delete(message.chat.id, progress.message_id)
                delivered = True
    except Exception as e:
        logging.exception("%s tayyorlashda xatolik", task["name"])
        if progress is not None:
            await safe_delete(message.chat.id, progress.message_id)
        text_err = user_error_text(e)
        if order is not None and await db.refund(order):
            text_err += f"\n💰 {money(pr)} so'm hisobingizga qaytarildi."
        await message.answer(text_err, reply_markup=MAIN_MENU)
    finally:
        _busy.discard(uid)

    if delivered and order is not None:
        try:
            res = await db.pay_referrer(order)
            if res:
                ref_uid, bonus = res
                await bot.send_message(
                    ref_uid,
                    f"🎁 Taklif qilgan obunachingiz ish tayyorladi: "
                    f"<b>+{money(bonus)} so'm</b> bonus!",
                    parse_mode="HTML")
        except Exception:
            logging.exception("Referal bonusini berishda xatolik")


# ---------------- STALE / FALLBACK ----------------

@dp.callback_query(F.data.startswith("fmt:"))
async def stale_format(call: types.CallbackQuery):
    await call.answer("Bu so'rov eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.callback_query(F.data.startswith("lng:"))
async def stale_lang(call: types.CallbackQuery):
    await call.answer("Bu so'rov eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.callback_query()
async def cb_fallback(call: types.CallbackQuery):
    await call.answer("Bu tugma eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.message()
async def handle_other(message: types.Message, state: FSMContext):
    if (message.text or "").startswith("/"):
        return await message.answer("Bunday buyruq yo'q. " + MENU_HINT, reply_markup=MAIN_MENU)
    # FSM holatini tozalaymiz, aks holda foydalanuvchi eski holatda qoladi
    cur = await state.get_state()
    if cur is not None:
        await state.clear()
    await message.answer(MENU_HINT, reply_markup=MAIN_MENU)


# ============================================================
#          VEB SERVER / BACKGROUND
# ============================================================

async def handle_ping(request):
    return web.Response(text="✅ Bot ishlayapti!")


async def web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_awake():
    if not SELF_URL:
        logging.warning("RENDER_EXTERNAL_URL yo'q: o'ziga ping o'chirilgan")
        return
    logging.info("keep_awake yoqildi: %s", SELF_URL)
    await asyncio.sleep(30)
    while True:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                async with s.get(SELF_URL) as r:
                    if r.status != 200:
                        logging.warning("keep_awake: status %s", r.status)
        except Exception as e:
            logging.warning("keep_awake xatosi: %s", e)
        await asyncio.sleep(240)


async def cleanup_caches():
    """Vaqti-vaqti bilan eski keshlarni tozalash (xotira oqishini oldini olish)."""
    while True:
        await asyncio.sleep(3600)
        cutoff = time.monotonic() - REQUEST_COOLDOWN * 2
        removed_r = 0
        for uid in list(_last_request):
            if _last_request[uid] < cutoff:
                del _last_request[uid]
                removed_r += 1
        removed_l = 0
        for uid in list(_tool_locks):
            if not _tool_locks[uid].locked():
                del _tool_locks[uid]
                removed_l += 1
        logging.info("Cache cleanup: %d requests, %d locks removed", removed_r, removed_l)


async def set_commands():
    user_cmds = [
        types.BotCommand(command="start", description="Asosiy menyu"),
        types.BotCommand(command="hisob", description="Hisobim va to'lov"),
        types.BotCommand(command="referal", description="Referal havolam"),
        types.BotCommand(command="cancel", description="Jarayonni to'xtatish"),
        types.BotCommand(command="myid", description="Telegram ID ni ko'rish"),
    ]
    admin_cmds = user_cmds + [
        types.BotCommand(command="stat", description="Statistika"),
        types.BotCommand(command="narx", description="Vazifa narxlarini belgilash"),
        types.BotCommand(command="add", description="Balans qo'shish: /add ID summa"),
        types.BotCommand(command="bonus", description="Yangi foydalanuvchi bonusi: /bonus 5000"),
        types.BotCommand(command="ai", description="Vazifalarni Groq/OpenRouter ga bo'lish"),
        types.BotCommand(command="karta", description="To'lov kartasini kiritish"),
        types.BotCommand(command="allow", description="Ruxsat berish: /allow ID"),
        types.BotCommand(command="block", description="Bloklash: /block ID"),
        types.BotCommand(command="users", description="Foydalanuvchilar ro'yxati"),
        types.BotCommand(command="mode", description="Rejim: open yoki closed"),
    ]
    try:
        await bot.set_my_commands(user_cmds)
        for admin_id in ADMIN_IDS:
            await bot.set_my_commands(
                admin_cmds, scope=types.BotCommandScopeChat(chat_id=admin_id))
    except Exception as e:
        logging.warning("Buyruqlar menyusini o'rnatib bo'lmadi: %s", e)


async def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    print("🤖 Ta'lim boti ishga tushdi...", flush=True)

    await db.init()
    if not (GROQ_API_KEY and OPENROUTER_API_KEY):
        logging.warning("Groq yoki OpenRouter kaliti yo'q: vazifalar mavjud bittasi orqali bajariladi")

    background = [
        asyncio.create_task(web_server()),
        asyncio.create_task(keep_awake()),
        asyncio.create_task(cleanup_caches()),
    ]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        if ADMIN_IDS:
            await load_acl()
        else:
            logging.warning("ADMIN_IDS berilmagan: /allow va /block ishlamaydi.")
        await set_commands()
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(main())