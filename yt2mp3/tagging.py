"""Metadata: identify songs with AcoustID/MusicBrainz, tag files without re-encoding, name them by template."""
from __future__ import annotations

import base64
import json
import logging
import re
import string
import subprocess
from pathlib import Path

import requests

from .settings import Settings

log = logging.getLogger(__name__)

ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
COVER_URL = "https://coverartarchive.org/release/{}/front-500"
MIN_SCORE = 0.85

# name -> template. Path separators create subfolders.
PRESETS = {
    "artist_title": "{artista} - {titulo}",
    "artist_album": "{artista}/{album}/{pista:02} - {titulo}",
    "youtube": "{titulo_yt}",
}
FIELDS = {"artista", "titulo", "album", "año", "pista", "titulo_yt", "canal"}
TOPIC_RE = re.compile(r"\s+-\s+Topic$")
NOISE_RE = re.compile(r"\s*[\(\[](official|video|audio|lyric|lyrics|hd|hq|4k|visualizer|videoclip)[^\)\]]*[\)\]]",
                      re.I)


def validate_template(tpl: str) -> str | None:
    """Return an error message, or None if the template is usable."""
    try:
        names = {f for _, f, _, _ in string.Formatter().parse(tpl) if f is not None}
    except ValueError:
        return "Llaves mal cerradas."
    unknown = names - FIELDS
    if unknown:
        return "Campos desconocidos: " + ", ".join(sorted(unknown))
    if not names:
        return "Tiene que llevar al menos un campo, p. ej. {titulo}."
    return None


def youtube_meta(info: dict) -> dict:
    """Best-effort metadata from what YouTube gives us."""
    title = info.get("title") or info.get("id") or "?"
    channel = TOPIC_RE.sub("", info.get("channel") or info.get("uploader") or "")
    artist = info.get("artist") or (info.get("artists") or [None])[0]
    track = info.get("track")
    if not (artist and track) and " - " in title:
        a, _, t = title.partition(" - ")
        artist, track = artist or a.strip(), track or t.strip()
    year = info.get("release_year") or (info.get("upload_date") or "")[:4] or None
    return {
        "artist": artist or channel or None,
        "title": NOISE_RE.sub("", track or title).strip() or title,
        "album": info.get("album"),
        "year": str(year) if year else None,
        "track": None,
        "cover_url": None,
        "yt_title": title,
        "channel": channel,
        "source": "youtube",
    }


def fingerprint(path: Path, fpcalc: str) -> tuple[int, str] | None:
    try:
        out = subprocess.run([fpcalc, "-json", str(path)], capture_output=True, text=True, timeout=120)
        d = json.loads(out.stdout)
        return int(d["duration"]), d["fingerprint"]
    except Exception as e:
        log.info("fpcalc failed: %s", e)
        return None


def _pick_release(recording: dict) -> tuple[dict | None, dict | None]:
    """Prefer an original studio album, earliest first; then anything else."""
    best, best_key = None, None
    for rg in recording.get("releasegroups") or []:
        secondary = rg.get("secondarytypes") or []
        rank = 0 if rg.get("type") == "Album" and not secondary else 1 if not secondary else 2
        for rel in rg.get("releases") or []:
            date = rel.get("date") or {}
            key = (rank, date.get("year", 9999), date.get("month", 12), date.get("day", 31))
            if best_key is None or key < best_key:
                best, best_key = (rg, rel), key
    return best if best else (None, None)


def parse_lookup(data: dict) -> dict | None:
    results = sorted(data.get("results") or [], key=lambda r: r.get("score", 0), reverse=True)
    for res in results:
        if res.get("score", 0) < MIN_SCORE:
            return None
        for rec in res.get("recordings") or []:
            if not rec.get("title") or not rec.get("artists"):
                continue
            artist = "".join(a["name"] + a.get("joinphrase", "") for a in rec["artists"]).strip()
            rg, rel = _pick_release(rec)
            track = None
            if rel:
                for medium in rel.get("mediums") or []:
                    for t in medium.get("tracks") or []:
                        if t.get("position"):
                            track = t["position"]
                            break
            year = (rel or {}).get("date", {}).get("year")
            return {
                "artist": artist,
                "title": rec["title"],
                "album": (rel or {}).get("title") or (rg or {}).get("title"),
                "year": str(year) if year else None,
                "track": track,
                "cover_url": COVER_URL.format(rel["id"]) if rel and rel.get("id") else None,
                "mbid": rec.get("id"),
                "source": "acoustid",
            }
    return None


