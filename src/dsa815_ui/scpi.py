"""SCPI transport over PyVISA (pyvisa-py backend, raw TCP socket on port 5555).

PyVISA is blocking, so every call runs in a worker thread. An asyncio.Lock keeps
coroutines in order, and a threading.Lock makes sure a call that is still running
in its thread (e.g. after its coroutine was cancelled) never overlaps with the next.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
from typing import Callable, TypeVar

import pyvisa
from pyvisa import constants
from pyvisa.errors import VisaIOError

log = logging.getLogger(__name__)
T = TypeVar("T")


class ScpiError(Exception):
    """Communication error. After this the connection is closed."""


class ScpiTimeout(ScpiError):
    """The instrument did not answer in time. The session has been reopened and is usable."""


class ScpiClient:
    """One VISA session to an instrument, e.g. TCPIP0::172.21.72.93::5555::SOCKET."""

    def __init__(self, host: str, port: int = 5555, timeout: float = 5.0, backend: str = "@py"):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.backend = backend
        self._rm: pyvisa.ResourceManager | None = None
        self._res = None  # pyvisa MessageBasedResource
        self._lock = asyncio.Lock()
        self._tlock = threading.Lock()

    @property
    def resource_name(self) -> str:
        return f"TCPIP0::{self.host}::{self.port}::SOCKET"

    @property
    def connected(self) -> bool:
        return self._res is not None

    # -- blocking helpers (run in a worker thread, hold _tlock) -------------
    def _open_sync(self) -> None:
        self._close_sync()
        if self._rm is None:
            self._rm = pyvisa.ResourceManager(self.backend)
        res = self._rm.open_resource(self.resource_name, open_timeout=int(self.timeout * 1000))
        err = self._socket_error(res)
        if err:
            res.close()
            raise OSError(err, os.strerror(err))
        res.read_termination = "\n"
        res.write_termination = "\n"
        res.timeout = int(self.timeout * 1000)
        res.chunk_size = 64 * 1024
        self._res = res

    @staticmethod
    def _socket_error(res) -> int:
        """pyvisa-py (<= 0.8) opens the socket non-blocking and never checks SO_ERROR,
        so a refused connection looks like a successful open. Check it here."""
        try:
            sock = res.visalib.sessions[res.session].interface
            return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        except Exception:  # noqa: BLE001 - other backends / internals changed: skip the check
            return 0

    def _close_sync(self) -> None:
        res, self._res = self._res, None
        if res is not None:
            try:
                res.close()
            except Exception:  # noqa: BLE001 - best effort on teardown
                pass

    def _close_all_sync(self) -> None:
        self._close_sync()
        rm, self._rm = self._rm, None
        if rm is not None:
            try:
                rm.close()
            except Exception:  # noqa: BLE001
                pass

    def _call_sync(self, what: str, fn: Callable[[object], T], timeout: float | None) -> T:
        with self._tlock:
            if self._res is None:
                raise ScpiError("not connected")
            res = self._res
            res.timeout = int((timeout or self.timeout) * 1000)
            try:
                return fn(res)
            except VisaIOError as exc:
                if exc.error_code == constants.StatusCode.error_timeout:
                    # A late reply would end up in front of the next answer. Reopening the
                    # session discards it; the instrument itself is still reachable.
                    log.warning("no reply to %r within %.1f s; reopening session", what, timeout or self.timeout)
                    try:
                        self._open_sync()
                    except Exception as reopen_exc:  # noqa: BLE001
                        self._close_sync()
                        raise ScpiError(f"connection lost after timeout on {what!r}: {reopen_exc}") from exc
                    raise ScpiTimeout(f"no reply to {what!r}") from exc
                self._close_sync()
                raise ScpiError(f"VISA error on {what!r}: {exc}") from exc
            except (OSError, ValueError) as exc:
                self._close_sync()
                raise ScpiError(f"I/O error on {what!r}: {exc}") from exc
            finally:
                if self._res is not None:
                    self._res.timeout = int(self.timeout * 1000)

    async def _run(self, what: str, fn: Callable[[object], T], timeout: float | None = None) -> T:
        async with self._lock:
            return await asyncio.to_thread(self._call_sync, what, fn, timeout)

    # -- public API ---------------------------------------------------------
    async def connect(self) -> None:
        def open_() -> None:
            with self._tlock:
                self._open_sync()
        try:
            async with self._lock:
                await asyncio.to_thread(open_)
        except Exception as exc:  # noqa: BLE001 - VisaIOError, OSError, ...
            raise ScpiError(f"cannot connect to {self.resource_name}: {exc}") from exc
        log.info("connected to %s", self.resource_name)

    async def close(self) -> None:
        def close_() -> None:
            with self._tlock:
                self._close_all_sync()
        await asyncio.to_thread(close_)

    async def write(self, command: str) -> None:
        log.debug(">> %s", command)
        await self._run(command, lambda r: r.write(command))

    async def query(self, command: str, timeout: float | None = None) -> str:
        reply = await self._run(command, lambda r: r.query(command), timeout)
        log.debug("<< %s", reply[:200])
        return reply.strip()

    async def query_block(self, command: str, timeout: float | None = None) -> str:
        """Query returning an IEEE 488.2 block (#<n><len><data>); returns the data part.

        In ASCII trace format the block contains no newline, so the reply is one line.
        """
        reply = (await self.query(command, timeout)).strip()
        if reply.startswith("#") and len(reply) > 2 and reply[1].isdigit():
            n = int(reply[1])
            if n:
                length = int(reply[2:2 + n])
                data = reply[2 + n:2 + n + length]
                if len(data) < length:
                    raise ScpiError(f"short block: expected {length} bytes, got {len(data)}")
                return data
            return reply[2:]
        return reply
