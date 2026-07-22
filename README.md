# 🎙️ Telegram Audio-to-Text Bot

Автоматична транскрибація голосових, аудіо і відео в Telegram через Groq Whisper large-v3-turbo з LLM-корекцією тексту. Оптимізовано для безкоштовного хостингу на [PythonAnywhere](https://www.pythonanywhere.com/).

## Можливості

- Приймає `voice`, `audio`, `video` і `video_note` через один хендлер.
- **Анти-тиша**: перед відправкою в Groq файл перевіряється через ffmpeg — порожні кружечки і тихі записи відхиляються одразу.
- **Анти-галюцинації**: транскрипція запитується як `verbose_json`, кожен сегмент фільтрується за `no_speech_prob`, `avg_logprob`, `compression_ratio`, детектором зациклених повторів і чорним списком типових фраз Whisper.
- **Анти-русифікація**: якщо Whisper визначив мову як російську — автоматично робиться друга спроба з `language="uk"`, залишається варіант із кращою впевненістю. Справжня російська і англійська не зачіпаються.
- **LLM-корекція**: після транскрибації безкоштовна LLM Groq (Llama 3.3 70B) виправляє фонетичні помилки розпізнавання, зберігаючи мову, суржик і розмовний стиль. Вимикається через `.env`.
- Великі файли ріжуться на фрагменти і транскрибуються частинами (ліміт Groq 25 МБ).
- Відповідає реплаєм на вихідне медіа — зручно працює в групах.
- Webhook-архітектура (Flask) — не потребує фонового процесу або Always-on task.
- Мінімальне споживання ресурсів: синхронний `requests`, без `asyncio`/`aiogram`.

## Файли

| Файл | Призначення |
|------|-------------|
| `bot.py` | Уся логіка бота: Telegram API, ffmpeg, Groq, фільтри, корекція |
| `flask_app.py` | Flask WSGI-адаптер для webhook |
| `set_webhook.py` | Реєстрація/видалення webhook у Telegram |
| `polling.py` | Локальний запуск через long-polling (для розробки) |
| `requirements.txt` | Python-залежності |
| `.env.example` | Приклад конфігурації |

## Вимоги

- Python 3.11+
- `ffmpeg` (для перевірки тиші і конвертації)
- Telegram bot token (від @BotFather)
- Groq API key — безкоштовно на [console.groq.com](https://console.groq.com)

## Хостинг: PythonAnywhere Free

> Бот оптимізований під [PythonAnywhere Beginner plan](https://www.pythonanywhere.com/pricing/) — без Docker, без VPS, без оплати.

1. Завантаж zip через **Files → Upload a file**.
2. У **Bash-консолі**:
   ```bash
   unzip audio-to-text-pythonanywhere-*.zip -d ~/audio-bot
   cd ~/audio-bot
   pip3.12 install --user -r requirements.txt
   cp .env.example .env
   nano .env   # впиши токени і PUBLIC_URL
   ```
3. Вкладка **Web → Add a new web app → Manual configuration → Python 3.12**.
4. **Source code**: `/home/твійлогін/audio-bot`
5. **WSGI configuration file** — заміни вміст на:
   ```python
   import sys
   path = "/home/твійлогін/audio-bot"
   if path not in sys.path:
       sys.path.insert(0, path)
   from flask_app import app as application
   ```
6. **Reload** → відкрий `https://твійлогін.pythonanywhere.com` — має показати `{"status": "ok"}`.
7. ```bash
   cd ~/audio-bot && python3.12 set_webhook.py
   ```

> ⚠️ Раз на місяць заходь на вкладку Web і натискай **«Run until 1 month from today»**, інакше сайт вимкнеться.

## Локальний запуск

```bash
pip install -r requirements.txt
cp .env.example .env  # заповни токени, PUBLIC_URL можна не вказувати
python polling.py
```

## Налаштування `.env`

| Змінна | Опис | За замовчуванням |
|--------|------|------------------|
| `TELEGRAM_BOT_TOKEN` | Токен бота від @BotFather | — |
| `GROQ_API_KEY` | Ключ Groq API | — |
| `WEBHOOK_SECRET` | Довільний рядок-пароль для захисту webhook | — |
| `PUBLIC_URL` | Адреса сайту, напр. `https://user.pythonanywhere.com` | — |
| `UKRAINIAN_RETRY_BONUS` | Пріоритет української при спірній мові (0 = чесне порівняння) | `0.05` |
| `TEXT_CORRECTION` | LLM-корекція тексту (`1` / `0`) | `1` |
| `GROQ_TEXT_MODEL` | Модель Groq для корекції | `llama-3.3-70b-versatile` |

## Тонкі налаштування (у `bot.py`)

- `MIN_VOICED_SECONDS` (`1.5`) — мінімум секунд «не-тиші»; нижче — запис вважається порожнім.
- `SILENCE_NOISE_DB` (`-30dB`) — поріг гучності для ffmpeg `silencedetect`.
- `NO_SPEECH_DROP_THRESHOLD`, `LOGPROB_DROP_THRESHOLD` — агресивність фільтра галюцинацій.
- `HALLUCINATION_MARKERS` — чорний список фраз-галюцинацій Whisper.
- `UKRAINIAN_RETRY_BONUS` — більше значення = частіше обирається українська.

## Групи

Щоб бот реагував на всі аудіо/кружки в групі — вимкни Privacy Mode у @BotFather: `/setprivacy`.
