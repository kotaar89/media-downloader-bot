import asyncio
import json
import logging
import re
import shutil
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse

import aiohttp

from config import COOKIES_FILE, MAX_CONCURRENT_JOBS, MAX_UPLOAD_SIZE_BYTES, PROXY_URL, TEMP_DIR
from errors import BotError, make_error

logger = logging.getLogger(__name__)

DownloadMode = Literal["video", "audio", "circle"]

SUBPROCESS_TIMEOUT_SEC = 180
CIRCLE_SIZE = 480
CIRCLE_MAX_DURATION_SEC = 59.8
CIRCLE_MAX_BYTES = 12 * 1024 * 1024

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*Video:\s*([a-z0-9_]+)(.*)")
_RES_RE = re.compile(r",\s*(\d{2,5})x(\d{2,5})(?:[\s,\[])")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*Audio:\s*([a-z0-9_]+)")

_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


@dataclass(frozen=True)
class MediaProbe:
    duration: Optional[float]
    width: Optional[int]
    height: Optional[int]
    has_audio: bool
    vcodec: Optional[str] = None
    pix_fmt: Optional[str] = None
    acodec: Optional[str] = None


@dataclass(frozen=True)
class DownloadResult:
    mode: DownloadMode
    file_path: Path
    job_dir: Path
    title: str
    uploader: str
    duration: Optional[int]
    width: Optional[int]
    height: Optional[int]
    source: str


def extract_url(text: Optional[str]) -> Optional[str]:
    """Извлекает первую HTTP(S)-ссылку из текста сообщения."""
    if not text:
        return None
    match = _URL_RE.search(text)
    if not match:
        return None
    return match.group(0).rstrip(".,);!?")


def detect_platform(url: str) -> str:
    """Определяет платформу по домену ссылки."""
    host = (urlparse(url).netloc or "").lower()
    path = (urlparse(url).path or "").lower()

    if "tiktok.com" in host:
        return "tiktok"
    if "instagram.com" in host or "instagr.am" in host:
        return "instagram"
    if "youtube.com" in host or "youtu.be" in host:
        if "/shorts/" in path:
            return "youtube_shorts"
        return "youtube"
    if "pin.it" in host or "pinterest." in host:
        return "pinterest"
    if "vk.com" in host or "vkvideo.ru" in host:
        return "vk"
    if "twitter.com" in host or "x.com" in host:
        return "twitter"
    if "rutube.ru" in host:
        return "rutube"
    return "other"


def is_short_form(platform: str) -> bool:
    """Платформы коротких роликов, которые удобно качать сразу без лишнего меню."""
    return platform in {"tiktok", "instagram", "youtube_shorts", "pinterest", "twitter"}


def get_ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as exc:
        raise RuntimeError("FFmpeg не найден. Установите ffmpeg (в Termux: pkg install ffmpeg).") from exc


def get_ytdlp_cmd() -> list[str]:
    """Возвращает базовую команду запуска yt-dlp (из текущего venv или PATH)."""
    ytdlp_bin = shutil.which("yt-dlp")
    if ytdlp_bin:
        return [ytdlp_bin]
    return [sys.executable, "-m", "yt_dlp"]


def get_active_cookies() -> Optional[Path]:
    if COOKIES_FILE and COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size > 0:
        return COOKIES_FILE
    return None


async def _run_proc(cmd: list[str], timeout: float = SUBPROCESS_TIMEOUT_SEC) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise make_error("E302", f"subprocess timeout after {int(timeout)}s")

    stdout = stdout_b.decode("utf-8", errors="replace") if stdout_b else ""
    stderr = stderr_b.decode("utf-8", errors="replace") if stderr_b else ""
    return proc.returncode or 0, stdout, stderr


