import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt2mp3 import media, worker
from yt2mp3.settings import Settings
from yt2mp3.store import Store


def make_settings(tmp_path, **kw):
    base = dict(telegram_token="x", admin_ids={1}, allowed_ids={2}, data_dir=tmp_path, local_root=None,
                dropbox_app_key="", google_client_id="", google_client_secret="", ffmpeg=None,
                cookies_file=None, js_runtime="node")
    base.update(kw)
    return Settings(**base)


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/watch?v=jNQXAC9IVRw", ("video", "jNQXAC9IVRw")),
    ("https://youtu.be/jNQXAC9IVRw?si=abc", ("video", "jNQXAC9IVRw")),
    ("https://m.youtube.com/watch?v=jNQXAC9IVRw&list=PLx", ("video", "jNQXAC9IVRw")),
    ("https://music.youtube.com/watch?v=jNQXAC9IVRw", ("video", "jNQXAC9IVRw")),
    ("https://www.youtube.com/shorts/jNQXAC9IVRw", ("video", "jNQXAC9IVRw")),
    ("https://youtube.com/playlist?list=PL123abc", ("playlist", "PL123abc")),
    ("https://example.com/watch?v=jNQXAC9IVRw", None),
    ("https://www.youtube.com/@channel", None),
])
def test_parse_link(url, expected):
    link = media.parse_link(url)
    assert (link.kind, link.id) == expected if expected else link is None


def test_find_links_dedup_and_text():
    text = "mira esto https://youtu.be/jNQXAC9IVRw y https://www.youtube.com/watch?v=jNQXAC9IVRw."
    assert media.find_links(text) == [media.Link("video", "jNQXAC9IVRw")]


def test_download_opts_never_reencode(tmp_path):
    s = make_settings(tmp_path, ffmpeg="/usr/bin/ffmpeg")
    audio = media.download_opts("audio", tmp_path, s)
    extract = [p for p in audio["postprocessors"] if p["key"] == "FFmpegExtractAudio"][0]
    assert extract["preferredcodec"] == "best" and "preferredquality" not in extract
    assert media.download_opts("video", tmp_path, s)["format"] == "bv*+ba/b"
    assert "postprocessors" not in media.download_opts("audio", tmp_path, make_settings(tmp_path))


def test_friendly_error():
    assert "bot" in media.friendly_error("ERROR: Sign in to confirm you're not a bot")
    assert media.friendly_error("ERROR: [youtube] x: Private video") == "El vídeo es privado."


def test_store_config_creds_jobs(tmp_path):
    st = Store(tmp_path)
    st.ensure_user(1, 100, "Yo")
    st.update_config(1, dest="local", kind="audio")
    assert st.config(1)["dest"] == "local"
    st.set_cred(1, "google", {"refresh_token": "secret"})
    assert st.cred(1, "google") == {"refresh_token": "secret"}
    raw = st._one("SELECT blob FROM creds")["blob"]
    assert b"secret" not in raw  # encrypted at rest
    assert st.enqueue(1, "vid", "t") and st.enqueue(1, "vid", "t") is None
    job = st.next_job()
    assert job["video_id"] == "vid" and st.next_job() is None
    st.finish_job(job["id"], True, location="x")
    st.add_history(1, "vid", "audio", "t", "x")
    assert st.has_history(1, "vid", "audio") and not st.has_history(1, "vid", "video")
    # running jobs are re-queued after a restart
    st.enqueue(1, "v2", None); st.next_job()
    assert Store(tmp_path).next_job()["video_id"] == "v2"


def test_deliver_local_with_year(tmp_path):
    s = make_settings(tmp_path)
    st = Store(tmp_path / "db")
    f = tmp_path / "song.opus"; f.write_text("x")
    cfg = {"dest": "local", "local_path": str(tmp_path / "out"), "year": True}
    loc = worker.deliver_sync(st, s, 1, cfg, f)
    assert Path(loc).exists() and Path(loc).parent.name.isdigit()


def test_local_forbidden_for_non_admin(tmp_path):
    s = make_settings(tmp_path)
    f = tmp_path / "a.m4a"; f.write_text("x")
    with pytest.raises(PermissionError):
        worker.deliver_sync(Store(tmp_path / "db"), s, 2, {"dest": "local", "local_path": str(tmp_path)}, f)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append(("msg", text))

    async def send_audio(self, chat, f, **kw):
        self.sent.append(("audio", kw["filename"]))


def test_worker_process_playlist_job(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    st = Store(tmp_path / "db")
    st.ensure_user(1, 100, "Yo")
    st.set_config(1, {"dest": "telegram", "kind": "audio", "pl_inbox": "IN", "pl_history": "HIST"})
    st.enqueue(1, "vid", "Song", source="playlist", playlist_item_id="item1")

    def fake_download(vid, kind, outdir, settings):
        p = outdir / "Song.opus"; p.write_text("x")
        return media.Result(p, "Song", {"duration": 3})
    moved = []
    monkeypatch.setattr(media, "download", fake_download)
    monkeypatch.setattr(worker, "move_to_history", lambda *a: moved.append(a[-2:]))
    bot = FakeBot()
    w = worker.Worker(st, s, bot)
    asyncio.run(w.process(st.next_job()))
    assert bot.sent == [("audio", "Song.opus")]
    assert moved == [("vid", "item1")]
    assert st.has_history(1, "vid", "audio")


def test_worker_reports_failure(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    st = Store(tmp_path / "db")
    st.ensure_user(1, 100, "Yo")
    st.set_config(1, {"dest": "telegram", "kind": "audio"})
    st.enqueue(1, "vid", "Song")

    def boom(*a):
        raise media.MediaError("El vídeo es privado.")
    monkeypatch.setattr(media, "download", boom)
    bot = FakeBot()
    asyncio.run(worker.Worker(st, s, bot).process(st.next_job()))
    assert "privado" in bot.sent[0][1]
    assert st.recent(1)[0]["status"] == "failed"
