import asyncio
import base64
import logging
import os
import sys

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiohttp import web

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

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

SYSTEM_INSTRUCTION = (
    "Siz maktab o'quvchilari va talabalarga ta'lim jarayonida, uy vazifalarini bajarishda, "
    "formula va qonuniyatlarni tushuntirishda yordam beruvchi aqlli sun'iy intellekt ustozisiz. "
    "Javoblaringizni doimo tushunarli, bosqichma-bosqich va o'zbek tilida bering."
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
                                 prompt_text: str, image_bytes: bytes = None, extra_headers: dict = None) -> str:
    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        user_content = [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = prompt_text

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", **(extra_headers or {})}
    timeout = aiohttp.ClientTimeout(total=120)
    last_error = None
    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_INSTRUCTION},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.7,
            "max_tokens": 4096,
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


async def call_groq_api(prompt_text: str, image_bytes: bytes = None) -> str:
    models = GROQ_VISION_MODELS if image_bytes else GROQ_TEXT_MODELS
    return await call_openai_compatible("Groq", GROQ_URL, GROQ_API_KEY, models, prompt_text, image_bytes)


async def call_openrouter_api(prompt_text: str, image_bytes: bytes = None) -> str:
    return await call_openai_compatible(
        "OpenRouter", OPENROUTER_URL, OPENROUTER_API_KEY, OPENROUTER_MODELS, prompt_text, image_bytes,
        extra_headers={"X-Title": "talim-bot"},
    )


async def call_ai(prompt_text: str, image_bytes: bytes = None) -> str:
    if OPENROUTER_API_KEY:
        return await call_openrouter_api(prompt_text, image_bytes)
    if GROQ_API_KEY:
        return await call_groq_api(prompt_text, image_bytes)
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


# --- MENYU ---
BTN_NAZORAT = "📝 Nazorat ishi"
BTN_SLAYD = "📊 Slayd (Gamma)"
BTN_REFERAT = "📚 Referat / Mustaqil ish"
BTN_STOP = "🛑 To'xtatish"

MAIN_MENU = types.ReplyKeyboardMarkup(
    keyboard=[
        [types.KeyboardButton(text=BTN_NAZORAT), types.KeyboardButton(text=BTN_SLAYD)],
        [types.KeyboardButton(text=BTN_REFERAT), types.KeyboardButton(text=BTN_STOP)],
    ],
    resize_keyboard=True,
)


class Task(StatesGroup):
    topic = State()


TASKS = {
    BTN_NAZORAT: {
        "name": "Nazorat ishi",
        "prompt": (
            "Quyidagi mavzu bo'yicha nazorat ishi tayyorla: \"{topic}\".\n"
            "Tuzilishi: 1) 10 ta test savoli (A, B, C, D variantlari bilan); "
            "2) 3 ta ochiq savol yoki masala; 3) oxirida \"Javoblar\" bo'limida test javoblari "
            "va ochiq savollarning qisqa, bosqichma-bosqich yechimlari."
        ),
    },
    BTN_SLAYD: {
        "name": "Slayd",
        "prompt": (
            "Gamma.app da taqdimot yaratish uchun quyidagi mavzu bo'yicha matn tayyorla: \"{topic}\".\n"
            "8-10 ta slayd. Har bir slayd uchun: \"Slayd N: sarlavha\" qatori, so'ng 3-5 ta qisqa band. "
            "Birinchi slayd titul, ikkinchisi reja, oxirgisi xulosa bo'lsin. "
            "Slaydlarni \"---\" qatori bilan ajrat. Boshqa izoh yozma."
        ),
        "after": "💡 Bu matnni nusxalab gamma.app saytida «Paste in text» bo'limiga qo'ying, taqdimot o'zi tayyor bo'ladi.",
    },
    BTN_REFERAT: {
        "name": "Referat",
        "prompt": (
            "Quyidagi mavzu bo'yicha referat (mustaqil ish) yoz: \"{topic}\".\n"
            "Tuzilishi: Reja, Kirish, 3-4 ta asosiy bo'lim (har biri bir necha to'liq abzats), "
            "Xulosa, Foydalanilgan adabiyotlar (faqat mavjudligi aniq ma'lum manbalar). "
            "Ilmiy uslubda, taxminan 1500-2000 so'z."
        ),
    },
}


@dp.message(Command("start"))
async def start_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Assalomu alaykum! 📚\n\n"
        "Men sizning sun'iy intellekt asosidagi ta'lim yordamchingizman.\n"
        "• Pastdagi tugmalardan birini tanlang: nazorat ishi, slayd yoki referat tayyorlab beraman.\n"
        "• Yoki istalgan savolingizni yozing yoki uy vazifasi rasmini yuboring.",
        reply_markup=MAIN_MENU,
    )


