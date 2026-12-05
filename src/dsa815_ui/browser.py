"""Open a URL in the user's browser, including from inside WSL."""

from __future__ import annotations

import logging
import shutil
import subprocess
import webbrowser
from pathlib import Path

log = logging.getLogger(__name__)


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def open_browser(url: str) -> bool:
    """Open `url`; in WSL use the Windows default browser. Returns True on success."""
    if is_wsl():
        # Windows forwards localhost to WSL2, so the same URL works there.
        for cmd in (["wslview", url], ["explorer.exe", url],
                    ["cmd.exe", "/c", "start", "", url.replace("&", "^&")]):
            if shutil.which(cmd[0]):
                try:
                    # explorer.exe returns exit code 1 even on success, so don't check it.
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                    log.info("opened %s in the Windows browser", url)
                    return True
                except (OSError, subprocess.SubprocessError):
                    continue
    try:
        if webbrowser.open(url):
            log.info("opened %s in the browser", url)
            return True
    except webbrowser.Error:
        pass
    log.warning("could not open a browser; open %s manually", url)
    return False
