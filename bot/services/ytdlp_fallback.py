"""Запасное скачивание постов и Reels через yt-dlp.

Зачем: Cobalt (и v10, и 11.7) на части Reels видео не получает. Instagram отдаёт
анонимам embed без video_url, и Cobalt молча возвращает обложку как фото
(tunnel + .jpg) или error.api.fetch.empty. yt-dlp читает веб-страницу поста,
где есть video_versions и DASH, и на тех же ссылках отдаёт видео со звуком
(проверено на сервере 2026-12-08).

Как работает: сначала сырой разбор поста без скачивания. Элементы с форматами —
видео, их качает yt-dlp. Элементы без форматов — фото, берём оригинал картинки
(последний в thumbnails, без ограничения размера).
"""
import asyncio
import glob
import logging
import os
import uuid

import yt_dlp
from yt_dlp.networking import Request

from bot.config import settings

logger = logging.getLogger(__name__)


class NoVideoError(RuntimeError):
    """В посте нет видео — это настоящее фото, а не обложка"""


# по этому тексту _get_error_text показывает юзеру error.video_unavailable
VIDEO_UNAVAILABLE_ERROR = "Instagram отдал только обложку Reels — видео получить не удалось"


# yt-dlp синхронный и гонит ffmpeg при склейке — держим не больше двух сразу,
# чтобы не забить пул потоков и не нарваться на лимит Instagram по IP
_semaphore = asyncio.Semaphore(2)

# Прогрессивный mp4 Instagram — H.264 (кодек yt-dlp не знает, отсюда «^=?»),
# Telegram играет его на всех клиентах без перекодирования. DASH у Instagram
# только VP9 (на iPhone бывают проблемы), поэтому склейку DASH берём, только
# если прогрессивного нет. Голый «b» не подходит: у беззвучного ролика все
# форматы «неполные», и b тогда выбирает самый большой — VP9 из DASH.
_FORMAT = "b[vcodec^=?avc1]/bv*+ba/b"

_MAX_FILESIZE = 2000 * 1024 * 1024  # лимит локального Telegram API

# поля верхнего уровня, которые yt-dlp ждёт и у элементов карусели
_COMMON_FIELDS = (
    "extractor", "extractor_key", "webpage_url", "webpage_url_basename",
    "webpage_url_domain", "original_url",
)


class _QuietLogger:
    """yt-dlp пишет много служебного — нам хватает исключений"""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _mask(text: str) -> str:
    """Убирает адрес прокси (с логином и паролем) из текста ошибки"""
    proxy = settings.instagram_proxy
    return text.replace(proxy, "<proxy>") if proxy else text


def _download_sync(url: str, download_dir: str, need_video: bool, proxy: str) -> list[dict]:
    prefix = os.path.join(download_dir, f"ytdlp_{uuid.uuid4().hex[:8]}")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        # фото-пост для yt-dlp «нет видео» — не падаем, фото разберём сами
        "ignore_no_formats_error": True,
        "format": _FORMAT,
        "merge_output_format": "mp4",
        "outtmpl": f"{prefix}_%(id)s.%(ext)s",
        "max_filesize": _MAX_FILESIZE,
        "socket_timeout": 30,
        "retries": 2,
        "proxy": proxy,  # "" = напрямую, без прокси из окружения
    }

    results: list[dict] = []
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
            if info.get("_type") == "playlist":
                common = {k: info[k] for k in _COMMON_FIELDS if k in info}
                entries = [{**common, **e} for e in (info.get("entries") or []) if e]
            else:
                entries = [info]

            if not entries:
                raise RuntimeError("yt-dlp не нашёл медиа в посте")
            if need_video and not any(e.get("formats") for e in entries):
                raise NoVideoError("В посте нет видео")

            for entry in entries:
                if entry.get("formats"):
                    done = ydl.process_ie_result(entry, download=True)
                    downloads = done.get("requested_downloads") or []
                    path = downloads[0].get("filepath") if downloads else None
                    if not path or not os.path.exists(path):
                        raise RuntimeError("yt-dlp не скачал видео (возможно, больше 2 ГБ)")
                    results.append({"file_path": path, "media_type": "video"})
                    continue

                thumbs = [t for t in (entry.get("thumbnails") or []) if t.get("url")]
                if not thumbs:
                    continue  # ни видео, ни картинки — пропускаем элемент
                path = f"{prefix}_{entry.get('id') or len(results)}.jpg"
                req = Request(thumbs[-1]["url"], headers={"Referer": "https://www.instagram.com/"})
                with ydl.urlopen(req) as resp:
                    content = resp.read()
                with open(path, "wb") as f:
                    f.write(content)
                results.append({"file_path": path, "media_type": "photo"})

        if not results:
            raise RuntimeError("yt-dlp не нашёл медиа в посте")
        return results
    except Exception:
        # не оставляем на диске половину карусели и куски DASH
        for path in glob.glob(f"{glob.escape(prefix)}_*"):
            try:
                os.remove(path)
            except OSError:
                pass
        raise


