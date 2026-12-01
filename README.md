# talim-bot

Telegram ta'lim boti. Menyu orqali nazorat ishi, slayd va referat tayyorlaydi.
Ketma-ketlik: bo'lim tugmasi, mavzu, ko'rinish (PDF, rasm yoki matn).
Bot erkin suhbat qilmaydi: faqat tugmalar va buyruqlar ishlaydi.

PDF uchun `fonts/` dagi DejaVu shrifti ishlatiladi (litsenziya: `fonts/LICENSE-DejaVu.txt`).

## Sozlash
Environment variables:
- `TELEGRAM_BOT_TOKEN` (majburiy)
- `GEMINI_API_KEY` (majburiy; bir nechta kalitni vergul bilan yozish mumkin)
- `GEMINI_MODEL` (ixtiyoriy, standart: `gemini-flash-lite-latest`)
- `OPENROUTER_API_KEY` (ixtiyoriy; bo'lsa birinchi navbatda OpenRouter ishlatiladi, model `openrouter/free`)
- `GROQ_API_KEY` (ixtiyoriy; bo'lsa Gemini o'rniga Groq ishlatiladi)
- `GROQ_MODEL`, `GROQ_VISION_MODEL` (ixtiyoriy, vergul bilan bir nechta model)
- `ADMIN_IDS` (admin Telegram ID lari, vergul bilan; ID ni botga /myid yuborib bilasiz)
- `PORT` (ixtiyoriy)

Kalitlarni kodga yozmang.

## Ishga tushirish
```
pip install -r requirements.txt
python bot.py
```

## Admin buyruqlari
- `/allow ID`: ruxsat berish (yoki foydalanuvchi haqidagi xabarga javob qilib `/allow`)
- `/block ID`: bloklash
- `/users`: ro'yxat
- `/mode open|closed`: ochiq yoki faqat ruxsat berilganlar uchun (standart: closed, yangi foydalanuvchi admin ruxsatini kutadi)
Yangi foydalanuvchi kelganda adminga "✅ Ruxsat berish" va "⛔ Bloklash" tugmalari bilan xabar keladi.
Ro'yxat bot ichida (`data/users.json`) saqlanadi. Admin chatidagi bitta qadalgan zaxira fayl jimgina yangilanadi (yangi xabar yuborilmaydi); Render qayta ishga tushganda ro'yxat shundan tiklanadi.
