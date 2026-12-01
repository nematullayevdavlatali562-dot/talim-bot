import asyncio
import base64
import html
import json
import logging
import os
import sys
import time

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiohttp import web

import pdf_maker

# --- TOKEN VA KALITLAR ---
# Environment variable bo'lsa u ishlatiladi, bo'lmasa quyidagi standart qiymatlar.
# DIQQAT: bu qiymatlar ochiq repoda. Tez orada almashtirib, faqat env orqali bering.
DEFAULT_TELEGRAM_TOKEN = "8786713515:AAGnN4qNudzmaEv5EGkd2SBsmf9OhPBO7u4"
DEFAULT_GEMINI_KEYS = "AQ.Ab8RN6LcH6Ph3Fb_l5e6DQKOZuuU15HOL-uD3QYy8FL0lry9jw"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or DEFAULT_TELEGRAM_TOKEN
# Bir yoki bir nechta kalit, vergul bilan ajratilgan. Ishlaganini o'zi tanlaydi.
GEMINI_KEYS = [k.strip() for k in (os.getenv("GEMINI_API_KEY", "").strip() or DEFAULT_GEMINI_KEYS).split(",") if k.strip()]
_key_idx = 0
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-flash-lite-latest"
PORT = int(os.getenv("PORT", 10000))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()  # Render o'zi beradi

# Groq: GROQ_API_KEY bo'lsa Gemini o'rniga Groq ishlatiladi
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


def _models(env: str, default: str) -> list:
    return [m.strip() for m in (os.getenv(env, "").strip() or default).split(",") if m.strip()]


# Birinchisi ishlamasa (o'chirilgan bo'lsa) keyingisi sinaladi
GROQ_TEXT_MODELS = _models("GROQ_MODEL", "openai/gpt-oss-120b,qwen/qwen3.8-27b,llama-3.3-70b-versatile")
GROQ_VISION_MODELS = _models("GROQ_VISION_MODEL", "qwen/qwen3.8-27b,meta-llama/llama-4-scout-17b-16e-instruct")

# OpenRouter: OPENROUTER_API_KEY bo'lsa birinchi navbatda shu ishlatiladi
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# openrouter/free bepul modellardan birini o'zi tanlaydi (rasm kelsa rasmni tushunadiganini)
OPENROUTER_MODELS = _models("OPENROUTER_MODEL", "openrouter/free")

if not TELEGRAM_BOT_TOKEN or not (OPENROUTER_API_KEY or GROQ_API_KEY or GEMINI_KEYS):
    raise SystemExit("TELEGRAM_BOT_TOKEN va AI kaliti (OPENROUTER_API_KEY, GROQ_API_KEY yoki GEMINI_API_KEY) topilmadi")

TG_LIMIT = 4000  # Telegram xabari 4096 belgidan oshmasligi kerak
RETRY_STATUSES = {429, 500, 502, 503, 504}

# Admin Telegram ID lari (vergul bilan). ID ni bilish uchun botga /myid yuboring.
DEFAULT_ADMIN_IDS = "6119649341"
ADMIN_IDS = {int(x) for x in (os.getenv("ADMIN_IDS", "").strip() or DEFAULT_ADMIN_IDS).replace(" ", "").split(",") if x.lstrip("-").isdigit()}

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

SYSTEM_INSTRUCTION = (
    "Siz tajribali o'qituvchi va o'quv materiallari tayyorlovchi mutaxassissiz. "
    "Faqat so'ralgan hujjat matnini yozing. O'zingizni tanishtirmang, sun'iy intellekt, model yoki yordamchi "
    "ekaningizni hech qachon aytmang. Kirish so'zlari, izohlar va oxirida taklif yoki savol yozmang. "
    "Matn o'zbek tilida, tushunarli va to'g'ri bo'lsin."
)


class GeminiError(Exception):
    def __init__(self, status: int, body):
        super().__init__(f"Gemini API xatosi ({status}): {body}")
        self.status = status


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
                            continue  # keyingi kalitni sinab ko'ramiz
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


