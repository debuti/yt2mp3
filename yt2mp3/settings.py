"""Server-side settings, read from the environment (and .env)."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _ids(value: str) -> set[int]:
    return {int(x) for x in value.replace(",", " ").split() if x.strip().lstrip("-").isdigit()}


@dataclass
class Settings:
    telegram_token: str
    admin_ids: set[int]
    allowed_ids: set[int]
    data_dir: Path
    local_root: Path | None
    dropbox_app_key: str
    google_client_id: str
    google_client_secret: str
    ffmpeg: str | None
    cookies_file: str | None
    js_runtime: str
    acoustid_key: str = ""
    fpcalc: str | None = None
    auto_update: bool = True
    telegram_max_bytes: int = 50 * 1024 * 1024
    extra: dict = field(default_factory=dict)

    def is_admin(self, uid: int) -> bool:
        return uid in self.admin_ids

    def is_allowed(self, uid: int) -> bool:
        return uid in self.admin_ids or uid in self.allowed_ids


def load(root: Path | None = None) -> Settings:
    root = root or Path(__file__).resolve().parent.parent
    _load_dotenv(root / ".env")
    env = os.environ.get
    data_dir = Path(env("DATA_DIR") or root / "data")
    local_root = env("LOCAL_ROOT")
    ffmpeg = env("FFMPEG_LOCATION") or shutil.which("ffmpeg")
    if not ffmpeg and (Path.home() / ".local/bin/ffmpeg").exists():
        ffmpeg = str(Path.home() / ".local/bin/ffmpeg")
    fpcalc = env("FPCALC") or shutil.which("fpcalc")
    if not fpcalc and (Path.home() / ".local/bin/fpcalc").exists():
        fpcalc = str(Path.home() / ".local/bin/fpcalc")
    return Settings(
        telegram_token=env("TELEGRAM_TOKEN", ""),
        admin_ids=_ids(env("ADMIN_IDS", "")),
        allowed_ids=_ids(env("ALLOWED_IDS", "")),
        data_dir=data_dir,
        local_root=Path(local_root).resolve() if local_root else None,
        dropbox_app_key=env("DROPBOX_APP_KEY", ""),
        google_client_id=env("GOOGLE_CLIENT_ID", ""),
        google_client_secret=env("GOOGLE_CLIENT_SECRET", ""),
        ffmpeg=ffmpeg,
        cookies_file=env("COOKIES_FILE") or None,
        js_runtime=env("JS_RUNTIME", "node"),
        acoustid_key=env("ACOUSTID_KEY", ""),
        fpcalc=fpcalc,
        auto_update=env("AUTO_UPDATE", "1") not in ("0", "false", "no"),
    )
