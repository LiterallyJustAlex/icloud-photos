"""iCloud Photos backend wrapping pyicloud (SRP auth, 2FA, lazy albums & paging)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hashlib
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAcceptTermsException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudPasswordException,
    PyiCloudPCSTimeoutException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailable,
    PyiCloudTrustedDeviceChallengeRequiredException,
)
from pyicloud.services.photos.constants import (
    DirectionEnum,
    ListTypeEnum,
    SmartAlbumEnum,
)
from pyicloud.services.photos.exceptions import (
    PhotosAuthError,
    PhotosRateLimited,
    PhotosServiceException,
)
from pyicloud.services.photos.service import (
    BasePhotoAlbum,
    PhotoAlbumFolder,
    PhotoAsset,
    SmartPhotoAlbum,
)

from .config import cache_dir, delete_password, session_dir

LOGGER = logging.getLogger(__name__)

ACCESS_DENIED_MESSAGE = (
    "iCloud returned ACCESS_DENIED for Photos.\n\n"
    "Make sure \"Access iCloud Data on the Web\" is enabled on your iPhone:\n"
    "Settings → [Your Name] → iCloud → Access iCloud Data on the Web.\n\n"
    "After enabling it, click Retry."
)


class AuthState(str, Enum):
    AUTHENTICATED = "authenticated"
    NEEDS_LOGIN = "needs_login"
    NEEDS_2FA = "needs_2fa"
    NEEDS_2SA = "needs_2sa"


class ICloudBrowserError(Exception):
    """Base error raised by ICloudPhotosClient."""


class AccessDeniedError(ICloudBrowserError):
    """Apple denied web access to iCloud Photos."""


class SessionExpiredError(ICloudBrowserError):
    """Existing session expired and requires re-authentication."""


class LoginFailedError(ICloudBrowserError):
    """Credentials rejected, account locked, or network unavailable."""


class ChallengeExpiredError(ICloudBrowserError):
    """The active 2FA challenge expired or was consumed; request a new code."""


def _walk_exception_chain(exc: BaseException):
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_access_denied(exc: BaseException) -> bool:
    """Detect Apple ACCESS_DENIED / web-access-disabled errors across exception chains."""
    for err in _walk_exception_chain(exc):
        code = getattr(err, "code", None)
        if isinstance(code, str) and code.upper() == "ACCESS_DENIED":
            return True
        if isinstance(err, PyiCloudPCSTimeoutException):
            return True
        text = str(err).upper()
        if "ACCESS_DENIED" in text or "ACCESS ICLOUD DATA ON THE WEB" in text:
            return True
        if "UNABLE TO REQUEST PCS ACCESS" in text:
            return True
        payload = getattr(err, "payload", None)
        if isinstance(payload, dict):
            if str(payload.get("serverErrorCode", "")).upper() == "ACCESS_DENIED":
                return True
            if "ACCESS_DENIED" in str(payload).upper():
                return True
    return False


def is_session_expired(exc: BaseException) -> bool:
    """Detect expired iCloud sessions / auth failures (excluding ACCESS_DENIED)."""
    if is_access_denied(exc):
        return False
    for err in _walk_exception_chain(exc):
        if isinstance(
            err,
            (
                PhotosAuthError,
                PyiCloudAuthRequiredException,
                PyiCloud2FARequiredException,
                PyiCloud2SARequiredException,
            ),
        ):
            return True
        if isinstance(err, PyiCloudAPIResponseException):
            status = getattr(getattr(err, "response", None), "status_code", None)
            if status in (401, 403):
                return True
            if err.code in (401, 403, "401", "403", "AUTHENTICATION_REQUIRED"):
                return True
    return False


def _extract_apple_error_detail(exc: BaseException) -> str:
    """Extract sanitized step/status/Apple serviceError details without secrets."""
    parts: list[str] = []
    for err in _walk_exception_chain(exc):
        msg = str(err).strip()
        if msg and msg not in parts:
            parts.append(msg)
        code = getattr(err, "code", None)
        if code is not None and f"code={code}" not in parts:
            parts.append(f"code={code}")
        resp = getattr(err, "response", None)
        if resp is not None:
            status = getattr(resp, "status_code", None)
            if status is not None and f"HTTP {status}" not in parts:
                parts.append(f"HTTP {status}")
            try:
                body = resp.json()
                if isinstance(body, dict):
                    svc_errors = body.get("serviceErrors") or body.get("service_errors")
                    if isinstance(svc_errors, list):
                        for se in svc_errors:
                            if isinstance(se, dict):
                                se_code = se.get("code", "")
                                se_msg = se.get("message", "")
                                detail = f"Apple {se_code}: {se_msg}".strip(": ")
                                if detail and detail not in parts:
                                    parts.append(detail)
                    for key in ("errorMessage", "reason", "error"):
                        val = body.get(key)
                        if isinstance(val, str) and val and val not in parts:
                            parts.append(val)
            except Exception:
                pass
    return " | ".join(parts[:4])


def _log_auth_error(exc: BaseException, detail: str) -> None:
    try:
        log_file = cache_dir() / "error.log"
        ts = datetime.now().isoformat(timespec="seconds")
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {type(exc).__name__}: {detail}\n")
    except OSError:
        pass


def _is_srp_init_900007(exc: BaseException) -> bool:
    """Return True if Apple rejected /signin/init with error code -900007."""
    for err in _walk_exception_chain(exc):
        resp = getattr(err, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 400:
            try:
                body = resp.json()
                if isinstance(body, dict):
                    for se in body.get("serviceErrors", []) or []:
                        if isinstance(se, dict) and str(se.get("code")) == "-900007":
                            return True
            except Exception:
                pass
        if "-900007" in str(err):
            return True
    return False


class _BrowserPyiCloudService(PyiCloudService):
    """PyiCloudService subclass that handles Apple's -900007 first-init rejection."""

    def _srp_begin(self, srp_password: Any) -> tuple[Any, str, dict[str, Any], Any]:
        try:
            return super()._srp_begin(srp_password)
        except PyiCloudFailedLoginException as first_exc:
            if not _is_srp_init_900007(first_exc):
                raise
            # Mirror browser / icloudpd PR #1530 behavior: retry /signin/init
            # once on the same session with a fresh ephemeral SRP key.
            LOGGER.info("Apple returned -900007 on SRP init; retrying once.")
            try:
                return super()._srp_begin(srp_password)
            except PyiCloudFailedLoginException as retry_exc:
                # Record response header names (never values) to aid diagnosis.
                for err in _walk_exception_chain(retry_exc):
                    resp = getattr(err, "response", None)
                    if resp is not None and hasattr(resp, "headers"):
                        hdr_names = sorted(str(k) for k in resp.headers.keys())
                        _log_auth_error(
                            retry_exc,
                            f"retry failed; response header names={hdr_names}",
                        )
                        break
                raise