class NoVisionError(Exception):
    pass


async def call_openai_compatible(name: str, url: str, api_key: str, models: list,
                                 prompt_text: str, image_bytes: bytes = None, extra_headers: dict = None,
                                 max_tokens: int = 4096) -> str:
    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        user_content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt_text

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", **(extra_headers or {})}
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
                continue  # bo'sh javob: qayta urinib ko'ramiz

            err = res_json.get("error") if isinstance(res_json, dict) else None
            code = (err or {}).get("code") if isinstance(err, dict) else None
            status = code if isinstance(code, int) and status == 200 else status
            last_error = GeminiError(status, res_json)
            logging.warning("%s %s: status %s: %s", name, model, status, res_json)
            if status in (401, 402, 403):
                raise last_error  # kalit yoki hisob muammosi, boshqa model yordam bermaydi
            if status in RETRY_STATUSES:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            break  # 400/404: model mavjud emas yoki rasmni qo'llamaydi, keyingi modelga
    if last_error is None:
        return "Javob olinmadi. Savolni qayta yuboring."
    if image_bytes and isinstance(last_error, GeminiError) and last_error.status in (400, 404):
        raise NoVisionError()
    raise last_error


async def call_groq_api(prompt_text: str, image_bytes: bytes = None, max_tokens: int = 4096) -> str:
    models = GROQ_VISION_MODELS if image_bytes else GROQ_TEXT_MODELS
    return await call_openai_compatible("Groq", GROQ_URL, GROQ_API_KEY, models, prompt_text, image_bytes,
                                        max_tokens=max_tokens)


async def call_openrouter_api(prompt_text: str, image_bytes: bytes = None, max_tokens: int = 4096) -> str:
    return await call_openai_compatible(
        "OpenRouter", OPENROUTER_URL, OPENROUTER_API_KEY, OPENROUTER_MODELS, prompt_text, image_bytes,
        extra_headers={"X-Title": "talim-bot"}, max_tokens=max_tokens,
    )


async def call_ai(prompt_text: str, image_bytes: bytes = None, max_tokens: int = 4096) -> str:
    if OPENROUTER_API_KEY:
        return await call_openrouter_api(prompt_text, image_bytes, max_tokens=max_tokens)
    if GROQ_API_KEY:
        return await call_groq_api(prompt_text, image_bytes, max_tokens=max_tokens)
    return await call_gemini_api(prompt_text, image_bytes)


def user_error_text(e: Exception) -> str:
    if isinstance(e, NoVisionError):
        return "🖼 Hozircha rasmni o'qiy olmayapman. Savolni matn ko'rinishida yozib yuboring."
    if isinstance(e, GeminiError) and e.status == 429:
        return "⏳ Hozir so'rovlar juda ko'p. 1 daqiqadan keyin qayta yozing."
    return "❌ Xatolik yuz berdi. Birozdan keyin qayta urinib ko'ring."


def clean_markdown(text: str) -> str:
    """Telegram oddiy matnda ** va ### belgilarini ko'rsatib yuboradi, ularni olib tashlaymiz."""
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


# --- ADMIN: RUXSAT VA BLOKLASH ---
# Ro'yxatlar admin chatida qadalgan (pin) JSON faylda saqlanadi.
# Shuning uchun Render qayta deploy qilganda ham yo'qolmaydi.
ACL_FILENAME = "talim_bot_users.json"
# Standart rejim: yopiq. Yangi foydalanuvchi faqat admin ruxsatidan keyin foydalana oladi.
acl = {"mode": "closed", "mode_explicit": False, "allowed": [], "blocked": [], "users": {}}
_last_request = {}  # foydalanuvchi -> adminga oxirgi so'rov vaqti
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
_backup_msg = {}  # admin_id -> zaxira fayl turgan xabar ID si
_backup_task = None
_backup_dirty = False