@dp.message(F.text == BTN_STOP)
@dp.message(Command("cancel"))
async def stop_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("🛑 To'xtatildi. Kerakli bo'limni tanlang yoki savolingizni yozing.", reply_markup=MAIN_MENU)


@dp.message(F.text.in_(set(TASKS)))
async def task_menu(message: types.Message, state: FSMContext):
    await state.set_state(Task.topic)
    await state.update_data(task=message.text)
    await message.answer(
        f"{TASKS[message.text]['name']}: qaysi mavzuda tayyorlamoqchisiz?\n"
        "Mavzuni yozib yuboring. Bekor qilish uchun «🛑 To'xtatish» ni bosing.",
        reply_markup=MAIN_MENU,
    )


@dp.message(StateFilter(Task.topic), F.text, ~F.text.startswith("/"))
async def task_topic(message: types.Message, state: FSMContext):
    topic = message.text.strip()
    if len(topic) < 3:
        return await message.answer("Mavzuni to'liqroq yozing (kamida 3 ta belgi).")
    data = await state.get_data()
    task = TASKS.get(data.get("task"))
    await state.clear()
    if not task:
        return await message.answer("Bo'limni qaytadan tanlang.", reply_markup=MAIN_MENU)

    processing_msg = await message.answer(f"⏳ «{topic[:100]}» mavzusida {task['name'].lower()} tayyorlanmoqda, 1-2 daqiqa kuting...")
    try:
        answer_text = await call_ai(task["prompt"].format(topic=topic[:300]))
        await safe_delete(message.chat.id, processing_msg.message_id)
        await send_long(message, answer_text)
        if task.get("after"):
            await message.answer(task["after"])
        await message.answer("✅ Tayyor. Yana nima kerak?", reply_markup=MAIN_MENU)
    except Exception as e:
        logging.exception("%s tayyorlashda xatolik", task["name"])
        await safe_delete(message.chat.id, processing_msg.message_id)
        await message.answer(user_error_text(e), reply_markup=MAIN_MENU)


@dp.message(F.text, ~F.text.startswith("/"))
async def handle_text_message(message: types.Message):
    processing_msg = await message.answer("⏳ Savolingiz tahlil qilinmoqda...")
    try:
        answer_text = await call_ai(message.text)
        await safe_delete(message.chat.id, processing_msg.message_id)
        await send_long(message, answer_text, reply_markup=MAIN_MENU)
    except Exception as e:
        logging.exception("Matnli so'rovda xatolik")
        await safe_delete(message.chat.id, processing_msg.message_id)
        await message.answer(user_error_text(e), reply_markup=MAIN_MENU)


@dp.message(F.photo)
async def handle_photo_message(message: types.Message, state: FSMContext):
    await state.clear()
    processing_msg = await message.answer("🖼 Rasm tahlil qilinmoqda, biroz kuting...")
    try:
        file_info = await bot.get_file(message.photo[-1].file_id)
        photo_bytes = await bot.download_file(file_info.file_path)
        caption_text = message.caption or "Ushbu rasmdagi masala yoki topshiriqni batafsil yechib tushuntirib bering."
        answer_text = await call_ai(caption_text, image_bytes=photo_bytes.read())
        await safe_delete(message.chat.id, processing_msg.message_id)
        await send_long(message, answer_text, reply_markup=MAIN_MENU)
    except Exception as e:
        logging.exception("Rasmli so'rovda xatolik")
        await safe_delete(message.chat.id, processing_msg.message_id)
        await message.answer(user_error_text(e), reply_markup=MAIN_MENU)


@dp.message()
async def handle_other(message: types.Message):
    await message.answer("Menga matnli savol yoki rasm yuboring, yoki pastdagi tugmalardan birini tanlang 🙂", reply_markup=MAIN_MENU)


async def handle_ping(request):
    return web.Response(text="Bot ishlayapti!")


async def web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_awake():
    """Render bepul tarifi 15 daqiqa so'rovsiz uxlab qolmasligi uchun o'ziga so'rov yuboradi."""
    if not SELF_URL:
        return
    await asyncio.sleep(60)
    while True:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(SELF_URL):
                    pass
        except Exception as e:
            logging.warning("keep_awake xatosi: %s", e)
        await asyncio.sleep(600)


async def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    print("🤖 Gemini Ta'lim boti ishga tushdi...", flush=True)

    background = [asyncio.create_task(web_server()), asyncio.create_task(keep_awake())]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
