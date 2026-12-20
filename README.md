# iCloud Photos Browser

A lightweight native **GTK4 + libadwaita** desktop browser for iCloud Photos on Arch Linux (Wayland & X11). Nothing is downloaded up front: albums fetch metadata only, thumbnails load lazily on screen (newest first), and only a size-capped LRU thumbnail cache is kept on disk.

## Features

- **Searchable Albums Sidebar:** Lists smart albums (`All Photos`, `Recents`, `Favorites`, `Live Photos`, `Screenshots`, `Videos`, `Panoramas`, `Bursts`, `Slo-mo`, `Time-lapse`, `Hidden`, `Recently Deleted`) and user albums with live search filtering.
- **Virtualized Lazy Grid:** Scrolls smoothly through libraries with thousands of photos; only visible thumbnails are downloaded in background threads, and queued fetches cancel if scrolled past.
- **Photo Viewer:** Opens Apple's medium preview first with one-click **Load Original**, Left/Right navigation, and Esc to return to your exact grid position.
- **Clipboard Copy (`Ctrl+C`):** Copies photos as **PNG** image data (including HEIC originals, with EXIF orientation applied) via GTK4's native clipboard, with automatic `wl-copy` (Wayland) / `xclip` (X11) fallback.
- **Drag-In Uploads:** Drag photos or videos onto the window to upload to your library (or the currently selected user album). Non-Apple formats (WebP, AVIF, BMP, TIFF, CMYK JPEG, WebM, MKV, AVI, non-H.264/AAC videos, etc.) are automatically converted to Apple-compatible JPEG/PNG or H.264/AAC MP4 before upload.
- **Drag-Out Export:** Drag any photo or video from the grid or viewer into your file manager to lazily stream the original file (`.HEIC`, `.JPG`, `.PNG`, `.MOV`, `.MP4`) into that folder.
- **In-Album Search (`Ctrl+F`):** Filter loaded items by filename or date.
- **Secure Auth & Persistent Sessions:** Uses `pyicloud` (SRP-6a) with GUI 2FA, persists trusted sessions so you aren't prompted every launch, and stores passwords exclusively in the system keyring (Freedesktop Secret Service / KWallet — never in a plain file).

## Prerequisite (iPhone)

Enable **"Access iCloud Data on the Web"** on your iPhone before signing in:

> **Settings → [Your Name] → iCloud → Access iCloud Data on the Web**

If it is disabled, Apple returns `ACCESS_DENIED` for Photos (the app detects this and shows a reminder with a Retry button).

## Installation (Arch Linux)

### From AUR

```bash
yay -S icloud-photos-browser
# or
paru -S icloud-photos-browser
```

### From Source (without system-wide `pip`)

1. Install system dependencies with `pacman`:

```bash
sudo pacman -S --needed \
  python python-gobject gtk4 libadwaita \
  python-pillow python-pillow-heif libheif \
  python-keyring python-secretstorage \
  ffmpeg wl-clipboard
```

*(On X11, install `xclip` instead of `wl-clipboard`. Make sure a Freedesktop Secret Service keyring such as `kwallet` or `gnome-keyring` is running if you want your password remembered securely.)*

2. Create a virtual environment that reuses the system packages and install the remaining Python dependencies:

```bash
git clone https://github.com/YOUR_GITHUB_USER/icloud-photos-browser.git
cd icloud-photos-browser
python -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
```

3. Launch the app:

```bash
./icloud-photos
```

To add it to your local app launcher manually:

```bash
install -Dm644 icloud-photos.png ~/.local/share/icons/hicolor/256x256/apps/io.github.icloud_photos_browser.png
sed "s|^Exec=.*|Exec=$(pwd)/icloud-photos|" icloud-photos.desktop > ~/.local/share/applications/io.github.icloud_photos_browser.desktop
```

## First-Run Sign-In

1. Launch **iCloud Photos**.
2. Sign in with your Apple ID and **primary Apple Account password** (app-specific passwords do not work with Apple's SRP authentication).
3. Enter the 6-digit 2FA verification code from your trusted Apple device (or SMS).
4. Subsequent launches reuse the trusted session without prompting for 2FA until Apple expires it.

## Shortcuts

- **Click thumbnail**: Open full viewer
- **Left / Right Arrow**: Previous / next photo in viewer
- **Esc**: Close viewer
- **Ctrl+C** (or **Copy** button, photos only): Copy photo as PNG to clipboard
- **Ctrl+F**: Filter loaded photos in the current album by filename or date
- **Ctrl+,**: Open Preferences (cache usage, configurable cache cap, clear cache, sign out)

## Data & Cache Locations

- **Config:** `~/.config/icloud-photos/config.json` (Apple ID and configurable `cache_max_mb`, default `1024`)
- **Session & trust tokens:** `~/.config/icloud-photos/session/` (`0700` permissions)
- **Password:** System keyring via Freedesktop Secret Service (`icloud-photos-browser`)
- **Thumbnail LRU cache:** `~/.cache/icloud-photos/thumbs/` (size-capped, default 1 GB)
- **Temporary drag-out exports:** `~/.cache/icloud-photos/exports/` (cleared automatically on next launch or via Clear Cache)

## Disclaimer & License

Released under the [MIT License](LICENSE).

*iCloud and Apple Photos are trademarks of Apple Inc. This project is an independent, unofficial client and is not affiliated with or endorsed by Apple Inc.*