def translate_error(exc: Exception) -> Exception:
    """Translate raw pyicloud/CloudKit exceptions into clear UI-level errors."""
    if isinstance(exc, ICloudBrowserError):
        return exc
    if is_access_denied(exc):
        return AccessDeniedError(ACCESS_DENIED_MESSAGE)
    if is_session_expired(exc):
        return SessionExpiredError(
            "Your iCloud session has expired. Please sign in again."
        )
    if isinstance(exc, PhotosRateLimited):
        return ICloudBrowserError(
            "iCloud is temporarily rate-limiting requests. Wait a moment and try again."
        )
    if isinstance(exc, PyiCloudConnectionException):
        return LoginFailedError(
            "Could not reach iCloud. Check your internet connection and try again."
        )
    if isinstance(exc, PyiCloudAccountLockedException):
        return LoginFailedError(
            "Your Apple Account is locked for security reasons. "
            "Unlock it at iforgot.apple.com and try again."
        )
    if isinstance(exc, PyiCloudAcceptTermsException):
        return LoginFailedError(
            "Apple requires you to accept updated iCloud Terms of Service on "
            "icloud.com or an Apple device before signing in."
        )
    if isinstance(exc, PyiCloudServiceNotActivatedException):
        return ICloudBrowserError(str(exc))
    if isinstance(exc, (PyiCloudFailedLoginException, PyiCloudPasswordException)):
        detail = _extract_apple_error_detail(exc)
        _log_auth_error(exc, detail)
        return LoginFailedError(
            f"Sign-in failed ({detail}).\n"
            "Verify your Apple ID and primary Apple Account password "
            "(app-specific passwords do not work with SRP sign-in)."
        )
    if isinstance(exc, PyiCloudServiceUnavailable):
        return ICloudBrowserError(f"iCloud Photos is temporarily unavailable: {exc}")
    if isinstance(exc, (PhotosServiceException, PyiCloudException)):
        detail = _extract_apple_error_detail(exc)
        _log_auth_error(exc, detail)
        return ICloudBrowserError(detail or str(exc))
    return exc


