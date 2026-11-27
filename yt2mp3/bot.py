"""Telegram bot: setup wizard, commands, link handling and the playlist watcher."""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

from . import dbx, google, media, tagging
from .settings import Settings
from .store import Store
from .worker import Worker, move_to_history

log = logging.getLogger(__name__)

INTERVALS = {"15": "15 min", "60": "1 hora", "360": "6 horas", "1440": "1 día"}
DEST_NAMES = {"telegram": "este chat", "dropbox": "Dropbox", "drive": "Google Drive", "local": "carpeta local"}
HELP = (
    "Mándame enlaces de YouTube (vídeos o playlists) y los bajo.\n\n"
    "/estado — config, cola y lo último bajado\n"
    "/config — cambiar la configuración\n"
    "/revisar — mirar ya la playlist de entrada\n"
    "/cancelar — vaciar la cola\n"
    "/pausa · /reanudar — parar o seguir\n"
    "/desconectar — olvidar las cuentas conectadas"
)


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[Btn(text, callback_data=data) for text, data in row] for row in rows])


def describe(cfg: dict) -> str:
    dest = cfg.get("dest")
    where = DEST_NAMES.get(dest, "?")
    if dest == "local":
        where += f" ({cfg.get('local_path')})"
    elif dest == "dropbox":
        where += f" ({cfg.get('dropbox_path') or '/'})"
    elif dest == "drive":
        where += f" (carpeta {cfg.get('drive_folder')})"
    lines = [
        f"📁 Destino: {where}",
        f"🎞 Qué bajo: {'vídeo' if cfg.get('kind') == 'video' else 'audio'} (calidad original, sin recomprimir)",
        f"🏷 Nombre: {cfg.get('naming') or tagging.PRESETS['youtube']}",
        f"🗓 Subcarpeta por año: {'sí' if cfg.get('year') else 'no'}",
    ]
    if cfg.get("pl_inbox"):
        hist = cfg.get("pl_history_name") or "ninguna (solo la quito de entrada)"
        lines.append(f"📥 Playlist de entrada: {cfg.get('pl_inbox_name')}, cada {INTERVALS.get(str(cfg.get('interval')), '?')}")
        lines.append(f"📚 Playlist de historial: {hist}")
    else:
        lines.append("📥 Playlist de entrada: no, solo enlaces por chat")
    return "\n".join(lines)


