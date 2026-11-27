"""Processes the job queue: download, deliver to the user's destination, update playlists."""
from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from telegram import Bot

from . import dbx, media, tagging
from .google import GoogleClient
from .settings import Settings
from .store import Store

log = logging.getLogger(__name__)


def subdir(cfg: dict) -> str:
    return str(datetime.now().year) if cfg.get("year") else ""


def local_target(cfg: dict, settings: Settings) -> Path:
    base = Path(cfg["local_path"])
    return base / subdir(cfg) if subdir(cfg) else base


def prepare(res: media.Result, kind: str, cfg: dict, settings: Settings) -> tuple[dict, Path]:
    """Identify/tag the file and work out its name. Returns (metadata, relative path)."""
    info = {"title": res.title, **res.info}
    if kind == "audio":
        meta = tagging.resolve(res.path, info, settings)
        tagging.write_tags(res.path, meta)
    else:
        meta = tagging.youtube_meta(info)
    template = cfg.get("naming") or tagging.PRESETS["youtube"]
    return meta, tagging.render(template, meta, res.path.suffix)


def deliver_sync(store: Store, settings: Settings, uid: int, cfg: dict, file: Path, rel: Path | None = None) -> str:
    """Deliver to a non-Telegram destination. Returns a human-readable location."""
    rel = rel or Path(file.name)
    dest = cfg["dest"]
    sub = subdir(cfg)
    if dest == "local":
        if not settings.is_admin(uid):
            raise PermissionError("La carpeta local solo está permitida al administrador.")
        final = local_target(cfg, settings) / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(file), final)
        return str(final)
    if dest == "dropbox":
        client = dbx.client(settings, store.cred(uid, "dropbox"))
        remote = "/".join(p for p in (dbx.norm(cfg.get("dropbox_path", "")), sub, rel.as_posix()) if p)
        return "Dropbox:" + dbx.upload(client, file, "/" + remote.lstrip("/"))
    if dest == "drive":
        g = GoogleClient(store, uid, settings)
        folder = cfg["drive_folder_id"]
        for part in ([sub] if sub else []) + list(rel.parts[:-1]):
            folder = g.folder(part, folder)
        g.upload(file, folder, rel.name)
        return f"Drive:{cfg.get('drive_folder', '')}/{sub + '/' if sub else ''}{rel.as_posix()}"
    raise ValueError(f"Destino desconocido: {dest}")


def move_to_history(store: Store, settings: Settings, uid: int, cfg: dict, video_id: str, item_id: str) -> None:
    g = GoogleClient(store, uid, settings)
    if cfg.get("pl_history"):
        g.add_to_playlist(cfg["pl_history"], video_id)
    g.remove_item(item_id)


class Worker:
    def __init__(self, store: Store, settings: Settings, bot: Bot):
        self.store, self.settings, self.bot = store, settings, bot
        self.wake = asyncio.Event()
        self.current: dict | None = None

    def kick(self) -> None:
        self.wake.set()

    async def run(self) -> None:
        while True:
            job = self.store.next_job()
            if not job:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=60)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.process(job)
            except Exception:  # never let one job kill the loop
                log.exception("job %s crashed", job["id"])
                self.store.finish_job(job["id"], False, "Error interno")

    async def notify(self, uid: int, text: str) -> None:
        chat = self.store.chat_id(uid)
        if chat:
            try:
                await self.bot.send_message(chat, text, disable_web_page_preview=True)
            except Exception:
                log.exception("cannot notify %s", uid)

    async def process(self, job) -> None:
        uid, vid = job["user_id"], job["video_id"]
        cfg = self.store.config(uid)
        kind = cfg.get("kind", "audio")
        self.current = {"user": uid, "video": vid, "title": job["title"]}
        tmp = Path(tempfile.mkdtemp(prefix="yt2mp3-", dir=self.settings.data_dir))
        try:
            res = await asyncio.to_thread(media.download, vid, kind, tmp, self.settings)
            meta, rel = await asyncio.to_thread(prepare, res, kind, cfg, self.settings)
            if meta.get("source") == "acoustid":
                res.title = f"{meta['artist']} - {meta['title']}"
            if cfg["dest"] == "telegram":
                location = await self.send_telegram(uid, res, kind, meta, rel.name)
            else:
                location = await asyncio.to_thread(deliver_sync, self.store, self.settings, uid, cfg, res.path, rel)
            self.store.add_history(uid, vid, kind, res.title, location)
            self.store.finish_job(job["id"], True, location=location, title=res.title)
            if job["playlist_item_id"]:
                try:
                    await asyncio.to_thread(move_to_history, self.store, self.settings, uid, cfg, vid,
                                            job["playlist_item_id"])
                except Exception as e:
                    await self.notify(uid, f"⚠️ Bajado, pero no he podido moverlo de playlist: {e}")
            if cfg["dest"] != "telegram":
                await self.notify(uid, f"✅ {res.title}\n📁 {location}")
        except Exception as e:
            log.warning("job %s failed: %s", job["id"], e)
            self.store.finish_job(job["id"], False, str(e))
            await self.notify(uid, f"❌ {job['title'] or media.video_url(vid)}\n{e}")
        finally:
            self.current = None
            shutil.rmtree(tmp, ignore_errors=True)

    async def send_telegram(self, uid: int, res: media.Result, kind: str, meta: dict, name: str) -> str:
        size = res.path.stat().st_size
        if size > self.settings.telegram_max_bytes:
            raise RuntimeError(f"Ocupa {size / 2**20:.0f} MB y Telegram solo deja enviar 50 MB. "
                               "Cambia el destino a Dropbox/Drive para archivos grandes.")
        chat = self.store.chat_id(uid)
        info = res.info
        with res.path.open("rb") as f:
            if kind == "audio":
                await self.bot.send_audio(chat, f, filename=name, title=meta.get("title") or res.title,
                                          performer=meta.get("artist"),
                                          duration=int(info.get("duration") or 0) or None,
                                          read_timeout=600, write_timeout=600)
            else:
                await self.bot.send_video(chat, f, filename=name, caption=res.title,
                                          supports_streaming=True, read_timeout=600, write_timeout=600)
        return "Telegram"