SMART_ALBUM_ORDER: list[tuple[str, str, str]] = [
    # (pyicloud album key, display title, icon name)
    (SmartAlbumEnum.ALL_PHOTOS.value, "All Photos", "emblem-photos-symbolic"),
    ("__RECENTS__", "Recents", "document-open-recent-symbolic"),
    (SmartAlbumEnum.FAVORITES.value, "Favorites", "starred-symbolic"),
    (SmartAlbumEnum.LIVE.value, "Live Photos", "camera-photo-symbolic"),
    (SmartAlbumEnum.SCREENSHOTS.value, "Screenshots", "applets-screenshooter-symbolic"),
    (SmartAlbumEnum.VIDEOS.value, "Videos", "camera-video-symbolic"),
    (SmartAlbumEnum.PANORAMAS.value, "Panoramas", "image-x-generic-symbolic"),
    (SmartAlbumEnum.BURSTS.value, "Bursts", "view-grid-symbolic"),
    (SmartAlbumEnum.SLO_MO.value, "Slo-mo", "media-playback-start-symbolic"),
    (SmartAlbumEnum.TIME_LAPSE.value, "Time-lapse", "preferences-system-time-symbolic"),
    (SmartAlbumEnum.HIDDEN.value, "Hidden", "view-conceal-symbolic"),
    (SmartAlbumEnum.RECENTLY_DELETED.value, "Recently Deleted", "user-trash-symbolic"),
]


@dataclass(frozen=True)
class AlbumInfo:
    """Lightweight album descriptor for the sidebar."""

    album_id: str
    title: str
    is_smart: bool
    icon_name: str
    album: BasePhotoAlbum


@dataclass(frozen=True)
class PhotoItem:
    """Lightweight metadata for one photo/video asset (no image bytes loaded)."""

    photo_id: str
    filename: str
    created: datetime
    item_type: str  # "image" or "movie"
    is_live_photo: bool
    width: int | None
    height: int | None
    size_bytes: int | None
    asset: PhotoAsset

    @property
    def date_str(self) -> str:
        try:
            local_dt = self.created.astimezone()
            return local_dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return self.created.strftime("%Y-%m-%d")

    @property
    def is_video(self) -> bool:
        return self.item_type == "movie"

    @property
    def dimensions_str(self) -> str:
        if self.width and self.height:
            return f"{self.width}×{self.height}"
        return ""

    @property
    def size_str(self) -> str:
        if not self.size_bytes:
            return ""
        size = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024.0
        return ""

    def matches_query(self, query: str) -> bool:
        q = query.strip().lower()
        if not q:
            return True
        if q in self.filename.lower():
            return True
        if q in self.date_str.lower():
            return True
        if q in self.created.strftime("%Y-%m-%d %B %b").lower():
            return True
        return False

    @classmethod
    def from_asset(cls, asset: PhotoAsset) -> PhotoItem:
        width, height = asset.dimensions
        return cls(
            photo_id=asset.id,
            filename=asset.filename,
            created=asset.created,
            item_type=asset.item_type,
            is_live_photo=asset.is_live_photo,
            width=width,
            height=height,
            size_bytes=asset.size,
            asset=asset,
        )


def version_candidates(item_type: str, quality: str) -> tuple[str, ...]:
    """Return ordered pyicloud resource keys for still images of photos and videos."""
    if item_type == "movie":
        # Videos show their still image only; never download the video stream.
        if quality == "thumb":
            return ("thumb_image", "medium_image")
        return ("medium_image", "thumb_image")

    if quality == "thumb":
        return ("thumb", "medium", "original")
    if quality == "medium":
        return ("medium", "original", "thumb")
    return ("original", "medium", "thumb")


