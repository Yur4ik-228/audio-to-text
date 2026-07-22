"""Ядро Telegram-бота «аудіо → текст» (Groq Whisper).

Синхронна webhook-версія, оптимізована під безкоштовний хостинг
(PythonAnywhere Beginner plan):

- без aiogram і полінгу: мінімум залежностей та пам'яті;
- ffmpeg викликається лише коли це справді потрібно;
- перевірка тиші (silencedetect) перед відправкою в Groq — «кружечки» з
  тишею більше не перетворюються на «Să vă mulțumim pentru vizionare!»;
- фільтрація галюцинацій Whisper за no_speech_prob / avg_logprob /
  compression_ratio + чорний список типових фраз-галюцинацій;
- анти-«русифікація»: якщо Whisper визначив мову як російську, робиться
  друга спроба з language="uk" і обирається варіант із кращою впевненістю.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import shutil
import subprocess
import time
import tempfile
from dataclasses import dataclass
from pathlib import Path

import requests
from dotenv import load_dotenv
from groq import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    Groq,
    RateLimitError,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Константи
# ---------------------------------------------------------------------------

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_CLOUD_DOWNLOAD_LIMIT_BYTES = 20 * 1024 * 1024
GROQ_MAX_FILE_SIZE_BYTES = 24 * 1024 * 1024  # трохи менше офіційних 25 МБ
TRANSCRIPTION_MODEL = "whisper-large-v3-turbo"
SEGMENT_SECONDS = 900  # ~15 хв FLAC 16kHz mono ≈ 15–18 МБ на фрагмент
RATE_LIMIT_RETRY_SLEEP_SECONDS = 20

# --- Перевірка тиші (до відправки в Groq) ---
MIN_VOICED_SECONDS = 1.5          # менше цього «не-тиші» = вважаємо, що мовлення немає
SILENCE_NOISE_DB = "-30dB"        # поріг гучності, нижче якого звук вважається тишею
SILENCE_MIN_DURATION = 0.4        # мінімальна тривалість тиші для silencedetect

# --- Фільтрація сегментів Whisper (аналог офіційних порогів openai/whisper) ---
NO_SPEECH_DROP_THRESHOLD = 0.6
LOGPROB_DROP_THRESHOLD = -0.7
COMPRESSION_RATIO_DROP_THRESHOLD = 2.4
COMPRESSION_LOGPROB_THRESHOLD = -0.9
BLACKLIST_NO_SPEECH_THRESHOLD = 0.2
SHORT_JUNK_NO_SPEECH_THRESHOLD = 0.5
HIGH_NO_SPEECH_DROP_THRESHOLD = 0.85    # майже напевно тиша/шум — викидаємо без додаткових умов
WORD_LOOP_MIN_REPEATS = 5               # "слово слово слово..." ≥ 5 разів поспіль = галюцинація
PHRASE_LOOP_MIN_REPEATS = 4             # "the flour, the flour, ..." ≥ 4 рази поспіль = галюцинація
SUSPICIOUS_KEPT_NO_SPEECH_THRESHOLD = 0.4  # див. правило 6 у filter_segments

# Типові фрази-галюцинації Whisper на тиші/шумі (перевіряються як підрядок
# нормалізованого тексту сегмента). Сегмент викидається, лише якщо разом із
# цим у нього підвищений no_speech_prob, тому реально сказане «дякую за
# перегляд» не постраждає.
HALLUCINATION_MARKERS = (
    "дякую за перегляд",
    "дякуємо за перегляд",
    "підписуйтесь на канал",
    "дякую за увагу",
    "спасибо за просмотр",
    "продолжение следует",
    "субтитры",
    "субтитри",
    "до новых встреч",
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "subtitles by",
    "see you in the next video",
    "amara.org",
    "mulțumim pentru vizionare",
    "takk for",
    "ご視聴ありがとう",
    "エンディング",
    "チャンネル登録",
    "구독",
    "다음 영상",
    # YouTube-вступи/аутро, які Whisper вигадує на шумі (гортання сторінок тощо).
    # Пишемо в нормалізованій формі (без пунктуації, малі літери).
    "добро пожаловать на наш канал",
    "добро пожаловать на канал",
    "ставьте лайки",
    "подписывайтесь на наш канал",
    "подписывайтесь на канал",
    "нажмите на колокольчик",
    "приятного просмотра",
    "ласкаво просимо на наш канал",
    "тисніть на дзвіночок",
    "welcome to my channel",
    "welcome to our channel",
    "welcome to the channel",
    "don t forget to subscribe",
    "like and subscribe",
    "hit the bell",
    "smash that like",
    "see you next time",
    "in today s video",
)

# Короткі «сміттєві» сегменти, які Whisper любить вигадувати на тиші.
SHORT_JUNK_PHRASES = {
    "you",
    "bye",
    "thank you",
    "thanks",
    "дякую",
    "спасибо",
    "пока",
}

RUSSIAN_LANGUAGE_TAGS = {"ru", "rus", "russian"}

GROQ_SUPPORTED_EXTENSIONS = {
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpga",
    ".ogg",
    ".wav",
    ".webm",
}

EXTENSION_ALIASES = {
    ".mpg": ".mpeg",
    ".oga": ".ogg",
}

MIME_TO_EXTENSION = {
    "audio/flac": ".flac",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/wav": ".wav",
    "audio/x-flac": ".flac",
    "audio/x-m4a": ".m4a",
    "audio/x-wav": ".wav",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}

START_TEXT = (
    "🎙️ Надішли голосове, аудіофайл, відео або кружечок (video note) — поверну текст.\n\n"
    "Бот сам визначає мову (укр/рос/англ тощо), пропускає записи з тишею і "
    "відсіює типові «галюцинації» розпізнавання.\n\n"
    "Обмеження: файли до 20 МБ (ліміт Telegram Bot API). У групах відповідаю "
    "реплаєм на медіа, якщо в BotFather вимкнено Privacy Mode (/setprivacy)."
)

# ---------------------------------------------------------------------------
# Конфігурація
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Config:
    telegram_bot_token: str
    groq_api_key: str
    webhook_secret: str | None
    public_url: str | None
    ukrainian_retry_bonus: float
    text_correction: bool
    groq_text_model: str


@dataclass(slots=True)
class MediaDescriptor:
    file_id: str
    file_name: str
    file_size: int | None
    mime_type: str | None
    duration: float | None


@dataclass(slots=True)
class TranscriptionOutcome:
    text: str
    language: str | None
    mean_logprob: float | None


def load_config() -> Config:
    # .env поруч із цим файлом (важливо для PythonAnywhere, де cwd інший),
    # потім — стандартний пошук.
    load_dotenv(Path(__file__).resolve().parent / ".env")
    load_dotenv()

    telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    groq_api_key = os.getenv("GROQ_API_KEY")

    if not telegram_bot_token:
        raise RuntimeError("Environment variable TELEGRAM_BOT_TOKEN is required.")
    if not groq_api_key:
        raise RuntimeError("Environment variable GROQ_API_KEY is required.")

    try:
        ukrainian_retry_bonus = float(os.getenv("UKRAINIAN_RETRY_BONUS", "0.05"))
    except ValueError:
        ukrainian_retry_bonus = 0.05

    return Config(
        telegram_bot_token=telegram_bot_token,
        groq_api_key=groq_api_key,
        webhook_secret=(os.getenv("WEBHOOK_SECRET") or "").strip() or None,
        public_url=(os.getenv("PUBLIC_URL") or "").strip().rstrip("/") or None,
        ukrainian_retry_bonus=ukrainian_retry_bonus,
        text_correction=(os.getenv("TEXT_CORRECTION", "1").strip().lower() not in {"0", "false", "no", "off"}),
        groq_text_model=(os.getenv("GROQ_TEXT_MODEL") or "llama-3.3-70b-versatile").strip(),
    )


_config: Config | None = None
_groq_client: Groq | None = None
_session = requests.Session()  # автоматично підхоплює proxy з env (PythonAnywhere)


def get_config() -> Config:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def get_groq() -> Groq:
    global _groq_client
    if _groq_client is None:
        # Великі файли можуть довго завантажуватися — збільшуємо таймаут.
        _groq_client = Groq(api_key=get_config().groq_api_key, timeout=600)
    return _groq_client


# ---------------------------------------------------------------------------
# Telegram API (мінімальний клієнт на requests)
# ---------------------------------------------------------------------------


class TelegramApiError(RuntimeError):
    pass


def tg_call(method: str, params: dict | None = None, *, http_timeout: float = 90.0):
    config = get_config()
    url = f"{TELEGRAM_API_BASE}/bot{config.telegram_bot_token}/{method}"
    response = _session.post(url, json=params or {}, timeout=http_timeout)
    try:
        data = response.json()
    except ValueError as exc:
        raise TelegramApiError(f"{method}: non-JSON response ({response.status_code})") from exc

    if not data.get("ok"):
        raise TelegramApiError(f"{method}: {data.get('description', 'unknown error')}")
    return data["result"]


def send_message(chat_id: int, text: str, reply_to: int | None = None) -> dict:
    params: dict = {"chat_id": chat_id, "text": text}
    if reply_to is not None:
        params["reply_parameters"] = {
            "message_id": reply_to,
            "allow_sending_without_reply": True,
        }
    return tg_call("sendMessage", params)


def edit_message(chat_id: int, message_id: int, text: str) -> None:
    try:
        tg_call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})
    except TelegramApiError as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


def download_telegram_file(file_path: str) -> bytes:
    config = get_config()
    url = f"{TELEGRAM_API_BASE}/file/bot{config.telegram_bot_token}/{file_path}"
    response = _session.get(url, timeout=300)
    response.raise_for_status()
    return response.content


# ---------------------------------------------------------------------------
# Робота з медіа
# ---------------------------------------------------------------------------


def guess_extension(mime_type: str | None, fallback: str) -> str:
    if mime_type in MIME_TO_EXTENSION:
        return MIME_TO_EXTENSION[mime_type]

    if mime_type:
        guessed = mimetypes.guess_extension(mime_type, strict=False)
        if guessed:
            return EXTENSION_ALIASES.get(guessed.lower(), guessed.lower())

    return fallback


def build_filename(stem: str, mime_type: str | None, fallback_extension: str) -> str:
    return f"{stem}{guess_extension(mime_type, fallback_extension)}"


def safe_stem(file_name: str, fallback: str = "media") -> str:
    stem = Path(file_name).stem.strip()
    return stem or fallback


def extract_media(message: dict) -> MediaDescriptor | None:
    voice = message.get("voice")
    if voice:
        return MediaDescriptor(
            file_id=voice["file_id"],
            file_name="voice.ogg",
            file_size=voice.get("file_size"),
            mime_type=voice.get("mime_type") or "audio/ogg",
            duration=voice.get("duration"),
        )

    audio = message.get("audio")
    if audio:
        return MediaDescriptor(
            file_id=audio["file_id"],
            file_name=audio.get("file_name") or build_filename("audio", audio.get("mime_type"), ".mp3"),
            file_size=audio.get("file_size"),
            mime_type=audio.get("mime_type"),
            duration=audio.get("duration"),
        )

    video = message.get("video")
    if video:
        return MediaDescriptor(
            file_id=video["file_id"],
            file_name=video.get("file_name") or build_filename("video", video.get("mime_type"), ".mp4"),
            file_size=video.get("file_size"),
            mime_type=video.get("mime_type"),
            duration=video.get("duration"),
        )

    video_note = message.get("video_note")
    if video_note:
        return MediaDescriptor(
            file_id=video_note["file_id"],
            file_name="video_note.mp4",
            file_size=video_note.get("file_size"),
            mime_type="video/mp4",
            duration=video_note.get("duration"),
        )

    return None


def choose_direct_upload_name(media: MediaDescriptor) -> str | None:
    path = Path(media.file_name)
    suffix = path.suffix.lower()

    if suffix in GROQ_SUPPORTED_EXTENSIONS:
        return path.name

    aliased_suffix = EXTENSION_ALIASES.get(suffix)
    if aliased_suffix in GROQ_SUPPORTED_EXTENSIONS:
        return path.with_suffix(aliased_suffix).name

    mime_based_suffix = guess_extension(media.mime_type, "")
    if mime_based_suffix in GROQ_SUPPORTED_EXTENSIONS:
        return f"{safe_stem(media.file_name)}{mime_based_suffix}"

    return None


# ---------------------------------------------------------------------------
# ffmpeg: перевірка тиші, конвертація, розбиття
# ---------------------------------------------------------------------------


FFMPEG_FALLBACK_PATHS = ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg")


def _ffmpeg_path() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    # У WSGI-середовищі (PythonAnywhere) PATH буває урізаним і ffmpeg через
    # shutil.which не знаходиться — перевіряємо типові абсолютні шляхи.
    for candidate in FFMPEG_FALLBACK_PATHS:
        if Path(candidate).exists():
            return candidate
    return None


def _run_ffmpeg(args: list[str], timeout: float = 600.0) -> None:
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError(
            "❌ Формат файлу не підтримується напряму, а ffmpeg для конвертації не знайдено."
        )

    process = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        timeout=timeout,
    )
    if process.returncode != 0:
        error_text = process.stderr.decode("utf-8", errors="ignore").strip()[-500:] or "невідома помилка"
        raise RuntimeError(f"❌ Помилка ffmpeg: {error_text}")


def detect_voiced_seconds(source_path: Path, known_duration: float | None) -> float | None:
    """Скільки секунд «не-тиші» у файлі. None = не вдалося визначити."""
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        logger.warning("Silence check skipped: ffmpeg not found (PATH=%s)", os.getenv("PATH"))
        return None

    command = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        str(source_path),
        "-vn",
        "-af",
        f"silencedetect=noise={SILENCE_NOISE_DB}:d={SILENCE_MIN_DURATION}",
        "-f",
        "null",
        "-",
    ]
    try:
        process = subprocess.run(command, capture_output=True, timeout=180)
    except (subprocess.TimeoutExpired, OSError):
        logger.warning("Silence check skipped: ffmpeg failed to start", exc_info=True)
        return None

    if process.returncode != 0:
        stderr_tail = process.stderr.decode("utf-8", errors="ignore")[-500:]
        logger.warning("Silence check skipped: ffmpeg exit code %s: %s", process.returncode, stderr_tail)
        return None

    stderr = process.stderr.decode("utf-8", errors="ignore")

    duration = known_duration
    if not duration:
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
        if match:
            hours, minutes, seconds = match.groups()
            duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    if not duration:
        logger.warning("Silence check skipped: could not determine media duration")
        return None

    silence_durations = [float(value) for value in re.findall(r"silence_duration:\s*([\d.]+)", stderr)]
    silence_starts = [float(value) for value in re.findall(r"silence_start:\s*(-?[\d.]+)", stderr)]

    total_silence = sum(silence_durations)
    # Тиша до кінця файлу не має парного silence_end/duration.
    if len(silence_starts) > len(silence_durations):
        total_silence += max(0.0, duration - max(0.0, silence_starts[-1]))

    return max(0.0, duration - total_silence)


def convert_to_flac(source_path: Path, target_path: Path) -> None:
    _run_ffmpeg(
        [
            "-y",
            "-i",
            str(source_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "flac",
            str(target_path),
        ]
    )


def split_to_flac_chunks(source_path: Path, output_dir: Path) -> list[Path]:
    output_pattern = output_dir / "chunk_%03d.flac"
    _run_ffmpeg(
        [
            "-y",
            "-i",
            str(source_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "flac",
            "-f",
            "segment",
            "-segment_time",
            str(SEGMENT_SECONDS),
            "-reset_timestamps",
            "1",
            str(output_pattern),
        ]
    )

    chunk_paths = sorted(output_dir.glob("chunk_*.flac"))
    if not chunk_paths:
        raise RuntimeError("❌ ffmpeg не створив жодного фрагмента для транскрибації.")

    for chunk_path in chunk_paths:
        if chunk_path.stat().st_size > GROQ_MAX_FILE_SIZE_BYTES:
            raise RuntimeError("❌ Один із фрагментів після розбиття все ще завеликий.")

    return chunk_paths


def prepare_payloads(
    media: MediaDescriptor,
    raw_bytes: bytes,
    source_path: Path,
    working_dir: Path,
) -> list[tuple[str, bytes]]:
    direct_upload_name = choose_direct_upload_name(media)
    if direct_upload_name and len(raw_bytes) <= GROQ_MAX_FILE_SIZE_BYTES:
        return [(direct_upload_name, raw_bytes)]

    base_name = safe_stem(media.file_name)
    flac_path = working_dir / "audio.flac"
    convert_to_flac(source_path, flac_path)

    if flac_path.stat().st_size <= GROQ_MAX_FILE_SIZE_BYTES:
        return [(f"{base_name}.flac", flac_path.read_bytes())]

    chunk_dir = working_dir / "chunks"
    chunk_dir.mkdir(exist_ok=True)
    chunk_paths = split_to_flac_chunks(source_path, chunk_dir)
    return [
        (f"{base_name}_part_{index:03d}.flac", chunk_path.read_bytes())
        for index, chunk_path in enumerate(chunk_paths, start=1)
    ]


# ---------------------------------------------------------------------------
# Groq: транскрибація + фільтрація галюцинацій + вибір мови
# ---------------------------------------------------------------------------


def _normalize_phrase(text: str) -> str:
    lowered = text.lower()
    lowered = re.sub(r"[^\w\s]", " ", lowered, flags=re.UNICODE)
    return re.sub(r"\s+", " ", lowered).strip()


def _has_looped_repetition(normalized: str) -> bool:
    """Детектор «зациклених» галюцинацій: 'the flour, the flour, the flour...'.

    Справжнє мовлення майже ніколи не повторює слово ≥5 разів або фразу
    ≥4 рази поспіль дослівно — а саме так виглядають loop-галюцинації Whisper.
    """
    words = normalized.split()
    if len(words) < WORD_LOOP_MIN_REPEATS:
        return False

    # Одне слово поспіль: "слово слово слово слово слово".
    run = 1
    for previous, current in zip(words, words[1:]):
        run = run + 1 if current == previous else 1
        if run >= WORD_LOOP_MIN_REPEATS:
            return True

    # Фраза з 2-5 слів, повторена поспіль ≥4 рази.
    for size in range(2, 6):
        limit = len(words) - size * PHRASE_LOOP_MIN_REPEATS
        for start in range(0, limit + 1):
            phrase = words[start : start + size]
            repeats = 1
            position = start + size
            while words[position : position + size] == phrase:
                repeats += 1
                position += size
            if repeats >= PHRASE_LOOP_MIN_REPEATS:
                return True

    return False


def _field(obj, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    value = getattr(obj, key, None)
    if value is None and hasattr(obj, "model_dump"):
        try:
            value = obj.model_dump().get(key, default)
        except Exception:  # noqa: BLE001
            value = default
    return value if value is not None else default


def filter_segments(segments: list) -> tuple[list[str], float | None]:
    """Повертає (тексти сегментів без галюцинацій, середній avg_logprob)."""
    kept: list[tuple[str, float]] = []
    logprobs: list[float] = []
    suspicious_drops = 0

    for segment in segments:
        text = str(_field(segment, "text", "") or "").strip()
        if not text:
            continue

        no_speech_prob = float(_field(segment, "no_speech_prob", 0.0) or 0.0)
        avg_logprob = float(_field(segment, "avg_logprob", 0.0) or 0.0)
        compression_ratio = float(_field(segment, "compression_ratio", 0.0) or 0.0)
        logprobs.append(avg_logprob)

        # 1. Класична евристика Whisper: «модель майже впевнена, що це тиша».
        if no_speech_prob > NO_SPEECH_DROP_THRESHOLD and avg_logprob < LOGPROB_DROP_THRESHOLD:
            suspicious_drops += 1
            continue

        # 1б. Дуже високий no_speech_prob — викидаємо незалежно від logprob.
        if no_speech_prob > HIGH_NO_SPEECH_DROP_THRESHOLD:
            suspicious_drops += 1
            continue

        # 2. Зациклені повтори (високий compression_ratio + низька впевненість).
        if compression_ratio > COMPRESSION_RATIO_DROP_THRESHOLD and avg_logprob < COMPRESSION_LOGPROB_THRESHOLD:
            suspicious_drops += 1
            continue

        normalized = _normalize_phrase(text)

        # 3. Чорний список типових галюцинацій («дякую за перегляд» тощо).
        if no_speech_prob > BLACKLIST_NO_SPEECH_THRESHOLD and any(
            marker in normalized for marker in HALLUCINATION_MARKERS
        ):
            suspicious_drops += 1
            continue

        # 4. Короткі «сміттєві» сегменти на кшталт "you" / "дякую".
        if normalized in SHORT_JUNK_PHRASES and no_speech_prob > SHORT_JUNK_NO_SPEECH_THRESHOLD:
            continue

        # 5. Зациклені повтори слова/фрази («the flour, the flour, the flour...»),
        # навіть коли модель формально «впевнена» у результаті.
        if _has_looped_repetition(normalized):
            suspicious_drops += 1
            continue

        kept.append((text, no_speech_prob))

    # 6. Якщо частину сегментів викинуто як явні галюцинації, а все, що
    # лишилося, теж має підвищений no_speech_prob — найімовірніше, у записі
    # взагалі немає мовлення (шум, гортання сторінок), і залишки — та сама
    # галюцинація. Справжнє мовлення має no_speech_prob близький до 0.
    if suspicious_drops and kept and all(
        no_speech > SUSPICIOUS_KEPT_NO_SPEECH_THRESHOLD for _, no_speech in kept
    ):
        kept = []

    mean_logprob = sum(logprobs) / len(logprobs) if logprobs else None
    return [text for text, _ in kept], mean_logprob


def _transcribe_once(upload_name: str, upload_bytes: bytes, language: str | None = None):
    client = get_groq()
    kwargs: dict = {
        "file": (upload_name, upload_bytes),
        "model": TRANSCRIPTION_MODEL,
        "response_format": "verbose_json",
        "temperature": 0,
    }
    if language:
        kwargs["language"] = language
    return client.audio.transcriptions.create(**kwargs)


def _transcribe(upload_name: str, upload_bytes: bytes, language: str | None = None) -> TranscriptionOutcome:
    attempts = 0
    while True:
        try:
            response = _transcribe_once(upload_name, upload_bytes, language)
            break
        except RateLimitError:
            attempts += 1
            if attempts > 1:
                raise
            time.sleep(RATE_LIMIT_RETRY_SLEEP_SECONDS)

    detected_language = _field(response, "language")
    segments = _field(response, "segments") or []

    if not segments:
        text = str(_field(response, "text", "") or "").strip()
        return TranscriptionOutcome(text=text, language=detected_language, mean_logprob=None)

    kept_texts, mean_logprob = filter_segments(segments)
    text = re.sub(r"\s+", " ", " ".join(kept_texts)).strip()
    return TranscriptionOutcome(text=text, language=detected_language, mean_logprob=mean_logprob)


def transcribe_smart(upload_name: str, upload_bytes: bytes) -> TranscriptionOutcome:
    """Транскрибація з анти-«русифікацією».

    Whisper визначає мову за першими секундами і часто плутає українську з
    російською (один русизм на початку — і весь текст стає російським).
    Тому якщо визначилась російська, робимо другу спробу з language="uk" і
    залишаємо варіант із кращою середньою впевненістю. Якщо аудіо справді
    російське — примусова українська дасть помітно гірший logprob, і
    залишиться російський варіант. Так само не чіпаємо англійську та інші мови.
    """
    config = get_config()
    primary = _transcribe(upload_name, upload_bytes)

    detected = (primary.language or "").strip().lower()
    if detected not in RUSSIAN_LANGUAGE_TAGS:
        return primary

    try:
        forced_uk = _transcribe(upload_name, upload_bytes, language="uk")
    except Exception:  # noqa: BLE001
        logger.warning("Ukrainian re-transcription failed, keeping primary result", exc_info=True)
        return primary

    if not forced_uk.text:
        return primary
    if not primary.text:
        return forced_uk
    if primary.mean_logprob is None or forced_uk.mean_logprob is None:
        return primary

    if forced_uk.mean_logprob + config.ukrainian_retry_bonus >= primary.mean_logprob:
        return forced_uk
    return primary


# ---------------------------------------------------------------------------
# Обробка повідомлень
# ---------------------------------------------------------------------------


CORRECTION_MAX_CHARS = 9000

CORRECTION_SYSTEM_PROMPT = (
    "Ти — редактор транскрипцій голосових повідомлень, розпізнаних через Whisper. "
    "Твоє завдання — виправити ВИКЛЮЧНО фонетичні помилки розпізнавання "
    "(слова, які звучать схоже, але написані неправильно: "
    "«кудо» → «куди», «сі» → «все», «надійшлось в українців» → «надіслали в Україну»). "
    "СУВОРО ЗАБОРОНЕНО: змінювати стиль мовлення, робити текст літературним, "
    "видаляти суржик, русизми чи сленг, придумувати слова яких не було, "
    "додавати пояснення або коментарі. "
    "Якщо фрагмент незрозумілий — залиш як є, не вигадуй. "
    "Збережи мову оригіналу (не перекладай). "
    "У відповіді поверни ЛИШЕ виправлений текст."
)


def correct_transcript(text: str) -> str:
    """Виправляє граматику/помилки розпізнавання безкоштовною LLM Groq.

    Використовує той самий GROQ_API_KEY, що й транскрибація. Якщо щось
    пішло не так (ліміт, мережа, задовгий текст) — тихо повертає оригінал.
    """
    config = get_config()
    if not config.text_correction:
        return text
    if len(text) < 2 or len(text) > CORRECTION_MAX_CHARS:
        return text

    try:
        client = get_groq()
        response = client.chat.completions.create(
            model=config.groq_text_model,
            temperature=0.2,
            max_tokens=4096,
            messages=[
                {"role": "system", "content": CORRECTION_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        )
        corrected = (response.choices[0].message.content or "").strip()
    except Exception:  # noqa: BLE001
        logger.warning("Text correction failed, keeping raw transcript", exc_info=True)
        return text

    if not corrected:
        return text
    # Запобіжник: якщо модель раптом «розговорилась» або згубила текст —
    # довіряємо оригіналу.
    if len(corrected) > len(text) * 2 + 100 or len(corrected) < len(text) * 0.4:
        logger.warning("Text correction rejected: length mismatch (%s -> %s)", len(text), len(corrected))
        return text
    return corrected


def split_text(text: str, max_length: int = 3900) -> list[str]:
    chunks: list[str] = []
    remaining = text.strip()

    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 0, max_length)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, max_length)
        if split_at == -1:
            split_at = max_length

        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    return chunks


def send_transcription(chat_id: int, reply_to: int, status_message_id: int, transcript: str) -> None:
    chunks = split_text(transcript)
    if not chunks:
        edit_message(chat_id, status_message_id, "⚠️ Не вдалося отримати текст із цього файлу.")
        return

    if len(chunks) == 1:
        edit_message(chat_id, status_message_id, chunks[0])
        return

    edit_message(chat_id, status_message_id, "✅ Транскрипція готова. Надсилаю текст частинами.")
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        send_message(chat_id, f"🧩 Частина {index}/{total}\n\n{chunk}", reply_to=reply_to)


def _process_media(chat_id: int, message_id: int, status_message_id: int, media: MediaDescriptor) -> None:
    telegram_file = tg_call("getFile", {"file_id": media.file_id})

    file_size = media.file_size or telegram_file.get("file_size")
    if file_size and file_size > TELEGRAM_CLOUD_DOWNLOAD_LIMIT_BYTES:
        edit_message(
            chat_id,
            status_message_id,
            "⚠️ Файли більші за 20 МБ не підтримуються (обмеження Telegram Bot API).",
        )
        return

    file_path = telegram_file.get("file_path")
    if not file_path:
        edit_message(chat_id, status_message_id, "⚠️ Telegram не повернув шлях до файлу. Спробуйте ще раз.")
        return

    raw_bytes = download_telegram_file(file_path)
    if not raw_bytes:
        edit_message(chat_id, status_message_id, "❌ Не вдалося завантажити файл із Telegram.")
        return

    with tempfile.TemporaryDirectory(prefix="tg_stt_") as temp_dir:
        working_dir = Path(temp_dir)
        source_suffix = Path(media.file_name).suffix.lower() or guess_extension(media.mime_type, ".bin")
        source_path = working_dir / f"source{source_suffix}"
        source_path.write_bytes(raw_bytes)

        # Перевірка тиші ДО звернення в Groq: економить запити і прибирає
        # галюцинації на «порожніх» кружечках/голосових.
        voiced_seconds = detect_voiced_seconds(source_path, media.duration)
        logger.info("Silence check: voiced_seconds=%s file=%s", voiced_seconds, media.file_name)
        if voiced_seconds is not None and voiced_seconds < MIN_VOICED_SECONDS:
            edit_message(
                chat_id,
                status_message_id,
                "🤫 У цьому записі не чутно мовлення (схоже, там тиша), тому транскрибувати нічого.",
            )
            return

        payloads = prepare_payloads(media, raw_bytes, source_path, working_dir)

        transcript_parts: list[str] = []
        total_parts = len(payloads)
        for index, (upload_name, upload_bytes) in enumerate(payloads, start=1):
            if total_parts > 1:
                edit_message(chat_id, status_message_id, f"📝 Транскрибую фрагмент {index}/{total_parts}...")
            outcome = transcribe_smart(upload_name, upload_bytes)
            if outcome.text:
                transcript_parts.append(outcome.text)

    transcript = "\n".join(transcript_parts).strip()
    if transcript:
        transcript = correct_transcript(transcript)
    if not transcript:
        edit_message(
            chat_id,
            status_message_id,
            "🤫 Мовлення не розпізнано — схоже, у записі тиша або лише шум.",
        )
        return

    send_transcription(chat_id, message_id, status_message_id, transcript)


def handle_update(update: dict) -> None:
    message = update.get("message")
    if not message:
        return

    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return

    text = (message.get("text") or "").strip()
    if text.startswith("/start"):
        send_message(chat_id, START_TEXT)
        return

    media = extract_media(message)
    if media is None:
        return

    if media.file_size and media.file_size > TELEGRAM_CLOUD_DOWNLOAD_LIMIT_BYTES:
        send_message(
            chat_id,
            "⚠️ Файли більші за 20 МБ не підтримуються (обмеження Telegram Bot API).",
            reply_to=message["message_id"],
        )
        return

    status = send_message(chat_id, "📥 Аудіо прийнято. Обробляю...", reply_to=message["message_id"])
    status_message_id = status["message_id"]

    try:
        _process_media(chat_id, message["message_id"], status_message_id, media)
    except RateLimitError:
        edit_message(
            chat_id,
            status_message_id,
            "⏳ Вичерпано ліміт безкоштовних запитів до Groq. Надішли це аудіо ще раз за 2–3 хвилини.",
        )
    except (APIConnectionError, APITimeoutError):
        logger.exception("Groq connectivity error")
        edit_message(chat_id, status_message_id, "🌐 Не вдалося зв'язатися з Groq API. Спробуйте пізніше.")
    except APIStatusError as exc:
        logger.exception("Groq API returned status %s", exc.status_code)
        edit_message(
            chat_id,
            status_message_id,
            f"❌ Groq API повернув помилку {exc.status_code}. Спробуйте ще раз пізніше.",
        )
    except TelegramApiError:
        logger.exception("Telegram API error")
        try:
            edit_message(
                chat_id,
                status_message_id,
                "⚠️ Telegram тимчасово не може віддати цей файл. Спробуйте надіслати його ще раз.",
            )
        except TelegramApiError:
            pass
    except requests.RequestException:
        logger.exception("Network error")
        edit_message(chat_id, status_message_id, "🌐 Мережева помилка. Спробуйте ще раз пізніше.")
    except RuntimeError as exc:
        logger.exception("Failed to prepare media for transcription")
        edit_message(chat_id, status_message_id, str(exc))
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected transcription pipeline error")
        edit_message(
            chat_id,
            status_message_id,
            "❌ Сталася неочікувана помилка під час обробки медіа або транскрибації.",
        )
