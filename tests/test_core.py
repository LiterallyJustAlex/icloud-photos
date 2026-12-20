"""Unit tests for core cache, HEIC imaging, keyring safety, and lazy iCloud paging."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image
import pillow_heif

from pyicloud.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudPCSTimeoutException,
)
from pyicloud.services.photos.constants import DirectionEnum, ListTypeEnum
from pyicloud.services.photos.exceptions import PhotosAuthError

from icloud_photos.app import APP_CSS, LazyExportUriProvider
from icloud_photos.cache import LRUDiskCache
from icloud_photos.config import _get_secure_keyring
from icloud_photos.icloud_client import (
    AccessDeniedError,
    AlbumPager,
    PhotoItem,
    SessionExpiredError,
    _BrowserPyiCloudService,
    translate_error,
    version_candidates,
)
from icloud_photos.imaging import bytes_to_gdk_texture, decode_image, to_png_bytes
from icloud_photos.media import (
    _analyze_video_streams,
    _probe_video,
    classify_media,
    prepare_for_icloud,
)


class _FakeAsset:
    def __init__(self, idx: int, item_type: str = "image") -> None:
        self.id = f"photo-{idx}"
        self.filename = f"IMG_{idx:04d}.HEIC"
        # Strictly increasing timestamps with idx so photo-499 is newest, photo-0 is oldest.
        self.created = datetime.fromtimestamp(1_700_000_000 + idx * 60, tz=timezone.utc)
        self.item_type = item_type
        self.is_live_photo = False
        self.dimensions = (4032, 3024)
        self.size = 2_500_000


class _FakeAlbum:
    """Simulates CloudKit rank walking: ASCENDING walks up, DESCENDING walks down."""

    def __init__(self, count: int, *, rank_zero_is_newest: bool = False) -> None:
        assets = [_FakeAsset(i) for i in range(count)]
        # If rank_zero_is_newest (like All Photos), index 0 is photo-(count-1) (newest).
        self._assets = list(reversed(assets)) if rank_zero_is_newest else assets
        self._list_type = ListTypeEnum.DEFAULT
        self._direction = DirectionEnum.DESCENDING
        self.queries: list[tuple[int, DirectionEnum, int]] = []

    def __len__(self) -> int:
        return len(self._assets)

    def _get_photos_at(self, index: int, direction: DirectionEnum, page_size: int):
        self.queries.append((index, direction, page_size))
        if direction == DirectionEnum.DESCENDING:
            # Walks DOWN in rank: index, index-1, ..., max(0, index-page_size+1)
            start = min(index, len(self._assets) - 1)
            end = max(-1, start - page_size)
            for i in range(start, end, -1):
                yield self._assets[i]
        else:
            # Walks UP in rank: index, index+1, ..., min(len-1, index+page_size-1)
            for i in range(index, min(len(self._assets), index + page_size)):
                yield self._assets[i]


class TestLRUDiskCache(unittest.TestCase):
    def test_evicts_least_recently_used_and_stays_under_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = LRUDiskCache(Path(tmp), max_bytes=250)
            cache.put("a", b"A" * 100)
            time.sleep(0.02)
            cache.put("b", b"B" * 100)
            time.sleep(0.02)
            # Touch "a" so "b" becomes least recently used.
            self.assertEqual(cache.get("a"), b"A" * 100)
            time.sleep(0.02)
            cache.put("c", b"C" * 100)

            self.assertLessEqual(cache.current_size_bytes(), 250)
            self.assertIsNotNone(cache.get("a"))
            self.assertIsNotNone(cache.get("c"))
            self.assertIsNone(cache.get("b"))

            # Lowering cap immediately evicts down to new cap.
            cache.set_max_bytes(120)
            self.assertLessEqual(cache.current_size_bytes(), 120)


class TestHEICImaging(unittest.TestCase):
    def test_heic_decodes_to_png_and_gdk_texture(self) -> None:
        # Create a real HEIC image in memory.
        src = Image.new("RGB", (64, 48), color=(30, 144, 255))
        heif_file = pillow_heif.from_pillow(src)
        heic_buf = io.BytesIO()
        heif_file.save(heic_buf, format="HEIF")
        heic_bytes = heic_buf.getvalue()
        self.assertGreater(len(heic_bytes), 32)

        decoded = decode_image(heic_bytes)
        self.assertEqual(decoded.size, (64, 48))

        png_bytes = to_png_bytes(heic_bytes)
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(io.BytesIO(png_bytes)) as roundtrip:
            self.assertEqual(roundtrip.format, "PNG")
            self.assertEqual(roundtrip.size, (64, 48))

        texture = bytes_to_gdk_texture(heic_bytes)
        self.assertEqual(texture.get_width(), 64)
        self.assertEqual(texture.get_height(), 48)


class TestICloudBackendHelpers(unittest.TestCase):
    def test_access_denied_translation(self) -> None:
        exc = PyiCloudAPIResponseException("Access denied", code="ACCESS_DENIED")
        translated = translate_error(exc)
        self.assertIsInstance(translated, AccessDeniedError)
        self.assertIn("Access iCloud Data on the Web", str(translated))

        pcs_exc = PyiCloudPCSTimeoutException("Unable to request PCS access!")
        self.assertIsInstance(translate_error(pcs_exc), AccessDeniedError)

    def test_session_expired_translation(self) -> None:
        self.assertIsInstance(
            translate_error(PhotosAuthError("HTTP 401")), SessionExpiredError
        )
        self.assertIsInstance(
            translate_error(PyiCloudAuthRequiredException("a@b.com", None)),  # type: ignore[arg-type]
            SessionExpiredError,
        )

    def test_video_always_uses_still_image_versions(self) -> None:
        for q in ("thumb", "medium", "original"):
            cands = version_candidates("movie", q)
            self.assertNotIn("original", cands)
            self.assertNotIn("medium", cands)
            self.assertNotIn("thumb", cands)
            self.assertTrue(all(v.endswith("_image") for v in cands))

    def test_lazy_newest_first_pager_only_fetches_requested_page(self) -> None:
        # Mode 1: Rank total-1 is newest (walks DOWN via DESCENDING).
        album_bwd = _FakeAlbum(500, rank_zero_is_newest=False)
        pager = AlbumPager(album_bwd, page_size=60)  # type: ignore[arg-type]
        self.assertEqual(len(album_bwd.queries), 0)

        page1 = pager.fetch_next_page()
        self.assertEqual(len(page1), 60)
        self.assertEqual(page1[0].photo_id, "photo-499")
        self.assertEqual(page1[-1].photo_id, "photo-440")
        self.assertFalse(pager.exhausted)

        page2 = pager.fetch_next_page()
        self.assertEqual(len(page2), 60)
        self.assertEqual(page2[0].photo_id, "photo-439")
        self.assertEqual(page2[-1].photo_id, "photo-380")

        # Mode 2: Rank 0 is newest (All Photos: walks UP 0, 60, 120 via ASCENDING).
        album_fwd = _FakeAlbum(500, rank_zero_is_newest=True)
        pager2 = AlbumPager(album_fwd, page_size=60)  # type: ignore[arg-type]
        p1 = pager2.fetch_next_page()
        self.assertEqual(len(p1), 60)
        self.assertEqual(p1[0].photo_id, "photo-499")
        self.assertEqual(p1[-1].photo_id, "photo-440")
        self.assertFalse(pager2.exhausted)

        p2 = pager2.fetch_next_page()
        self.assertEqual(len(p2), 60)
        self.assertEqual(p2[0].photo_id, "photo-439")
        self.assertEqual(p2[-1].photo_id, "photo-380")

        # Mode 3: Small album (<= page_size) fetches all items, newest first.
        small_album = _FakeAlbum(12, rank_zero_is_newest=True)
        pager3 = AlbumPager(small_album, page_size=60)  # type: ignore[arg-type]
        small_page = pager3.fetch_next_page()
        self.assertEqual(len(small_page), 12)
        self.assertEqual(small_page[0].photo_id, "photo-11")
        self.assertEqual(small_page[-1].photo_id, "photo-0")
        self.assertTrue(pager3.exhausted)

    def test_photo_item_search_matching(self) -> None:
        item = PhotoItem.from_asset(_FakeAsset(42))  # type: ignore[arg-type]
        self.assertTrue(item.matches_query("IMG_0042"))
        self.assertTrue(item.matches_query("2023-11"))
        self.assertFalse(item.matches_query("vacation"))

    def test_keyring_never_selects_plaintext_alt_backend(self) -> None:
        backend = _get_secure_keyring()
        if backend is not None:
            mod = backend.__class__.__module__
            self.assertFalse(mod.startswith("keyrings.alt"))

    def test_srp_begin_retries_once_on_900007(self) -> None:
        from pyicloud.base import PyiCloudService
        from pyicloud.exceptions import PyiCloudFailedLoginException

        calls = {"n": 0}

        def fake_srp_begin(self_obj, srp_pw):
            calls["n"] += 1
            if calls["n"] == 1:
                inner = PyiCloudAPIResponseException(
                    '{"iteration":0,"serviceErrors":[{"code":"-900007"}]}', code=400
                )
                raise PyiCloudFailedLoginException(
                    "Failed to initiate srp authentication.", inner
                ) from inner
            return ("usr", "uname", {}, "ok-response")

        svc = _BrowserPyiCloudService.__new__(_BrowserPyiCloudService)
        with patch.object(PyiCloudService, "_srp_begin", new=fake_srp_begin):
            res = svc._srp_begin("pw")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(res[3], "ok-response")


class TestMediaPreparation(unittest.TestCase):
    def test_classify_media(self) -> None:
        self.assertEqual(classify_media(Path("a.webp")), "image")
        self.assertEqual(classify_media(Path("a.HEIC")), "image")
        self.assertEqual(classify_media(Path("clip.MKV")), "video")
        self.assertEqual(classify_media(Path("clip.webm")), "video")
        self.assertIsNone(classify_media(Path("notes.txt")))

    def test_image_conversion_and_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # Native sRGB JPEG passes through untouched.
            native_jpg = tdir / "native.jpg"
            Image.new("RGB", (32, 24), (10, 20, 30)).save(native_jpg, format="JPEG")
            prep = prepare_for_icloud(native_jpg)
            try:
                self.assertFalse(prep.converted)
                self.assertEqual(prep.upload_path, native_jpg)
            finally:
                prep.cleanup()

            # Opaque WebP converts to JPEG.
            webp_opaque = tdir / "pic.webp"
            Image.new("RGB", (32, 24), (200, 100, 50)).save(webp_opaque, format="WEBP")
            prep = prepare_for_icloud(webp_opaque)
            try:
                self.assertTrue(prep.converted)
                self.assertEqual(prep.upload_path.suffix, ".jpg")
                with Image.open(prep.upload_path) as out:
                    self.assertEqual(out.format, "JPEG")
                    self.assertEqual(out.mode, "RGB")
            finally:
                prep.cleanup()

            # Transparent WebP converts to PNG preserving alpha.
            webp_alpha = tdir / "sticker.webp"
            Image.new("RGBA", (32, 24), (200, 100, 50, 128)).save(
                webp_alpha, format="WEBP"
            )
            prep = prepare_for_icloud(webp_alpha)
            try:
                self.assertTrue(prep.converted)
                self.assertEqual(prep.upload_path.suffix, ".png")
                with Image.open(prep.upload_path) as out:
                    self.assertEqual(out.format, "PNG")
                    self.assertEqual(out.mode, "RGBA")
            finally:
                prep.cleanup()

            # CMYK JPEG converts to sRGB JPEG.
            cmyk_jpg = tdir / "print.jpg"
            Image.new("CMYK", (32, 24), (0, 100, 100, 0)).save(cmyk_jpg, format="JPEG")
            prep = prepare_for_icloud(cmyk_jpg)
            try:
                self.assertTrue(prep.converted)
                with Image.open(prep.upload_path) as out:
                    self.assertEqual(out.mode, "RGB")
            finally:
                prep.cleanup()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
    def test_video_transcode_remux_and_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # 1. Non-Apple AVI (mpeg4 + odd dimensions) -> transcoded H.264/AAC MP4.
            avi = tdir / "clip.avi"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=66x50:d=0.4",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo",
                    "-t",
                    "0.4",
                    "-c:v",
                    "mpeg4",
                    "-c:a",
                    "pcm_s16le",
                    str(avi),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            prep = prepare_for_icloud(avi)
            try:
                self.assertTrue(prep.converted)
                self.assertEqual(prep.upload_path.suffix, ".mp4")
                v_ok, a_ok = _analyze_video_streams(_probe_video(prep.upload_path))
                self.assertTrue(v_ok)
                self.assertTrue(a_ok)

                # 2. The resulting Apple-native MP4 passes through untouched.
                native_mp4 = tdir / "already_apple.mp4"
                shutil.copy2(prep.upload_path, native_mp4)
                prep2 = prepare_for_icloud(native_mp4)
                try:
                    self.assertFalse(prep2.converted)
                    self.assertEqual(prep2.upload_path, native_mp4)
                finally:
                    prep2.cleanup()
            finally:
                prep.cleanup()


class TestLazyDragOutProvider(unittest.TestCase):
    def test_lazy_uri_provider_deduplicates_repeated_probes(self) -> None:
        from gi.repository import Gio, GLib

        with tempfile.TemporaryDirectory() as tmp:
            exported = Path(tmp) / "IMG_9999.MOV"
            exported.write_bytes(b"fake-mov-data")
            item = PhotoItem.from_asset(_FakeAsset(9999, item_type="movie"))  # type: ignore[arg-type]

            export_calls = {"n": 0}
            notices: list[str] = []

            def fake_export(_p):
                export_calls["n"] += 1
                time.sleep(0.03)
                return exported

            with ThreadPoolExecutor(max_workers=2) as pool:
                provider = LazyExportUriProvider(
                    item=item,
                    export_fn=fake_export,
                    executor=pool,
                    on_notice=notices.append,
                )
                self.assertIn("text/uri-list", provider.ref_formats().to_string())

                loop = GLib.MainLoop()
                results: list[tuple[bool, bytes]] = []
                streams: list[Gio.MemoryOutputStream] = []

                def make_cb(mem_stream: Gio.MemoryOutputStream):
                    def on_done(src, res) -> None:
                        ok = src.write_mime_type_finish(res)
                        mem_stream.close(None)
                        results.append((ok, mem_stream.steal_as_bytes().get_data()))
                        if len(results) == 8:
                            loop.quit()

                    return on_done

                # Simulate 8 rapid file-manager probes + final drop on one drag.
                for _ in range(8):
                    ms = Gio.MemoryOutputStream.new_resizable()
                    streams.append(ms)
                    provider.write_mime_type_async(
                        "text/uri-list", ms, GLib.PRIORITY_DEFAULT, None, make_cb(ms)
                    )
                loop.run()

                expected = f"{exported.as_uri()}\r\n".encode("utf-8")
                self.assertEqual(len(results), 8)
                self.assertTrue(all(ok and data == expected for ok, data in results))
                self.assertEqual(export_calls["n"], 1)
                self.assertEqual(len(notices), 1)


if __name__ == "__main__":
    unittest.main()