async def download(url: str, download_dir: str, need_video: bool = False) -> list[dict]:
    """Скачивает пост/Reels через yt-dlp. Возвращает [{file_path, media_type, title}].

    need_video=True — нужен именно видеоролик (проверка обложки от Cobalt):
    если в посте нет видео, бросает NoVideoError, ничего не скачивая.
    Сначала идём напрямую (как Cobalt), при ошибке — через INSTAGRAM_PROXY.
    """
    routes = [("напрямую", "")]
    if settings.instagram_proxy:
        routes.append(("через прокси", settings.instagram_proxy))

    last_error: Exception | None = None
    async with _semaphore:
        for name, proxy in routes:
            try:
                items = await asyncio.to_thread(
                    _download_sync, url, download_dir, need_video, proxy,
                )
            except NoVideoError:
                raise
            except Exception as e:
                last_error = RuntimeError(_mask(str(e)))
                logger.warning(f"yt-dlp {name} не скачал {url}: {last_error}")
                continue

            videos = sum(1 for i in items if i["media_type"] == "video")
            logger.info(
                f"yt-dlp {name}: {url} — {len(items)} медиа ({videos} видео)"
            )
            for item in items:
                item["title"] = (
                    "Instagram Reels" if item["media_type"] == "video" else "Instagram Фото"
                )
            return items

    raise last_error or RuntimeError("yt-dlp не смог скачать пост")


def _extract_urls_sync(url: str, proxy: str) -> list[dict]:
    """Только разбор поста, без скачивания — прямые CDN-ссылки для inline-режима"""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "logger": _QuietLogger(),
        "ignore_no_formats_error": True,
        "socket_timeout": 15,
        "proxy": proxy,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False, process=False)

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
    else:
        entries = [info]

    items: list[dict] = []
    for entry in entries:
        # thumbnails идут от маленькой к оригиналу
        thumbs = [t["url"] for t in (entry.get("thumbnails") or []) if t.get("url")]
        formats = entry.get("formats") or []
        if formats:
            # Telegram по ссылке берёт только цельный mp4 — это прогрессивные
            # версии (H.264). DASH — отдельные дорожки без звука, не годятся
            video_urls = [
                f["url"] for f in formats
                if f.get("url") and f.get("vcodec") != "none"
                and not str(f.get("format_id") or "").startswith("dash")
            ]
            if video_urls and thumbs:
                items.append({
                    "media_type": "video", "video_urls": video_urls, "thumb": thumbs[-1],
                })
        elif thumbs:
            items.append({"media_type": "photo", "url": thumbs[-1], "thumb": thumbs[0]})

    if not items:
        raise RuntimeError("yt-dlp не нашёл медиа с прямыми ссылками")
    return items


async def extract_urls(url: str) -> list[dict]:
    """Медиа поста без скачивания. Видео: {media_type, video_urls, thumb},
    фото: {media_type, url, thumb}. Сначала напрямую, потом через прокси.

    Без общего семафора: inline-запрос ждёт ответа считанные секунды, а семафор
    могут держать долгие скачивания.
    """
    routes = [("напрямую", "")]
    if settings.instagram_proxy:
        routes.append(("через прокси", settings.instagram_proxy))

    last_error: Exception | None = None
    for name, proxy in routes:
        try:
            items = await asyncio.to_thread(_extract_urls_sync, url, proxy)
        except Exception as e:
            last_error = RuntimeError(_mask(str(e)))
            logger.warning(f"yt-dlp {name} не разобрал {url}: {last_error}")
            continue
        logger.info(f"yt-dlp {name}: ссылки для {url} — {len(items)} медиа")
        return items

    raise last_error or RuntimeError("yt-dlp не смог разобрать пост")
