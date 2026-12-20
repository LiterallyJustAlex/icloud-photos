"""Entry point for `python -m icloud_photos`."""

from __future__ import annotations

import logging
import os
import sys


def main() -> int:
    log_level = os.environ.get("ICLOUD_PHOTOS_LOG", "WARNING").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.WARNING),
        format="%(levelname)s %(name)s: %(message)s",
    )

    from .app import ICloudPhotosApp

    app = ICloudPhotosApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
