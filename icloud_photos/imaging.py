"""Image decoding (including HEIC), PNG conversion, and clipboard helpers."""

from __future__ import annotations

import io
import logging
import os
import shutil
import subprocess
from typing import Any

from PIL import Image, ImageOps

LOGGER = logging.getLogger(__name__)

_HEIF_REGISTERED = False


def register_heif() -> bool:
    """Register pillow-heif opener with Pillow once."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return True
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True
        return True
    except Exception as exc:
        LOGGER.warning("pillow-heif unavailable: %s", exc)
        return False


def decode_image(raw_bytes: bytes) -> Image.Image:
    """Decode JPEG/PNG/HEIC/etc. bytes into an orientation-corrected Pillow image."""
    register_heif()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        else:
            img = img.copy()
    return img


def to_png_bytes(raw_bytes: bytes, max_edge: int | None = None) -> bytes:
    """Convert raw image bytes (including HEIC) into PNG bytes."""
    img = decode_image(raw_bytes)
    if max_edge and max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_square_thumbnail_png(raw_bytes: bytes, size: int = 240) -> bytes:
    """Decode image bytes and create a crisp square-cropped PNG thumbnail."""
    img = decode_image(raw_bytes)
    thumb = ImageOps.fit(img, (size, size), method=Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    thumb.save(buf, format="PNG")
    return buf.getvalue()


def bytes_to_gdk_texture(raw_bytes: bytes, *, max_edge: int | None = None) -> Any:
    """Decode raw image bytes (including HEIC) into a Gdk.Texture."""
    import gi

    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib

    img = decode_image(raw_bytes)
    if max_edge and max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    rgba = img.convert("RGBA")
    width, height = rgba.size
    glib_bytes = GLib.Bytes.new(rgba.tobytes())
    return Gdk.MemoryTexture.new(
        width,
        height,
        Gdk.MemoryFormat.R8G8B8A8,
        glib_bytes,
        width * 4,
    )


def copy_png_to_clipboard(
    png_bytes: bytes,
    *,
    gdk_display: Any | None = None,
    prefer_native: bool = True,
) -> tuple[bool, str]:
    """Copy PNG image bytes to the clipboard.

    Prefers GTK4's native Gdk.Clipboard API when available, falling back to
    wl-copy (Wayland) or xclip (X11). Returns (success, method_or_error).
    """
    if prefer_native:
        try:
            import gi

            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk, GLib

            display = gdk_display or Gdk.Display.get_default()
            if display is not None:
                clipboard = display.get_clipboard()
                provider = Gdk.ContentProvider.new_for_bytes(
                    "image/png", GLib.Bytes.new(png_bytes)
                )
                if clipboard.set_content(provider):
                    return True, "gtk4"
        except Exception as exc:
            LOGGER.debug("Native GTK clipboard failed, trying CLI fallback: %s", exc)

    return _copy_png_cli_fallback(png_bytes)


def _copy_png_cli_fallback(png_bytes: bytes) -> tuple[bool, str]:
    is_wayland = bool(os.environ.get("WAYLAND_DISPLAY")) or (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    )
    commands: list[tuple[str, list[str]]] = []
    if is_wayland and shutil.which("wl-copy"):
        commands.append(("wl-copy", ["wl-copy", "-t", "image/png"]))
    if shutil.which("xclip"):
        commands.append(
            ("xclip", ["xclip", "-selection", "clipboard", "-t", "image/png"])
        )
    if not is_wayland and shutil.which("wl-copy"):
        commands.append(("wl-copy", ["wl-copy", "-t", "image/png"]))

    last_err = "Neither native clipboard nor wl-copy/xclip is available."
    for label, cmd in commands:
        try:
            # Both wl-copy and xclip fork/linger to serve clipboard requests,
            # so avoid capturing stdout/stderr pipes that would block wait().
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            assert proc.stdin is not None
            proc.stdin.write(png_bytes)
            proc.stdin.close()
            try:
                rc = proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                # Expected when wl-copy stays alive to serve the selection.
                return True, label
            if rc == 0:
                return True, label
            last_err = f"{label} exited with code {rc}"
        except OSError as exc:
            last_err = f"{label} failed: {exc}"

    return False, last_err
