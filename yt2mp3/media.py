"""yt-dlp wrapper: resolve links into videos and download them without re-encoding."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp

from .settings import Settings

YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
URL_RE = re.compile(r"https?://\S+")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


@dataclass
class Link:
    kind: str  # "video" or "playlist"
    id: str


@dataclass
class Entry:
    id: str
    title: str | None


@dataclass
class Result:
    path: Path
    title: str
    info: dict


class MediaError(Exception):
    pass


def find_links(text: str) -> list[Link]:
    """Extract YouTube video/playlist links from a message, in order, without duplicates."""
    out: list[Link] = []
    for raw in URL_RE.findall(text or ""):
        link = parse_link(raw.rstrip(").,>"))
        if link and link not in out:
            out.append(link)
    return out


def parse_link(url: str) -> Link | None:
    try:
        u = urlparse(url)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in YT_HOSTS):
        return None
    q = parse_qs(u.query)
    path = u.path.rstrip("/")
    if host.endswith("youtu.be"):
        vid = path.lstrip("/")
        return Link("video", vid) if ID_RE.match(vid) else None
    if path == "/playlist" and q.get("list"):
        return Link("playlist", q["list"][0])
    if path == "/watch" and q.get("v") and ID_RE.match(q["v"][0]):
        # A video opened from a playlist is still just that video.
        return Link("video", q["v"][0])
    m = re.match(r"^/(shorts|live|embed|v)/([A-Za-z0-9_-]{11})$", path)
    if m:
        return Link("video", m.group(2))
    return None


def video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _base_opts(settings: Settings) -> dict:
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "js_runtimes": {settings.js_runtime: {}},
        "retries": 5,
        "fragment_retries": 5,
        "windowsfilenames": True,  # safe names for Dropbox / Drive / any FS
    }
    if settings.cookies_file:
        opts["cookiefile"] = settings.cookies_file
    if settings.ffmpeg:
        opts["ffmpeg_location"] = settings.ffmpeg
    return opts


def expand(link: Link, settings: Settings) -> list[Entry]:
    """Turn a link into the list of videos it refers to."""
    if link.kind == "video":
        return [Entry(link.id, None)]
    opts = _base_opts(settings) | {"extract_flat": "in_playlist", "skip_download": True}
    url = f"https://www.youtube.com/playlist?list={link.id}"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise MediaError(friendly_error(str(e))) from e
    return [Entry(e["id"], e.get("title")) for e in info.get("entries") or [] if e and e.get("id")]


def download_opts(kind: str, outdir: Path, settings: Settings) -> dict:
    opts = _base_opts(settings) | {
        "outtmpl": str(outdir / "%(title).180B.%(ext)s"),
        "noplaylist": True,
    }
    if not settings.ffmpeg:
        # Without ffmpeg nothing can be merged or tagged: take one ready-made file.
        opts["format"] = "bestaudio[ext=m4a]/bestaudio/best" if kind == "audio" else "best"
        return opts
    pps: list[dict] = []
    if kind == "audio":
        opts["format"] = "bestaudio/best"
        # "best" keeps the original codec (opus/aac...) and only remuxes it: no quality loss.
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "best"})
    else:
        opts["format"] = "bv*+ba/b"
        opts["merge_output_format"] = "mp4/mkv"
    opts["writethumbnail"] = True
    pps += [
        {"key": "FFmpegMetadata", "add_metadata": True},
        {"key": "EmbedThumbnail", "already_have_thumbnail": False},
    ]
    opts["postprocessors"] = pps
    return opts


def download(video_id: str, kind: str, outdir: Path, settings: Settings) -> Result:
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        with yt_dlp.YoutubeDL(download_opts(kind, outdir, settings)) as ydl:
            info = ydl.extract_info(video_url(video_id), download=True)
    except yt_dlp.utils.DownloadError as e:
        raise MediaError(friendly_error(str(e))) from e
    path = _final_path(info, outdir)
    return Result(path=path, title=info.get("title") or video_id, info=info)


def _final_path(info: dict, outdir: Path) -> Path:
    for item in reversed(info.get("requested_downloads") or []):
        p = item.get("filepath")
        if p and Path(p).exists():
            return Path(p)
    files = [p for p in outdir.iterdir() if p.is_file() and p.suffix not in (".part", ".webp", ".jpg", ".png")]
    if not files:
        raise MediaError("La descarga terminó pero no encuentro el archivo.")
    return max(files, key=lambda p: p.stat().st_size)


def friendly_error(msg: str) -> str:
    low = msg.lower()
    if "confirm you" in low and "bot" in low:
        return "YouTube pide confirmar que no soy un bot (hacen falta cookies)."
    if "private video" in low:
        return "El vídeo es privado."
    if "members-only" in low or "join this channel" in low:
        return "El vídeo es solo para miembros del canal."
    if "sign in to confirm your age" in low or "age-restricted" in low:
        return "El vídeo tiene restricción de edad (hacen falta cookies)."
    if "video unavailable" in low or "not available" in low:
        return "El vídeo no está disponible."
    if "playlist does not exist" in low or "the playlist does not exist" in low:
        return "La playlist no existe o es privada."
    return msg.replace("ERROR: ", "").strip()[:300]
