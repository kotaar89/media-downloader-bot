# media-downloader-bot

Telegram-бот для скачивания видео, аудио (`MP3`) и создания кружочков по ссылкам из TikTok, Instagram, YouTube / Shorts, VK, Rutube, Pinterest, X (Twitter) и других платформ.

## ✨ Возможности
- Скачивание видео через `yt-dlp` (с резервным загрузчиком для TikTok без водяных знаков)
- Короткие ролики (TikTok, Reels, Shorts, Pinterest, X) загружаются сразу по ссылке
- Для длинных видео (YouTube, VK и др.) — выбор формата: **🎬 Видео**, **🎵 MP3**, **⭕ Кружочек**
- Команды `/mp3 <ссылка>` и `/circle <ссылка>` для любых поддерживаемых ссылок
- Автоматическое сжатие через `ffmpeg`, если видео превышает лимит Telegram (50 МБ)
- Автоматическая очистка временных файлов сразу после отправки
- Поддержка прокси (`PROXY_URL`), `cookies.txt`, кастомного Bot API endpoint (`TG_API_BASE`) и опционального архива (`ARCHIVE_CHAT_ID`)

## 🚀 Установка и запуск

Требуется Python 3.10+, `ffmpeg` в `PATH` и Node.js / Deno (для JS-челленджей YouTube в `yt-dlp`).

```bash
git clone https://github.com/kotaar89/media-downloader-bot.git
cd media-downloader-bot

python -m venv .venv
source .venv/bin/activate  # Linux/macOS (Windows: .venv\Scripts\activate)
pip install -r requirements.txt

cp .env.example .env
# Укажите BOT_TOKEN (и при необходимости PROXY_URL) в .env
python main.py
```

## ⚙️ Переменные окружения (`.env`)
- `BOT_TOKEN` — токен бота из `@BotFather` *(обязательно)*
- `TG_API_BASE` — кастомный URL для Telegram Bot API *(опционально)*
- `PROXY_URL` — прокси для `yt-dlp`, например `http://127.0.0.1:1080` или `socks5://...` *(опционально)*
- `COOKIES_FILE` — путь к файлу cookies в формате Netscape (по умолчанию `./cookies.txt`) *(опционально)*
- `ARCHIVE_CHAT_ID` — ID чата/группы для пересылки входящих сообщений *(опционально)*
- `MAX_CONCURRENT_JOBS` — максимум одновременных загрузок (по умолчанию `1`)

> Для стабильной работы загрузчика рекомендуется периодически обновлять `yt-dlp`: `pip install -U yt-dlp`.
