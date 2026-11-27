"""Dropbox: PKCE auth by pasting a code (no app secret, no web server) and uploads."""
from __future__ import annotations

from pathlib import Path

import dropbox
from dropbox.files import CommitInfo, UploadSessionCursor, WriteMode

from .settings import Settings

CHUNK = 8 * 1024 * 1024


class DropboxError(Exception):
    pass


def start_flow(settings: Settings) -> dropbox.DropboxOAuth2FlowNoRedirect:
    if not settings.dropbox_app_key:
        raise DropboxError("Falta DROPBOX_APP_KEY en la configuración del servidor.")
    return dropbox.DropboxOAuth2FlowNoRedirect(settings.dropbox_app_key, use_pkce=True, token_access_type="offline")


def finish_flow(flow: dropbox.DropboxOAuth2FlowNoRedirect, code: str) -> dict:
    try:
        res = flow.finish(code.strip())
    except Exception as e:  # the SDK raises several types here
        raise DropboxError(f"Código no válido: {e}") from e
    return {"refresh_token": res.refresh_token}


def client(settings: Settings, cred: dict | None) -> dropbox.Dropbox:
    if not cred:
        raise DropboxError("No hay cuenta de Dropbox conectada.")
    return dropbox.Dropbox(oauth2_refresh_token=cred["refresh_token"], app_key=settings.dropbox_app_key)


def norm(path: str) -> str:
    path = "/" + path.strip().strip("/")
    return "" if path == "/" else path


def upload(dbx: dropbox.Dropbox, local: Path, remote: str) -> str:
    size = local.stat().st_size
    with local.open("rb") as f:
        if size <= CHUNK:
            dbx.files_upload(f.read(), remote, mode=WriteMode.overwrite)
            return remote
        start = dbx.files_upload_session_start(f.read(CHUNK))
        cursor = UploadSessionCursor(session_id=start.session_id, offset=f.tell())
        commit = CommitInfo(path=remote, mode=WriteMode.overwrite)
        while True:
            chunk = f.read(CHUNK)
            if f.tell() >= size:
                dbx.files_upload_session_finish(chunk, cursor, commit)
                return remote
            dbx.files_upload_session_append_v2(chunk, cursor)
            cursor.offset = f.tell()