def _apply_acl(data: dict) -> bool:
    """Saqlangan ma'lumotni xotiraga yuklaydi. Eski ochiq rejimdan o'tgan bo'lsa True qaytaradi."""
    acl["allowed"] = [int(x) for x in data.get("allowed", [])]
    acl["blocked"] = [int(x) for x in data.get("blocked", [])]
    acl["users"] = {str(k): v for k, v in (data.get("users") or {}).items()}
    if data.get("mode_explicit"):
        acl["mode"], acl["mode_explicit"] = data.get("mode", "closed"), True
        return False
    if data.get("mode", "open") == "open":
        # Eski "ochiq" rejimdan o'tish: botdan oldin foydalanganlar ruxsatini saqlab qoladi
        for uid in acl["users"]:
            if int(uid) not in acl["blocked"] and int(uid) not in acl["allowed"]:
                acl["allowed"].append(int(uid))
        acl["mode"] = "closed"
        return True
    acl["mode"] = "closed"
    return False


async def load_acl():
    """Ro'yxatni avval bot ichidagi fayldan, bo'lmasa admin chatidagi zaxiradan o'qiydi."""
    for admin_id in ADMIN_IDS:  # zaxira xabarni eslab qolamiz (keyin jimgina yangilash uchun)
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
            logging.info("Ro'yxat fayldan yuklandi: %s ruxsat, %s blok", len(acl["allowed"]), len(acl["blocked"]))
            if migrated:
                await save_acl()
            return
        except Exception as e:
            logging.warning("users.json ni o'qib bo'lmadi: %s", e)

    for admin_id, msg_id in _backup_msg.items():
        try:
            pm = (await bot.get_chat(admin_id)).pinned_message
            f = await bot.get_file(pm.document.file_id)
            data = json.loads((await bot.download_file(f.file_path)).read().decode("utf-8"))
            migrated = _apply_acl(data)
            _write_local()
            logging.info("Ro'yxat zaxiradan tiklandi: %s ruxsat, %s blok", len(acl["allowed"]), len(acl["blocked"]))
            if migrated:
                await save_acl()
            return
        except Exception as e:
            logging.warning("Zaxiradan tiklab bo'lmadi (admin %s): %s", admin_id, e)


