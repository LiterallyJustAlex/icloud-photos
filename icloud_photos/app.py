"""Native GTK4 + libadwaita on-demand iCloud Photos browser."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import logging
from pathlib import Path
import shutil
import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import APP_ID, APP_TITLE, __version__
from .cache import LRUDiskCache
from .config import (
    AppConfig,
    cache_dir,
    keyring_available,
    load_password,
    save_password,
    session_dir,
)
from .icloud_client import (
    AccessDeniedError,
    AlbumInfo,
    AlbumPager,
    AuthState,
    ChallengeExpiredError,
    ICloudPhotosClient,
    LoginFailedError,
    PhotoItem,
    SessionExpiredError,
)
from .imaging import (
    bytes_to_gdk_texture,
    copy_png_to_clipboard,
    register_heif,
    to_png_bytes,
)
from .media import (
    MediaConversionError,
    classify_media,
    prepare_for_icloud,
)

LOGGER = logging.getLogger(__name__)

THUMB_TILE_SIZE = 184
THUMB_MEM_CACHE_MAX = 250
VIEWER_MEM_CACHE_MAX = 8
PAGE_SIZE = 60

APP_CSS = """
.photo-tile {
    border-radius: 10px;
    background-color: alpha(currentColor, 0.08);
}

.photo-grid {
    padding: 12px;
}

.photo-grid > child {
    padding: 4px;
    border-radius: 12px;
}

.photo-badge {
    background-color: rgba(0, 0, 0, 0.62);
    color: #ffffff;
    font-size: 11px;
    font-weight: 700;
    padding: 2px 7px;
    border-radius: 999px;
    margin: 6px;
}

.tile-copy-btn {
    background-color: rgba(0, 0, 0, 0.62);
    color: #ffffff;
    border-radius: 999px;
    min-width: 30px;
    min-height: 30px;
    padding: 0;
    margin: 6px;
}

.tile-copy-btn:hover {
    background-color: rgba(0, 0, 0, 0.85);
}

.viewer-canvas {
    background-color: #111111;
}

.sidebar-section-label {
    font-size: 11px;
    font-weight: 700;
    opacity: 0.6;
    margin: 10px 12px 4px 12px;
}

.error-label {
    color: @error_color;
}

.drop-overlay {
    background-color: alpha(@accent_bg_color, 0.18);
    border: 3px dashed @accent_bg_color;
    border-radius: 16px;
    margin: 16px;
}

.drop-overlay-card {
    background-color: @window_bg_color;
    border-radius: 14px;
    padding: 20px 28px;
    box-shadow: 0 6px 24px rgba(0, 0, 0, 0.28);
}

