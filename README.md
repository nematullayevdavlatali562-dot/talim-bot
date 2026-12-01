# talim-bot

Telegram ta'lim boti (Gemini). Matn va rasmli uy vazifalarini yechib tushuntiradi.

## Sozlash
Environment variables:
- `TELEGRAM_BOT_TOKEN` (majburiy)
- `GEMINI_API_KEY` (majburiy; bir nechta kalitni vergul bilan yozish mumkin)
- `GEMINI_MODEL` (ixtiyoriy, standart: `gemini-flash-lite-latest`)
- `OPENROUTER_API_KEY` (ixtiyoriy; bo'lsa birinchi navbatda OpenRouter ishlatiladi, model `openrouter/free`)
- `GROQ_API_KEY` (ixtiyoriy; bo'lsa Gemini o'rniga Groq ishlatiladi)
- `GROQ_MODEL`, `GROQ_VISION_MODEL` (ixtiyoriy, vergul bilan bir nechta model)
- `PORT` (ixtiyoriy)

Kalitlarni kodga yozmang.

## Ishga tushirish
```
pip install -r requirements.txt
python bot.py
```