def _write_local():
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(acl, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


async def _update_backup():
    """Admin chatidagi bitta zaxira faylni jimgina almashtiradi. Yangi xabar yuborilmaydi."""
    global _backup_dirty
    while _backup_dirty:
        await asyncio.sleep(5)  # ketma-ket o'zgarishlarni bitta yangilanishga jamlaymiz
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
    """Ro'yxatni bot ichida (data/users.json) saqlaydi va zaxirani jimgina yangilaydi."""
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


async def notify_admins(text: str, user_id: int):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=acl_buttons(user_id))
        except Exception as e:
            logging.warning("Adminga xabar yuborilmadi: %s", e)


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
            await notify_admins(f"🆕 Yangi foydalanuvchi ruxsat so'ramoqda:\n{user_label(user.id)}", user.id)
        else:
            await notify_admins(f"🆕 Yangi foydalanuvchi botdan foydalanishni boshladi:\n{user_label(user.id)}", user.id)

    # /myid hammaga ochiq (admin ID sini bilish uchun)
    if isinstance(event, types.Message) and (event.text or "").startswith("/myid"):
        return await handler(event, data)

    if has_access(user.id):
        return await handler(event, data)

    if isinstance(event, types.CallbackQuery):
        await event.answer("Sizga ruxsat berilmagan", show_alert=True)
    elif user.id in acl["blocked"]:
        await event.answer("⛔ Siz bloklangansiz. Admin bilan bog'laning.", reply_markup=types.ReplyKeyboardRemove())
    else:
        now = time.monotonic()
        if not new_user and ADMIN_IDS and now - _last_request.get(user.id, -REQUEST_COOLDOWN) >= REQUEST_COOLDOWN:
            _last_request[user.id] = now
            await notify_admins(f"🔔 Foydalanuvchi hali ham ruxsat kutmoqda:\n{user_label(user.id)}", user.id)
        await event.answer(
            "⏳ Botdan foydalanish uchun admin ruxsati kerak.\n"
            "So'rovingiz adminga yuborildi. Ruxsat berilgach, sizga shu yerda xabar keladi.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    return None


dp.message.outer_middleware(access_middleware)
dp.callback_query.outer_middleware(access_middleware)


def parse_target(message: types.Message):
    """ID ni buyruqdan (/block 123) yoki javob berilgan xabardan oladi."""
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
            await bot.send_message(user_id, "✅ Sizga botdan foydalanishga ruxsat berildi! Pastdagi tugmalardan birini tanlang 👇",
                                   reply_markup=MAIN_MENU)
        else:
            await bot.send_message(user_id, "⛔ Siz bloklandingiz.", reply_markup=types.ReplyKeyboardRemove())
    except Exception:
        pass  # foydalanuvchi botni to'xtatgan bo'lishi mumkin
    return ("✅ Ruxsat berildi: " if allow else "⛔ Bloklandi: ") + user_label(user_id)


@dp.message(Command("myid"))
async def myid_handler(message: types.Message):
    await message.answer(f"Sizning Telegram ID ingiz: {message.from_user.id}")


@dp.message(Command("allow", "block"))
async def allow_block_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    cmd = message.text.split()[0].lstrip("/").split("@")[0]
    target = parse_target(message)
    if target is None:
        return await message.answer(f"Foydalanish: /{cmd} <ID>\nYoki foydalanuvchi haqidagi xabarga javob qilib /{cmd} yozing.")
    if is_admin(target):
        return await message.answer("Adminni bloklab bo'lmaydi.")
    await message.answer(await set_access(target, cmd == "allow"))


@dp.callback_query(F.data.startswith("acl:"))
async def acl_callback(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Faqat admin uchun", show_alert=True)
    _, action, uid = call.data.split(":")
    result = await set_access(int(uid), action == "allow")
    await call.answer("Bajarildi")
    try:
        await call.message.edit_text(f"{call.message.text}\n\n{result}", reply_markup=acl_buttons(int(uid)))
    except Exception:
        pass


@dp.message(Command("users"))
async def users_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return await message.answer("Bu buyruq faqat admin uchun.")
    mode = "yopiq (faqat ruxsat berilganlar)" if acl["mode"] == "closed" else "ochiq (bloklanganlardan tashqari hamma)"
    lines = [f"Rejim: {mode}", f"Jami foydalanuvchilar: {len(acl['users'])}", ""]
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
            f"Hozirgi rejim: {acl['mode']}\n"
            "/mode open: bloklanganlardan tashqari hamma foydalana oladi\n"
            "/mode closed: faqat /allow qilinganlar foydalana oladi"
        )
    async with _acl_lock:
        acl["mode"], acl["mode_explicit"] = parts[1], True
        await save_acl()
    await message.answer(f"Rejim o'zgardi: {parts[1]}")


# --- MENYU ---
BTN_NAZORAT = "📝 Nazorat ishi"
BTN_SLAYD = "🎞 Slayd"
BTN_REFERAT = "📚 Referat"
BTN_STOP = "✖️ Bekor qilish"
# Eski tugma nomlari (Telegram ularni foydalanuvchida bir muddat saqlab turadi)
BTN_ALIASES = {
    "📊 Slayd (Gamma)": BTN_SLAYD,
    "📚 Referat / Mustaqil ish": BTN_REFERAT,
    "🛑 To'xtatish": BTN_STOP,
}

MAIN_MENU = types.ReplyKeyboardMarkup(
    keyboard=[
        [types.KeyboardButton(text=BTN_NAZORAT)],
        [types.KeyboardButton(text=BTN_SLAYD), types.KeyboardButton(text=BTN_REFERAT)],
        [types.KeyboardButton(text=BTN_STOP)],
    ],
    resize_keyboard=True,
    is_persistent=True,
    input_field_placeholder="Bo'limni tanlang 👇",
)


class Task(StatesGroup):
    topic = State()
    fmt = State()


FORMAT_RULES = (
    "Javobni faqat o'zbek tilida (lotin yozuvida) yoz. Markdown ishlat: bo'lim sarlavhalari \"## \" bilan, "
    "ro'yxat bandlari \"- \" bilan boshlansin. Jadval, emoji va kirish so'zlari (\"Mana\", \"Albatta\") ishlatma, "
    "oxirida qo'shimcha savol yoki taklif yozma."
)

TASKS = {
    BTN_NAZORAT: {
        "name": "Nazorat ishi",
        "icon": "📝",
        "about": "10 ta test, 3 ta ochiq savol va javoblar bilan",
        "example": "Kvadrat tenglamalar",
        "max_tokens": 6000,
        "prompt": (
            "Quyidagi mavzu bo'yicha nazorat ishi tayyorla: \"{topic}\".\n"
            "Tuzilishi: \"## Test savollari\" bo'limida 10 ta test savoli (har birida A), B), C), D) variantlari alohida qatorda); "
            "\"## Ochiq savollar\" bo'limida 3 ta ochiq savol yoki masala; "
            "\"## Javoblar\" bo'limida test javoblari va ochiq savollarning qisqa, bosqichma-bosqich yechimlari.\n"
        ),
    },
    BTN_SLAYD: {
        "name": "Slayd",
        "icon": "🎞",
        "about": "8-10 ta slayd, har biri alohida sahifada",
        "example": "Quyosh sistemasi sayyoralari",
        "slides": True,
        "max_tokens": 4000,
        "prompt": (
            "Quyidagi mavzu bo'yicha taqdimot slaydlari matnini tayyorla: \"{topic}\".\n"
            "8-10 ta slayd. Har bir slayd \"## Slayd N: sarlavha\" qatori bilan boshlansin, so'ng 3-5 ta qisqa band (\"- \" bilan). "
            "Birinchi slayd reja, oxirgisi xulosa bo'lsin. Slaydlar orasiga \"---\" qatorini qo'y.\n"
        ),
    },
    BTN_REFERAT: {
        "name": "Referat",
        "icon": "📚",
        "about": "Reja, kirish, asosiy qism, xulosa va adabiyotlar",
        "example": "Amir Temur davlati",
        "max_tokens": 8000,
        "prompt": (
            "Quyidagi mavzu bo'yicha referat (mustaqil ish) yoz: \"{topic}\".\n"
            "Bo'limlar: \"## Reja\", \"## Kirish\", 3-4 ta asosiy bo'lim (har biri bir necha to'liq abzats), "
            "\"## Xulosa\", \"## Foydalanilgan adabiyotlar\" (faqat mavjudligi aniq ma'lum manbalar). "
            "Ilmiy uslubda, taxminan 1500-2000 so'z.\n"
        ),
    },
}

MENU_HINT = "Pastdagi menyudan bo'limni tanlang 👇"
E = html.escape


@dp.message(Command("start"))
async def start_handler(message: types.Message, state: FSMContext):
    await state.clear()
    name = E(message.from_user.first_name or "")
    await message.answer(
        f"👋 <b>Assalomu alaykum{', ' + name if name else ''}!</b>\n\n"
        "Sizga quyidagi turdagi vazifalarda yordam bera olaman:\n\n"
        "📝 <b>Nazorat ishi</b>: test, savollar va javoblar\n"
        "🎞 <b>Slayd</b>: taqdimot uchun slaydlar\n"
        "📚 <b>Referat</b>: mustaqil ish to'liq matni\n\n"
        "<b>Qanday ishlaydi?</b>\n"
        "<code>1</code> Bo'limni tanlang\n"
        "<code>2</code> Mavzuni yozing\n"
        "<code>3</code> Ko'rinishni tanlang: PDF, rasm yoki matn\n\n"
        "<i>Boshlash uchun pastdagi tugmani bosing</i> 👇",
        parse_mode="HTML",
        reply_markup=MAIN_MENU,
    )


@dp.message(F.text.in_({BTN_STOP} | {k for k, v in BTN_ALIASES.items() if v == BTN_STOP}))
@dp.message(Command("cancel"))
async def stop_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("✖️ Bekor qilindi.\n" + MENU_HINT, reply_markup=MAIN_MENU)


@dp.message(F.text.in_(set(TASKS) | {k for k, v in BTN_ALIASES.items() if v in TASKS}))
async def task_menu(message: types.Message, state: FSMContext):
    key = BTN_ALIASES.get(message.text, message.text)
    task = TASKS[key]
    await state.set_state(Task.topic)
    await state.update_data(task=key)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"<i>{task['about']}</i>\n\n"
        "✍️ <b>Qaysi mavzuda tayyorlamoqchisiz?</b>\n"
        f"Mavzuni yozib yuboring. Masalan: <code>{task['example']}</code>",
        parse_mode="HTML",
        reply_markup=MAIN_MENU,
    )