async def probe_media(file_path: Path) -> MediaProbe:
    ffmpeg_exe = get_ffmpeg_exe()
    _, _, stderr = await _run_proc([ffmpeg_exe, "-hide_banner", "-i", str(file_path)], timeout=30)

    duration: Optional[float] = None
    d_match = _DURATION_RE.search(stderr)
    if d_match:
        h, m, s = d_match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)

    width = height = None
    vcodec = pix_fmt = None
    v_match = _VIDEO_STREAM_RE.search(stderr)
    if v_match:
        vcodec = v_match.group(1).lower()
        rest = v_match.group(2)
        res_m = _RES_RE.search(rest)
        if res_m:
            width, height = int(res_m.group(1)), int(res_m.group(2))
        if "yuv420p(" in rest or ", yuv420p," in rest or ", yuv420p " in rest:
            pix_fmt = "yuv420p"
        elif "yuv420p10" in rest:
            pix_fmt = "yuv420p10"
        elif "yuv444p" in rest:
            pix_fmt = "yuv444p"

    a_match = _AUDIO_STREAM_RE.search(stderr)
    has_audio = bool(a_match)
    acodec = a_match.group(1).lower() if a_match else None
    return MediaProbe(
        duration=duration,
        width=width,
        height=height,
        has_audio=has_audio,
        vcodec=vcodec,
        pix_fmt=pix_fmt,
        acodec=acodec,
    )


def _classify_ytdlp_error(stderr: str, platform: str) -> BotError:
    low = stderr.lower()
    last_err = [line.strip() for line in stderr.splitlines() if "ERROR:" in line]
    detail = last_err[-1] if last_err else stderr[-300:]

    if "media not found or unavailable" in low or "private video" in low or "video unavailable" in low:
        return make_error("E202", detail)
    if "file is larger than max-filesize" in low:
        return make_error("E201", detail)
    if "unsupported url" in low:
        return make_error("E203", detail)
    if "http error 429" in low or "too many requests" in low:
        return make_error("E104", detail)
    if "sign in to confirm" in low or "not a bot" in low or "login required" in low or "cookies" in low:
        if platform == "instagram":
            return make_error("E102", detail)
        return make_error("E101", detail)
    if platform == "instagram" and "http error 400" in low:
        return make_error("E102", detail)
    if (
        "timed out" in low
        or "unable to download webpage" in low
        or "unable to download api page" in low
        or "connection refused" in low
        or "connection reset" in low
        or "failed to resolve" in low
        or "unexpected_eof_while_reading" in low
    ):
        return make_error("E103", detail)
    return make_error("E105", detail)


async def _download_via_tikwm(url: str, job_dir: Path) -> tuple[Path, str, str]:
    """
    Резервный загрузчик для TikTok через публичный API TikWM (без водяного знака).
    Работает, даже если yt-dlp не может напрямую достучаться до TikTok.
    """
    api_url = "https://www.tikwm.com/api/"
    timeout = aiohttp.ClientTimeout(total=45)
    proxy = PROXY_URL if (PROXY_URL and PROXY_URL.startswith("http")) else None

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(api_url, data={"url": url, "hd": "1"}, proxy=proxy) as resp:
            if resp.status != 200:
                raise RuntimeError(f"TikWM вернул HTTP {resp.status}")
            payload = await resp.json(content_type=None)

        if payload.get("code") != 0 or not payload.get("data"):
            raise RuntimeError(payload.get("msg") or "TikWM не смог обработать ссылку")

        data = payload["data"]
        video_url = data.get("play") or data.get("hdplay")
        if not video_url:
            raise RuntimeError("TikWM не вернул ссылку на видео")

        out_path = job_dir / "tiktok.mp4"
        total = 0
        async with session.get(video_url, proxy=proxy) as vresp:
            if vresp.status != 200:
                raise RuntimeError(f"Ошибка загрузки файла TikTok (HTTP {vresp.status})")
            with out_path.open("wb") as f:
                async for chunk in vresp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > MAX_UPLOAD_SIZE_BYTES:
                        raise make_error("E201", f"tikwm file > {MAX_UPLOAD_SIZE_BYTES}")
                    f.write(chunk)

        title = (data.get("title") or "TikTok видео").strip()
        author = (data.get("author") or {}).get("nickname") or ""
        return out_path, title, author