class AlbumPager:
    """Lazy, newest-first CloudKit metadata pager for a single album."""

    def __init__(self, album: BasePhotoAlbum, page_size: int = 60) -> None:
        self.album = album
        self.page_size = max(1, min(100, int(page_size)))
        self._lock = threading.Lock()
        self._initialized = False
        self._total_count: int | None = None
        self._offset: int = 0
        self._direction = DirectionEnum.DESCENDING
        self._step_sign: int = -1  # +1 walks 0 -> total-1, -1 walks total-1 -> 0
        self._is_added_index = getattr(album, "_list_type", None) == ListTypeEnum.ADDED
        self._seen_ids: set[str] = set()
        self._exhausted = False

    @property
    def total_count(self) -> int | None:
        return self._total_count

    @property
    def exhausted(self) -> bool:
        return self._exhausted

    def fetch_next_page(self) -> list[PhotoItem]:
        """Fetch one batch of photo metadata (no image bytes). Thread-safe."""
        with self._lock:
            if self._exhausted:
                return []

            try:
                if self._is_added_index:
                    return self._fetch_added_page()
                return self._fetch_ranked_page()
            except Exception as exc:
                raise translate_error(exc) from exc

    def _fetch_added_page(self) -> list[PhotoItem]:
        if not self._initialized:
            self._initialized = True
            self._offset = max(self.page_size - 1, 0)

        window: list[PhotoAsset] = []
        for asset in self.album._get_photos_at(
            self._offset, DirectionEnum.DESCENDING, self.page_size
        ):
            if asset.id in self._seen_ids:
                continue
            self._seen_ids.add(asset.id)
            window.append(asset)

        if not window:
            self._exhausted = True
            return []

        if len(window) < self.page_size:
            self._exhausted = True
        else:
            self._offset += len(window)

        window.reverse()
        return [PhotoItem.from_asset(asset) for asset in window]

    def _probe_one(self, offset: int, direction: DirectionEnum) -> PhotoItem | None:
        try:
            for asset in self.album._get_photos_at(offset, direction, 1):
                return PhotoItem.from_asset(asset)
        except Exception:
            return None
        return None

    def _init_ranked_strategy(self, total: int) -> None:
        """Detect which end of the CloudKit index holds the newest photos.

        In CloudKit Photos indexes, ASCENDING always walks up from startRank
        (0 -> total-1) and DESCENDING always walks down from startRank
        (total-1 -> 0). Some indexes (such as All Photos) store the newest
        photo at rank 0, while others store the newest photo at rank total-1.
        """
        rank0 = self._probe_one(0, DirectionEnum.ASCENDING)
        tail_offset = total - 1
        rank_end = self._probe_one(tail_offset, DirectionEnum.DESCENDING)
        if rank_end is None and total > self.page_size:
            tail_offset = max(0, total - self.page_size)
            rank_end = self._probe_one(tail_offset, DirectionEnum.DESCENDING)

        if rank0 is not None and rank_end is not None:
            if rank0.created >= rank_end.created:
                # Rank 0 is newest: walk UP (0, 60, 120...) using ASCENDING.
                self._direction = DirectionEnum.ASCENDING
                self._offset = 0
                self._step_sign = 1
            else:
                # Rank total-1 is newest: walk DOWN (total-1, total-61...) using DESCENDING.
                self._direction = DirectionEnum.DESCENDING
                self._offset = tail_offset
                self._step_sign = -1
            return

        if rank_end is not None:
            self._direction = DirectionEnum.DESCENDING
            self._offset = tail_offset
            self._step_sign = -1
        else:
            self._direction = DirectionEnum.ASCENDING
            self._offset = 0
            self._step_sign = 1

    def _fetch_ranked_page(self) -> list[PhotoItem]:
        if not self._initialized:
            self._initialized = True
            total = len(self.album)
            self._total_count = total
            if total <= 0:
                self._exhausted = True
                return []

            if total <= self.page_size:
                # Single-page album: ASCENDING from 0 walks 0..total-1 (all items).
                raw = list(
                    self.album._get_photos_at(0, DirectionEnum.ASCENDING, self.page_size)
                )
                if not raw:
                    raw = list(
                        self.album._get_photos_at(
                            total - 1, DirectionEnum.DESCENDING, self.page_size
                        )
                    )
                self._exhausted = True
                return self._dedupe_and_sort_newest_first(raw)

            self._init_ranked_strategy(total)

        if self._step_sign < 0 and self._offset < 0:
            self._exhausted = True
            return []
        if (
            self._step_sign > 0
            and self._total_count is not None
            and self._offset >= self._total_count
        ):
            self._exhausted = True
            return []

        raw = list(
            self.album._get_photos_at(self._offset, self._direction, self.page_size)
        )
        return self._consume_raw_page(raw)

    def _dedupe_and_sort_newest_first(self, raw: list[PhotoAsset]) -> list[PhotoItem]:
        items: list[PhotoItem] = []
        for asset in raw:
            if asset.id in self._seen_ids:
                continue
            self._seen_ids.add(asset.id)
            items.append(PhotoItem.from_asset(asset))
        items.sort(key=lambda item: item.created, reverse=True)
        return items

    def _consume_raw_page(self, raw: list[PhotoAsset]) -> list[PhotoItem]:
        if not raw:
            self._exhausted = True
            return []

        items = self._dedupe_and_sort_newest_first(raw)
        raw_count = len(raw)

        if raw_count < max(1, self.page_size // 2):
            self._exhausted = True
        elif self._step_sign < 0:
            self._offset -= raw_count
            if self._offset < 0:
                self._exhausted = True
        else:
            self._offset += raw_count
            if self._total_count is not None and self._offset >= self._total_count:
                self._exhausted = True

        return items


class ICloudPhotosClient:
    """High-level wrapper around PyiCloudService for on-demand Photos browsing."""

    def __init__(self) -> None:
        self._api: PyiCloudService | None = None
        self._apple_id: str = ""
        self._auth_lock = threading.Lock()
        self._export_locks_guard = threading.Lock()
        self._export_locks: dict[str, threading.Lock] = {}
        self._cdn_session = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
        self._cdn_session.mount("https://", adapter)
        self._cdn_session.mount("http://", adapter)

    @property
    def apple_id(self) -> str:
        return self._apple_id

    @property
    def is_connected(self) -> bool:
        return self._api is not None and not self._api.requires_2fa and not self._api.requires_2sa

    @property
    def two_factor_delivery_method(self) -> str:
        if self._api is None:
            return "unknown"
        return getattr(self._api, "two_factor_delivery_method", "unknown")

    @property
    def two_factor_delivery_notice(self) -> str | None:
        if self._api is None:
            return None
        return getattr(self._api, "two_factor_delivery_notice", None)

    def has_saved_session(self, apple_id: str) -> bool:
        if not apple_id:
            return False
        sdir = session_dir()
        return any(sdir.glob("*.session")) or any(sdir.glob("*.cookiejar"))

    def connect(self, apple_id: str, password: str | None = None) -> AuthState:
        """Authenticate or reuse a persisted session without blocking callers."""
        apple_id = apple_id.strip()
        if not apple_id:
            return AuthState.NEEDS_LOGIN

        with self._auth_lock:
            self._apple_id = apple_id
            sdir = str(session_dir())
            try:
                api = _BrowserPyiCloudService(
                    apple_id,
                    password,
                    cookie_directory=sdir,
                    authenticate=False,
                )
                api.authenticate()
            except (PyiCloudFailedLoginException, PyiCloudPasswordException) as exc:
                if password is None:
                    # Saved session expired or missing and we don't have a password yet.
                    return AuthState.NEEDS_LOGIN
                raise translate_error(exc) from exc
            except Exception as exc:
                raise translate_error(exc) from exc

            self._api = api
            if api.requires_2fa:
                return AuthState.NEEDS_2FA
            if api.requires_2sa:
                return AuthState.NEEDS_2SA
            return AuthState.AUTHENTICATED

    def validate_2fa_code(self, code: str) -> bool:
        with self._auth_lock:
            if self._api is None:
                raise SessionExpiredError("No active sign-in session.")
            cleaned = "".join(ch for ch in code if ch.isdigit())
            if not cleaned:
                return False
            try:
                ok = self._api.validate_2fa_code(cleaned)
            except PyiCloudTrustedDeviceChallengeRequiredException as exc:
                raise ChallengeExpiredError(
                    "That verification code expired or was rejected. "
                    "Click 'Resend Code' to request a fresh code."
                ) from exc
            except Exception as exc:
                raise translate_error(exc) from exc

            if ok and not self._api.is_trusted_session:
                self._api.trust_session()
            return ok

    def request_2fa_code(self) -> bool:
        with self._auth_lock:
            if self._api is None:
                raise SessionExpiredError("No active sign-in session.")
            try:
                return bool(self._api.request_2fa_code())
            except Exception as exc:
                raise translate_error(exc) from exc

    def trusted_devices(self) -> list[dict[str, Any]]:
        with self._auth_lock:
            if self._api is None:
                return []
            try:
                return list(self._api.trusted_devices or [])
            except Exception as exc:
                raise translate_error(exc) from exc

    def send_2sa_code(self, device: dict[str, Any]) -> bool:
        with self._auth_lock:
            if self._api is None:
                raise SessionExpiredError("No active sign-in session.")
            try:
                return bool(self._api.send_verification_code(device))
            except Exception as exc:
                raise translate_error(exc) from exc

    def validate_2sa_code(self, device: dict[str, Any], code: str) -> bool:
        with self._auth_lock:
            if self._api is None:
                raise SessionExpiredError("No active sign-in session.")
            try:
                return bool(self._api.validate_verification_code(device, code.strip()))
            except Exception as exc:
                raise translate_error(exc) from exc

    def sign_out(self) -> None:
        with self._auth_lock:
            if self._apple_id:
                delete_password(self._apple_id)
            self._api = None
            sdir = session_dir()
            if sdir.exists():
                shutil.rmtree(sdir, ignore_errors=True)
            session_dir()

    def list_albums(self) -> list[AlbumInfo]:
        """Fetch smart + user album metadata only (zero photos downloaded)."""
        api = self._api
        if api is None:
            raise SessionExpiredError("Not signed in to iCloud.")

        try:
            photos = api.photos
            albums_container = photos.albums
        except Exception as exc:
            raise translate_error(exc) from exc

        result: list[AlbumInfo] = []
        seen_smart_ids: set[str] = set()

        # 1. Smart albums in Photos-like order, including virtual Recents.
        root_library = getattr(photos, "_root_library", None)
        for key, display_title, icon_name in SMART_ALBUM_ORDER:
            if key == "__RECENTS__":
                if root_library is not None and hasattr(root_library, "recently_added"):
                    try:
                        recents_album = root_library.recently_added()
                        result.append(
                            AlbumInfo(
                                album_id="smart:Recents",
                                title=display_title,
                                is_smart=True,
                                icon_name=icon_name,
                                album=recents_album,
                            )
                        )
                    except Exception:
                        LOGGER.debug("Could not construct Recents album", exc_info=True)
                continue

            album = albums_container.get(key)
            if album is not None:
                seen_smart_ids.add(album.id)
                result.append(
                    AlbumInfo(
                        album_id=f"smart:{album.id}",
                        title=display_title,
                        is_smart=True,
                        icon_name=icon_name,
                        album=album,
                    )
                )

        # 2. User albums (skip folder containers; show nested paths via fullname).
        user_albums: list[AlbumInfo] = []
        for album in albums_container:
            if album.id in seen_smart_ids or isinstance(album, SmartPhotoAlbum):
                continue
            if isinstance(album, PhotoAlbumFolder):
                continue
            title = getattr(album, "fullname", None) or album.title
            user_albums.append(
                AlbumInfo(
                    album_id=f"user:{album.id}",
                    title=title,
                    is_smart=False,
                    icon_name="folder-pictures-symbolic",
                    album=album,
                )
            )

        user_albums.sort(key=lambda a: a.title.casefold())
        result.extend(user_albums)
        return result

    def create_pager(self, album_info: AlbumInfo, page_size: int = 60) -> AlbumPager:
        return AlbumPager(album_info.album, page_size=page_size)

    def download_photo_bytes(
        self, item: PhotoItem, quality: str = "thumb"
    ) -> tuple[bytes, str]:
        """Download a single still-image version on demand. Thread-safe."""
        candidates = version_candidates(item.item_type, quality)
        last_error: Exception | None = None

        for version_key in candidates:
            try:
                url = item.asset.download_url(version_key)
            except Exception as exc:
                last_error = exc
                continue
            if not url:
                continue

            try:
                # Fast thread-safe pooled GET directly against Apple's signed CDN URL.
                resp = self._cdn_session.get(url, timeout=30)
                if resp.status_code == 200 and resp.content:
                    return resp.content, version_key
                if resp.status_code in (401, 403):
                    # Fall back to authenticated pyicloud download if cookies are needed.
                    data = item.asset.download(version_key)
                    if data:
                        return data, version_key
            except Exception as exc:
                last_error = exc
                if is_session_expired(exc) or is_access_denied(exc):
                    raise translate_error(exc) from exc

        if last_error is not None:
            raise translate_error(last_error) from last_error
        raise ICloudBrowserError(
            f"No downloadable still image available for {item.filename}."
        )

    def export_original_file(self, item: PhotoItem, export_root: Path) -> Path:
        """Stream the full original photo or video file to disk for drag-out."""
        with self._export_locks_guard:
            item_lock = self._export_locks.setdefault(item.photo_id, threading.Lock())
        with item_lock:
            return self._export_original_file_locked(item, export_root)

    def _export_original_file_locked(self, item: PhotoItem, export_root: Path) -> Path:
        safe_name = Path(item.filename or f"{item.photo_id}.bin").name
        safe_name = safe_name.replace("/", "_").replace("\x00", "_") or "photo.bin"
        digest = hashlib.sha256(item.photo_id.encode("utf-8")).hexdigest()[:16]
        target_dir = export_root / digest
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_path = target_dir / safe_name

        if dest_path.is_file() and dest_path.stat().st_size > 0:
            return dest_path

        # Original first for both images (HEIC/JPG/PNG) and videos (MOV/MP4).
        candidates = ("original", "medium")
        last_error: Exception | None = None

        for version_key in candidates:
            try:
                url = item.asset.download_url(version_key)
            except Exception as exc:
                last_error = exc
                continue
            if not url:
                continue

            tmp_path = target_dir / f".{safe_name}.{threading.get_ident()}.tmp"
            try:
                with self._cdn_session.get(url, stream=True, timeout=120) as resp:
                    if resp.status_code == 200:
                        written = 0
                        with open(tmp_path, "wb") as out:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if chunk:
                                    out.write(chunk)
                                    written += len(chunk)
                        if written > 0:
                            os.replace(tmp_path, dest_path)
                            try:
                                ts = item.created.timestamp()
                                if ts > 0:
                                    os.utime(dest_path, (ts, ts))
                            except OSError:
                                pass
                            return dest_path
                    elif resp.status_code in (401, 403):
                        data = item.asset.download(version_key)
                        if data:
                            tmp_path.write_bytes(data)
                            os.replace(tmp_path, dest_path)
                            return dest_path
            except Exception as exc:
                last_error = exc
                if is_session_expired(exc) or is_access_denied(exc):
                    raise translate_error(exc) from exc
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        if last_error is not None:
            raise translate_error(last_error) from last_error
        raise ICloudBrowserError(
            f"No downloadable original file available for {item.filename}."
        )

    def upload_file(
        self,
        path: Path,
        *,
        album_info: AlbumInfo | None = None,
    ) -> PhotoItem | None:
        """Upload a prepared photo or video file to iCloud Photos."""
        api = self._api
        if api is None:
            raise SessionExpiredError("Not signed in to iCloud.")

        target_album = (
            album_info.album
            if album_info is not None and not album_info.is_smart
            else None
        )
        try:
            asset = api.photos.upload(str(path), album=target_album)
        except Exception as exc:
            raise translate_error(exc) from exc

        if asset is None:
            return None
        return PhotoItem.from_asset(asset)
