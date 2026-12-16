"""空间预检与归档清理。

策略（均在全局锁内、每批拼接前执行）：
1. 需求空间 = 本批源文件总大小 × SPACE_SAFETY_FACTOR；
2. 可用 < 需求 + MIN_FREE_SPACE_GB 时，才进入清理；
3. 清理候选严格限定为本工具生成的归档
   ``<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4``（目录日期必须等于文件名日期）；
4. 按录制时间升序（解析失败回退 mtime）逐个删除，每删一个重新 statvfs；
5. 保护集：本批源 + 本批目标 + 本轮已产出归档 + `protect_mtime_since` 之后修改过的文件
   （同一轮后续批次不得删掉前序批次刚生成的归档）；
6. 无收益保护：若 `可用 + Σ未被保护候选大小 < 需求`，一个都不删，返回 `insufficient_no_benefit`；
7. 绝不删除本批源文件、未合并片段、非本工具命名文件、机位目录之外的文件；
   CLEANUP_KEEP_DAYS > 0 时录制时间或 mtime 任一不早于 cutoff 即保护；
8. 候选耗尽仍不足则返回 ok=False，由调用方放弃本批并跳过本轮后续批次。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Iterable, List, Optional, Sequence

if __package__:
    from . import naming
else:  # pragma: no cover - 容器内扁平布局
    import naming  # type: ignore

LOGGER = logging.getLogger("xiaomi-camera-archiver.space")


def default_available_bytes(path: str) -> int:
    """可用字节数。Linux 用 statvfs（f_bavail * f_frsize，非特权用户可用空间）；
    无 statvfs 的开发环境降级到 shutil.disk_usage。
    """
    if hasattr(os, "statvfs"):
        stat = os.statvfs(path)
        return int(stat.f_bavail * stat.f_frsize)
    return int(shutil.disk_usage(path).free)


@dataclass
class ArchiveFile:
    """归档候选文件（严格匹配 ``<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4``）。

    path：文件实际路径；rel：相对机位根的三层相对路径；size：字节数；
    record_time：归档名解析出的录制小时（非法为 None）；mtime：修改时间 epoch 秒；
    camera_id：所属机位目录名。
    """

    path: str
    rel: str
    size: int
    record_time: Optional[datetime]
    mtime: float
    camera_id: str

    @property
    def sort_time(self) -> datetime:
        """清理排序时间：优先录制时间 record_time，解析失败回退 mtime 的 UTC+8 本地时间。"""
        if self.record_time is not None:
            return self.record_time
        return naming.epoch_to_local(self.mtime)


@dataclass
class SpaceDecision:
    """单批空间预检结果。

    ok：最终是否满足 required_bytes + min_free_bytes；required_bytes：本批需求空间；
    min_free_bytes：必须保留的最小空闲空间；available_before/available_after：清理前后可用字节；
    freed_bytes：本次清理释放字节；deleted：实际删除的归档路径；
    cleanup_attempted：是否进入清理阶段；
    reason：内部原因码（enough/dry_run/cleanup_disabled/insufficient_no_benefit/
    cleaned/insufficient/statvfs_error）。
    """

    ok: bool
    required_bytes: int
    min_free_bytes: int
    available_before: int
    available_after: int
    freed_bytes: int = 0
    deleted: List[str] = field(default_factory=list)
    cleanup_attempted: bool = False
    reason: str = ""


class SpaceManager:
    """空间预检与旧归档清理管理器。

    负责查询输出目录可用空间、枚举严格匹配本工具归档命名的旧归档，
    并在空间不足时按保护集与录制时间从旧到新删除归档，同时给出 SpaceDecision。
    """

    def __init__(
        self,
        cameras_root: str,
        available_bytes: Optional[Callable[[str], int]] = None,
        unlink: Optional[Callable[[str], None]] = None,
        log: logging.Logger = LOGGER,
    ) -> None:
        """初始化空间管理器（可用空间/删除/日志均可注入，默认使用系统实现）。"""
        self.cameras_root = cameras_root
        self._available = available_bytes or default_available_bytes
        self._unlink = unlink or os.unlink
        self.log = log

    def available(self, path: str) -> int:
        """返回指定路径所在文件系统的可用字节数（委托可注入实现）。"""
        return int(self._available(path))

    def _discover_cameras(self) -> List[str]:
        """枚举机位根下一级真实目录（跳过隐藏目录与 vidio）；读取失败告警并返回空列表。"""
        try:
            with os.scandir(self.cameras_root) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            self.log.warning("space_scan_error 扫描归档目录失败 root=%s error=%r", self.cameras_root, exc)
            return []
        result: List[str] = []
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name.startswith(".") or entry.name == "vidio":
                continue
            result.append(entry.name)
        return result

    def list_archives(self, camera_ids: Optional[Sequence[str]] = None) -> List[ArchiveFile]:
        """枚举所有严格匹配归档命名的文件（不递归，只看 <机位>/<YYYYMMDD>/<file>）。

        仅接受命名解析与目录日期严格一致的普通文件；目录不可读记 warning 跳过。
        """
        cameras = list(camera_ids) if camera_ids else self._discover_cameras()
        result: List[ArchiveFile] = []
        for camera_id in cameras:
            camera_dir = os.path.join(self.cameras_root, camera_id)
            if not os.path.isdir(camera_dir):
                continue
            try:
                with os.scandir(camera_dir) as iterator:
                    day_entries = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                self.log.warning("space_scan_error 扫描归档目录失败 dir=%s error=%r", camera_dir, exc)
                continue
            for day_entry in day_entries:
                try:
                    if not day_entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if not naming.DAY_DIR_PATTERN.match(day_entry.name):
                    continue
                try:
                    with os.scandir(day_entry.path) as iterator:
                        file_entries = sorted(iterator, key=lambda item: item.name)
                except OSError as exc:
                    self.log.warning("space_scan_error 扫描归档目录失败 dir=%s error=%r", day_entry.path, exc)
                    continue
                for file_entry in file_entries:
                    if not file_entry.name.endswith(".mp4"):
                        continue
                    rel = "{0}/{1}/{2}".format(camera_id, day_entry.name, file_entry.name)
                    parsed = naming.parse_archive_relpath(rel)
                    if parsed is None:
                        continue
                    try:
                        if not file_entry.is_file(follow_symlinks=False):
                            continue
                        stat_result = file_entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    result.append(
                        ArchiveFile(
                            path=file_entry.path,
                            rel=rel,
                            size=int(stat_result.st_size),
                            record_time=parsed.record_time,
                            mtime=float(stat_result.st_mtime),
                            camera_id=camera_id,
                        )
                    )
        return result

    def ensure_space(
        self,
        output_dir: str,
        required_bytes: int,
        min_free_bytes: int,
        cleanup_enabled: bool = True,
        keep_days: int = 0,
        now: Optional[datetime] = None,
        protected_paths: Iterable[str] = (),
        protect_mtime_since: Optional[float] = None,
        camera_ids: Optional[Sequence[str]] = None,
        dry_run: bool = False,
    ) -> SpaceDecision:
        """执行单批空间预检，必要时按录制时间从旧到新清理本工具生成的归档。

        策略步骤：
        1. 需求 need = required_bytes + min_free_bytes，读取输出目录可用空间；
           读取失败记 space_check 告警并返回 reason=statvfs_error；
        2. 可用 >= need 直接返回 enough；dry_run 返回 dry_run；未启用清理返回 cleanup_disabled；
        3. 枚举归档候选按 (sort_time, rel) 升序过滤保护项：protected_paths、
           protect_mtime_since 之后修改的文件、keep_days 截止时间（录制时间与 mtime
           任一不早于 cutoff 均保护）；
        4. 若 可用 + 全部未保护候选大小 < need，判定无收益，一个都不删并返回
           insufficient_no_benefit；
        5. 逐个 unlink 旧归档，每删一个重新读取可用空间，达到 need 即停；删除失败记
           cleanup_failed 并继续；重新读取空间失败记 space_check 告警后中止清理；
        6. 最终 ok 取决于 available_after >= need，reason 为 cleaned 或 insufficient。
        """
        required = max(0, int(required_bytes))
        min_free = max(0, int(min_free_bytes))
        need = required + min_free
        try:
            available = self.available(output_dir)
        except OSError as exc:
            self.log.warning(
                "space_check 空间预检失败 ok=false reason=statvfs_error dir=%s error=%r", output_dir, exc
            )
            return SpaceDecision(
                ok=False,
                required_bytes=required,
                min_free_bytes=min_free,
                available_before=0,
                available_after=0,
                reason="statvfs_error",
            )
        decision = SpaceDecision(
            ok=available >= need,
            required_bytes=required,
            min_free_bytes=min_free,
            available_before=available,
            available_after=available,
        )
        if decision.ok:
            decision.reason = "enough"
            return decision
        if dry_run:
            decision.reason = "dry_run"
            return decision
        if not cleanup_enabled:
            decision.reason = "cleanup_disabled"
            return decision

        decision.cleanup_attempted = True
        protected_abs = {os.path.abspath(path) for path in protected_paths}
        cutoff: Optional[datetime] = None
        if keep_days > 0 and now is not None:
            cutoff = now - timedelta(days=int(keep_days))
        candidates = sorted(
            self.list_archives(camera_ids), key=lambda item: (item.sort_time, item.rel)
        )
        eligible: List[ArchiveFile] = []
        possible = decision.available_after
        for candidate in candidates:
            if os.path.abspath(candidate.path) in protected_abs:
                continue
            # 本轮开始后写入的文件一律不删（防止删掉刚生成的归档）
            if protect_mtime_since is not None and float(candidate.mtime) >= float(protect_mtime_since):
                continue
            if cutoff is not None:
                # 录制时间或 mtime 任一不早于 cutoff 即保护
                if candidate.sort_time >= cutoff or naming.epoch_to_local(candidate.mtime) >= cutoff:
                    continue
            eligible.append(candidate)
            possible += candidate.size
        if possible < need:
            # 即使删光所有未被保护的候选也不够：一个都不删
            self.log.info(
                "cleanup_no_benefit 清理无收益，未删除任何文件 possible=%d need=%d candidates=%d",
                possible,
                need,
                len(eligible),
            )
            decision.freed_bytes = 0
            decision.reason = "insufficient_no_benefit"
            return decision
        freed = 0
        for candidate in eligible:
            if decision.available_after >= need:
                break
            try:
                self._unlink(candidate.path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.log.warning(
                    "cleanup_failed 删除旧归档失败 path=%s error=%r", candidate.path, exc
                )
                continue
            freed += candidate.size
            decision.deleted.append(candidate.path)
            try:
                decision.available_after = self.available(output_dir)
            except OSError as exc:
                self.log.warning(
                    "space_check 空间预检失败 ok=false reason=statvfs_error dir=%s error=%r", output_dir, exc
                )
                break
            self.log.info(
                "cleanup_deleted 已删除旧归档 path=%s size=%d freed=%d avail_after=%d",
                candidate.path,
                candidate.size,
                freed,
                decision.available_after,
            )
        decision.freed_bytes = freed
        decision.ok = decision.available_after >= need
        decision.reason = "cleaned" if decision.ok else "insufficient"
        return decision