def identify(path: Path, settings: Settings) -> dict | None:
    if not (settings.acoustid_key and settings.fpcalc):
        return None
    fp = fingerprint(path, settings.fpcalc)
    if not fp:
        return None
    try:
        r = requests.post(ACOUSTID_URL, data={
            "client": settings.acoustid_key, "duration": fp[0], "fingerprint": fp[1],
            "meta": "recordings releasegroups releases tracks", "format": "json",
        }, timeout=30)
        data = r.json()
    except Exception as e:
        log.info("acoustid lookup failed: %s", e)
        return None
    if data.get("status") != "ok":
        log.info("acoustid error: %s", data.get("error"))
        return None
    return parse_lookup(data)


def resolve(path: Path, info: dict, settings: Settings) -> dict:
    meta = youtube_meta(info)
    found = identify(path, settings)
    if found:
        meta.update({k: v for k, v in found.items() if v})
    return meta


def _clean(value: object) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(value)).strip(" .")
    return s[:150] or "_"


def render(template: str, meta: dict, ext: str) -> Path:
    """Relative path for a file. Falls back to 'artist - title' if the template needs missing data."""
    values = {
        "artista": meta.get("artist"), "titulo": meta.get("title"), "album": meta.get("album"),
        "año": meta.get("year"), "pista": meta.get("track"), "titulo_yt": meta.get("yt_title"),
        "canal": meta.get("channel"),
    }
    needed = {f for _, f, _, _ in string.Formatter().parse(template) if f}
    if any(values.get(f) in (None, "") for f in needed):
        template = "{artista} - {titulo}" if values["artista"] and values["titulo"] else "{titulo_yt}"
        needed = {f for _, f, _, _ in string.Formatter().parse(template) if f}
    safe = {k: (v if k == "pista" and isinstance(v, int) else _clean(v)) for k, v in values.items()
            if k in needed and v not in (None, "")}
    if "titulo_yt" in needed and "titulo_yt" not in safe:
        safe["titulo_yt"] = _clean(meta.get("title") or "audio")
    parts = [p for p in template.format(**safe).split("/") if p.strip(" .")]
    parts = [_clean(p) for p in parts] or ["audio"]
    return Path(*parts[:-1], parts[-1] + ext)


# --- tag writing (mutagen; audio is never re-encoded) -----------------------
def _cover(meta: dict) -> bytes | None:
    if not meta.get("cover_url"):
        return None
    try:
        r = requests.get(meta["cover_url"], timeout=30)
        return r.content if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") else None
    except Exception:
        return None


def write_tags(path: Path, meta: dict) -> bool:
    try:
        import mutagen
        f = mutagen.File(path)
    except Exception:
        return False
    if f is None:
        return False
    cover = _cover(meta)
    ext = path.suffix.lower()
    try:
        if ext in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4Cover
            tags = f.tags if f.tags is not None else (f.add_tags() or f.tags)
            for junk in ("desc", "ldes", "\xa9cmt", "\xa9too"):
                tags.pop(junk, None)
            for key, val in (("\xa9ART", meta.get("artist")), ("\xa9nam", meta.get("title")),
                             ("\xa9alb", meta.get("album")), ("\xa9day", meta.get("year"))):
                if val:
                    tags[key] = [val]
            if meta.get("track"):
                tags["trkn"] = [(int(meta["track"]), 0)]
            if cover:
                tags["covr"] = [MP4Cover(cover, MP4Cover.FORMAT_PNG if cover[:4] == b"\x89PNG"
                                         else MP4Cover.FORMAT_JPEG)]
        elif ext in (".opus", ".ogg", ".flac"):
            for junk in ("synopsis", "description", "comment", "encoder"):
                f.pop(junk, None)
            for key, val in (("artist", meta.get("artist")), ("title", meta.get("title")),
                             ("album", meta.get("album")), ("date", meta.get("year")),
                             ("tracknumber", meta.get("track"))):
                if val:
                    f[key] = [str(val)]
            if meta.get("mbid"):
                f["musicbrainz_trackid"] = [meta["mbid"]]
            if cover:
                from mutagen.flac import Picture
                pic = Picture()
                pic.type, pic.mime, pic.data = 3, "image/jpeg", cover
                if ext == ".flac":
                    f.clear_pictures()
                    f.add_picture(pic)
                else:
                    f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
        elif ext == ".mp3":
            from mutagen.easyid3 import EasyID3
            e = EasyID3(path) if f.tags else None
            if e is None:
                f.add_tags()
                f.save()
                e = EasyID3(path)
            for key, val in (("artist", meta.get("artist")), ("title", meta.get("title")),
                             ("album", meta.get("album")), ("date", meta.get("year")),
                             ("tracknumber", meta.get("track"))):
                if val:
                    e[key] = str(val)
            e.save()
            return True
        else:
            return False  # e.g. .webm: no reliable tag support
        f.save()
        return True
    except Exception as e:
        log.info("tagging %s failed: %s", path.name, e)
        return False