.upload-banner {
    background-color: alpha(@accent_bg_color, 0.14);
    padding: 8px 16px;
}
"""


class PhotoRowObject(GObject.Object):
    """GObject wrapper holding one PhotoItem for Gio.ListStore."""

    def __init__(self, item: PhotoItem) -> None:
        super().__init__()
        self.item = item


class LazyExportUriProvider(Gdk.ContentProvider):
    """Downloads an original photo or video once per drag, even if probed repeatedly."""

    def __init__(
        self,
        item: PhotoItem,
        export_fn: Callable[[PhotoItem], Path],
        executor: ThreadPoolExecutor,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._item = item
        self._export_fn = export_fn
        self._executor = executor
        self._on_notice = on_notice
        self._pending_refs: set[Any] = set()
        self._lock = threading.Lock()
        self._export_future: Future[Path] | None = None
        self._error_noticed = False

    def do_ref_formats(self) -> Gdk.ContentFormats:
        return Gdk.ContentFormats.new(["text/uri-list"])

    def _get_or_start_export(self) -> Future[Path]:
        with self._lock:
            if self._export_future is None:
                if self._on_notice:
                    GLib.idle_add(
                        self._on_notice, f"Preparing {self._item.filename}…"
                    )
                self._export_future = self._executor.submit(
                    self._export_fn, self._item
                )
            return self._export_future

    def do_write_mime_type_async(
        self,
        mime_type: str,
        stream: Gio.OutputStream,
        io_priority: int,
        cancellable: Gio.Cancellable | None,
        callback: Callable[..., None],
        *user_data: Any,
    ) -> None:
        task = Gio.Task.new(self, cancellable, callback)
        if mime_type != "text/uri-list":
            task.return_error(
                GLib.Error.new_literal(
                    Gio.io_error_quark(),
                    f"Unsupported MIME type: {mime_type}",
                    int(Gio.IOErrorEnum.NOT_SUPPORTED),
                )
            )
            return

        # Keep strong references alive until the async write finishes.
        ref_bundle = (task, stream, cancellable)
        self._pending_refs.add(ref_bundle)

        export_fut = self._get_or_start_export()

        def on_download_done(fut: Future[Path]) -> None:
            if cancellable is not None and cancellable.is_cancelled():
                path, err = None, RuntimeError("Drag cancelled")
            else:
                try:
                    path, err = fut.result(), None
                except Exception as exc:
                    path, err = None, exc
            GLib.idle_add(self._write_uri_to_stream, ref_bundle, io_priority, path, err)

        export_fut.add_done_callback(on_download_done)

    def _write_uri_to_stream(
        self,
        ref_bundle: tuple[Gio.Task, Gio.OutputStream, Gio.Cancellable | None],
        io_priority: int,
        path: Path | None,
        err: Exception | None,
    ) -> bool:
        task, stream, cancellable = ref_bundle
        if err is not None or path is None:
            self._pending_refs.discard(ref_bundle)
            msg = str(err) if err is not None else "Download failed"
            if self._on_notice and not self._error_noticed and msg != "Drag cancelled":
                self._error_noticed = True
                self._on_notice(f"Export failed: {msg}")
            task.return_error(
                GLib.Error.new_literal(
                    Gio.io_error_quark(),
                    msg,
                    int(Gio.IOErrorEnum.FAILED),
                )
            )
            return False

        uri_bytes = f"{path.as_uri()}\r\n".encode("utf-8")

        def on_written(out_stream: Gio.OutputStream, res: Gio.AsyncResult) -> None:
            self._pending_refs.discard(ref_bundle)
            try:
                out_stream.write_bytes_finish(res)
                task.return_boolean(True)
            except Exception as write_err:
                task.return_error(
                    GLib.Error.new_literal(
                        Gio.io_error_quark(),
                        str(write_err),
                        int(Gio.IOErrorEnum.FAILED),
                    )
                )

        stream.write_bytes_async(
            GLib.Bytes.new(uri_bytes), io_priority, cancellable, on_written
        )
        return False

    def do_write_mime_type_finish(self, result: Gio.AsyncResult) -> bool:
        return result.propagate_boolean()


class _TileState:
    """Per-recycled-widget state for Gtk.GridView cells."""

    def __init__(
        self,
        overlay: Gtk.Overlay,
        picture: Gtk.Picture,
        badge: Gtk.Label,
        copy_btn: Gtk.Button,
    ) -> None:
        self.overlay = overlay
        self.picture = picture
        self.badge = badge
        self.copy_btn = copy_btn
        self.photo_item: PhotoItem | None = None
        self.bind_token: int = 0
        self.pending_future: Future[Any] | None = None


class _MemoryLRU:
    """Simple thread-safe bounded LRU cache."""

    def __init__(self, max_items: int) -> None:
        self._max_items = max(1, max_items)
        self._data: OrderedDict[Any, Any] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: Any, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max_items:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


def _format_bytes(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


class SignInDialog(Adw.Dialog):
    """Modal dialog for signing in with Apple ID and password."""

    def __init__(
        self,
        parent: ICloudPhotosWindow,
        initial_apple_id: str,
        on_submit: Callable[[str, str, bool, SignInDialog], None],
        message: str | None = None,
    ) -> None:
        super().__init__()
        self.set_title("Sign in to iCloud")
        self.set_content_width(440)
        self._parent = parent
        self._on_submit = on_submit

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(12)
        box.set_margin_bottom(20)
        box.set_margin_start(20)
        box.set_margin_end(20)

        note = Gtk.Label(
            label=(
                "Enable \"Access iCloud Data on the Web\" on your iPhone "
                "(Settings → [Your Name] → iCloud). Use your primary Apple "
                "Account password (app-specific passwords do not work with SRP)."
            ),
            wrap=True,
            xalign=0.0,
        )
        note.add_css_class("dim-label")
        box.append(note)

        if message:
            info_lbl = Gtk.Label(label=message, wrap=True, xalign=0.0)
            info_lbl.add_css_class("error-label")
            box.append(info_lbl)

        group = Adw.PreferencesGroup()
        self.apple_id_row = Adw.EntryRow(title="Apple ID")
        self.apple_id_row.set_text(initial_apple_id)
        self.apple_id_row.connect("entry-activated", lambda *_: self.password_row.grab_focus())
        group.add(self.apple_id_row)

        self.password_row = Adw.PasswordEntryRow(title="Password")
        self.password_row.connect("entry-activated", lambda *_: self._submit())
        group.add(self.password_row)

        has_keyring = keyring_available()
        self.remember_row = Adw.SwitchRow(
            title="Save password in system keyring",
            subtitle=(
                "Stored via Freedesktop Secret Service (never in a plain file)"
                if has_keyring
                else "No Secret Service keyring running; password stays in memory only"
            ),
        )
        self.remember_row.set_active(has_keyring)
        self.remember_row.set_sensitive(has_keyring)
        group.add(self.remember_row)
        box.append(group)

        self.error_label = Gtk.Label(wrap=True, xalign=0.0, visible=False)
        self.error_label.add_css_class("error-label")
        box.append(self.error_label)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_row.set_halign(Gtk.Align.END)

        self.spinner = Gtk.Spinner(visible=False)
        btn_row.append(self.spinner)

        self.sign_in_btn = Gtk.Button(label="Sign In")
        self.sign_in_btn.add_css_class("suggested-action")
        self.sign_in_btn.connect("clicked", lambda *_: self._submit())
        btn_row.append(self.sign_in_btn)

        box.append(btn_row)
        toolbar.set_content(box)
        self.set_child(toolbar)

    def _submit(self) -> None:
        apple_id = self.apple_id_row.get_text().strip()
        password = self.password_row.get_text()
        if not apple_id or not password:
            self.set_error("Enter both your Apple ID and password.")
            return
        self.set_busy(True)
        self._on_submit(apple_id, password, self.remember_row.get_active(), self)

    def set_busy(self, busy: bool) -> None:
        self.sign_in_btn.set_sensitive(not busy)
        self.apple_id_row.set_sensitive(not busy)
        self.password_row.set_sensitive(not busy)
        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
            self.error_label.set_visible(False)
        else:
            self.spinner.stop()

    def set_error(self, message: str) -> None:
        self.set_busy(False)
        self.error_label.set_text(message)
        self.error_label.set_visible(True)


class TwoFactorDialog(Adw.Dialog):
    """Modal dialog for Apple 2FA (HSA2) verification code entry."""

    def __init__(
        self,
        delivery_method: str,
        notice: str | None,
        on_verify: Callable[[str, TwoFactorDialog], None],
        on_resend: Callable[[TwoFactorDialog], None],
    ) -> None:
        super().__init__()
        self.set_title("Two-Factor Authentication")
        self.set_content_width(420)
        self._on_verify = on_verify
        self._on_resend = on_resend

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(12)
        box.set_margin_bottom(20)
        box.set_margin_start(20)
        box.set_margin_end(20)

        desc = (
            "Enter the 6-digit verification code sent via SMS."
            if delivery_method == "sms"
            else "Enter the 6-digit verification code shown on your trusted Apple device."
        )
        if notice:
            desc = f"{desc}\n{notice}"
        self.desc_label = Gtk.Label(label=desc, wrap=True, xalign=0.0)
        self.desc_label.add_css_class("dim-label")
        box.append(self.desc_label)

        group = Adw.PreferencesGroup()
        self.code_row = Adw.EntryRow(title="Verification Code")
        self.code_row.connect("entry-activated", lambda *_: self._submit())
        group.add(self.code_row)
        box.append(group)

        self.error_label = Gtk.Label(wrap=True, xalign=0.0, visible=False)
        self.error_label.add_css_class("error-label")
        box.append(self.error_label)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.resend_btn = Gtk.Button(label="Resend Code")
        self.resend_btn.connect("clicked", lambda *_: self._resend())
        btn_row.append(self.resend_btn)

        spacer = Gtk.Box(hexpand=True)
        btn_row.append(spacer)

        self.spinner = Gtk.Spinner(visible=False)
        btn_row.append(self.spinner)

        self.verify_btn = Gtk.Button(label="Verify")
        self.verify_btn.add_css_class("suggested-action")
        self.verify_btn.connect("clicked", lambda *_: self._submit())
        btn_row.append(self.verify_btn)

        box.append(btn_row)
        toolbar.set_content(box)
        self.set_child(toolbar)

    def _submit(self) -> None:
        code = "".join(ch for ch in self.code_row.get_text() if ch.isdigit())
        if len(code) != 6:
            self.set_error("Enter the 6-digit code from your Apple device.")
            return
        self.set_busy(True)
        self._on_verify(code, self)

    def _resend(self) -> None:
        self.set_busy(True)
        self._on_resend(self)

    def set_busy(self, busy: bool) -> None:
        self.verify_btn.set_sensitive(not busy)
        self.resend_btn.set_sensitive(not busy)
        self.code_row.set_sensitive(not busy)
        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
            self.error_label.set_visible(False)
        else:
            self.spinner.stop()

    def set_error(self, message: str) -> None:
        self.set_busy(False)
        self.error_label.set_text(message)
        self.error_label.set_visible(True)

    def set_info(self, message: str) -> None:
        self.set_busy(False)
        self.error_label.set_visible(False)
        self.desc_label.set_text(message)
        self.code_row.set_text("")
        self.code_row.grab_focus()


class PreferencesDialog(Adw.PreferencesDialog):
    """Cache size cap and account preferences dialog."""

    def __init__(self, window: ICloudPhotosWindow) -> None:
        super().__init__()
        self.set_title("Preferences")
        self._window = window

        page = Adw.PreferencesPage()

        cache_group = Adw.PreferencesGroup(
            title="Thumbnail Cache",
            description=f"Location: {window.disk_cache.directory}",
        )

        self._usage_row = Adw.ActionRow(title="Current Disk Usage")
        self._refresh_usage_label()
        cache_group.add(self._usage_row)

        adj = Gtk.Adjustment(
            value=window.config.cache_max_mb,
            lower=64,
            upper=16384,
            step_increment=128,
            page_increment=512,
        )
        cap_row = Adw.SpinRow(
            title="Maximum Cache Size (MB)",
            subtitle="Oldest thumbnails are evicted automatically (LRU)",
            adjustment=adj,
        )
        cap_row.connect("notify::value", self._on_cap_changed)
        cache_group.add(cap_row)

        clear_row = Adw.ActionRow(title="Clear Cached Thumbnails")
        clear_btn = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)
        clear_btn.connect("clicked", self._on_clear_cache)
        clear_row.add_suffix(clear_btn)
        cache_group.add(clear_row)
        page.add(cache_group)

        acct_group = Adw.PreferencesGroup(
            title="iCloud Account",
            description=f"Session stored in: {session_dir()}",
        )
        acct_row = Adw.ActionRow(
            title=window.config.apple_id or "Not signed in",
            subtitle=(
                "System keyring (Secret Service) active"
                if keyring_available()
                else "No system Secret Service keyring detected"
            ),
        )
        sign_out_btn = Gtk.Button(label="Sign Out", valign=Gtk.Align.CENTER)
        sign_out_btn.add_css_class("destructive-action")
        sign_out_btn.set_sensitive(bool(window.config.apple_id))
        sign_out_btn.connect("clicked", self._on_sign_out)
        acct_row.add_suffix(sign_out_btn)
        acct_group.add(acct_row)
        page.add(acct_group)

        self.add(page)

    def _refresh_usage_label(self) -> None:
        used = self._window.disk_cache.current_size_bytes()
        cap = self._window.config.cache_max_bytes
        self._usage_row.set_subtitle(f"{_format_bytes(used)} / {_format_bytes(cap)}")

    def _on_cap_changed(self, row: Adw.SpinRow, _pspec: Any) -> None:
        new_mb = int(row.get_value())
        self._window.config.cache_max_mb = new_mb
        self._window.config.save()
        self._window.disk_cache.set_max_bytes(self._window.config.cache_max_bytes)
        self._refresh_usage_label()

    def _on_clear_cache(self, _btn: Gtk.Button) -> None:
        self._window.clear_caches()
        self._refresh_usage_label()
        self._window.show_toast("Thumbnail cache cleared")

    def _on_sign_out(self, _btn: Gtk.Button) -> None:
        self.close()
        self._window.sign_out()


class ICloudPhotosWindow(Adw.ApplicationWindow):
    """Main application window with Albums sidebar, lazy thumbnail grid, and viewer."""

    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title=APP_TITLE)
        self.set_default_size(1200, 800)

        register_heif()
        self.config = AppConfig.load()
        self.client = ICloudPhotosClient()
        self.disk_cache = LRUDiskCache(
            cache_dir() / "thumbs", max_bytes=self.config.cache_max_bytes
        )
        self.export_dir = cache_dir() / "exports"
        # Clear stale drag-out exports from prior sessions on startup.
        if self.export_dir.exists():
            shutil.rmtree(self.export_dir, ignore_errors=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        self._thumb_mem_cache = _MemoryLRU(THUMB_MEM_CACHE_MAX)
        self._viewer_mem_cache = _MemoryLRU(VIEWER_MEM_CACHE_MAX)

        # Separate bounded pools so thumbnail scrolling never blocks auth/paging/viewer/transfers.
        self._api_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="icloud-api")
        self._thumb_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="icloud-thumb")
        self._viewer_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="icloud-view")
        self._transfer_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="icloud-export")
        self._upload_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="icloud-upload")
        self._active_uploads: int = 0

        self._albums: list[AlbumInfo] = []
        self._album_rows: dict[str, Gtk.ListBoxRow] = {}
        self._current_album: AlbumInfo | None = None
        self._current_pager: AlbumPager | None = None
        self._album_generation: int = 0
        self._fetching_page: bool = False

        self._photo_filter_query: str = ""
        self._hovered_photo: PhotoItem | None = None

        self._viewer_index: int = -1
        self._viewer_generation: int = 0
        self._viewer_loaded_quality: str = ""
        self._viewer_photo: PhotoItem | None = None

        self._active_dialog: Adw.Dialog | None = None
        self._reauth_in_progress: bool = False

        self._build_ui()
        self._setup_shortcuts()
        self.connect("close-request", self._on_close_request)

        # Start connection / session reuse asynchronously after window is presented.
        GLib.idle_add(self._startup_connect)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        self.main_stack = Gtk.Stack()
        self.main_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.main_stack.set_transition_duration(120)

        self.main_stack.add_named(self._build_browser_view(), "browser")
        self.main_stack.add_named(self._build_viewer_view(), "viewer")
        self.main_stack.set_visible_child_name("browser")

        self.toast_overlay.set_child(self.main_stack)
        self.set_content(self.toast_overlay)

    def _build_browser_view(self) -> Gtk.Widget:
        self.split_view = Adw.NavigationSplitView()
        self.split_view.set_min_sidebar_width(240)
        self.split_view.set_max_sidebar_width(340)

        # --- Sidebar ---
        sidebar_toolbar = Adw.ToolbarView()
        sidebar_header = Adw.HeaderBar()
        sidebar_header.set_title_widget(Adw.WindowTitle(title="Albums"))

        refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text="Refresh albums",
        )
        refresh_btn.connect("clicked", lambda *_: self._refresh_albums())
        sidebar_header.pack_start(refresh_btn)

        menu = Gio.Menu()
        menu.append("Preferences", "win.preferences")
        menu.append("Sign Out", "win.sign-out")
        menu_btn = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            menu_model=menu,
            tooltip_text="Menu",
        )
        sidebar_header.pack_end(menu_btn)
        sidebar_toolbar.add_top_bar(sidebar_header)

        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.album_search_entry = Gtk.SearchEntry(
            placeholder_text="Search albums…",
        )
        self.album_search_entry.set_margin_start(10)
        self.album_search_entry.set_margin_end(10)
        self.album_search_entry.set_margin_top(6)
        self.album_search_entry.connect("search-changed", self._on_album_search_changed)
        sidebar_box.append(self.album_search_entry)

        self.album_listbox = Gtk.ListBox()
        self.album_listbox.add_css_class("navigation-sidebar")
        self.album_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.album_listbox.set_filter_func(self._filter_album_row)
        self.album_listbox.connect("row-selected", self._on_album_row_selected)

        sidebar_scroll = Gtk.ScrolledWindow(vexpand=True)
        sidebar_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sidebar_scroll.set_child(self.album_listbox)
        sidebar_box.append(sidebar_scroll)

        sidebar_toolbar.set_content(sidebar_box)
        sidebar_page = Adw.NavigationPage.new(sidebar_toolbar, "Albums")
        self.split_view.set_sidebar(sidebar_page)

        # --- Content Area ---
        content_toolbar = Adw.ToolbarView()
        content_header = Adw.HeaderBar()

        self.content_title = Adw.WindowTitle(title=APP_TITLE, subtitle="")
        content_header.set_title_widget(self.content_title)

        self.page_spinner = Gtk.Spinner(visible=False)
        content_header.pack_start(self.page_spinner)

        self.grid_copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text="Copy selected photo as PNG (Ctrl+C)",
        )
        self.grid_copy_btn.set_sensitive(False)
        self.grid_copy_btn.connect("clicked", lambda *_: self._copy_grid_selection())
        content_header.pack_end(self.grid_copy_btn)

        self.photo_search_toggle = Gtk.ToggleButton(
            icon_name="system-search-symbolic",
            tooltip_text="Filter album by filename or date (Ctrl+F)",
        )
        content_header.pack_end(self.photo_search_toggle)
        content_toolbar.add_top_bar(content_header)

        # In-album filename/date search bar (Feature 5 - optional).
        self.photo_search_entry = Gtk.SearchEntry(
            placeholder_text="Filter loaded photos by filename or date (e.g. 2025-07)…",
            hexpand=True,
        )
        self.photo_search_entry.connect("search-changed", self._on_photo_search_changed)

        self.photo_search_bar = Gtk.SearchBar()
        self.photo_search_bar.set_child(self.photo_search_entry)
        self.photo_search_bar.connect_entry(self.photo_search_entry)
        self.photo_search_bar.set_show_close_button(True)
        self.photo_search_toggle.bind_property(
            "active",
            self.photo_search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL,
        )
        content_toolbar.add_top_bar(self.photo_search_bar)

        # Live upload status banner (shown while converting/uploading dropped files).
        self.upload_revealer = Gtk.Revealer(reveal_child=False)
        upload_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        upload_box.add_css_class("upload-banner")
        self.upload_spinner = Gtk.Spinner()
        self.upload_status_label = Gtk.Label(xalign=0.0, ellipsize=Pango.EllipsizeMode.END, hexpand=True)
        upload_box.append(self.upload_spinner)
        upload_box.append(self.upload_status_label)
        self.upload_revealer.set_child(upload_box)
        content_toolbar.add_top_bar(self.upload_revealer)

        # Content stack: status page vs virtualized grid, wrapped in a drop-zone overlay.
        self.content_stack = Gtk.Stack()
        self.content_stack.set_vexpand(True)
        self.content_stack.set_hexpand(True)

        self.status_page = Adw.StatusPage(
            title=APP_TITLE,
            description="Connecting to iCloud…",
            icon_name="emblem-photos-symbolic",
        )
        self.status_action_btn = Gtk.Button(
            label="Sign In",
            halign=Gtk.Align.CENTER,
            visible=False,
        )
        self.status_action_btn.add_css_class("suggested-action")
        self.status_action_btn.add_css_class("pill")
        self._status_action_cb: Callable[[], None] | None = None
        self.status_action_btn.connect("clicked", self._on_status_action_clicked)
        self.status_page.set_child(self.status_action_btn)
        self.content_stack.add_named(self.status_page, "status")

        # Virtualized GridView model pipeline.
        self.photo_store = Gio.ListStore.new(PhotoRowObject)
        self.photo_filter = Gtk.CustomFilter.new(self._filter_photo_obj, None)
        self.filtered_model = Gtk.FilterListModel.new(self.photo_store, self.photo_filter)
        self.selection_model = Gtk.SingleSelection.new(self.filtered_model)
        self.selection_model.set_autoselect(False)
        self.selection_model.set_can_unselect(True)
        self.selection_model.connect("notify::selected-item", self._on_selection_changed)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_tile_setup)
        factory.connect("bind", self._on_tile_bind)
        factory.connect("unbind", self._on_tile_unbind)

        self.grid_view = Gtk.GridView.new(self.selection_model, factory)
        self.grid_view.add_css_class("photo-grid")
        self.grid_view.set_min_columns(2)
        self.grid_view.set_max_columns(12)
        self.grid_view.set_single_click_activate(True)
        self.grid_view.set_enable_rubberband(False)
        self.grid_view.connect("activate", self._on_grid_activate)

        self.grid_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.grid_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.grid_scroll.set_child(self.grid_view)
        self.grid_scroll.get_vadjustment().connect(
            "value-changed", self._on_grid_scrolled
        )
        self.content_stack.add_named(self.grid_scroll, "grid")
        self.content_stack.set_visible_child_name("status")

        self.content_drop_overlay = Gtk.Overlay()
        self.content_drop_overlay.set_child(self.content_stack)

        self.drop_overlay_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.FILL,
            visible=False,
        )
        self.drop_overlay_box.set_can_target(False)
        self.drop_overlay_box.add_css_class("drop-overlay")

        drop_card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            vexpand=True,
        )
        drop_card.add_css_class("drop-overlay-card")
        drop_icon = Gtk.Image.new_from_icon_name("document-send-symbolic")
        drop_icon.set_pixel_size(40)
        self.drop_overlay_title = Gtk.Label(label="Drop photos or videos to upload")
        self.drop_overlay_title.add_css_class("title-3")
        drop_sub = Gtk.Label(
            label="Unsupported formats are automatically converted for iCloud Photos"
        )
        drop_sub.add_css_class("dim-label")
        drop_card.append(drop_icon)
        drop_card.append(self.drop_overlay_title)
        drop_card.append(drop_sub)
        self.drop_overlay_box.append(drop_card)
        self.content_drop_overlay.add_overlay(self.drop_overlay_box)

        drop_target = Gtk.DropTarget.new(Gdk.FileList.__gtype__, Gdk.DragAction.COPY)
        drop_target.connect("enter", self._on_drop_enter)
        drop_target.connect("leave", self._on_drop_leave)
        drop_target.connect("drop", self._on_files_dropped)
        self.content_drop_overlay.add_controller(drop_target)

        content_toolbar.set_content(self.content_drop_overlay)
        content_page = Adw.NavigationPage.new(content_toolbar, APP_TITLE)
        self.split_view.set_content(content_page)
        return self.split_view

    def _build_viewer_view(self) -> Gtk.Widget:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()

        back_btn = Gtk.Button(
            icon_name="go-previous-symbolic",
            tooltip_text="Back to grid (Esc)",
        )
        back_btn.connect("clicked", lambda *_: self._close_viewer())
        header.pack_start(back_btn)

        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        nav_box.add_css_class("linked")
        self.viewer_prev_btn = Gtk.Button(
            icon_name="pan-start-symbolic",
            tooltip_text="Previous photo (Left Arrow)",
        )
        self.viewer_prev_btn.connect("clicked", lambda *_: self._viewer_step(-1))
        self.viewer_next_btn = Gtk.Button(
            icon_name="pan-end-symbolic",
            tooltip_text="Next photo (Right Arrow)",
        )
        self.viewer_next_btn.connect("clicked", lambda *_: self._viewer_step(1))
        nav_box.append(self.viewer_prev_btn)
        nav_box.append(self.viewer_next_btn)
        header.pack_start(nav_box)

        self.viewer_title = Adw.WindowTitle(title="", subtitle="")
        header.set_title_widget(self.viewer_title)

        self.viewer_copy_btn = Gtk.Button(
            label="Copy",
            tooltip_text="Copy image as PNG (Ctrl+C)",
        )
        self.viewer_copy_btn.add_css_class("suggested-action")
        self.viewer_copy_btn.connect("clicked", lambda *_: self._copy_viewer_photo())
        header.pack_end(self.viewer_copy_btn)

        self.viewer_orig_btn = Gtk.Button(
            label="Load Original",
            tooltip_text="Fetch full-resolution original from iCloud",
        )
        self.viewer_orig_btn.connect("clicked", lambda *_: self._load_viewer_original())
        header.pack_end(self.viewer_orig_btn)

        toolbar.add_top_bar(header)

        overlay = Gtk.Overlay()
        overlay.add_css_class("viewer-canvas")
        overlay.set_vexpand(True)
        overlay.set_hexpand(True)

        self.viewer_picture = Gtk.Picture()
        self.viewer_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.viewer_picture.set_can_shrink(True)
        self.viewer_picture.set_vexpand(True)
        self.viewer_picture.set_hexpand(True)

        viewer_drag = Gtk.DragSource()
        viewer_drag.set_actions(Gdk.DragAction.COPY)
        viewer_drag.connect("prepare", self._on_viewer_drag_prepare)
        self.viewer_picture.add_controller(viewer_drag)

        overlay.set_child(self.viewer_picture)

        self.viewer_spinner = Gtk.Spinner(
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            width_request=40,
            height_request=40,
            visible=False,
        )
        overlay.add_overlay(self.viewer_spinner)

        toolbar.set_content(overlay)
        return toolbar

    def _setup_shortcuts(self) -> None:
        prefs_action = Gio.SimpleAction.new("preferences", None)
        prefs_action.connect("activate", lambda *_: self._open_preferences())
        self.add_action(prefs_action)

        signout_action = Gio.SimpleAction.new("sign-out", None)
        signout_action.connect("activate", lambda *_: self.sign_out())
        self.add_action(signout_action)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self._active_dialog is not None:
            return False

        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        in_viewer = self.main_stack.get_visible_child_name() == "viewer"

        if ctrl and keyval == Gdk.KEY_comma:
            self._open_preferences()
            return True

        if in_viewer:
            if keyval == Gdk.KEY_Escape:
                self._close_viewer()
                return True
            if keyval == Gdk.KEY_Left:
                self._viewer_step(-1)
                return True
            if keyval == Gdk.KEY_Right:
                self._viewer_step(1)
                return True
            if ctrl and keyval in (Gdk.KEY_c, Gdk.KEY_C):
                self._copy_viewer_photo()
                return True
            return False

        # Browser view shortcuts
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            active = not self.photo_search_bar.get_search_mode()
            self.photo_search_bar.set_search_mode(active)
            if active:
                self.photo_search_entry.grab_focus()
            return True

        if ctrl and keyval in (Gdk.KEY_c, Gdk.KEY_C):
            focus = self.get_focus()
            if isinstance(focus, (Gtk.Text, Gtk.Editable)):
                return False
            self._copy_grid_selection()
            return True

        return False

    # ------------------------------------------------------------------
    # Authentication & Session Lifecycle
    # ------------------------------------------------------------------

    def _startup_connect(self) -> bool:
        if not self.config.apple_id:
            self._show_status(
                "Sign in to iCloud Photos",
                "Browse your iCloud Photos library on demand without downloading it.",
                action_label="Sign In",
                action_cb=self._prompt_sign_in,
            )
            self._prompt_sign_in()
            return False

        self._show_status(
            "Connecting to iCloud…",
            f"Restoring session for {self.config.apple_id}",
        )
        password = load_password(self.config.apple_id)
        self._connect_async(self.config.apple_id, password, dialog=None)
        return False

    def _connect_async(
        self,
        apple_id: str,
        password: str | None,
        *,
        dialog: SignInDialog | None,
        save_to_keyring: bool = False,
    ) -> None:
        def worker() -> tuple[AuthState | None, Exception | None]:
            try:
                state = self.client.connect(apple_id, password)
                return state, None
            except Exception as exc:
                return None, exc

        def done(fut: Future[tuple[AuthState | None, Exception | None]]) -> None:
            state, err = fut.result()
            GLib.idle_add(
                self._on_connect_finished,
                apple_id,
                password,
                save_to_keyring,
                dialog,
                state,
                err,
            )

        self._api_pool.submit(worker).add_done_callback(done)

    def _on_connect_finished(
        self,
        apple_id: str,
        password: str | None,
        save_to_keyring: bool,
        dialog: SignInDialog | None,
        state: AuthState | None,
        err: Exception | None,
    ) -> bool:
        self._reauth_in_progress = False
        if err is not None:
            if dialog is not None:
                dialog.set_error(str(err))
            else:
                self._handle_error(err, retry_cb=self._startup_connect)
            return False

        assert state is not None
        if state == AuthState.NEEDS_LOGIN:
            if dialog is not None:
                dialog.set_error("Sign-in required. Enter your Apple ID and password.")
            else:
                self._show_status(
                    "Session Expired",
                    "Sign in to reconnect to iCloud Photos.",
                    action_label="Sign In",
                    action_cb=self._prompt_sign_in,
                )
                self._prompt_sign_in(
                    message="Your saved iCloud session expired. Please sign in again."
                )
            return False

        # Save Apple ID and (optionally) store password in Secret Service keyring.
        self.config.apple_id = apple_id
        self.config.save()
        if save_to_keyring and password:
            ok, warn = save_password(apple_id, password)
            if not ok and warn:
                self.show_toast(warn, timeout=6)

        if dialog is not None:
            dialog.close()
            self._active_dialog = None

        if state == AuthState.NEEDS_2FA:
            self._prompt_2fa()
            return False

        if state == AuthState.NEEDS_2SA:
            self._show_status(
                "Two-Step Verification Needed",
                "Legacy two-step authentication (2SA) is enabled on this account. "
                "Upgrade to Apple Two-Factor Authentication (2FA) or sign in again.",
                action_label="Sign In",
                action_cb=self._prompt_sign_in,
            )
            return False

        self._load_albums_async()
        return False

    def _prompt_sign_in(self, message: str | None = None) -> None:
        if self._active_dialog is not None:
            return

        def on_submit(
            apple_id: str, password: str, remember: bool, dlg: SignInDialog
        ) -> None:
            self._connect_async(
                apple_id,
                password,
                dialog=dlg,
                save_to_keyring=remember,
            )

        dlg = SignInDialog(self, self.config.apple_id, on_submit, message=message)
        dlg.connect("closed", self._on_dialog_closed)
        self._active_dialog = dlg
        dlg.present(self)

    def _prompt_2fa(self) -> None:
        if self._active_dialog is not None:
            self._active_dialog.close()
            self._active_dialog = None

        def on_verify(code: str, dlg: TwoFactorDialog) -> None:
            def worker() -> tuple[bool, Exception | None]:
                try:
                    return self.client.validate_2fa_code(code), None
                except Exception as exc:
                    return False, exc

            def done(fut: Future[tuple[bool, Exception | None]]) -> None:
                ok, err = fut.result()
                GLib.idle_add(self._on_2fa_verified, dlg, ok, err)

            self._api_pool.submit(worker).add_done_callback(done)

        def on_resend(dlg: TwoFactorDialog) -> None:
            def worker() -> tuple[bool, Exception | None]:
                try:
                    return self.client.request_2fa_code(), None
                except Exception as exc:
                    return False, exc

            def done(fut: Future[tuple[bool, Exception | None]]) -> None:
                ok, err = fut.result()
                GLib.idle_add(self._on_2fa_resent, dlg, ok, err)

            self._api_pool.submit(worker).add_done_callback(done)

        dlg = TwoFactorDialog(
            self.client.two_factor_delivery_method,
            self.client.two_factor_delivery_notice,
            on_verify=on_verify,
            on_resend=on_resend,
        )
        dlg.connect("closed", self._on_dialog_closed)
        self._active_dialog = dlg
        dlg.present(self)

    def _on_2fa_verified(
        self, dlg: TwoFactorDialog, ok: bool, err: Exception | None
    ) -> bool:
        if err is not None:
            if isinstance(err, ChallengeExpiredError):
                dlg.set_error(str(err))
            else:
                dlg.set_error(str(err))
            return False
        if not ok:
            dlg.set_error("Invalid verification code. Please try again.")
            return False

        dlg.close()
        self._active_dialog = None
        self.show_toast("Signed in and session trusted")
        self._load_albums_async()
        return False

    def _on_2fa_resent(
        self, dlg: TwoFactorDialog, ok: bool, err: Exception | None
    ) -> bool:
        if err is not None:
            dlg.set_error(str(err))
            return False
        if ok:
            dlg.set_info("A new 6-digit verification code has been requested.")
        else:
            dlg.set_error("Could not request a new verification code.")
        return False

    def _on_dialog_closed(self, dlg: Adw.Dialog) -> None:
        if self._active_dialog is dlg:
            self._active_dialog = None

    def sign_out(self) -> None:
        self._close_viewer()
        self._album_generation += 1
        self.client.sign_out()
        self.config.apple_id = ""
        self.config.save()
        self._albums.clear()
        self._clear_album_listbox()
        self.photo_store.remove_all()
        self._current_album = None
        self._current_pager = None
        self.content_title.set_title(APP_TITLE)
        self.content_title.set_subtitle("")
        self._show_status(
            "Signed Out",
            "Sign in with your Apple ID to browse your iCloud Photos library.",
            action_label="Sign In",
            action_cb=self._prompt_sign_in,
        )
        self.show_toast("Signed out and cleared saved session")

    def _handle_error(
        self,
        err: Exception,
        *,
        retry_cb: Callable[[], None] | None = None,
    ) -> None:
        if isinstance(err, AccessDeniedError):
            self._close_viewer()
            self._show_status(
                "Web Access Disabled (ACCESS_DENIED)",
                str(err),
                icon_name="dialog-warning-symbolic",
                action_label="Retry",
                action_cb=retry_cb or self._load_albums_async,
            )
            return

        if isinstance(err, SessionExpiredError):
            self._close_viewer()
            self._show_status(
                "Session Expired",
                str(err),
                icon_name="dialog-password-symbolic",
                action_label="Sign In",
                action_cb=self._prompt_sign_in,
            )
            if not self._reauth_in_progress:
                self._reauth_in_progress = True
                self._prompt_sign_in(
                    message="Your iCloud session expired. Sign in again to continue."
                )
            return

        if isinstance(err, LoginFailedError):
            self._show_status(
                "Sign-In Failed",
                str(err),
                icon_name="dialog-error-symbolic",
                action_label="Sign In",
                action_cb=self._prompt_sign_in,
            )
            return

        self.show_toast(str(err), timeout=5)
        if self.photo_store.get_n_items() == 0:
            self._show_status(
                "Could Not Load iCloud Photos",
                str(err),
                icon_name="dialog-error-symbolic",
                action_label="Retry",
                action_cb=retry_cb or self._load_albums_async,
            )

    # ------------------------------------------------------------------
    # Albums Sidebar
    # ------------------------------------------------------------------

    def _refresh_albums(self) -> None:
        if not self.client.is_connected:
            self._startup_connect()
            return
        self._load_albums_async()

    def _load_albums_async(self) -> None:
        self._show_status("Loading Albums…", "Fetching album list from iCloud")

        def worker() -> tuple[list[AlbumInfo] | None, Exception | None]:
            try:
                return self.client.list_albums(), None
            except Exception as exc:
                return None, exc

        def done(fut: Future[tuple[list[AlbumInfo] | None, Exception | None]]) -> None:
            albums, err = fut.result()
            GLib.idle_add(self._on_albums_loaded, albums, err)

        self._api_pool.submit(worker).add_done_callback(done)

    def _clear_album_listbox(self) -> None:
        self._album_rows.clear()
        while (child := self.album_listbox.get_first_child()) is not None:
            self.album_listbox.remove(child)

    def _on_albums_loaded(
        self, albums: list[AlbumInfo] | None, err: Exception | None
    ) -> bool:
        if err is not None:
            self._handle_error(err, retry_cb=self._load_albums_async)
            return False

        self._albums = albums or []
        self._clear_album_listbox()

        added_user_header = False
        first_selectable: Gtk.ListBoxRow | None = None

        for info in self._albums:
            if not info.is_smart and not added_user_header:
                added_user_header = True
                sep_row = Gtk.ListBoxRow(selectable=False, activatable=False)
                lbl = Gtk.Label(label="MY ALBUMS", xalign=0.0)
                lbl.add_css_class("sidebar-section-label")
                sep_row.set_child(lbl)
                sep_row._is_section_header = True  # type: ignore[attr-defined]
                self.album_listbox.append(sep_row)

            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(6)
            box.set_margin_end(6)

            icon = Gtk.Image.new_from_icon_name(info.icon_name)
            label = Gtk.Label(
                label=info.title,
                xalign=0.0,
                ellipsize=Pango.EllipsizeMode.END,
                hexpand=True,
            )
            box.append(icon)
            box.append(label)
            row.set_child(box)
            row._album_info = info  # type: ignore[attr-defined]
            self.album_listbox.append(row)
            self._album_rows[info.album_id] = row
            if first_selectable is None:
                first_selectable = row

        self.album_listbox.invalidate_filter()

        if first_selectable is not None:
            self.album_listbox.select_row(first_selectable)
        else:
            self._show_status("No Albums Found", "Your iCloud Photos library has no albums.")
        return False

    def _on_album_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self.album_listbox.invalidate_filter()

    def _filter_album_row(self, row: Gtk.ListBoxRow) -> bool:
        query = self.album_search_entry.get_text().strip().casefold()
        if getattr(row, "_is_section_header", False):
            return not query
        info: AlbumInfo | None = getattr(row, "_album_info", None)
        if info is None:
            return True
        if not query:
            return True
        return query in info.title.casefold()

    def _on_album_row_selected(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None
    ) -> None:
        if row is None:
            return
        info: AlbumInfo | None = getattr(row, "_album_info", None)
        if info is None:
            return
        self._select_album(info)

    # ------------------------------------------------------------------
    # Lazy Photo Grid & Virtualized Thumbnails
    # ------------------------------------------------------------------

    def _select_album(self, info: AlbumInfo) -> None:
        self._close_viewer()
        self._album_generation += 1
        self._current_album = info
        self._current_pager = self.client.create_pager(info, page_size=PAGE_SIZE)
        self._fetching_page = False
        self._hovered_photo = None
        self.photo_store.remove_all()
        self.grid_scroll.get_vadjustment().set_value(0)
        self.content_title.set_title(info.title)
        self.content_title.set_subtitle("Loading…")
        self._show_status(f"Loading {info.title}…", "Fetching photo list (no images downloaded yet)")
        self._fetch_next_page_async()

    def _fetch_next_page_async(self) -> None:
        pager = self._current_pager
        if pager is None or pager.exhausted or self._fetching_page:
            return

        gen = self._album_generation
        self._fetching_page = True
        self.page_spinner.set_visible(True)
        self.page_spinner.start()

        def worker() -> tuple[list[PhotoItem] | None, Exception | None]:
            try:
                return pager.fetch_next_page(), None
            except Exception as exc:
                return None, exc

        def done(fut: Future[tuple[list[PhotoItem] | None, Exception | None]]) -> None:
            items, err = fut.result()
            GLib.idle_add(self._on_page_loaded, gen, pager, items, err)

        self._api_pool.submit(worker).add_done_callback(done)

    def _on_page_loaded(
        self,
        gen: int,
        pager: AlbumPager,
        items: list[PhotoItem] | None,
        err: Exception | None,
    ) -> bool:
        if gen != self._album_generation:
            return False

        self._fetching_page = False
        self.page_spinner.stop()
        self.page_spinner.set_visible(False)

        if err is not None:
            self._handle_error(err, retry_cb=self._fetch_next_page_async)
            return False

        if items:
            self.photo_store.splice(
                self.photo_store.get_n_items(),
                0,
                [PhotoRowObject(item) for item in items],
            )

        self._update_album_subtitle()

        if self.photo_store.get_n_items() == 0:
            album_name = self._current_album.title if self._current_album else "Album"
            self._show_status(
                f"{album_name} is Empty",
                "No photos or videos in this album.",
                icon_name="emblem-photos-symbolic",
            )
        else:
            self.content_stack.set_visible_child_name("grid")
            GLib.idle_add(self._maybe_fetch_more_for_viewport)
            if self.main_stack.get_visible_child_name() == "viewer":
                self._update_viewer_nav_buttons()

        return False

    def _update_album_subtitle(self) -> None:
        loaded = self.photo_store.get_n_items()
        pager = self._current_pager
        total = pager.total_count if pager else None
        if self._photo_filter_query:
            matched = self.filtered_model.get_n_items()
            if total is not None and not (pager and pager.exhausted):
                self.content_title.set_subtitle(
                    f"{matched} matches ({loaded:,} of {total:,} loaded)"
                )
            else:
                self.content_title.set_subtitle(f"{matched} matches of {loaded:,}")
            return

        if total is not None and total > loaded and not (pager and pager.exhausted):
            self.content_title.set_subtitle(f"{loaded:,} of {total:,} items")
        else:
            unit = "item" if loaded == 1 else "items"
            self.content_title.set_subtitle(f"{loaded:,} {unit}")

    def _on_grid_scrolled(self, adj: Gtk.Adjustment) -> None:
        self._maybe_fetch_more_for_viewport()

    def _maybe_fetch_more_for_viewport(self) -> bool:
        if self._fetching_page or self._current_pager is None or self._current_pager.exhausted:
            return False
        if self.content_stack.get_visible_child_name() != "grid":
            return False
        adj = self.grid_scroll.get_vadjustment()
        remaining = adj.get_upper() - (adj.get_value() + adj.get_page_size())
        if remaining <= THUMB_TILE_SIZE * 3:
            self._fetch_next_page_async()
        return False

    def _on_photo_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._photo_filter_query = entry.get_text().strip()
        self.photo_filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_album_subtitle()

    def _filter_photo_obj(self, obj: PhotoRowObject, _user_data: Any) -> bool:
        if not self._photo_filter_query:
            return True
        return obj.item.matches_query(self._photo_filter_query)

    # --- Virtualized Gtk.GridView Cell Factory ---

    def _on_tile_setup(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        overlay = Gtk.Overlay()
        overlay.add_css_class("photo-tile")
        overlay.set_overflow(Gtk.Overflow.HIDDEN)
        overlay.set_size_request(THUMB_TILE_SIZE, THUMB_TILE_SIZE)

        picture = Gtk.Picture()
        picture.set_content_fit(Gtk.ContentFit.COVER)
        picture.set_can_shrink(True)
        picture.set_size_request(THUMB_TILE_SIZE, THUMB_TILE_SIZE)
        overlay.set_child(picture)

        badge = Gtk.Label(visible=False)
        badge.add_css_class("photo-badge")
        badge.set_halign(Gtk.Align.END)
        badge.set_valign(Gtk.Align.START)
        overlay.add_overlay(badge)

        copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text="Copy photo as PNG (Ctrl+C)",
            visible=False,
        )
        copy_btn.add_css_class("tile-copy-btn")
        copy_btn.add_css_class("flat")
        copy_btn.set_halign(Gtk.Align.END)
        copy_btn.set_valign(Gtk.Align.END)
        overlay.add_overlay(copy_btn)

        state = _TileState(overlay, picture, badge, copy_btn)
        copy_btn.connect("clicked", self._on_tile_copy_clicked, state)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_tile_hover_enter, state)
        motion.connect("leave", self._on_tile_hover_leave, state)
        overlay.add_controller(motion)

        drag_source = Gtk.DragSource()
        drag_source.set_actions(Gdk.DragAction.COPY)
        drag_source.connect("prepare", self._on_tile_drag_prepare, state)
        overlay.add_controller(drag_source)

        list_item._tile_state = state  # type: ignore[attr-defined]
        list_item.set_child(overlay)

    def _on_tile_hover_enter(
        self, _ctrl: Gtk.EventControllerMotion, _x: float, _y: float, state: _TileState
    ) -> None:
        self._hovered_photo = state.photo_item
        if state.photo_item is not None and not state.photo_item.is_video:
            state.copy_btn.set_visible(True)
        else:
            state.copy_btn.set_visible(False)

    def _on_tile_hover_leave(
        self, _ctrl: Gtk.EventControllerMotion, state: _TileState
    ) -> None:
        if self._hovered_photo is state.photo_item:
            self._hovered_photo = None
        state.copy_btn.set_visible(False)

    def _on_tile_copy_clicked(self, _btn: Gtk.Button, state: _TileState) -> None:
        if state.photo_item is not None:
            self._copy_photo_to_clipboard(state.photo_item)

    def _on_tile_bind(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        state: _TileState = list_item._tile_state  # type: ignore[attr-defined]
        row_obj: PhotoRowObject = list_item.get_item()
        item = row_obj.item

        state.bind_token += 1
        token = state.bind_token
        state.photo_item = item
        state.copy_btn.set_visible(False)
        state.overlay.set_tooltip_text(f"{item.filename}\n{item.date_str}")

        if item.is_video:
            state.badge.set_text("VIDEO")
            state.badge.set_visible(True)
        elif item.is_live_photo:
            state.badge.set_text("LIVE")
            state.badge.set_visible(True)
        else:
            state.badge.set_visible(False)

        # 1. Fast path: already decoded in RAM LRU.
        mem_tex = self._thumb_mem_cache.get(item.photo_id)
        if mem_tex is not None:
            state.picture.set_paintable(mem_tex)
            return

        state.picture.set_paintable(None)

        # 2. On-demand background fetch (disk LRU first, then iCloud CDN).
        gen = self._album_generation

        def worker() -> tuple[Any | None, Exception | None]:
            if state.bind_token != token or gen != self._album_generation:
                return None, None
            cache_key = f"thumb:{item.photo_id}"
            raw = self.disk_cache.get(cache_key)
            if raw is None:
                if state.bind_token != token or gen != self._album_generation:
                    return None, None
                try:
                    raw, _ver = self.client.download_photo_bytes(item, quality="thumb")
                except Exception as exc:
                    return None, exc
                self.disk_cache.put(cache_key, raw)

            if state.bind_token != token or gen != self._album_generation:
                return None, None
            try:
                texture = bytes_to_gdk_texture(raw, max_edge=THUMB_TILE_SIZE * 2)
                self._thumb_mem_cache.put(item.photo_id, texture)
                return texture, None
            except Exception as exc:
                LOGGER.debug("Thumbnail decode failed for %s: %s", item.filename, exc)
                return None, None

        def done(fut: Future[tuple[Any | None, Exception | None]]) -> None:
            if fut.cancelled():
                return
            try:
                texture, err = fut.result()
            except Exception:
                return
            if err is not None:
                if isinstance(err, (AccessDeniedError, SessionExpiredError)):
                    GLib.idle_add(self._handle_error, err)
                return
            if texture is not None:
                GLib.idle_add(self._apply_tile_texture, state, token, texture)

        fut = self._thumb_pool.submit(worker)
        state.pending_future = fut
        fut.add_done_callback(done)

    def _apply_tile_texture(
        self, state: _TileState, token: int, texture: Any
    ) -> bool:
        if state.bind_token == token:
            state.picture.set_paintable(texture)
        return False

    def _on_tile_unbind(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        state: _TileState = list_item._tile_state  # type: ignore[attr-defined]
        state.bind_token += 1
        if state.pending_future is not None:
            state.pending_future.cancel()
            state.pending_future = None
        if self._hovered_photo is state.photo_item:
            self._hovered_photo = None
        state.photo_item = None
        state.picture.set_paintable(None)

    def _on_selection_changed(self, _model: Gtk.SingleSelection, _pspec: Any) -> None:
        selected = self.selection_model.get_selected_item()
        is_video = selected is not None and selected.item.is_video
        self.grid_copy_btn.set_visible(not is_video)
        self.grid_copy_btn.set_sensitive(selected is not None and not is_video)

    def _on_grid_activate(self, _grid: Gtk.GridView, position: int) -> None:
        self._open_viewer(position)

    # ------------------------------------------------------------------
    # Full Photo Viewer (Medium first, Original on request, Left/Right/Esc)
    # ------------------------------------------------------------------

    def _open_viewer(self, index: int) -> None:
        count = self.filtered_model.get_n_items()
        if index < 0 or index >= count:
            return

        row_obj: PhotoRowObject = self.filtered_model.get_item(index)
        item = row_obj.item
        self._viewer_index = index
        self._viewer_photo = item
        self._viewer_generation += 1
        self._viewer_loaded_quality = ""
        self.selection_model.set_selected(index)

        self.main_stack.set_visible_child_name("viewer")
        self._update_viewer_nav_buttons()

        # Show cached thumbnail immediately while medium image loads.
        cached_thumb = self._thumb_mem_cache.get(item.photo_id)
        self.viewer_picture.set_paintable(cached_thumb)

        self.viewer_orig_btn.set_visible(not item.is_video)
        self.viewer_orig_btn.set_label("Load Original")
        self.viewer_orig_btn.set_sensitive(not item.is_video)
        self.viewer_copy_btn.set_visible(not item.is_video)
        self._update_viewer_header(item, "Loading medium…")

        self._load_viewer_image(item, quality="medium")

    def _close_viewer(self) -> None:
        if self.main_stack.get_visible_child_name() != "viewer":
            return
        self._viewer_generation += 1
        self._viewer_photo = None
        self.viewer_spinner.stop()
        self.viewer_spinner.set_visible(False)
        self.viewer_picture.set_paintable(None)
        self.main_stack.set_visible_child_name("browser")

    def _viewer_step(self, delta: int) -> None:
        if self.main_stack.get_visible_child_name() != "viewer":
            return
        new_idx = self._viewer_index + delta
        count = self.filtered_model.get_n_items()
        if 0 <= new_idx < count:
            self._open_viewer(new_idx)
            # Pre-fetch next metadata page when nearing the end of loaded items.
            if new_idx >= count - 5:
                self._fetch_next_page_async()

    def _update_viewer_nav_buttons(self) -> None:
        count = self.filtered_model.get_n_items()
        self.viewer_prev_btn.set_sensitive(self._viewer_index > 0)
        self.viewer_next_btn.set_sensitive(0 <= self._viewer_index < count - 1)

    def _update_viewer_header(self, item: PhotoItem, quality_label: str) -> None:
        self.viewer_title.set_title(item.filename)
        parts = [item.date_str]
        if item.dimensions_str:
            parts.append(item.dimensions_str)
        if item.size_str:
            parts.append(item.size_str)
        if item.is_video:
            parts.append("Video still")
        elif item.is_live_photo:
            parts.append("Live Photo")
        if quality_label:
            parts.append(quality_label)
        self.viewer_title.set_subtitle(" • ".join(parts))

    def _load_viewer_original(self) -> None:
        item = self._viewer_photo
        if item is None or item.is_video:
            return
        self.viewer_orig_btn.set_sensitive(False)
        self.viewer_orig_btn.set_label("Loading Original…")
        self._load_viewer_image(item, quality="original")

    def _load_viewer_image(self, item: PhotoItem, quality: str) -> None:
        gen = self._viewer_generation
        self.viewer_spinner.set_visible(True)
        self.viewer_spinner.start()

        def worker() -> tuple[Any | None, str, Exception | None]:
            cache_key = (item.photo_id, quality)
            raw = self._viewer_mem_cache.get(cache_key)
            used_version = quality
            if raw is None:
                try:
                    raw, used_version = self.client.download_photo_bytes(
                        item, quality=quality
                    )
                except Exception as exc:
                    return None, quality, exc
                self._viewer_mem_cache.put(cache_key, raw)

            if gen != self._viewer_generation:
                return None, used_version, None

            try:
                max_edge = 2400 if quality == "medium" else 4096
                texture = bytes_to_gdk_texture(raw, max_edge=max_edge)
                return texture, used_version, None
            except Exception as exc:
                return None, used_version, exc

        def done(fut: Future[tuple[Any | None, str, Exception | None]]) -> None:
            texture, used_version, err = fut.result()
            GLib.idle_add(
                self._on_viewer_image_ready, gen, item, quality, used_version, texture, err
            )

        self._viewer_pool.submit(worker).add_done_callback(done)

    def _on_viewer_image_ready(
        self,
        gen: int,
        item: PhotoItem,
        requested_quality: str,
        used_version: str,
        texture: Any | None,
        err: Exception | None,
    ) -> bool:
        if gen != self._viewer_generation:
            return False

        self.viewer_spinner.stop()
        self.viewer_spinner.set_visible(False)

        if err is not None:
            if requested_quality == "original":
                self.viewer_orig_btn.set_label("Load Original")
                self.viewer_orig_btn.set_sensitive(True)
            self._handle_error(err)
            return False

        if texture is not None:
            self.viewer_picture.set_paintable(texture)

        if used_version == "original" or requested_quality == "original":
            self._viewer_loaded_quality = "original"
            self.viewer_orig_btn.set_label("Original Loaded")
            self.viewer_orig_btn.set_sensitive(False)
            self._update_viewer_header(item, "Original")
        else:
            self._viewer_loaded_quality = "medium"
            if not item.is_video:
                self.viewer_orig_btn.set_label("Load Original")
                self.viewer_orig_btn.set_sensitive(True)
            self._update_viewer_header(item, "Medium")

        return False

    # ------------------------------------------------------------------
    # Copy Image Data to Clipboard (PNG, HEIC supported)
    # ------------------------------------------------------------------

    def _copy_grid_selection(self) -> None:
        selected = self.selection_model.get_selected_item()
        if selected is not None:
            self._copy_photo_to_clipboard(selected.item)
        elif self._hovered_photo is not None:
            self._copy_photo_to_clipboard(self._hovered_photo)
        else:
            self.show_toast("Select or hover over a photo to copy it")

    def _copy_viewer_photo(self) -> None:
        if self._viewer_photo is not None:
            self._copy_photo_to_clipboard(self._viewer_photo)

    def _copy_photo_to_clipboard(self, item: PhotoItem) -> None:
        if item.is_video:
            self.show_toast(
                "Copy as PNG is for photos only — drag videos out to copy the video file"
            )
            return

        self.show_toast(f"Copying {item.filename}…", timeout=2)

        def worker() -> tuple[bytes | None, Exception | None]:
            # Fetch full original for images (so HEIC originals are decoded to crisp PNG).
            quality = "original"
            cache_key = (item.photo_id, quality)
            raw = self._viewer_mem_cache.get(cache_key)
            if raw is None:
                try:
                    raw, _ver = self.client.download_photo_bytes(item, quality=quality)
                except Exception as exc:
                    return None, exc
                self._viewer_mem_cache.put(cache_key, raw)

            try:
                png_bytes = to_png_bytes(raw)
                return png_bytes, None
            except Exception as exc:
                return None, exc

        def done(fut: Future[tuple[bytes | None, Exception | None]]) -> None:
            png_bytes, err = fut.result()
            GLib.idle_add(self._finish_clipboard_copy, item, png_bytes, err)

        self._viewer_pool.submit(worker).add_done_callback(done)

    def _finish_clipboard_copy(
        self, item: PhotoItem, png_bytes: bytes | None, err: Exception | None
    ) -> bool:
        if err is not None:
            self._handle_error(err)
            return False
        if not png_bytes:
            self.show_toast(f"Could not convert {item.filename} to PNG")
            return False

        # Prefer GTK4 native clipboard while the window is active; fall back to
        # wl-copy / xclip if the window lost focus during download or native fails.
        ok, method = copy_png_to_clipboard(
            png_bytes,
            gdk_display=self.get_display(),
            prefer_native=self.is_active(),
        )
        if ok:
            self.show_toast(f"Copied {item.filename} as PNG")
        else:
            self.show_toast(f"Clipboard copy failed: {method}", timeout=5)
        return False

    # ------------------------------------------------------------------
    # Drag-Out Export (Photo / Video -> File Manager)
    # ------------------------------------------------------------------

    def _make_drag_provider(
        self, source: Gtk.DragSource, item: PhotoItem | None
    ) -> Gdk.ContentProvider | None:
        if item is None or not self.client.is_connected:
            return None
        thumb = self._thumb_mem_cache.get(item.photo_id)
        if thumb is not None:
            source.set_icon(thumb, 32, 32)
        return LazyExportUriProvider(
            item=item,
            export_fn=lambda photo: self.client.export_original_file(
                photo, self.export_dir
            ),
            executor=self._transfer_pool,
            on_notice=lambda msg: self.show_toast(msg, timeout=3),
        )

    def _on_tile_drag_prepare(
        self,
        source: Gtk.DragSource,
        _x: float,
        _y: float,
        state: _TileState,
    ) -> Gdk.ContentProvider | None:
        return self._make_drag_provider(source, state.photo_item)

    def _on_viewer_drag_prepare(
        self,
        source: Gtk.DragSource,
        _x: float,
        _y: float,
    ) -> Gdk.ContentProvider | None:
        return self._make_drag_provider(source, self._viewer_photo)

    # ------------------------------------------------------------------
    # Drag-In Upload (Files -> Apple-compatible format -> iCloud Photos)
    # ------------------------------------------------------------------

    def _is_internal_drag(self, target: Gtk.DropTarget) -> bool:
        drop = target.get_current_drop()
        return drop is not None and drop.get_drag() is not None

    def _upload_target_label(self) -> str:
        if self._current_album is not None and not self._current_album.is_smart:
            return f"album “{self._current_album.title}”"
        return "iCloud Photos Library"

    def _on_drop_enter(
        self, target: Gtk.DropTarget, _x: float, _y: float
    ) -> Gdk.DragAction:
        if not self.client.is_connected or self._is_internal_drag(target):
            return Gdk.DragAction(0)
        self.drop_overlay_title.set_text(
            f"Drop photos or videos to upload to {self._upload_target_label()}"
        )
        self.drop_overlay_box.set_visible(True)
        return Gdk.DragAction.COPY

    def _on_drop_leave(self, _target: Gtk.DropTarget) -> None:
        self.drop_overlay_box.set_visible(False)

    def _on_files_dropped(
        self, target: Gtk.DropTarget, value: Any, _x: float, _y: float
    ) -> bool:
        self.drop_overlay_box.set_visible(False)
        if not self.client.is_connected or self._is_internal_drag(target):
            return False

        raw_files: list[Gio.File] = []
        if isinstance(value, Gdk.FileList):
            raw_files = list(value.get_files())
        elif isinstance(value, Gio.File):
            raw_files = [value]

        media_paths: list[Path] = []
        skipped = 0
        for gfile in raw_files:
            local_path = gfile.get_path()
            if not local_path:
                skipped += 1
                continue
            path = Path(local_path)
            if path.is_file() and classify_media(path) is not None:
                media_paths.append(path)
            else:
                skipped += 1

        if not media_paths:
            self.show_toast("No supported photo or video files were dropped", timeout=4)
            return False

        if skipped:
            self.show_toast(
                f"Queued {len(media_paths)} file(s) ({skipped} unsupported skipped)",
                timeout=3,
            )

        target_album = (
            self._current_album
            if self._current_album is not None and not self._current_album.is_smart
            else None
        )
        self._start_upload_batch(media_paths, target_album)
        return True

    def _set_upload_banner(self, text: str | None) -> bool:
        if text:
            self.upload_status_label.set_text(text)
            self.upload_spinner.start()
            self.upload_revealer.set_reveal_child(True)
        else:
            self.upload_spinner.stop()
            self.upload_revealer.set_reveal_child(False)
        return False

    def _start_upload_batch(
        self, paths: list[Path], target_album: AlbumInfo | None
    ) -> None:
        self._active_uploads += 1
        total = len(paths)
        target_name = target_album.title if target_album is not None else "Library"

        def worker() -> tuple[int, list[str], Exception | None]:
            uploaded = 0
            errors: list[str] = []
            fatal_err: Exception | None = None

            for idx, src in enumerate(paths, start=1):
                prefix = f"({idx}/{total})"
                prepared = None
                try:
                    prepared = prepare_for_icloud(
                        src,
                        on_status=lambda msg, p=prefix: GLib.idle_add(
                            self._set_upload_banner, f"{p} {msg}"
                        ),
                    )
                    suffix = f" ({prepared.note})" if prepared.converted else ""
                    GLib.idle_add(
                        self._set_upload_banner,
                        f"{prefix} Uploading {prepared.upload_path.name}{suffix} to {target_name}…",
                    )
                    self.client.upload_file(
                        prepared.upload_path, album_info=target_album
                    )
                    uploaded += 1
                except (AccessDeniedError, SessionExpiredError) as exc:
                    fatal_err = exc
                    break
                except (MediaConversionError, Exception) as exc:
                    LOGGER.warning("Upload failed for %s: %s", src.name, exc)
                    errors.append(f"{src.name}: {exc}")
                finally:
                    if prepared is not None:
                        prepared.cleanup()

            return uploaded, errors, fatal_err

        def done(fut: Future[tuple[int, list[str], Exception | None]]) -> None:
            uploaded, errors, fatal_err = fut.result()
            GLib.idle_add(
                self._on_upload_batch_finished,
                uploaded,
                errors,
                fatal_err,
                target_album,
            )

        self._set_upload_banner(f"Preparing {total} file(s) for upload…")
        self._upload_pool.submit(worker).add_done_callback(done)

    def _on_upload_batch_finished(
        self,
        uploaded: int,
        errors: list[str],
        fatal_err: Exception | None,
        target_album: AlbumInfo | None,
    ) -> bool:
        self._active_uploads = max(0, self._active_uploads - 1)
        if self._active_uploads == 0:
            self._set_upload_banner(None)

        if fatal_err is not None:
            self._handle_error(fatal_err)
            return False

        target_name = target_album.title if target_album is not None else "iCloud Photos"
        if uploaded > 0 and not errors:
            unit = "item" if uploaded == 1 else "items"
            self.show_toast(f"Uploaded {uploaded} {unit} to {target_name}", timeout=4)
        elif uploaded > 0 and errors:
            self.show_toast(
                f"Uploaded {uploaded}, {len(errors)} failed ({errors[0]})", timeout=6
            )
        elif errors:
            self.show_toast(f"Upload failed: {errors[0]}", timeout=6)

        # Refresh current album view if the uploaded item belongs to it.
        if uploaded > 0 and self._current_album is not None:
            cur = self._current_album
            should_refresh = (
                (target_album is not None and cur.album_id == target_album.album_id)
                or cur.title in ("All Photos", "Recents", "Videos")
            )
            if should_refresh:
                self._select_album(cur)

        return False

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _show_status(
        self,
        title: str,
        description: str,
        *,
        icon_name: str = "emblem-photos-symbolic",
        action_label: str | None = None,
        action_cb: Callable[[], None] | None = None,
    ) -> None:
        self.status_page.set_title(title)
        self.status_page.set_description(description)
        self.status_page.set_icon_name(icon_name)
        self._status_action_cb = action_cb
        if action_label and action_cb is not None:
            self.status_action_btn.set_label(action_label)
            self.status_action_btn.set_visible(True)
        else:
            self.status_action_btn.set_visible(False)
        self.content_stack.set_visible_child_name("status")

    def _on_status_action_clicked(self, _btn: Gtk.Button) -> None:
        if self._status_action_cb is not None:
            self._status_action_cb()

    def show_toast(self, title: str, timeout: int = 3) -> None:
        toast = Adw.Toast.new(title)
        toast.set_timeout(timeout)
        self.toast_overlay.add_toast(toast)

    def clear_caches(self) -> None:
        self.disk_cache.clear()
        if self.export_dir.exists():
            shutil.rmtree(self.export_dir, ignore_errors=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self._thumb_mem_cache.clear()
        self._viewer_mem_cache.clear()

    def _open_preferences(self) -> None:
        dlg = PreferencesDialog(self)
        dlg.present(self)

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self._album_generation += 1
        self._viewer_generation += 1
        self._thumb_pool.shutdown(wait=False, cancel_futures=True)
        self._viewer_pool.shutdown(wait=False, cancel_futures=True)
        self._transfer_pool.shutdown(wait=False, cancel_futures=True)
        self._upload_pool.shutdown(wait=False, cancel_futures=True)
        self._api_pool.shutdown(wait=False, cancel_futures=True)
        return False


class ICloudPhotosApp(Adw.Application):
    """Libadwaita application wrapper."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._window: ICloudPhotosWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(APP_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    def do_activate(self) -> None:
        if self._window is None:
            self._window = ICloudPhotosWindow(self)
        self._window.present()
