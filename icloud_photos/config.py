"""Configuration, paths, and system keyring helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
from typing import Any

from . import APP_NAME

LOGGER = logging.getLogger(__name__)

KEYRING_SERVICE = "icloud-photos-browser"
DEFAULT_CACHE_MAX_MB = 1024


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = base / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_dir() -> Path:
    path = config_dir() / "session"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    path = base / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return config_dir() / "config.json"


@dataclass
class AppConfig:
    apple_id: str = ""
    cache_max_mb: int = DEFAULT_CACHE_MAX_MB

    @property
    def cache_max_bytes(self) -> int:
        return max(32, int(self.cache_max_mb)) * 1024 * 1024

    @classmethod
    def load(cls) -> AppConfig:
        path = config_path()
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOGGER.warning("Could not read config %s: %s", path, exc)
            return cls()
        if not isinstance(data, dict):
            return cls()
        apple_id = str(data.get("apple_id", "")).strip()
        try:
            cache_max_mb = max(32, int(data.get("cache_max_mb", DEFAULT_CACHE_MAX_MB)))
        except (TypeError, ValueError):
            cache_max_mb = DEFAULT_CACHE_MAX_MB
        return cls(apple_id=apple_id, cache_max_mb=cache_max_mb)

    def save(self) -> None:
        path = config_path()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(asdict(self), indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)


def _get_secure_keyring() -> Any | None:
    """Return a system Secret Service or KWallet keyring backend, never plaintext."""
    try:
        import keyring.backend
    except Exception:
        return None

    # Never allow keyrings.alt (PlaintextKeyring / unencrypted file backends).
    preferred_modules = (
        "keyring.backends.SecretService",
        "keyring.backends.kwallet",
    )
    candidates: list[Any] = []
    for backend in keyring.backend.get_all_keyring():
        mod = backend.__class__.__module__
        if any(mod.startswith(prefix) for prefix in preferred_modules):
            candidates.append(backend)

    # Also try instantiating SecretService directly in case Chainer skipped it.
    if not candidates:
        try:
            from keyring.backends import SecretService

            backend = SecretService.Keyring()
            if backend.priority > 0:
                candidates.append(backend)
        except Exception:
            pass

    if not candidates:
        return None

    candidates.sort(key=lambda b: getattr(b, "priority", 0), reverse=True)
    return candidates[0]


def keyring_available() -> bool:
    return _get_secure_keyring() is not None


def load_password(apple_id: str) -> str | None:
    if not apple_id:
        return None
    backend = _get_secure_keyring()
    if backend is None:
        return None
    try:
        return backend.get_password(KEYRING_SERVICE, apple_id.strip().lower())
    except Exception as exc:
        LOGGER.warning("Keyring lookup failed: %s", exc)
        return None


def save_password(apple_id: str, password: str) -> tuple[bool, str | None]:
    """Store password in the system keyring. Never falls back to a plain file."""
    backend = _get_secure_keyring()
    if backend is None:
        return (
            False,
            "No system Secret Service keyring is running (e.g. kwalletd6 or "
            "gnome-keyring-daemon). Your password will be kept in memory for "
            "this session only and will not be written to disk.",
        )
    try:
        backend.set_password(KEYRING_SERVICE, apple_id.strip().lower(), password)
        return True, None
    except Exception as exc:
        LOGGER.warning("Failed to save password to keyring: %s", exc)
        return (
            False,
            f"Could not store password in system keyring ({exc}). "
            "It will be kept in memory for this session only.",
        )


def delete_password(apple_id: str) -> None:
    if not apple_id:
        return
    backend = _get_secure_keyring()
    if backend is None:
        return
    try:
        backend.delete_password(KEYRING_SERVICE, apple_id.strip().lower())
    except Exception:
        pass
