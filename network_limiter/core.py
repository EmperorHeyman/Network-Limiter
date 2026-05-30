"""GUI-free network limiting engine.

This module contains :class:`NetworkLimiter`, a pure-Python (no GUI / Qt)
per-process bandwidth throttling engine for Windows built on top of
``pydivert`` (WinDivert) and ``psutil``.

It can be used programmatically::

    from network_limiter import NetworkLimiter, find_pids_by_name

    limiter = NetworkLimiter()
    limiter.start()

    for pid in find_pids_by_name("chrome.exe"):
        limiter.set_limit(pid, down_kbs=500, up_kbs=100)

    # ... later ...
    limiter.clear_limit()
    limiter.stop()

Or as a context manager::

    with NetworkLimiter() as limiter:
        limiter.set_limit(1234, down_kbs=1000)
        ...

.. note::
   WinDivert requires Administrator privileges. The engine raises
   :class:`PermissionError` (delivered through ``on_error``) if it cannot
   open the WinDivert handle without elevation.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Callable, Optional

import psutil
import pydivert

#: WinDivert capture filter. Matches TCP/UDP, excluding loopback traffic.
FILTER = "(tcp or udp) and !loopback"

#: How often (seconds) the connection/PID maps are rebuilt.
CONNECTION_REFRESH_SECONDS = 1.0

#: How often (seconds) aggregated statistics are reported through ``on_stats``.
STATS_EMIT_SECONDS = 1.0

#: Upper bound (KB/s) accepted by :meth:`NetworkLimiter.set_limit`.
MAX_LIMIT_KBS = 2_000_000

#: Maximum number of rows reported in a single ``on_stats`` callback.
MAX_STATS_ROWS = 300


StatsCallback = Callable[[list[dict]], None]
StatusCallback = Callable[[str], None]
ErrorCallback = Callable[[str], None]
LimitsCallback = Callable[[dict], None]


def list_processes() -> list[dict]:
    """Return a snapshot of running processes.

    Each entry is a dict with ``pid`` (int) and ``name`` (str). Processes
    that vanish while iterating are skipped.
    """
    processes: list[dict] = []
    for proc in psutil.process_iter(attrs=["pid", "name"]):
        pid = proc.info.get("pid")
        if pid is None:
            continue
        processes.append({"pid": pid, "name": proc.info.get("name") or "unknown"})
    return processes


def find_pids_by_name(name: str) -> list[int]:
    """Return all PIDs whose process name matches ``name`` (case-insensitive).

    Matching is a substring match so ``"chrome"`` matches ``"chrome.exe"``.
    """
    needle = name.strip().lower()
    if not needle:
        return []
    return [
        proc["pid"]
        for proc in list_processes()
        if needle in proc["name"].lower()
    ]


class NetworkLimiter:
    """Per-process bandwidth throttling engine.

    The engine runs its capture/throttle loop on a background daemon thread.
    Limits can be added or removed at any time from any thread.

    :param packet_filter: WinDivert capture filter string.
    :param on_stats: Called roughly once per second with a list of per-process
        throughput dicts: ``{"pid", "name", "down_kbs", "up_kbs"}``.
    :param on_status: Called with human-readable status messages.
    :param on_error: Called with an error message if the capture loop fails.
    :param on_limits_changed: Called with the current limit map whenever limits
        are added or removed.

    .. warning::
       Callbacks are invoked from the engine's background thread. If you use
       them to update a GUI, marshal back to the UI thread yourself.
    """

    def __init__(
        self,
        packet_filter: str = FILTER,
        on_stats: Optional[StatsCallback] = None,
        on_status: Optional[StatusCallback] = None,
        on_error: Optional[ErrorCallback] = None,
        on_limits_changed: Optional[LimitsCallback] = None,
    ) -> None:
        self.packet_filter = packet_filter
        self.on_stats = on_stats
        self.on_status = on_status
        self.on_error = on_error
        self.on_limits_changed = on_limits_changed

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._handle = None
        self._thread: Optional[threading.Thread] = None
        self._limits: dict[int, dict[str, int | str]] = {}
        self._latest_stats: list[dict] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start the capture/throttle loop on a background thread.

        Does nothing if the engine is already running.
        """
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="NetworkLimiterWorker", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: Optional[float] = 5.0) -> None:
        """Signal the loop to stop and wait for the thread to finish.

        :param timeout: Maximum seconds to wait for the worker thread.
        """
        self._stop_event.set()
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        """Whether the capture loop thread is currently alive."""
        return self._thread is not None and self._thread.is_alive()

    def __enter__(self) -> "NetworkLimiter":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- limit management --------------------------------------------------

    def set_limit(
        self,
        pid: int,
        down_kbs: int = 0,
        up_kbs: int = 0,
        name: Optional[str] = None,
    ) -> None:
        """Apply a download/upload limit (in KB/s) to a process.

        A value of ``0`` means *unlimited* for that direction. If both
        directions are ``0`` the limit is removed entirely.

        :param pid: Target process id.
        :param down_kbs: Download cap in KB/s (0 = unlimited).
        :param up_kbs: Upload cap in KB/s (0 = unlimited).
        :param name: Optional friendly name stored alongside the limit.
        :raises ValueError: If a limit exceeds :data:`MAX_LIMIT_KBS`.
        """
        if down_kbs < 0 or up_kbs < 0:
            raise ValueError("Limits cannot be negative.")
        if down_kbs > MAX_LIMIT_KBS or up_kbs > MAX_LIMIT_KBS:
            raise ValueError(f"Limits cannot exceed {MAX_LIMIT_KBS} KB/s.")

        if down_kbs <= 0 and up_kbs <= 0:
            self.clear_limit(pid)
            return

        app_name = name or self._resolve_name(pid)
        with self._lock:
            self._limits[pid] = {
                "name": app_name,
                "down_kbs": down_kbs,
                "up_kbs": up_kbs,
                "down_bps": down_kbs * 1024,
                "up_bps": up_kbs * 1024,
            }

        self._emit_limits_changed()
        self._emit_status(
            f"Custom limit set for {app_name} (PID {pid}) - "
            f"Down: {down_kbs} KB/s, Up: {up_kbs} KB/s"
        )

    def clear_limit(self, pid: Optional[int] = None) -> None:
        """Remove the limit for ``pid``, or all limits when ``pid`` is ``None``."""
        with self._lock:
            if pid is None:
                self._limits.clear()
            else:
                self._limits.pop(pid, None)

        self._emit_limits_changed()
        if pid is None:
            self._emit_status("All limits removed. Monitoring only.")
        else:
            self._emit_status(f"Limit removed for PID {pid}.")

    def get_limits(self) -> dict[int, dict[str, int | str]]:
        """Return a copy of the currently active limits keyed by PID."""
        with self._lock:
            return {
                pid: {
                    "name": str(item.get("name", "")),
                    "down_kbs": int(item.get("down_kbs", 0)),
                    "up_kbs": int(item.get("up_kbs", 0)),
                }
                for pid, item in self._limits.items()
            }

    def get_stats(self) -> list[dict]:
        """Return the most recently reported per-process throughput rows.

        Each row is ``{"pid", "name", "down_kbs", "up_kbs"}``. The list is a
        copy of the latest ``on_stats`` payload (empty until the first report).
        """
        with self._lock:
            return list(self._latest_stats)

    @staticmethod
    def list_processes() -> list[dict]:
        """Convenience wrapper around :func:`list_processes`."""
        return list_processes()

    @staticmethod
    def find_pids_by_name(name: str) -> list[int]:
        """Convenience wrapper around :func:`find_pids_by_name`."""
        return find_pids_by_name(name)

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _resolve_name(pid: int) -> str:
        try:
            return psutil.Process(pid).name() or "unknown"
        except (psutil.Error, OSError):
            return "unknown"

    def _emit_status(self, message: str) -> None:
        if self.on_status is not None:
            self.on_status(message)

    def _emit_error(self, message: str) -> None:
        if self.on_error is not None:
            self.on_error(message)

    def _read_limit_for_pid(self, pid: Optional[int]) -> tuple[int, int]:
        if pid is None:
            return 0, 0
        with self._lock:
            limit = self._limits.get(pid)
            if not limit:
                return 0, 0
            return int(limit.get("down_bps", 0)), int(limit.get("up_bps", 0))

    def _emit_limits_changed(self) -> None:
        if self.on_limits_changed is None:
            return
        self.on_limits_changed(self.get_limits())

    def _build_endpoint_map(
        self,
    ) -> tuple[dict[tuple[str, int], int], dict[int, int], dict[int, str]]:
        endpoint_to_pid: dict[tuple[str, int], int] = {}
        port_to_pid: dict[int, int] = {}  # fallback for wildcard-bound UDP (QUIC/HTTP3)
        pid_to_name: dict[int, str] = {}

        for proc in psutil.process_iter(attrs=["pid", "name"]):
            pid = proc.info.get("pid")
            if pid is not None:
                pid_to_name[pid] = proc.info.get("name") or "unknown"

        for conn in psutil.net_connections(kind="inet"):
            if conn.pid and conn.laddr:
                endpoint_to_pid[(conn.laddr.ip, conn.laddr.port)] = conn.pid
                if conn.laddr.ip in ("0.0.0.0", "::", ""):
                    port_to_pid[conn.laddr.port] = conn.pid

        return endpoint_to_pid, port_to_pid, pid_to_name

    def _refresh_maps_if_needed(
        self,
        now: float,
        last_refresh: float,
        endpoint_to_pid: dict[tuple[str, int], int],
        port_to_pid: dict[int, int],
        pid_to_name: dict[int, str],
    ) -> tuple[float, dict[tuple[str, int], int], dict[int, int], dict[int, str]]:
        if now - last_refresh < CONNECTION_REFRESH_SECONDS:
            return last_refresh, endpoint_to_pid, port_to_pid, pid_to_name
        endpoints, ports, names = self._build_endpoint_map()
        return now, endpoints, ports, names

    @staticmethod
    def _packet_pid(
        packet,
        endpoint_to_pid: dict[tuple[str, int], int],
        port_to_pid: dict[int, int],
    ) -> Optional[int]:
        local_endpoint = (
            (packet.dst_addr, packet.dst_port)
            if packet.is_inbound
            else (packet.src_addr, packet.src_port)
        )
        pid = endpoint_to_pid.get(local_endpoint)
        if pid is None:
            # Fallback: match by port for wildcard-bound UDP sockets (QUIC/HTTP3)
            pid = port_to_pid.get(local_endpoint[1])
        return pid

    def _apply_throttle_if_needed(
        self,
        packet,
        pid: Optional[int],
        size: int,
        now: float,
        down_window_bytes: dict[int, int],
        down_window_start: dict[int, float],
        up_window_bytes: dict[int, int],
        up_window_start: dict[int, float],
    ) -> None:
        if pid is None:
            return

        down_bps, up_bps = self._read_limit_for_pid(pid)
        if packet.is_inbound:
            self._throttle_direction(
                pid, size, now, down_bps, down_window_bytes, down_window_start
            )
        else:
            self._throttle_direction(
                pid, size, now, up_bps, up_window_bytes, up_window_start
            )

    @staticmethod
    def _throttle_direction(
        pid: int,
        size: int,
        now: float,
        limit_bps: int,
        window_bytes: dict[int, int],
        window_start: dict[int, float],
    ) -> None:
        if limit_bps <= 0:
            return

        start = window_start.get(pid, now)
        current = window_bytes.get(pid, 0) + size
        elapsed = now - start
        expected_elapsed = current / limit_bps

        if elapsed < expected_elapsed:
            time.sleep(expected_elapsed - elapsed)

        if elapsed >= 2.0:
            window_bytes[pid] = 0
            window_start[pid] = time.perf_counter()
        else:
            window_bytes[pid] = current
            window_start[pid] = start

    @staticmethod
    def _record_stats(
        packet,
        pid: Optional[int],
        size: int,
        down_bytes: dict[int, int],
        up_bytes: dict[int, int],
    ) -> None:
        if pid is None:
            return
        if packet.is_inbound:
            down_bytes[pid] += size
        else:
            up_bytes[pid] += size

    def _emit_stats_if_due(
        self,
        now: float,
        last_emit: float,
        down_bytes: dict[int, int],
        up_bytes: dict[int, int],
        pid_to_name: dict[int, str],
    ) -> float:
        if now - last_emit < STATS_EMIT_SECONDS:
            return last_emit

        rows = []
        active_pids = set(down_bytes.keys()) | set(up_bytes.keys())
        for active_pid in active_pids:
            rows.append(
                {
                    "pid": active_pid,
                    "name": pid_to_name.get(active_pid, "unknown"),
                    "down_kbs": down_bytes.get(active_pid, 0) / 1024.0,
                    "up_kbs": up_bytes.get(active_pid, 0) / 1024.0,
                }
            )

        rows.sort(key=lambda r: r["down_kbs"] + r["up_kbs"], reverse=True)
        trimmed = rows[:MAX_STATS_ROWS]
        with self._lock:
            self._latest_stats = trimmed
        if self.on_stats is not None:
            self.on_stats(trimmed)
        down_bytes.clear()
        up_bytes.clear()
        return now

    def _run(self) -> None:
        endpoint_to_pid: dict[tuple[str, int], int] = {}
        port_to_pid: dict[int, int] = {}
        pid_to_name: dict[int, str] = {}
        down_bytes: dict[int, int] = defaultdict(int)
        up_bytes: dict[int, int] = defaultdict(int)
        down_window_bytes: dict[int, int] = {}
        down_window_start: dict[int, float] = {}
        up_window_bytes: dict[int, int] = {}
        up_window_start: dict[int, float] = {}

        last_refresh = 0.0
        last_emit = time.perf_counter()

        self._emit_status("Monitoring network traffic...")

        try:
            with pydivert.WinDivert(self.packet_filter) as handle:
                self._handle = handle

                for packet in handle:
                    if self._stop_event.is_set():
                        break

                    now = time.perf_counter()
                    size = len(packet.raw)

                    (
                        last_refresh,
                        endpoint_to_pid,
                        port_to_pid,
                        pid_to_name,
                    ) = self._refresh_maps_if_needed(
                        now,
                        last_refresh,
                        endpoint_to_pid,
                        port_to_pid,
                        pid_to_name,
                    )
                    pid = self._packet_pid(packet, endpoint_to_pid, port_to_pid)
                    self._record_stats(packet, pid, size, down_bytes, up_bytes)
                    self._apply_throttle_if_needed(
                        packet,
                        pid,
                        size,
                        now,
                        down_window_bytes,
                        down_window_start,
                        up_window_bytes,
                        up_window_start,
                    )

                    handle.send(packet)
                    last_emit = self._emit_stats_if_due(
                        now,
                        last_emit,
                        down_bytes,
                        up_bytes,
                        pid_to_name,
                    )
        except PermissionError:
            self._emit_error("Administrator privileges are required to use WinDivert.")
        except OSError as exc:
            if not self._stop_event.is_set():
                self._emit_error(f"WinDivert error: {exc}")
        finally:
            self._handle = None
