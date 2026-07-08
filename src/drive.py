"""Google Drive upload через OAuth токен оператора.

Структура:
  Вео 3 клиент/
    готовые видео/{YYYY-MM-DD}/{slug}.mp4
    исходники фото/{slug}/start_frame.png
    карточки фото/{slug}/cover.png
"""
import json
from datetime import datetime
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from . import config

SCOPES = ["https://www.googleapis.com/auth/drive"]


def _svc():
    token_data = json.loads(config.DRIVE_TOKEN.read_text())
    creds = Credentials.from_authorized_user_info(token_data, SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _ensure_folder(svc, name: str, parent_id: str) -> str:
    q = (
        f"'{parent_id}' in parents and name = '{name}' "
        f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = svc.files().list(q=q, fields="files(id)").execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]
    f = svc.files().create(
        body={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
        fields="id",
    ).execute()
    return f["id"]


def _upload(svc, local: Path, name: str, parent_id: str, mime: str) -> str:
    media = MediaFileUpload(str(local), mimetype=mime, resumable=False)
    f = svc.files().create(
        body={"name": name, "parents": [parent_id]},
        media_body=media,
        fields="id, webViewLink",
        supportsAllDrives=True,
    ).execute()
    return f["webViewLink"]


def videos_day_url() -> str:
    """URL папки готовых видео за сегодня (VIDEOS/YYYY-MM-DD) — для batch-сообщения.
    Раньше слали ссылку на ROOT, где видны только обложки Cards → клиент думал что видео нет."""
    try:
        svc = _svc()
        today = datetime.utcnow().strftime("%Y-%m-%d")
        fid = _ensure_folder(svc, today, config.DRIVE_VIDEOS_ID)
        return f"https://drive.google.com/drive/folders/{fid}"
    except Exception:
        return f"https://drive.google.com/drive/folders/{config.DRIVE_VIDEOS_ID}"


def upload_batch(slug: str, video: Path, start_frame: Path, cover: Path) -> str:
    svc = _svc()
    today = datetime.utcnow().strftime("%Y-%m-%d")

    # готовые видео/YYYY-MM-DD/slug.mp4
    videos_day = _ensure_folder(svc, today, config.DRIVE_VIDEOS_ID)
    video_url = _upload(svc, video, f"{slug}.mp4", videos_day, "video/mp4")

    # исходники фото/slug/start_frame.png
    photos_slug = _ensure_folder(svc, slug, config.DRIVE_PHOTOS_ID)
    _upload(svc, start_frame, "start_frame.png", photos_slug, "image/png")

    # карточки фото/slug/cover.png
    if cover.exists():
        cards_slug = _ensure_folder(svc, slug, config.DRIVE_CARDS_ID)
        _upload(svc, cover, "cover.png", cards_slug, "image/png")

    return video_url
