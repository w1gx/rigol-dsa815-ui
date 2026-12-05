"""Command line entry point: `dsa815-ui`."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

import uvicorn


def parse_target(text: str) -> tuple[str, int | None]:
    """'172.21.72.93' -> (host, None); '172.21.72.93:5555' -> (host, 5555)."""
    host, sep, port = text.rpartition(":")
    if sep and port.isdigit() and host and not host.endswith(":"):  # leave bare IPv6 alone
        return host.strip("[]"), int(port)
    return text.strip("[]"), None


def connect_from_env() -> str | None:
    """Default for --connect from DSA815_UI_CONNECT (used by the Docker deployment):
    unset/empty/'off' -> don't connect, 'saved' -> saved address, otherwise IP[:PORT]."""
    value = os.environ.get("DSA815_UI_CONNECT", "").strip()
    if value.lower() in ("", "off", "no", "false", "0"):
        return None
    return "" if value.lower() == "saved" else value


def main() -> None:
    p = argparse.ArgumentParser(description="Web UI for the Rigol DSA815 spectrum analyzer")
    p.add_argument("--host", default="127.0.0.1", help="address the web server binds to (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8000, help="web server port (default 8000)")
    p.add_argument("--open", action="store_true", help="open the UI in the browser after starting")
    p.add_argument("--connect", nargs="?", const="", default=connect_from_env(), metavar="IP[:PORT]",
                   help="connect to the analyzer at startup and start the live sweep; without a value "
                        "the saved address is used, with a value it is used and saved (port defaults to 5555). "
                        "Default from $DSA815_UI_CONNECT (IP[:PORT], 'saved' or 'off')")
    p.add_argument("--data-dir", type=Path, help="config/profiles/logs directory (default ~/.config/dsa815-ui)")
    p.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    a = p.parse_args()

    if a.data_dir:
        os.environ["DSA815_UI_HOME"] = str(a.data_dir)
    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from .app import create_app
    from .config import ConfigStore, ConnectionConfig

    try:
        store = ConfigStore()
        probe = store.base / ".write-test"
        probe.write_text("")
        probe.unlink()
    except OSError as exc:
        base = os.environ.get("DSA815_UI_HOME", "~/.config/dsa815-ui")
        p.exit(2, f"dsa815-ui: data directory {base} is not writable ({exc.strerror}) for uid {os.getuid()}.\n"
                  f"In Docker: make ./data owned by DSA815_UID/DSA815_GID from .env "
                  f"(e.g. sudo chown -R $(id -u):$(id -g) data).\n")
    if a.connect:  # an explicit address: store it so the UI and the next start use it too
        host, port = parse_target(a.connect)
        cfg = store.load()
        try:
            cfg.connection = ConnectionConfig(host=host, port=port or 5555, timeout=cfg.connection.timeout)
        except ValueError as exc:
            p.error(f"--connect: {exc}")
        store.save(cfg)

    browse_host = "localhost" if a.host in ("0.0.0.0", "::", "127.0.0.1") else a.host
    url = f"http://{browse_host}:{a.port}/"
    app = create_app(store, autoconnect=a.connect is not None, open_url=url if a.open else None)
    uvicorn.run(app, host=a.host, port=a.port, log_level=a.log_level)


if __name__ == "__main__":
    main()
