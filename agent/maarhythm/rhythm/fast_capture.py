"""High-FPS screen capture backends (pure stdlib + NumPy for desktop & Android)."""

from __future__ import annotations

import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np

MRF1_MAGIC = b"MRF1"
MRF1_HEADER_STRUCT = struct.Struct("<4sHHHHQI")
MRF1_HEADER_BYTES = MRF1_HEADER_STRUCT.size  # 24 bytes
REMOTE_DEX_PATH = "/data/local/tmp/maarhythm_cap.dex"


@dataclass
class FramePacket:
    """Single captured BGR24 frame with monotonic host receipt timestamp."""

    bgr: np.ndarray
    capture_ts_ms: float
    raw_width: int
    raw_height: int
    device_ts_ms: float = 0.0


def parse_mrf1_header(header_bytes: bytes) -> tuple[int, int, int, int, int, int]:
    """Unpack a 24-byte MRF1 binary header into (w, h, raw_w, raw_h, ts_ns, payload_len)."""
    if len(header_bytes) != MRF1_HEADER_BYTES:
        raise ValueError(f"Expected {MRF1_HEADER_BYTES}-byte MRF1 header, got {len(header_bytes)}")
    magic, width, height, raw_w, raw_h, ts_ns, payload_len = MRF1_HEADER_STRUCT.unpack(header_bytes)
    if magic != MRF1_MAGIC:
        raise ValueError(f"Invalid MRF1 magic: {magic!r}")
    expected_len = int(width) * int(height) * 3
    if width <= 0 or height <= 0 or payload_len != expected_len:
        raise ValueError(
            f"Malformed MRF1 geometry w={width} h={height} payload_len={payload_len} expected={expected_len}"
        )
    return int(width), int(height), int(raw_w), int(raw_h), int(ts_ns), int(payload_len)