_busy = set()  # bir foydalanuvchi bir vaqtda faqat bitta hujjat buyurtma qila oladi

FORMATS = {"pdf": "📄 PDF", "img": "🖼 Rasm", "txt": "💬 Matn"}
FORMAT_KB = types.InlineKeyboardMarkup(inline_keyboard=[
    [types.InlineKeyboardButton(text=label, callback_data=f"fmt:{key}") for key, label in FORMATS.items()],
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
    await state.set_state(Task.fmt)
    await message.answer(
        f"{task['icon']} <b>{task['name']}</b>\n"
        f"📌 Mavzu: <b>{E(topic)}</b>\n\n"
        "Qaysi ko'rinishda olmoqchisiz?",
        parse_mode="HTML",
        reply_markup=FORMAT_KB,
    )


@dp.message(StateFilter(Task.fmt))
async def task_fmt_reminder(message: types.Message):
    await message.answer("👆 Yuqoridagi tugmalardan ko'rinishni tanlang", reply_markup=FORMAT_KB)


def render_images(pdf_bytes: bytes) -> list:
    """PDF sahifalarini PNG rasmlarga aylantiradi."""
    import fitz  # PyMuPDF
    images = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            images.append(page.get_pixmap(dpi=120).tobytes("png"))
    return images


async def send_images(message: types.Message, images: list, caption: str):
    for start in range(0, len(images), 10):  # Telegram albomida ko'pi bilan 10 ta rasm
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
    lines = []
    for i, name in enumerate(steps):
        mark = "✅" if i < step else ("⏳" if i == step else "▫️")
        lines.append(f"{mark} {name}")
    return (
        f"{task['icon']} <b>{task['name']}</b> · {FORMATS[fmt]}\n"
        f"📌 <b>{E(topic)}</b>\n\n" + "\n".join(lines) + "\n\n<i>Odatda 1-3 daqiqa vaqt oladi</i>"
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

    _busy.add(uid)
    progress = await message.answer(_progress(task, topic, fmt, 0), parse_mode="HTML")
    caption = (
        f"{task['icon']} <b>{task['name']}</b> tayyor!\n"
        f"📌 <b>{E(topic)}</b>\n\n"
        "<i>Topshirishdan oldin o'qib chiqing va faktlarni tekshiring.</i>"
    )
    try:
        await bot.send_chat_action(message.chat.id, "typing")
        text = await call_ai(task["prompt"].format(topic=topic) + FORMAT_RULES, max_tokens=task["max_tokens"])
        if len(text.strip()) < 200:
            raise RuntimeError(f"AI juda qisqa javob qaytardi: {text[:200]!r}")

        if fmt == "txt":
            await _edit(progress, _progress(task, topic, fmt, 1))
            await send_long(message, text)
            await safe_delete(message.chat.id, progress.message_id)
            await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
            return

        await _edit(progress, _progress(task, topic, fmt, 1))
        pdf_bytes = await asyncio.to_thread(pdf_maker.build_pdf, task["name"], topic, text, task.get("slides", False))
        if fmt == "img":
            try:
                images = await asyncio.to_thread(render_images, pdf_bytes)
                await _edit(progress, _progress(task, topic, fmt, 2))
                await bot.send_chat_action(message.chat.id, "upload_photo")
                await send_images(message, images, None)
                await safe_delete(message.chat.id, progress.message_id)
                await message.answer(caption, parse_mode="HTML", reply_markup=MAIN_MENU)
                return
            except Exception:
                logging.exception("Rasmga aylantirishda xatolik, PDF yuboriladi")
                caption += "\n\n⚠️ Rasm tayyorlab bo'lmadi, PDF ko'rinishida yuborildi."

        await _edit(progress, _progress(task, topic, fmt, 2))
        await bot.send_chat_action(message.chat.id, "upload_document")
        await message.answer_document(
            types.BufferedInputFile(pdf_bytes, filename=pdf_maker.safe_filename(topic, task["name"])),
            caption=caption, parse_mode="HTML", reply_markup=MAIN_MENU,
        )
        await safe_delete(message.chat.id, progress.message_id)
    except Exception as e:
        logging.exception("%s tayyorlashda xatolik", task["name"])
        await safe_delete(message.chat.id, progress.message_id)
        await message.answer(user_error_text(e), reply_markup=MAIN_MENU)
    finally:
        _busy.discard(uid)


@dp.callback_query(F.data.startswith("fmt:"))
async def stale_format(call: types.CallbackQuery):
    await call.answer("Bu so'rov eskirgan. Menyudan qaytadan tanlang.", show_alert=True)


@dp.message()
async def handle_other(message: types.Message, state: FSMContext):
    # Bot erkin suhbat qilmaydi: faqat menyu tugmalari va buyruqlar ishlaydi
    if (message.text or "").startswith("/"):
        return await message.answer("Bunday buyruq yo'q. " + MENU_HINT, reply_markup=MAIN_MENU)
    await message.answer(MENU_HINT, reply_markup=MAIN_MENU)


async def handle_ping(request):
    return web.Response(text="Bot ishlayapti!")


async def web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_awake():
    """Render bepul tarifi 15 daqiqa kirish so'rovisiz uxlab qolmasligi uchun har 4 daqiqada o'ziga so'rov yuboradi."""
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


async def set_commands():
    user_cmds = [
        types.BotCommand(command="start", description="Asosiy menyu"),
        types.BotCommand(command="cancel", description="Jarayonni to'xtatish"),
        types.BotCommand(command="myid", description="Telegram ID ni ko'rish"),
    ]
    admin_cmds = user_cmds + [
        types.BotCommand(command="allow", description="Ruxsat berish: /allow ID"),
        types.BotCommand(command="block", description="Bloklash: /block ID"),
        types.BotCommand(command="users", description="Foydalanuvchilar ro'yxati"),
        types.BotCommand(command="mode", description="Rejim: open yoki closed"),
    ]
    try:
        await bot.set_my_commands(user_cmds)
        for admin_id in ADMIN_IDS:
            await bot.set_my_commands(admin_cmds, scope=types.BotCommandScopeChat(chat_id=admin_id))
    except Exception as e:
        logging.warning("Buyruqlar menyusini o'rnatib bo'lmadi: %s", e)


async def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    print("🤖 Ta'lim boti ishga tushdi...", flush=True)

    background = [asyncio.create_task(web_server()), asyncio.create_task(keep_awake())]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        if ADMIN_IDS:
            await load_acl()
        else:
            logging.warning("ADMIN_IDS berilmagan: /allow va /block ishlamaydi. ID ni /myid bilan bilib oling.")
        await set_commands()
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