async def _download_via_ytdlp(
    url: str,
    job_dir: Path,
    mode: DownloadMode,
    use_cookies: bool = True,
) -> tuple[Path, str, str]:
    ffmpeg_exe = get_ffmpeg_exe()
    out_template = str(job_dir / "media.%(ext)s")
    platform = detect_platform(url)

    # Убираем трекинг-параметры из ссылок Instagram (?igsh=..., ?obrf=...)
    if platform == "instagram" and "?" in url:
        url = url.split("?", 1)[0]

    cmd = [
        *get_ytdlp_cmd(),
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "--restrict-filenames",
        "--socket-timeout",
        "20",
        "--retries",
        "4",
        "--extractor-retries",
        "3",
        "--max-filesize",
        "50M",
        "--ffmpeg-location",
        ffmpeg_exe,
        "--print-json",
        "-o",
        out_template,
    ]

    if PROXY_URL:
        cmd.extend(["--proxy", PROXY_URL])

    cookies = get_active_cookies() if use_cookies else None
    if cookies:
        # Копируем cookies.txt в папку задачи, чтобы yt-dlp никогда не перезаписывал мастер-файл
        job_cookies = job_dir / "cookies.txt"
        shutil.copy2(cookies, job_cookies)
        cmd.extend(["--cookies", str(job_cookies)])

    # Включаем JS-рантайм (deno / node) и EJS challenge solver для YouTube
    if shutil.which("deno"):
        cmd.extend(["--js-runtimes", "deno", "--remote-components", "ejs:github"])
    elif shutil.which("node"):
        cmd.extend(["--js-runtimes", "node", "--remote-components", "ejs:github"])

    if mode == "audio":
        cmd.extend(
            [
                "-f",
                "bestaudio/best",
                "-x",
                "--audio-format",
                "mp3",
                "--audio-quality",
                "192K",
            ]
        )
    else:
        # В приоритете H.264 (avc1) + AAC (mp4a) — максимальная совместимость с TikTok/iOS/Android
        cmd.extend(
            [
                "-f",
                (
                    "bv*[ext=mp4][vcodec^=avc1][height<=720][filesize<45M]+ba[ext=m4a][acodec^=mp4a]/"
                    "bv*[ext=mp4][vcodec^=avc1][height<=720]+ba[ext=m4a]/"
                    "b[ext=mp4][vcodec^=avc1][height<=720]/"
                    "bv*[ext=mp4][height<=720][filesize<45M]+ba[ext=m4a]/"
                    "bv*[ext=mp4][height<=720]+ba[ext=m4a]/"
                    "b[ext=mp4][height<=720]/"
                    "bv*[height<=720]+ba/"
                    "b[height<=720]/best"
                ),
                "--merge-output-format",
                "mp4",
            ]
        )

    cmd.append(url)
    code, stdout, stderr = await _run_proc(cmd, timeout=SUBPROCESS_TIMEOUT_SEC)

    if code != 0:
        logger.warning("yt-dlp failed (code=%s, platform=%s): %s", code, platform, stderr[-800:])
        raise _classify_ytdlp_error(stderr, platform)

    title = ""
    uploader = ""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                info = json.loads(line)
                title = (info.get("title") or "").strip()
                uploader = (info.get("uploader") or info.get("channel") or "").strip()
                break
            except json.JSONDecodeError:
                pass

    # Ищем итоговый скачанный файл
    expected_ext = ".mp3" if mode == "audio" else ".mp4"
    candidates = [
        p
        for p in job_dir.iterdir()
        if p.is_file() and p.name != "cookies.txt" and not p.name.endswith((".part", ".ytdl"))
    ]
    preferred = [p for p in candidates if p.suffix.lower() == expected_ext]
    chosen = preferred[0] if preferred else (candidates[0] if candidates else None)
    if not chosen or chosen.stat().st_size == 0:
        raise make_error("E105", "yt-dlp produced no output file")

    return chosen, title, uploader


