"""运行期状态：全局 flock、state.json、心跳文件。

* 锁：``STATE_DIR/archiver.lock`` 上 fcntl.flock 非阻塞独占；覆盖整轮。
  fcntl 不可用（Windows 开发环境）时降级为进程内 threading.Lock，仅本地测试用。
* state.json：只记录上次运行时间与统计计数，不参与正确性判断；损坏时重建。
* 心跳：``STATE_DIR/heartbeat``，供容器 HEALTHCHECK 用 python 检测新鲜度。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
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
    """默认 state.json 结构。

    * last_run_at：上次完成轮次的时间戳（ISO 字符串，初始 None）；
    * failures：连续失败记录，key 为 "<camera>|<YYYYMMDDHH>"，value 含
      count/last_reason/updated_at 及可选 next_retry_at/quarantined；
    * stats：累计统计（cycles/batches_merged/batches_failed/batches_backoff/
      sources_deleted/bytes_archived/bytes_freed/last_status）。
    """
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

    POSIX 使用 ``fcntl.flock`` 非阻塞独占文件锁；无 fcntl（Windows 开发环境）时
    降级为进程内 threading.Lock，仅本地测试有效。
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
        """非阻塞尝试获取整轮锁。

        无 fcntl 或 use_file_lock=False 时降级为进程内 threading.Lock（同路径共享）；
        文件锁模式会创建 STATE_DIR 与锁文件并 flock 非阻塞独占。
        返回 True 表示获取成功，False 表示锁被占用/打开失败（由调用方本轮跳过）。
        """
        if fcntl is None or not self.use_file_lock:
            with _PROCESS_LOCKS_GUARD:
                lock = _PROCESS_LOCKS.setdefault(self.path, threading.Lock())
            self._thread_lock = lock
            return lock.acquire(blocking=False)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            handle = open(self.path, "a+")
        except OSError as exc:
            self.log.warning("lock_open_failed 打开锁文件失败 path=%s error=%r", self.path, exc)
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        """释放 acquire() 获取的锁（线程锁或 flock 并关闭句柄）；未持锁时安全无操作。"""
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
    """state.json 持久化存储。

    负责读取/容错修复状态（缺失或损坏时回退默认值），以及通过临时文件+原子替换保存状态。
    """

    def __init__(self, state_dir: str, log: logging.Logger = LOGGER) -> None:
        """初始化状态文件路径与默认内存状态（需调用 load 读取磁盘）。"""
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, STATE_FILE_NAME)
        self.log = log
        self.data: Dict[str, Any] = default_state()

    def load(self) -> Dict[str, Any]:
        """读取 state.json 并补齐缺失字段；文件不存在时返回默认状态。

        读取/JSON 解析失败或顶层不是对象时记 state_corrupt 告警并回退默认状态；
        损坏的 failures 条目由 _sanitize_failures 丢弃，stats 缺失键补默认值。
        """
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            self.data = default_state()
            return self.data
        except (OSError, ValueError) as exc:
            self.log.warning("state_corrupt 状态文件损坏 path=%s error=%r", self.path, exc)
            self.data = default_state()
            return self.data
        if not isinstance(data, dict):
            self.log.warning("state_corrupt 状态文件损坏 path=%s reason=not_object", self.path)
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
        """原子保存 state.json（先写 .tmp 再 os.replace）。

        失败时记 state_save_failed 告警并返回 False，不抛异常。
        """
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.path + TMP_SUFFIX
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.log.warning("state_save_failed 状态文件保存失败 path=%s error=%r", self.path, exc)
            return False


class Heartbeat:
    """心跳文件管理器。

    负责原子刷新 STATE_DIR/heartbeat 的 mtime 与 epoch 时间戳，供容器 HEALTHCHECK 判断进程存活。
    """

    def __init__(self, state_dir: str, log: logging.Logger = LOGGER) -> None:
        """初始化心跳文件路径（STATE_DIR/heartbeat），供容器 HEALTHCHECK 检测新鲜度。"""
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, HEARTBEAT_FILE_NAME)
        self.log = log

    def touch(self) -> bool:
        """原子刷新心跳文件（写入当前 epoch 秒，先写 .tmp 再 os.replace）。

        供容器 HEALTHCHECK 判断进程存活；失败仅记 DEBUG 日志并返回 False，不影响主流程。
        """
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.path + TMP_SUFFIX
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(str(int(time.time())))
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.log.debug("heartbeat_failed 心跳刷新失败 path=%s error=%r", self.path, exc)
            return False