class YtBot:
    def __init__(self, settings: Settings, store: Store):
        self.s = settings
        self.store = store
        self.app = (Application.builder().token(settings.telegram_token)
                    .post_init(self._post_init).build())
        self.worker = Worker(store, settings, self.app.bot)
        self.last_check: dict[int, float] = {}
        self.last_watch_error: dict[int, str] = {}
        self.restart_pending = False
        a = self.app
        a.add_handler(CommandHandler("start", self.cmd_start))
        a.add_handler(CommandHandler(["config", "configurar"], self.cmd_config))
        a.add_handler(CommandHandler(["estado", "status"], self.cmd_status))
        a.add_handler(CommandHandler(["cancelar", "cancel"], self.cmd_cancel))
        a.add_handler(CommandHandler(["pausa", "pause"], self.cmd_pause))
        a.add_handler(CommandHandler(["reanudar", "resume"], self.cmd_resume))
        a.add_handler(CommandHandler(["revisar", "check"], self.cmd_check))
        a.add_handler(CommandHandler("desconectar", self.cmd_disconnect))
        a.add_handler(CommandHandler(["ayuda", "help"], self.cmd_help))
        a.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^w:"))
        a.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))

    async def _post_init(self, app: Application) -> None:
        await app.bot.set_my_commands([
            ("estado", "Config, cola y lo último bajado"), ("config", "Cambiar la configuración"),
            ("revisar", "Mirar ya la playlist de entrada"), ("cancelar", "Vaciar la cola"),
            ("pausa", "Parar"), ("reanudar", "Seguir"), ("desconectar", "Olvidar cuentas"),
            ("ayuda", "Ayuda"),
        ])
        app.create_task(self.worker.run())
        app.job_queue.run_repeating(self.watch_playlists, interval=300, first=20)
        if self.s.auto_update:
            app.job_queue.run_repeating(self.self_update, interval=24 * 3600, first=600)
            app.job_queue.run_repeating(self.maybe_restart, interval=60, first=60)

    def run(self) -> None:
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)

    # access ---------------------------------------------------------------
    async def _gate(self, update: Update) -> int | None:
        user = update.effective_user
        if not user or not self.s.is_allowed(user.id):
            if update.effective_message:
                await update.effective_message.reply_text(
                    f"No estás autorizado. Tu ID de Telegram es {user.id if user else '?'}.")
            return None
        self.store.ensure_user(user.id, update.effective_chat.id, user.full_name)
        return user.id

    # commands -------------------------------------------------------------
    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        if self.store.is_active(uid):
            await update.message.reply_text("Ya estás configurado.\n\n" + describe(self.store.config(uid)) + "\n\n" + HELP)
            return
        await update.message.reply_text("👋 Hola. Antes de empezar, vamos a configurarlo.")
        await self.wiz_start(update, ctx)

    async def cmd_config(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._gate(update) is not None:
            await self.wiz_start(update, ctx)

    async def cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._gate(update) is not None:
            await update.message.reply_text(HELP)

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        if not self.store.config(uid).get("dest"):
            await update.message.reply_text("Aún no está configurado: /start")
            return
        parts = [("▶️ Activo" if self.store.is_active(uid) else "⏸ En pausa"), describe(self.store.config(uid))]
        cur = self.worker.current
        if cur and cur["user"] == uid:
            parts.append(f"⬇️ Bajando: {cur['title'] or cur['video']}")
        pend = self.store.pending(uid)
        parts.append(f"⏳ En cola: {len(pend)}")
        recent = self.store.recent(uid, 5)
        if recent:
            parts.append("Últimos:\n" + "\n".join(
                f"{'✅' if r['status'] == 'done' else '❌'} {r['title'] or r['video_id']}" for r in recent))
        if not self.s.ffmpeg:
            parts.append("⚠️ Sin ffmpeg en el servidor: sin portada ni tags, y el vídeo sale en baja calidad.")
        await update.message.reply_text("\n\n".join(parts), disable_web_page_preview=True)

    async def cmd_cancel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is not None:
            n = self.store.cancel_pending(uid)
            await update.message.reply_text(f"🗑 Quitados {n} de la cola (lo que se está bajando ahora termina).")

    async def cmd_pause(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is not None:
            self.store.set_active(uid, False)
            await update.message.reply_text("⏸ En pausa. /reanudar para seguir.")

    async def cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        if not self.store.config(uid).get("dest"):
            await update.message.reply_text("Aún no está configurado: /start")
            return
        self.store.set_active(uid, True)
        self.worker.kick()
        await update.message.reply_text("▶️ Activo.")

    async def cmd_check(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        if not self.store.config(uid).get("pl_inbox"):
            await update.message.reply_text("No tienes playlist de entrada configurada (/config).")
            return
        n = await self.check_user(uid, report_errors=True)
        await update.message.reply_text(f"🔎 Revisada: {n} nuevos en cola." if n is not None else "No he podido revisarla.")

    async def cmd_disconnect(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        self.store.del_cred(uid, "google")
        self.store.del_cred(uid, "dropbox")
        cfg = self.store.config(uid)
        if cfg.get("dest") in ("drive", "dropbox") or cfg.get("pl_inbox"):
            self.store.set_active(uid, False)
            await update.message.reply_text("🔌 Cuentas olvidadas. Tu config las usaba, así que está en pausa: /config.")
        else:
            await update.message.reply_text("🔌 Cuentas olvidadas.")

    # links ----------------------------------------------------------------
    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = await self._gate(update)
        if uid is None:
            return
        if ctx.user_data.get("await"):
            await self.wiz_text(update, ctx)
            return
        links = media.find_links(update.message.text)
        if not links:
            await update.message.reply_text("Mándame un enlace de YouTube (vídeo o playlist). /ayuda")
            return
        if not self.store.is_active(uid):
            msg = "Está en pausa: /reanudar." if self.store.config(uid).get("dest") else "Primero configúralo: /start"
            await update.message.reply_text(msg)
            return
        kind = self.store.config(uid).get("kind", "audio")
        queued = skipped = 0
        errors = []
        for link in links:
            try:
                entries = await asyncio.to_thread(media.expand, link, self.s)
            except media.MediaError as e:
                errors.append(str(e))
                continue
            for e in entries:
                if link.kind == "playlist" and self.store.has_history(uid, e.id, kind):
                    skipped += 1
                elif self.store.enqueue(uid, e.id, e.title):
                    queued += 1
                else:
                    skipped += 1
        self.worker.kick()
        parts = []
        if queued:
            parts.append(f"⏳ En cola: {queued}")
        if skipped:
            parts.append(f"⏭ Ya los tenías o ya estaban en cola: {skipped}")
        parts += [f"❌ {e}" for e in errors]
        await update.message.reply_text("\n".join(parts) or "Nada que bajar.")

    # playlist watcher -----------------------------------------------------
    async def watch_playlists(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        now = time.time()
        for uid in self.store.active_users():
            cfg = self.store.config(uid)
            if not cfg.get("pl_inbox"):
                continue
            if now - self.last_check.get(uid, 0) < int(cfg.get("interval", 60)) * 60:
                continue
            await self.check_user(uid)

    async def check_user(self, uid: int, report_errors: bool = False) -> int | None:
        self.last_check[uid] = time.time()
        cfg = self.store.config(uid)
        kind = cfg.get("kind", "audio")
        try:
            g = google.GoogleClient(self.store, uid, self.s)
            items = await asyncio.to_thread(g.playlist_items, cfg["pl_inbox"])
        except Exception as e:
            err = str(e)
            # Tell the user once per distinct error, not every few minutes.
            if report_errors or self.last_watch_error.get(uid) != err:
                self.last_watch_error[uid] = err
                await self.worker.notify(uid, f"⚠️ No puedo leer la playlist de entrada: {err}")
            return None
        self.last_watch_error.pop(uid, None)
        n = 0
        for item_id, vid, title in items:
            if self.store.has_history(uid, vid, kind):
                # Already downloaded (e.g. moving it failed last time): just move it now.
                try:
                    await asyncio.to_thread(move_to_history, self.store, self.s, uid, cfg, vid, item_id)
                except Exception:
                    log.exception("move retry failed")
            elif self.store.enqueue(uid, vid, title, source="playlist", playlist_item_id=item_id):
                n += 1
        if n:
            self.worker.kick()
        return n

    # self-update ----------------------------------------------------------
    async def self_update(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        cmd = [sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp[default]", "yt-dlp-ejs"]
        before = _ytdlp_version()
        proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=600)
        after = _ytdlp_version()
        if proc.returncode != 0:
            for admin in self.s.admin_ids:
                await self.worker.notify(admin, f"⚠️ No he podido actualizar yt-dlp:\n{proc.stderr[-500:]}")
        elif after != before:
            log.info("yt-dlp %s -> %s, restarting when idle", before, after)
            self.restart_pending = True

    async def maybe_restart(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.restart_pending and self.worker.current is None:
            log.info("restarting to load the new yt-dlp")
            os.execv(sys.executable, [sys.executable, "-m", "yt2mp3"])

    # setup wizard -----------------------------------------------------------
    # The draft lives in user_data and is only saved when the user activates it.
    async def _say(self, update: Update, text: str, markup=None) -> None:
        q = update.callback_query
        if q:
            try:
                await q.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)
                return
            except Exception:
                pass
        await update.effective_chat.send_message(text, reply_markup=markup, disable_web_page_preview=True)

    async def wiz_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        task = ctx.user_data.get("google_task")
        if task:
            task.cancel()
        ctx.user_data.clear()
        ctx.user_data["draft"] = {}
        uid = update.effective_user.id
        rows = [[("💬 Este chat", "w:dest:telegram")], [("📦 Dropbox", "w:dest:dropbox")],
                [("🟢 Google Drive", "w:dest:drive")]]
        if self.s.is_admin(uid):
            rows.append([("🖥 Carpeta local (admin)", "w:dest:local")])
        await self._say(update, "1/5 · ¿Dónde dejo lo que baje?\n\n(En el chat, Telegram limita los archivos a 50 MB.)",
                        kb(*rows))

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        await q.answer()
        uid = await self._gate(update)
        if uid is None:
            return
        if "draft" not in ctx.user_data:
            await self._say(update, "Esa configuración ha caducado. Empieza otra vez con /config.")
            return
        _, step, value = q.data.split(":", 2)
        d = ctx.user_data["draft"]
        if step == "dest":
            d["dest"] = value
            await self.wiz_dest(update, ctx, value)
        elif step == "dbx":
            if value == "reuse":
                await self.ask_dropbox_path(update, ctx)
            else:
                await self.start_dropbox(update, ctx)
        elif step == "dbxpath":
            await self.set_dropbox_path(update, ctx, "/yt2mp3")
        elif step == "local":
            await self.set_local_path(update, ctx, value == "default" and self.default_local() or value)
        elif step == "drivefolder":
            await self.set_drive_folder(update, ctx, "yt2mp3")
        elif step == "kind":
            d["kind"] = value
            await self.ask_naming(update, ctx)
        elif step == "name":
            if value == "custom":
                ctx.user_data["await"] = "naming"
                await self._say(update, "Escribe la plantilla. Campos: {artista} {titulo} {album} {año} {pista} "
                                "{titulo_yt} {canal}. Con / creas subcarpetas. Ej:\n{artista}/{año} - {titulo}")
            else:
                await self.set_naming(update, ctx, tagging.PRESETS[value])
        elif step == "year":
            d["year"] = value == "1"
            await self.wiz_playlist(update, ctx)
        elif step == "pl":
            if value == "no":
                for k in ("pl_inbox", "pl_inbox_name", "pl_history", "pl_history_name", "interval"):
                    d.pop(k, None)
                await self.wiz_summary(update, ctx)
            else:
                await self.need_google(update, ctx, google.SCOPE_YOUTUBE, self.ask_inbox)
        elif step == "plin":
            pid, name = ctx.user_data["playlists"][int(value)]
            d["pl_inbox"], d["pl_inbox_name"] = pid, name
            await self.ask_history(update, ctx)
        elif step == "plhist":
            if value == "none":
                d["pl_history"] = d["pl_history_name"] = None
            else:
                d["pl_history"], d["pl_history_name"] = ctx.user_data["playlists"][int(value)]
            await self._say(update, "¿Cada cuánto miro la playlist de entrada?",
                            kb([(v, f"w:int:{k}") for k, v in INTERVALS.items()]))
        elif step == "int":
            d["interval"] = int(value)
            await self.wiz_summary(update, ctx)
        elif step == "done":
            if value == "ok":
                await self.wiz_activate(update, ctx)
            else:
                await self.wiz_start(update, ctx)

    async def wiz_dest(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, dest: str) -> None:
        uid = update.effective_user.id
        if dest == "telegram":
            await self.ask_kind(update, ctx)
        elif dest == "local":
            if not self.s.is_admin(uid):
                await self._say(update, "La carpeta local es solo para el administrador.")
                return
            ctx.user_data["await"] = "local_path"
            default = self.default_local()
            await self._say(update, f"Escríbeme la ruta de la carpeta, o usa la de por defecto:\n{default}",
                            kb([("Usar la de por defecto", "w:local:default")]))
        elif dest == "dropbox":
            if self.store.cred(uid, "dropbox"):
                await self._say(update, "Ya tienes Dropbox conectado.",
                                kb([("Usar esa cuenta", "w:dbx:reuse"), ("Conectar otra", "w:dbx:new")]))
            else:
                await self.start_dropbox(update, ctx)
        elif dest == "drive":
            await self.need_google(update, ctx, google.SCOPE_DRIVE, self.ask_drive_folder)

    def default_local(self) -> str:
        return str(self.s.local_root or (self.s.data_dir / "descargas"))

    async def ask_kind(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._say(update, "2/5 · ¿Qué bajo? Siempre en la mejor calidad, sin recomprimir.",
                        kb([("🎵 Solo audio", "w:kind:audio"), ("🎬 Vídeo", "w:kind:video")]))

    async def ask_naming(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        audio = ctx.user_data["draft"].get("kind") == "audio"
        note = ""
        if audio:
            note = ("\n\nEn audio identifico cada canción por su huella (AcoustID/MusicBrainz) para sacar artista, "
                    "álbum, año, pista y portada; si no la encuentro, uso los datos de YouTube.")
            if not (self.s.acoustid_key and self.s.fpcalc):
                note += "\n⚠️ Ahora mismo no está disponible en el servidor (falta fpcalc o la clave)."
        rows = [[("Artista - Título", "w:name:artist_title")],
                [("Artista/Álbum/01 - Título", "w:name:artist_album")],
                [("Título original de YouTube", "w:name:youtube")],
                [("✏️ Escribir la mía", "w:name:custom")]]
        await self._say(update, "3/5 · ¿Cómo nombro los archivos?" + note, kb(*rows))

    async def set_naming(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, tpl: str) -> None:
        err = tagging.validate_template(tpl)
        if err:
            await self._say(update, f"❌ {err} Prueba otra vez:")
            return
        ctx.user_data.pop("await", None)
        ctx.user_data["draft"]["naming"] = tpl
        await self._say(update, "4/5 · ¿Lo meto en una subcarpeta por año (p. ej. 2026/)?",
                        kb([("Sí", "w:year:1"), ("No", "w:year:0")]))

    # local
    async def set_local_path(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, raw: str) -> None:
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            path = Path(self.default_local()) / path
        path = path.resolve()
        if self.s.local_root and not path.is_relative_to(self.s.local_root):
            await self._say(update, f"Tiene que estar dentro de {self.s.local_root}. Prueba otra:")
            return
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".yt2mp3-probe"
            probe.write_text("ok")
            probe.unlink()
        except OSError as e:
            await self._say(update, f"No puedo escribir ahí ({e.strerror}). Prueba otra ruta:")
            return
        ctx.user_data.pop("await", None)
        ctx.user_data["draft"]["local_path"] = str(path)
        await self.ask_kind(update, ctx)

    # dropbox
    async def start_dropbox(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            flow = dbx.start_flow(self.s)
        except dbx.DropboxError as e:
            await self._say(update, f"❌ {e}")
            return
        ctx.user_data["dbx_flow"] = flow
        ctx.user_data["await"] = "dropbox_code"
        await self._say(update, "Abre este enlace, pulsa «Permitir» y pégame aquí el código que te dé:\n\n"
                        + flow.start())

    async def ask_dropbox_path(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.user_data["await"] = "dropbox_path"
        await self._say(update, "¿En qué carpeta de Dropbox? Escríbela (p. ej. /Música/youtube) o usa /yt2mp3.",
                        kb([("Usar /yt2mp3", "w:dbxpath:default")]))

    async def set_dropbox_path(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, raw: str) -> None:
        ctx.user_data.pop("await", None)
        ctx.user_data["draft"]["dropbox_path"] = dbx.norm(raw) or "/"
        await self.ask_kind(update, ctx)

    # google (drive + youtube share one connection)
    async def need_google(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, scope: str, then) -> None:
        uid = update.effective_user.id
        cred = self.store.cred(uid, "google")
        if google.has_scopes(cred, scope):
            await then(update, ctx)
            return
        scopes = set((cred or {}).get("scope", "").split()) & {google.SCOPE_DRIVE, google.SCOPE_YOUTUBE}
        scopes.add(scope)
        try:
            dc = await asyncio.to_thread(google.start_device_flow, self.s, scopes)
        except Exception as e:
            await self._say(update, f"❌ {e}")
            return
        await self._say(update, f"Conecta tu cuenta de Google:\n\n1. Abre {dc.verification_url}\n"
                        f"2. Escribe el código: {dc.user_code}\n3. Acepta los permisos.\n\n"
                        "Te aviso aquí en cuanto esté (tienes unos minutos).")
        old = ctx.user_data.get("google_task")
        if old:
            old.cancel()
        ctx.user_data["google_task"] = asyncio.create_task(self._poll_google(update, ctx, dc, then))

    async def _poll_google(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, dc, then) -> None:
        uid = update.effective_user.id
        chat = update.effective_chat
        try:
            while time.time() < dc.expires_at:
                await asyncio.sleep(dc.interval)
                cred = await asyncio.to_thread(google.poll_device_flow, self.s, dc)
                if cred:
                    old = self.store.cred(uid, "google") or {}
                    if not cred.get("refresh_token"):
                        cred["refresh_token"] = old.get("refresh_token")
                    self.store.set_cred(uid, "google", cred)
                    await chat.send_message("✅ Google conectado.")
                    # Continue the wizard in a fresh message (no callback to edit).
                    shim = SimpleNamespace(callback_query=None, effective_user=update.effective_user,
                                           effective_chat=chat, message=None)
                    await then(shim, ctx)
                    return
            await chat.send_message("⌛ El código de Google ha caducado. Vuelve a empezar con /config.")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await chat.send_message(f"❌ {e}\nVuelve a empezar con /config.")

    async def ask_drive_folder(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.user_data["await"] = "drive_folder"
        await self._say(update, "¿Cómo se llama la carpeta de Drive donde lo dejo? Escríbelo o usa «yt2mp3».",
                        kb([("Usar yt2mp3", "w:drivefolder:default")]))

    async def set_drive_folder(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, name: str) -> None:
        name = name.strip().strip("/") or "yt2mp3"
        try:
            g = google.GoogleClient(self.store, update.effective_user.id, self.s)
            fid = await asyncio.to_thread(g.folder, name)
        except Exception as e:
            await self._say(update, f"❌ No he podido crear la carpeta: {e}")
            return
        ctx.user_data.pop("await", None)
        ctx.user_data["draft"].update(drive_folder=name, drive_folder_id=fid)
        await self.ask_kind(update, ctx)

    # playlists
    async def wiz_playlist(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._say(update, "5/5 · ¿Vigilo también una playlist tuya de YouTube?\n\n"
                        "Añades vídeos a una playlist de «entrada», yo los bajo y los paso a otra de «historial».\n"
                        "(«Ver más tarde» no vale: YouTube no deja leerla.)",
                        kb([("Sí, conectar YouTube", "w:pl:yes")], [("No, solo enlaces por chat", "w:pl:no")]))

    async def _load_playlists(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> list | None:
        try:
            g = google.GoogleClient(self.store, update.effective_user.id, self.s)
            pls = await asyncio.to_thread(g.playlists)
        except Exception as e:
            await self._say(update, f"❌ No puedo leer tus playlists: {e}")
            return None
        ctx.user_data["playlists"] = pls[:60]
        if not pls:
            await self._say(update, "No tienes playlists. Crea dos en YouTube (p. ej. «bajar» y «bajado») y vuelve "
                            "a /config.", kb([("Seguir sin playlist", "w:pl:no")]))
            return None
        return ctx.user_data["playlists"]

    async def ask_inbox(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        pls = await self._load_playlists(update, ctx)
        if pls is None:
            return
        rows = [[(name[:40], f"w:plin:{i}")] for i, (_, name) in enumerate(pls)]
        await self._say(update, "¿Cuál es la playlist de ENTRADA (lo que añadas ahí, lo bajo)?", kb(*rows))

    async def ask_history(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        inbox = ctx.user_data["draft"]["pl_inbox"]
        rows = [[(name[:40], f"w:plhist:{i}")] for i, (pid, name) in enumerate(ctx.user_data["playlists"])
                if pid != inbox]
        rows.append([("Ninguna: solo quitarlo de entrada", "w:plhist:none")])
        await self._say(update, "¿Y la de HISTORIAL (a dónde lo paso cuando está bajado)?", kb(*rows))

    # finish
    async def wiz_summary(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._say(update, "Así queda:\n\n" + describe(ctx.user_data["draft"]),
                        kb([("✅ Activar", "w:done:ok"), ("🔄 Empezar de nuevo", "w:done:again")]))

    async def wiz_activate(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        uid = update.effective_user.id
        self.store.set_config(uid, ctx.user_data["draft"])
        self.store.set_active(uid, True)
        self.last_check.pop(uid, None)
        ctx.user_data.clear()
        await self._say(update, "✅ Activado. Mándame enlaces cuando quieras.\n\n" + HELP)
        if self.store.config(uid).get("pl_inbox"):
            await self.check_user(uid, report_errors=True)
        self.worker.kick()

    async def wiz_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        what = ctx.user_data["await"]
        text = update.message.text.strip()
        if what == "local_path":
            await self.set_local_path(update, ctx, text)
        elif what == "dropbox_code":
            try:
                cred = await asyncio.to_thread(dbx.finish_flow, ctx.user_data["dbx_flow"], text)
                self.store.set_cred(update.effective_user.id, "dropbox", cred)
            except dbx.DropboxError as e:
                await update.message.reply_text(f"❌ {e}\nPégalo otra vez o empieza de nuevo con /config.")
                return
            await update.message.reply_text("✅ Dropbox conectado.")
            await self.ask_dropbox_path(update, ctx)
        elif what == "dropbox_path":
            await self.set_dropbox_path(update, ctx, text)
        elif what == "drive_folder":
            await self.set_drive_folder(update, ctx, text)
        elif what == "naming":
            await self.set_naming(update, ctx, text)


def _ytdlp_version() -> str:
    try:
        from importlib.metadata import version
        return version("yt-dlp")
    except Exception:
        return "?"