def resolve_cap_dex_path(explicit_path: Path | str | None = None) -> Path | None:
    """Locate bundled maarhythm_cap.dex across dev repo, staged bundle, and frozen EXE."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    cwd = Path.cwd().resolve()
    candidates.extend(
        [
            cwd / "libs" / "maarhythm_cap.dex",
            cwd / "assets" / "libs" / "maarhythm_cap.dex",
        ]
    )
    repo_root = Path(__file__).resolve().parents[3]
    candidates.extend(
        [
            repo_root / "assets" / "libs" / "maarhythm_cap.dex",
            repo_root / "libs" / "maarhythm_cap.dex",
        ]
    )
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir / "libs" / "maarhythm_cap.dex",
                exe_dir.parent / "libs" / "maarhythm_cap.dex",
            ]
        )

    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            return cand.resolve()
    return None


def extract_adb_target(controller: Any) -> tuple[str, str] | None:
    """Extract (adb_path, serial) from a MaaFramework AdbController if available."""
    if controller is None:
        return None
    raw_info = getattr(controller, "info", None)
    info = raw_info() if callable(raw_info) else raw_info
    if not isinstance(info, dict):
        return None
    if str(info.get("type", "")).strip().lower() != "adb":
        return None
    adb_path = str(info.get("adb_path", "")).strip()
    serial = str(info.get("adb_serial") or info.get("address") or "").strip()
    if not adb_path or not serial:
        return None
    return adb_path, serial


class FastFrameCapture(Protocol):
    """Unified streaming frame source for Android DEX capture, controller polling, or test stubs."""

    def start(self) -> None: ...

    def wait_for_frame(
        self,
        timeout_s: float = 1.0,
        after_seq: int = 0,
    ) -> tuple[int, FramePacket] | None: ...

    def latest(self) -> tuple[int, FramePacket | None]: ...

    def stats(self) -> dict[str, float]: ...

    def close(self) -> None: ...


class _LatestFrameSlot:
    """Lock + condition store keeping only the newest frame without queue lag."""

    def __init__(self, clock_ms: Callable[[], float]) -> None:
        self._clock_ms = clock_ms
        self._cond = threading.Condition()
        self._seq = 0
        self._packet: FramePacket | None = None
        self._recent_ts_ms: deque[float] = deque(maxlen=64)
        self._last_capture_ts_ms: float | None = None
        self._max_gap_ms: float = 0.0
        self._stalls: int = 0
        self._error: str = ""
        self._closed = False

    def publish(self, packet: FramePacket) -> None:
        with self._cond:
            self._seq += 1
            if self._last_capture_ts_ms is not None:
                gap_ms = max(0.0, float(packet.capture_ts_ms) - self._last_capture_ts_ms)
                if gap_ms > self._max_gap_ms:
                    self._max_gap_ms = gap_ms
                if gap_ms >= 800.0:
                    self._stalls += 1
            self._last_capture_ts_ms = float(packet.capture_ts_ms)
            self._packet = packet
            self._recent_ts_ms.append(packet.capture_ts_ms)
            self._cond.notify_all()

    def set_error(self, msg: str) -> None:
        with self._cond:
            self._error = msg
            self._cond.notify_all()

    def mark_closed(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def latest(self) -> tuple[int, FramePacket | None]:
        with self._cond:
            return self._seq, self._packet

    def wait_for_frame(
        self,
        timeout_s: float = 1.0,
        after_seq: int = 0,
    ) -> tuple[int, FramePacket] | None:
        deadline = self._clock_ms() + max(0.0, timeout_s * 1000.0)
        with self._cond:
            while not self._closed and self._seq <= after_seq:
                remaining_ms = deadline - self._clock_ms()
                if remaining_ms <= 0.0:
                    return None
                self._cond.wait(timeout=remaining_ms / 1000.0)
            if self._packet is not None and self._seq > after_seq:
                return self._seq, self._packet
            return None

    def stats(self) -> dict[str, float]:
        with self._cond:
            fps = 0.0
            if len(self._recent_ts_ms) >= 2:
                span_ms = self._recent_ts_ms[-1] - self._recent_ts_ms[0]
                if span_ms > 1.0:
                    fps = (len(self._recent_ts_ms) - 1) * 1000.0 / span_ms
            return {
                "seq": float(self._seq),
                "fps": fps,
                "max_gap_ms": round(self._max_gap_ms, 2),
                "stalls": float(self._stalls),
                "has_error": 1.0 if self._error else 0.0,
            }

    def last_error(self) -> str:
        with self._cond:
            return self._error


def _grab_controller_frame_raw(controller: Any) -> Any:
    if controller is None:
        return None
    if hasattr(controller, "post_screencap"):
        job = controller.post_screencap()
        if hasattr(job, "wait"):
            job.wait()
        if hasattr(job, "get"):
            try:
                frame = job.get()
                if frame is not None:
                    return frame
            except Exception:
                pass
    cached = getattr(controller, "cached_image", None)
    return cached() if callable(cached) else cached


def _read_exact(stream: Any, size: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _popen_hidden_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class AndroidDexFastCapture:
    """Streams MRF1 frames from MaaRhythmCap.dex over ADB exec-out at 30-45+ FPS."""

    _SERIAL_LOCKS_GUARD = threading.Lock()
    _SERIAL_LOCKS: dict[str, threading.Lock] = {}
    _PENDING_KILLS: dict[str, threading.Thread] = {}

    @classmethod
    def _serial_lock(cls, serial: str) -> threading.Lock:
        with cls._SERIAL_LOCKS_GUARD:
            lock = cls._SERIAL_LOCKS.get(serial)
            if lock is None:
                lock = threading.Lock()
                cls._SERIAL_LOCKS[serial] = lock
            return lock

    def _kill_remote_serialized(self) -> None:
        with self._serial_lock(self.serial):
            self._kill_remote_daemon()

    def __init__(
        self,
        adb_path: str,
        serial: str,
        dex_path: Path | str | None = None,
        short_side: int = 220,
        max_fps: int = 60,
        mode: str = "auto",
        clock_ms: Callable[[], float] | None = None,
    ) -> None:
        self.adb_path = str(adb_path)
        self.serial = str(serial)
        self.dex_path = resolve_cap_dex_path(dex_path)
        self.short_side = int(short_side)
        self.max_fps = int(max_fps)
        self.mode = str(mode)
        self._clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self._slot = _LatestFrameSlot(self._clock_ms)
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def clock_cache_key(self) -> str:
        """Stable monotonic-clock identity for reusing minimum transport delay across retries."""
        return f"dex:{self.serial}"

    def _ensure_remote_dex(self) -> None:
        if self.dex_path is None or not self.dex_path.is_file():
            raise FileNotFoundError("Missing maarhythm_cap.dex for fast ADB capture")
        expected_size = self.dex_path.stat().st_size
        check = subprocess.run(
            [self.adb_path, "-s", self.serial, "shell", f"stat -c %s {REMOTE_DEX_PATH} 2>/dev/null"],
            capture_output=True,
            text=True,
            timeout=5,
            **_popen_hidden_kwargs(),
        )
        remote_size_match = re.search(r"(\d+)", check.stdout.strip())
        if remote_size_match and int(remote_size_match.group(1)) == expected_size:
            return
        subprocess.run(
            [self.adb_path, "-s", self.serial, "push", str(self.dex_path), REMOTE_DEX_PATH],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            **_popen_hidden_kwargs(),
        )

    def _kill_remote_daemon(self) -> None:
        try:
            subprocess.run(
                [self.adb_path, "-s", self.serial, "shell", "pkill -f com.maarhythm.cap.MaaRhythmCap || true"],
                capture_output=True,
                timeout=3,
                **_popen_hidden_kwargs(),
            )
        except Exception:
            pass

    def start(self) -> None:
        if self._thread is not None:
            return
        with self._serial_lock(self.serial):
            pending = self._PENDING_KILLS.pop(self.serial, None)
        if pending is not None and pending.is_alive():
            pending.join(timeout=2.0)
        self._ensure_remote_dex()
        self._kill_remote_daemon()
        remote_cmd = (
            f"CLASSPATH={REMOTE_DEX_PATH} app_process /data/local/tmp "
            f"com.maarhythm.cap.MaaRhythmCap {self.short_side} {self.max_fps} {self.mode} 2>/dev/null"
        )
        self._proc = subprocess.Popen(
            [self.adb_path, "-s", self.serial, "exec-out", remote_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            **_popen_hidden_kwargs(),
        )
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader_loop, name="mrf-adb-cap", daemon=True)
        self._thread.start()

    def _reader_loop(self) -> None:
        proc = self._proc
        stdout = proc.stdout if proc is not None else None
        if stdout is None:
            self._slot.mark_closed()
            return
        try:
            while not self._stop.is_set():
                hdr = _read_exact(stdout, MRF1_HEADER_BYTES)
                if not hdr:
                    if not self._stop.is_set():
                        self._slot.set_error("ADB fast-capture stream EOF")
                    break
                w, h, raw_w, raw_h, ts_ns, plen = parse_mrf1_header(hdr)
                payload = _read_exact(stdout, plen)
                if not payload:
                    if not self._stop.is_set():
                        self._slot.set_error("ADB fast-capture frame truncated")
                    break
                now_ms = self._clock_ms()
                arr = np.frombuffer(payload, dtype=np.uint8).reshape((h, w, 3)).copy()
                self._slot.publish(
                    FramePacket(
                        bgr=arr,
                        capture_ts_ms=now_ms,
                        raw_width=raw_w,
                        raw_height=raw_h,
                        device_ts_ms=float(ts_ns) / 1_000_000.0,
                    )
                )
        except Exception as exc:
            self._slot.set_error(str(exc))
        finally:
            self._slot.mark_closed()

    def wait_for_frame(
        self,
        timeout_s: float = 1.0,
        after_seq: int = 0,
    ) -> tuple[int, FramePacket] | None:
        return self._slot.wait_for_frame(timeout_s=timeout_s, after_seq=after_seq)

    def latest(self) -> tuple[int, FramePacket | None]:
        return self._slot.latest()

    def stats(self) -> dict[str, float]:
        return self._slot.stats()

    def last_error(self) -> str:
        return self._slot.last_error()

    def close(self) -> None:
        self._stop.set()
        self._slot.mark_closed()
        proc = self._proc
        self._proc = None
        if proc is not None:
            # Terminate the child process before closing stdout on Windows so any concurrent
            # blocking ReadFile() receives EOF instead of deadlocking FileIO.close().
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        if proc is not None and (thread is None or not thread.is_alive()):
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
        # Clean up the Android app_process asynchronously so close() returns immediately
        # before timed note playback while the next start() still serializes on cleanup.
        kill_thread = threading.Thread(
            target=self._kill_remote_serialized,
            name="mrf-adb-kill",
            daemon=True,
        )
        with self._serial_lock(self.serial):
            self._PENDING_KILLS[self.serial] = kill_thread
        kill_thread.start()


def _is_android_agent_runtime() -> bool:
    return hasattr(sys, "getandroidapilevel") or bool(os.environ.get("PYTHON_SERVICE_ARGUMENT"))


class AndroidNativeSocketFastCapture:
    """Streams MRF1 frames directly over loopback TCP from libmfabridge inside single-APK mode."""

    def __init__(
        self,
        controller: Any = None,
        host: str = "127.0.0.1",
        port: int = 17923,
        clock_ms: Callable[[], float] | None = None,
    ) -> None:
        self._controller = controller
        self.host = str(host)
        self.port = int(port)
        self._clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self._slot = _LatestFrameSlot(self._clock_ms)
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._raw_wh: tuple[int, int] | None = None

    @property
    def clock_cache_key(self) -> str:
        """Stable monotonic-clock identity for reusing minimum transport delay across retries."""
        return f"mrf1_tcp:{self.host}:{self.port}"

    def _resolve_raw_size(self, rw: int, rh: int) -> tuple[int, int]:
        if self._raw_wh is not None:
            cw, ch = self._raw_wh
            if (rw >= rh and cw < ch) or (rh > rw and cw > ch):
                return ch, cw
            return cw, ch
        return rw, rh

    def start(self) -> None:
        if self._thread is not None:
            return
        res = getattr(self._controller, "resolution", None)
        if isinstance(res, tuple) and len(res) == 2 and res[0] > 0 and res[1] > 0:
            self._raw_wh = (int(res[0]), int(res[1]))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1.5)
        sock.connect((self.host, self.port))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(0.5)
        self._sock = sock
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader_loop, name="mrf-native-cap", daemon=True)
        self._thread.start()

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int, stop_event: threading.Event) -> bytes:
        buf = bytearray(size)
        view = memoryview(buf)
        got = 0
        while got < size:
            if stop_event.is_set():
                return b""
            try:
                n = sock.recv_into(view[got:], size - got)
            except socket.timeout:
                continue
            if n <= 0:
                return b""
            got += n
        return bytes(buf)

    def _reader_loop(self) -> None:
        sock = self._sock
        if sock is None:
            self._slot.mark_closed()
            return
        try:
            while not self._stop.is_set():
                hdr = self._recv_exact(sock, MRF1_HEADER_BYTES, self._stop)
                if not hdr:
                    if not self._stop.is_set():
                        self._slot.set_error("Native fast-capture stream EOF")
                    break
                w, h, raw_w, raw_h, ts_ns, plen = parse_mrf1_header(hdr)
                payload = self._recv_exact(sock, plen, self._stop)
                if not payload:
                    if not self._stop.is_set():
                        self._slot.set_error("Native fast-capture frame truncated")
                    break
                now_ms = self._clock_ms()
                rw, rh = self._resolve_raw_size(raw_w, raw_h)
                arr = np.frombuffer(payload, dtype=np.uint8).reshape((h, w, 3)).copy()
                self._slot.publish(
                    FramePacket(
                        bgr=arr,
                        capture_ts_ms=now_ms,
                        raw_width=rw,
                        raw_height=rh,
                        device_ts_ms=float(ts_ns) / 1_000_000.0,
                    )
                )
        except Exception as exc:
            if not self._stop.is_set():
                self._slot.set_error(str(exc))
        finally:
            self._slot.mark_closed()

    def wait_for_frame(
        self,
        timeout_s: float = 1.0,
        after_seq: int = 0,
    ) -> tuple[int, FramePacket] | None:
        return self._slot.wait_for_frame(timeout_s=timeout_s, after_seq=after_seq)

    def latest(self) -> tuple[int, FramePacket | None]:
        return self._slot.latest()

    def stats(self) -> dict[str, float]:
        return self._slot.stats()

    def last_error(self) -> str:
        return self._slot.last_error()

    def close(self) -> None:
        self._stop.set()
        self._slot.mark_closed()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None


class ControllerFrameCapture:
    """Polling capture over MaaFramework controller (threaded on desktop, single-threaded under Android Agent)."""

    def __init__(
        self,
        controller: Any,
        poll_interval_s: float = 0.002,
        clock_ms: Callable[[], float] | None = None,
        threaded: bool | None = None,
    ) -> None:
        self._controller = controller
        self._poll_interval_s = max(0.0, poll_interval_s)
        self._clock_ms = clock_ms or (lambda: time.perf_counter() * 1000.0)
        self._threaded = (not _is_android_agent_runtime()) if threaded is None else bool(threaded)
        self._slot = _LatestFrameSlot(self._clock_ms)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._raw_wh: tuple[int, int] | None = None
        self._last_bgr: np.ndarray | None = None
        self._last_publish_ms: float = 0.0

    def _resolve_raw_size(self, h: int, w: int) -> tuple[int, int]:
        if self._raw_wh is not None:
            return self._raw_wh
        res = getattr(self._controller, "resolution", None)
        if isinstance(res, tuple) and len(res) == 2 and res[0] > 0 and res[1] > 0:
            rw, rh = int(res[0]), int(res[1])
            # Align orientation with captured frame dimensions.
            if (w >= h and rw < rh) or (h > w and rw > rh):
                rw, rh = rh, rw
            self._raw_wh = (rw, rh)
            return self._raw_wh
        return w, h

    def _capture_once(self) -> bool:
        t0 = self._clock_ms()
        frame = _grab_controller_frame_raw(self._controller)
        now_ms = self._clock_ms()
        frame_ts_ms = t0 if not self._threaded else now_ms
        if isinstance(frame, np.ndarray) and frame.ndim == 3 and frame.shape[2] >= 3 and frame.size > 0:
            fh, fw = frame.shape[:2]
            rw, rh = self._resolve_raw_size(fh, fw)
            step = max(1, min(fh, fw) // 220) if min(fh, fw) > 360 else 1
            bgr = np.ascontiguousarray(frame[::step, ::step, :3]) if step > 1 else frame[:, :, :3]
            if (
                self._last_bgr is not None
                and bgr.shape == self._last_bgr.shape
                and (now_ms - self._last_publish_ms) < 120.0
                and np.array_equal(bgr, self._last_bgr)
            ):
                return False
            self._last_bgr = bgr.copy()
            self._last_publish_ms = now_ms
            self._slot.publish(
                FramePacket(
                    bgr=bgr,
                    capture_ts_ms=frame_ts_ms,
                    raw_width=rw,
                    raw_height=rh,
                    device_ts_ms=frame_ts_ms,
                )
            )
            return True
        return False

    def start(self) -> None:
        self._stop.clear()
        if not self._threaded:
            return
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._poll_loop, name="mrf-ctrl-cap", daemon=True)
        self._thread.start()

    def _poll_loop(self) -> None:
        try:
            while not self._stop.is_set():
                self._capture_once()
                if self._poll_interval_s > 0.0:
                    self._stop.wait(self._poll_interval_s)
        except Exception as exc:
            self._slot.set_error(str(exc))
        finally:
            self._slot.mark_closed()

    def wait_for_frame(
        self,
        timeout_s: float = 1.0,
        after_seq: int = 0,
    ) -> tuple[int, FramePacket] | None:
        if not self._threaded:
            seq, pkt = self._slot.latest()
            if pkt is not None and seq > after_seq:
                return seq, pkt
            deadline = self._clock_ms() + max(0.0, timeout_s * 1000.0)
            while not self._stop.is_set():
                try:
                    if self._capture_once():
                        seq, pkt = self._slot.latest()
                        if pkt is not None and seq > after_seq:
                            return seq, pkt
                except Exception as exc:
                    self._slot.set_error(str(exc))
                    return None
                remaining_ms = deadline - self._clock_ms()
                if remaining_ms <= 0.0:
                    return None
                self._stop.wait(min(max(0.005, self._poll_interval_s), remaining_ms / 1000.0))
            return None
        return self._slot.wait_for_frame(timeout_s=timeout_s, after_seq=after_seq)

    def latest(self) -> tuple[int, FramePacket | None]:
        return self._slot.latest()

    def stats(self) -> dict[str, float]:
        return self._slot.stats()

    def last_error(self) -> str:
        return self._slot.last_error()

    def close(self) -> None:
        self._stop.set()
        self._slot.mark_closed()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None


def create_fast_capture(
    controller: Any,
    *,
    short_side: int = 220,
    max_fps: int = 60,
    dex_path: Path | str | None = None,
    startup_timeout_s: float = 2.5,
    clock_ms: Callable[[], float] | None = None,
) -> FastFrameCapture:
    """Create the fastest working capture source for controller (DEX for ADB, FramePool for Win32)."""
    target = extract_adb_target(controller)
    resolved_dex = resolve_cap_dex_path(dex_path)
    if target is not None and resolved_dex is not None:
        adb_path, serial = target
        dex_cap = AndroidDexFastCapture(
            adb_path=adb_path,
            serial=serial,
            dex_path=resolved_dex,
            short_side=short_side,
            max_fps=max_fps,
            clock_ms=clock_ms,
        )
        try:
            dex_cap.start()
            first = dex_cap.wait_for_frame(timeout_s=startup_timeout_s, after_seq=0)
            if first is not None:
                return dex_cap
            dex_cap.close()
        except Exception:
            dex_cap.close()

    if target is None and _is_android_agent_runtime():
        native_cap = AndroidNativeSocketFastCapture(controller=controller, clock_ms=clock_ms)
        try:
            native_cap.start()
            first = native_cap.wait_for_frame(timeout_s=1.0, after_seq=0)
            if first is not None:
                return native_cap
            native_cap.close()
        except Exception:
            native_cap.close()

    ctrl_cap = ControllerFrameCapture(controller=controller, clock_ms=clock_ms)
    ctrl_cap.start()
    return ctrl_cap
