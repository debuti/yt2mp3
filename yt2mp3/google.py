"""Google OAuth (device flow, no web server needed), YouTube playlists and Drive uploads."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import requests

from .settings import Settings
from .store import Store

DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
YT = "https://www.googleapis.com/youtube/v3"
DRIVE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE_YOUTUBE = "https://www.googleapis.com/auth/youtube"
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive.file"
FOLDER_MIME = "application/vnd.google-apps.folder"


class GoogleError(Exception):
    pass


@dataclass
class DeviceCode:
    device_code: str
    user_code: str
    verification_url: str
    interval: int
    expires_at: float
    scopes: str


def has_scopes(cred: dict | None, *scopes: str) -> bool:
    granted = set((cred or {}).get("scope", "").split())
    return bool(cred and cred.get("refresh_token")) and set(scopes) <= granted


def start_device_flow(settings: Settings, scopes: set[str]) -> DeviceCode:
    if not settings.google_client_id:
        raise GoogleError("Falta GOOGLE_CLIENT_ID en la configuración del servidor.")
    scope = " ".join(sorted(scopes))
    r = requests.post(DEVICE_URL, data={"client_id": settings.google_client_id, "scope": scope}, timeout=30)
    if r.status_code != 200:
        raise GoogleError(f"Google rechazó la petición: {r.text[:200]}")
    d = r.json()
    return DeviceCode(d["device_code"], d["user_code"], d.get("verification_url", "https://www.google.com/device"),
                      int(d.get("interval", 5)), time.time() + int(d.get("expires_in", 1800)), scope)


def poll_device_flow(settings: Settings, dc: DeviceCode) -> dict | None:
    """One poll. Returns the credential dict, None if still pending; raises on denial/expiry."""
    r = requests.post(TOKEN_URL, data={
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "device_code": dc.device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }, timeout=30)
    d = r.json()
    if r.status_code == 200:
        return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
                "expires_at": time.time() + int(d.get("expires_in", 3600)) - 60,
                "scope": d.get("scope", dc.scopes)}
    err = d.get("error")
    if err == "authorization_pending":
        return None
    if err == "slow_down":
        dc.interval += 5
        return None
    if err == "access_denied":
        raise GoogleError("Has denegado el acceso.")
    if err == "expired_token":
        raise GoogleError("El código ha caducado.")
    raise GoogleError(f"Error de Google: {err or r.text[:200]}")


class GoogleClient:
    def __init__(self, store: Store, uid: int, settings: Settings):
        self.store, self.uid, self.settings = store, uid, settings
        cred = store.cred(uid, "google")
        if not cred:
            raise GoogleError("No hay cuenta de Google conectada.")
        self.cred = cred

    def _token(self, force: bool = False) -> str:
        if force or time.time() >= self.cred.get("expires_at", 0):
            r = requests.post(TOKEN_URL, data={
                "client_id": self.settings.google_client_id,
                "client_secret": self.settings.google_client_secret,
                "refresh_token": self.cred["refresh_token"],
                "grant_type": "refresh_token",
            }, timeout=30)
            if r.status_code != 200:
                raise GoogleError("El acceso a Google ha caducado o se ha revocado: vuelve a conectar con /config.")
            d = r.json()
            self.cred["access_token"] = d["access_token"]
            self.cred["expires_at"] = time.time() + int(d.get("expires_in", 3600)) - 60
            self.store.set_cred(self.uid, "google", self.cred)
        return self.cred["access_token"]

    def request(self, method: str, url: str, **kw) -> requests.Response:
        kw.setdefault("timeout", 60)
        for attempt in range(2):
            headers = dict(kw.pop("headers", {}) or {})
            headers["Authorization"] = f"Bearer {self._token(force=attempt > 0)}"
            r = requests.request(method, url, headers=headers, **kw)
            if r.status_code != 401:
                break
            kw["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
        if r.status_code >= 400:
            try:
                msg = r.json()["error"]["message"]
            except Exception:
                msg = r.text[:200]
            raise GoogleError(f"Google {r.status_code}: {msg}")
        return r

    def _pages(self, url: str, params: dict):
        params = dict(params, maxResults=50)
        while True:
            d = self.request("GET", url, params=params).json()
            yield from d.get("items", [])
            if not d.get("nextPageToken"):
                return
            params["pageToken"] = d["nextPageToken"]

    # YouTube -------------------------------------------------------------
    def channel_name(self) -> str:
        items = self.request("GET", f"{YT}/channels", params={"part": "snippet", "mine": "true"}).json().get("items")
        return items[0]["snippet"]["title"] if items else "?"

    def playlists(self) -> list[tuple[str, str]]:
        return [(p["id"], p["snippet"]["title"])
                for p in self._pages(f"{YT}/playlists", {"part": "snippet", "mine": "true"})]

    def playlist_items(self, playlist_id: str) -> list[tuple[str, str, str]]:
        """(playlist_item_id, video_id, title) for every item."""
        return [(i["id"], i["snippet"]["resourceId"]["videoId"], i["snippet"].get("title", ""))
                for i in self._pages(f"{YT}/playlistItems", {"part": "snippet", "playlistId": playlist_id})
                if i["snippet"].get("resourceId", {}).get("videoId")]

    def add_to_playlist(self, playlist_id: str, video_id: str) -> None:
        self.request("POST", f"{YT}/playlistItems", params={"part": "snippet"}, json={
            "snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}})

    def remove_item(self, playlist_item_id: str) -> None:
        self.request("DELETE", f"{YT}/playlistItems", params={"id": playlist_item_id})

    # Drive ---------------------------------------------------------------
    def email(self) -> str:
        d = self.request("GET", f"{DRIVE}/about", params={"fields": "user(emailAddress)"}).json()
        return d.get("user", {}).get("emailAddress", "?")

    def folder(self, name: str, parent: str | None = None) -> str:
        """Find (among the files this app created) or create a folder, returning its id."""
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = f"name='{safe}' and mimeType='{FOLDER_MIME}' and trashed=false"
        if parent:
            q += f" and '{parent}' in parents"
        found = self.request("GET", f"{DRIVE}/files", params={"q": q, "fields": "files(id)"}).json().get("files")
        if found:
            return found[0]["id"]
        meta = {"name": name, "mimeType": FOLDER_MIME}
        if parent:
            meta["parents"] = [parent]
        return self.request("POST", f"{DRIVE}/files", json=meta, params={"fields": "id"}).json()["id"]

    def upload(self, path: Path, folder_id: str, name: str | None = None) -> str:
        r = self.request("POST", DRIVE_UPLOAD, params={"uploadType": "resumable"},
                         json={"name": name or path.name, "parents": [folder_id]})
        session = r.headers["Location"]
        with path.open("rb") as f:
            up = requests.put(session, data=f, headers={"Content-Length": str(path.stat().st_size)}, timeout=3600)
        if up.status_code not in (200, 201):
            raise GoogleError(f"Fallo subiendo a Drive: {up.status_code} {up.text[:200]}")
        return up.json()["id"]
