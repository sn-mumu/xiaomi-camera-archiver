"""运行期状态：全局 flock、state.json、心跳文件。

* 锁：``STATE_DIR/archiver.lock`` 上 fcntl.flock 非阻塞独占；覆盖整轮。
  fcntl 不可用（Windows 开发环境）时降级为进程内 threading.Lock，仅本地测试用。
* state.json：只记录上次运行时间与统计计数，不参与正确性判断；损坏时重建。
* 心跳：``STATE_DIR/heartbeat``，供容器 HEALTHCHECK 用 python 检测新鲜度。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

LOGGER = logging.getLogger("xiaomi-camera-archiver.store")

try:  # POSIX
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows 开发环境
    fcntl = None  # type: ignore

_PROCESS_LOCKS: Dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()

STATE_FILE_NAME = "state.json"
LOCK_FILE_NAME = "archiver.lock"
HEARTBEAT_FILE_NAME = "heartbeat"
TMP_SUFFIX = ".tmp"


def default_state() -> Dict[str, Any]:
    return {
        "last_run_at": None,
        # 连续失败计数：key = "<camera>|<YYYYMMDDHH>"
        "failures": {},
        "stats": {
            "cycles": 0,
            "batches_merged": 0,
            "batches_failed": 0,
            "batches_backoff": 0,
            "sources_deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": 0,
            "last_status": "",
        },
    }


def _sanitize_failures(raw: Any) -> Dict[str, Dict[str, Any]]:
    """容错重建连续失败记录（损坏条目直接丢弃，不影响主流程）。"""
    if not isinstance(raw, dict):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        try:
            count = int(value.get("count", 0) or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        entry: Dict[str, Any] = {
            "count": count,
            "last_reason": str(value.get("last_reason", "") or ""),
            "updated_at": str(value.get("updated_at", "") or ""),
        }
        retry_at = value.get("next_retry_at")
        if isinstance(retry_at, (int, float)) and float(retry_at) > 0:
            entry["next_retry_at"] = float(retry_at)
        if bool(value.get("quarantined", False)):
            entry["quarantined"] = True
        result[str(key)] = entry
    return result


class GlobalLock:
    """整轮互斥锁。acquire() 返回 False 表示拿不到锁（本轮跳过）。

    use_file_lock=False 时不碰磁盘（不建 STATE_DIR、不建 lock 文件），
    降级为进程内 threading.Lock，供 DRY_RUN 保持“仅写日志”的只读语义。
    """

    def __init__(
        self, path: str, log: logging.Logger = LOGGER, use_file_lock: bool = True
    ) -> None:
        self.path = os.path.abspath(path)
        self.log = log
        self.use_file_lock = bool(use_file_lock)
        self.mode = "flock" if (fcntl is not None and self.use_file_lock) else "thread"
        self._handle = None
        self._thread_lock: Optional[threading.Lock] = None

    def acquire(self) -> bool:
        if fcntl is None or not self.use_file_lock:
            with _PROCESS_LOCKS_GUARD:
                lock = _PROCESS_LOCKS.setdefault(self.path, threading.Lock())
            self._thread_lock = lock
            return lock.acquire(blocking=False)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            handle = open(self.path, "a+")
        except OSError as exc:
            self.log.warning("lock_open_failed path=%s error=%r", self.path, exc)
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._thread_lock is not None:
            try:
                self._thread_lock.release()
            except RuntimeError:
                pass
            self._thread_lock = None
            return
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        except OSError:
            pass
        finally:
            handle.close()


class StateStore:
    def __init__(self, state_dir: str, log: logging.Logger = LOGGER) -> None:
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, STATE_FILE_NAME)
        self.log = log
        self.data: Dict[str, Any] = default_state()

    def load(self) -> Dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            self.data = default_state()
            return self.data
        except (OSError, ValueError) as exc:
            self.log.warning("state_corrupt path=%s error=%r", self.path, exc)
            self.data = default_state()
            return self.data
        if not isinstance(data, dict):
            self.log.warning("state_corrupt path=%s reason=not_object", self.path)
            self.data = default_state()
            return self.data
        defaults = default_state()
        stats = data.get("stats")
        if not isinstance(stats, dict):
            stats = {}
        for key, value in defaults["stats"].items():
            stats.setdefault(key, value)
        data["stats"] = stats
        data.setdefault("last_run_at", defaults["last_run_at"])
        data["failures"] = _sanitize_failures(data.get("failures"))
        self.data = data
        return self.data

    def save(self) -> bool:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.path + TMP_SUFFIX
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.log.warning("state_save_failed path=%s error=%r", self.path, exc)
            return False


class Heartbeat:
    def __init__(self, state_dir: str, log: logging.Logger = LOGGER) -> None:
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, HEARTBEAT_FILE_NAME)
        self.log = log

    def touch(self) -> bool:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.path + TMP_SUFFIX
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(str(int(time.time())))
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.log.debug("heartbeat_failed path=%s error=%r", self.path, exc)
            return False