async def _ensure_mp4_compatible(src: Path, job_dir: Path) -> Path:
    """
    Гарантирует универсальный MP4 (H.264 yuv420p + AAC + faststart) размером <= 49 МБ,
    чтобы видео без проблем открывалось и загружалось в TikTok, CapCut, iOS и Android.
    """
    ffmpeg_exe = get_ffmpeg_exe()
    probe = await probe_media(src)
    size = src.stat().st_size

    is_universal_codecs = (
        probe.vcodec == "h264"
        and probe.pix_fmt == "yuv420p"
        and (not probe.has_audio or probe.acodec == "aac")
    )

    # Быстрый путь: кодеки уже H.264/yuv420p + AAC и размер в норме — просто чистый remux с faststart
    if is_universal_codecs and size <= MAX_UPLOAD_SIZE_BYTES:
        remux_path = job_dir / "ready.mp4"
        cmd = [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-i",
            str(src),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(remux_path),
        ]
        code, _, _ = await _run_proc(cmd, timeout=60)
        if code == 0 and remux_path.exists() and remux_path.stat().st_size > 0:
            return remux_path
        return src

    # Перекодирование из AV1 / HEVC / VP9 / 10-bit / Opus или сжатие > 49 МБ в H.264 + AAC
    logger.info(
        "Transcoding to universal H.264/AAC (src vcodec=%s pix_fmt=%s acodec=%s size=%d)",
        probe.vcodec,
        probe.pix_fmt,
        probe.acodec,
        size,
    )
    duration = max(probe.duration or 30.0, 1.0)
    out_path = job_dir / "compatible.mp4"

    max_w = 720 if size > MAX_UPLOAD_SIZE_BYTES else 1080
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-y",
        "-i",
        str(src),
        "-vf",
        f"scale='trunc(min({max_w},iw)/2)*2':-2:flags=lanczos",
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "fast",
    ]

    if size > MAX_UPLOAD_SIZE_BYTES:
        target_total_kbps = int((45 * 8 * 1024) / duration)
        audio_kbps = 128
        video_kbps = max(250, min(2500, target_total_kbps - audio_kbps))
        cmd.extend(["-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.2)}k", "-bufsize", f"{int(video_kbps * 2)}k"])
    else:
        cmd.extend(["-crf", "23", "-maxrate", "2500k", "-bufsize", "5000k"])

    if probe.has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"])
    else:
        cmd.append("-an")

    cmd.extend(["-movflags", "+faststart", str(out_path)])

    code, _, stderr = await _run_proc(cmd, timeout=SUBPROCESS_TIMEOUT_SEC)
    if code != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        logger.error("FFmpeg transcode error:\n%s", stderr[-1200:])
        raise make_error("E301", "ffmpeg transcode to h264/aac failed")

    if out_path.stat().st_size > MAX_UPLOAD_SIZE_BYTES:
        raise make_error("E201", f"transcoded file still > {MAX_UPLOAD_SIZE_BYTES}")

    return out_path


