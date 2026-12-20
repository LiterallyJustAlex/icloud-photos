"""Media format detection and Apple-compatible conversion for iCloud Photos uploads."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Callable

from PIL import Image, ImageOps

from .imaging import register_heif

LOGGER = logging.getLogger(__name__)

# Extensions we recognize as images or videos when files are dropped onto the window.
IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".avif",
    ".jfif",
    ".ico",
    ".tga",
    ".ppm",
    ".pgm",
    ".pbm",
    ".qoi",
})

VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4",
    ".mov",
    ".m4v",
    ".mkv",
    ".webm",
    ".avi",
    ".flv",
    ".wmv",
    ".mts",
    ".m2ts",
    ".ogv",
    ".3gp",
    ".ts",
    ".mpg",
    ".mpeg",
})

# Formats Apple iCloud Photos accepts directly without conversion.
APPLE_NATIVE_IMAGE_EXTS: frozenset[str] = frozenset({
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".gif",
})

APPLE_NATIVE_VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v"})
APPLE_NATIVE_VIDEO_CODECS: frozenset[str] = frozenset({"h264", "hevc"})
APPLE_NATIVE_PIX_FMTS: frozenset[str] = frozenset({
    "yuv420p",
    "yuvj420p",
    "yuv420p10le",
    "nv12",
})
APPLE_NATIVE_AUDIO_CODECS: frozenset[str] = frozenset({"aac", "alac"})


class MediaConversionError(Exception):
    """Raised when a dropped file cannot be prepared for iCloud Photos."""


@dataclass
class PreparedMedia:
    """Result of preparing a local file for upload to iCloud Photos."""

    upload_path: Path
    original_path: Path
    converted: bool
    note: str
    temp_dir: Path | None = None

    def cleanup(self) -> None:
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None


def classify_media(path: Path) -> str | None:
    """Return 'image', 'video', or None based on file extension."""
    ext = path.suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return None


def _copy_mtime(src: Path, dst: Path) -> None:
    try:
        st = src.stat()
        os.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        pass


def _image_has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def prepare_image_for_icloud(src: Path) -> PreparedMedia:
    """Pass through Apple-native images or convert others to sRGB JPEG/PNG."""
    register_heif()
    ext = src.suffix.lower()

    # Check if native image is already in a safe colorspace.
    if ext in APPLE_NATIVE_IMAGE_EXTS:
        if ext in (".heic", ".heif", ".gif"):
            return PreparedMedia(src, src, converted=False, note="native")
        try:
            with Image.open(src) as img:
                # CMYK JPEGs and exotic modes often get rejected by iCloud Photos.
                if img.mode in ("RGB", "RGBA", "L", "LA", "P"):
                    return PreparedMedia(src, src, converted=False, note="native")
        except Exception as exc:
            raise MediaConversionError(f"Could not read image {src.name}: {exc}") from exc

    tmp_dir = Path(tempfile.mkdtemp(prefix="icloud-upload-img-"))
    try:
        with Image.open(src) as img:
            exif_bytes = img.info.get("exif")
            img = ImageOps.exif_transpose(img)
            if _image_has_alpha(img):
                out_path = tmp_dir / f"{src.stem}.png"
                img.convert("RGBA").save(out_path, format="PNG", optimize=True)
                note = f"converted {ext or 'image'} → PNG"
            else:
                out_path = tmp_dir / f"{src.stem}.jpg"
                save_kwargs: dict[str, object] = {
                    "format": "JPEG",
                    "quality": 95,
                    "subsampling": 0,
                }
                if exif_bytes:
                    save_kwargs["exif"] = exif_bytes
                img.convert("RGB").save(out_path, **save_kwargs)
                note = f"converted {ext or 'image'} → JPEG"
        _copy_mtime(src, out_path)
        return PreparedMedia(
            upload_path=out_path,
            original_path=src,
            converted=True,
            note=note,
            temp_dir=tmp_dir,
        )
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise MediaConversionError(f"Failed to convert {src.name}: {exc}") from exc


def _probe_video(src: Path) -> dict[str, object] | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                str(src),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        LOGGER.debug("ffprobe failed for %s: %s", src, exc)
        return None


def _analyze_video_streams(probe: dict[str, object] | None) -> tuple[bool, bool]:
    """Return (video_stream_ok, audio_stream_ok) for Apple H.264/HEVC + AAC."""
    if not probe:
        return False, False
    streams = probe.get("streams")
    if not isinstance(streams, list):
        return False, False

    video_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        return False, False

    v_codec = str(video_stream.get("codec_name", "")).lower()
    pix_fmt = str(video_stream.get("pix_fmt", "")).lower()
    video_ok = v_codec in APPLE_NATIVE_VIDEO_CODECS and pix_fmt in APPLE_NATIVE_PIX_FMTS

    audio_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"),
        None,
    )
    if audio_stream is None:
        audio_ok = True
    else:
        a_codec = str(audio_stream.get("codec_name", "")).lower()
        audio_ok = a_codec in APPLE_NATIVE_AUDIO_CODECS

    return video_ok, audio_ok


def prepare_video_for_icloud(
    src: Path,
    *,
    on_status: Callable[[str], None] | None = None,
) -> PreparedMedia:
    """Pass through, remux, or transcode a video into Apple-compatible H.264/AAC MP4."""
    ext = src.suffix.lower()
    probe = _probe_video(src)
    video_ok, audio_ok = _analyze_video_streams(probe)

    if ext in APPLE_NATIVE_VIDEO_EXTS and video_ok and audio_ok:
        return PreparedMedia(src, src, converted=False, note="native")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if ext in APPLE_NATIVE_VIDEO_EXTS:
            return PreparedMedia(src, src, converted=False, note="native (no ffmpeg)")
        raise MediaConversionError(
            f"ffmpeg is required to convert {src.name} to Apple-compatible MP4."
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="icloud-upload-vid-"))
    out_path = tmp_dir / f"{src.stem}.mp4"

    try:
        if video_ok and audio_ok:
            if on_status:
                on_status(f"Remuxing {src.name} to MP4…")
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                str(src),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-map_metadata",
                "0",
                str(out_path),
            ]
            note = f"remuxed {ext} → MP4"
        else:
            if on_status:
                on_status(f"Converting {src.name} to H.264/AAC MP4…")
            v_args = (
                ["-c:v", "copy"]
                if video_ok
                else [
                    "-vf",
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-c:v",
                    "libx264",
                    "-profile:v",
                    "high",
                    "-level",
                    "4.1",
                    "-pix_fmt",
                    "yuv420p",
                    "-crf",
                    "20",
                    "-preset",
                    "medium",
                ]
            )
            a_args = (
                ["-c:a", "copy"]
                if audio_ok
                else ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
            )
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                str(src),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                *v_args,
                *a_args,
                "-movflags",
                "+faststart",
                "-map_metadata",
                "0",
                str(out_path),
            ]
            note = f"converted {ext or 'video'} → H.264/AAC MP4"

        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600,
            check=False,
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            err_tail = (proc.stderr or "").strip().splitlines()[-3:]
            raise MediaConversionError(
                f"ffmpeg failed converting {src.name}: {' '.join(err_tail)}"
            )

        _copy_mtime(src, out_path)
        return PreparedMedia(
            upload_path=out_path,
            original_path=src,
            converted=True,
            note=note,
            temp_dir=tmp_dir,
        )
    except MediaConversionError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise MediaConversionError(f"Failed converting {src.name}: {exc}") from exc


def prepare_for_icloud(
    src: Path,
    *,
    on_status: Callable[[str], None] | None = None,
) -> PreparedMedia:
    """Prepare any supported image or video file for upload to iCloud Photos."""
    kind = classify_media(src)
    if kind == "image":
        if on_status:
            on_status(f"Preparing {src.name}…")
        return prepare_image_for_icloud(src)
    if kind == "video":
        return prepare_video_for_icloud(src, on_status=on_status)
    raise MediaConversionError(f"Unsupported file format: {src.name}")