async def _convert_to_circle(src: Path, job_dir: Path) -> Path:
    """Конвертирует скачанное видео в кружочек (480x480 H.264/AAC <= 59.8s)."""
    ffmpeg_exe = get_ffmpeg_exe()
    probe = await probe_media(src)
    out_path = job_dir / "circle.mp4"

    vf = (
        f"fps=30,"
        f"scale='max(2,trunc(iw*if(gt(sar,0),sar,1)/2)*2)':'max(2,trunc(ih/2)*2)':flags=lanczos,"
        f"setsar=1,"
        f"crop='min(iw,ih)':'min(iw,ih)',"
        f"scale={CIRCLE_SIZE}:{CIRCLE_SIZE}:flags=lanczos,"
        f"setsar=1"
    )

    cmd = [ffmpeg_exe, "-hide_banner", "-y", "-i", str(src)]
    if not probe.has_audio:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    cmd.extend(["-t", str(CIRCLE_MAX_DURATION_SEC)])
    if probe.has_audio:
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])

    cmd.extend(
        [
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "main",
            "-level",
            "3.1",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "fast",
            "-crf",
            "24",
            "-maxrate",
            "1200k",
            "-bufsize",
            "2400k",
            "-c:a",
            "aac",
            "-b:a",
            "96k" if probe.has_audio else "64k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
        ]
    )
    if not probe.has_audio:
        cmd.append("-shortest")
    cmd.append(str(out_path))

    code, _, stderr = await _run_proc(cmd, timeout=SUBPROCESS_TIMEOUT_SEC)
    if code != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        logger.error("FFmpeg circle error:\n%s", stderr[-1200:])
        raise make_error("E301", "ffmpeg circle conversion failed")

    if out_path.stat().st_size > CIRCLE_MAX_BYTES:
        raise make_error("E204", f"circle output > {CIRCLE_MAX_BYTES}")

    return out_path


async def download_media(url: str, mode: DownloadMode = "video") -> DownloadResult:
    """
    Скачивает видео/аудио по ссылке и подготавливает к отправке в Telegram.
    Вызывающая сторона обязана удалить result.job_dir после отправки!
    """
    platform = detect_platform(url)
    job_dir = TEMP_DIR / f"job_{uuid.uuid4().hex}"
    job_dir.mkdir(parents=True, exist_ok=True)

    async with _SEMAPHORE:
        try:
            source = "yt-dlp"
            try:
                raw_path, title, uploader = await _download_via_ytdlp(url, job_dir, mode)
            except Exception as ytdlp_err:
                # Резерв для TikTok через TikWM, если yt-dlp не пробился (например, без прокси)
                if platform == "tiktok" and mode in {"video", "circle"}:
                    logger.info("Пробую резервный загрузчик TikWM для %s", url)
                    try:
                        raw_path, title, uploader = await _download_via_tikwm(url, job_dir)
                        source = "tikwm"
                    except Exception as tikwm_err:
                        logger.warning("TikWM fallback тоже не сработал: %s", tikwm_err)
                        raise ytdlp_err
                else:
                    raise

            if mode == "circle":
                final_path = await _convert_to_circle(raw_path, job_dir)
                info = await probe_media(final_path)
                dur = max(1, min(60, int(round(info.duration or 1))))
                return DownloadResult(
                    mode="circle",
                    file_path=final_path,
                    job_dir=job_dir,
                    title=title,
                    uploader=uploader,
                    duration=dur,
                    width=CIRCLE_SIZE,
                    height=CIRCLE_SIZE,
                    source=source,
                )

            if mode == "audio":
                if raw_path.stat().st_size > MAX_UPLOAD_SIZE_BYTES:
                    raise make_error("E201", f"audio file > {MAX_UPLOAD_SIZE_BYTES}")
                info = await probe_media(raw_path)
                dur = int(round(info.duration)) if info.duration else None
                return DownloadResult(
                    mode="audio",
                    file_path=raw_path,
                    job_dir=job_dir,
                    title=title or "Audio",
                    uploader=uploader,
                    duration=dur,
                    width=None,
                    height=None,
                    source=source,
                )

            final_path = await _ensure_mp4_compatible(raw_path, job_dir)
            info = await probe_media(final_path)
            dur = int(round(info.duration)) if info.duration else None
            return DownloadResult(
                mode="video",
                file_path=final_path,
                job_dir=job_dir,
                title=title,
                uploader=uploader,
                duration=dur,
                width=info.width,
                height=info.height,
                source=source,
            )
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
