"""扫描、按小时分组、静默期与两轮稳定性判定、批次排序。

关键约束：
* 只有真实存在的片段才会进入分组；空小时/空天不产生任何组，也不告警。
* 可合并需要同时满足：静默期已过（含小时结束后静默期）、组内最新 mtime 已静默、
  以及该组 (size, mtime) 与上一轮扫描快照完全一致（首次见到的组只记基线）。
* 批次按小时从早到晚排序。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

if __package__:
    from . import naming
    from .naming import Clip
else:  # pragma: no cover - 容器内扁平布局
    import naming  # type: ignore
    from naming import Clip  # type: ignore

LOGGER = logging.getLogger("xiaomi-camera-archiver.planner")

GroupKey = Tuple[str, str]  # (camera_id, YYYYMMDDHH)
Signature = Tuple[Tuple[str, int, float], ...]


@dataclass
class ClipGroup:
    """同一机位同一小时键（YYYYMMDDHH）的片段集合。"""

    camera_id: str
    hour: str
    clips: List[Clip] = field(default_factory=list)

    @property
    def day(self) -> str:
        """日期部分 YYYYMMDD。"""
        return self.hour[:8]

    @property
    def hour_of_day(self) -> str:
        """两位小时 HH。"""
        return self.hour[8:10]

    @property
    def start(self) -> datetime:
        """组内最早录制开始时间。"""
        return min(clip.start for clip in self.clips)

    @property
    def total_size(self) -> int:
        """组内片段总字节数。"""
        return sum(int(clip.size) for clip in self.clips)

    @property
    def latest_mtime(self) -> float:
        """组内最新 mtime（epoch 秒）。"""
        return max(float(clip.mtime) for clip in self.clips)

    @property
    def hour_start(self) -> datetime:
        """小时键对应的小时起始 naive datetime（UTC+8）。"""
        return datetime.strptime(self.hour, "%Y%m%d%H")

    @property
    def hour_end(self) -> datetime:
        """小时结束时间（hour_start + 1 小时）。"""
        return self.hour_start + timedelta(hours=1)

    def sorted_clips(self) -> List[Clip]:
        """按 (录制开始时间, 路径) 排序的片段列表。"""
        return sorted(self.clips, key=lambda clip: (clip.start, clip.path))

    def signature(self) -> Signature:
        """组稳定性签名：排序后的 (path, size, mtime) 元组，用于两轮快照比较。"""
        return tuple(
            (clip.path, int(clip.size), float(clip.mtime)) for clip in self.sorted_clips()
        )


@dataclass
class ScanOutcome:
    """一轮扫描的结果汇总。"""

    groups: Dict[GroupKey, ClipGroup] = field(default_factory=dict)  # (camera_id, hour) -> 片段组
    file_counts: Dict[str, int] = field(default_factory=dict)  # 各机位成功解析的片段数
    unparsable: Dict[str, int] = field(default_factory=dict)  # 各机位无法解析的文件数
    hint_mismatch: Dict[str, int] = field(default_factory=dict)  # 各机位 HD 分/秒提示不一致数
    hour_dir_mismatch: Dict[str, int] = field(default_factory=dict)  # 各机位父小时目录与解析小时不一致数
    missing_cameras: List[str] = field(default_factory=list)  # 目录缺失的机位
    # 本轮实际存在并完成扫描的机位（missing_cameras 与未在白名单内的机位不包含）
    scanned_cameras: List[str] = field(default_factory=list)

    @property
    def total_files(self) -> int:
        """本轮成功解析的文件总数（file_counts 之和）。"""
        return sum(self.file_counts.values())


def discover_cameras(cameras_root: str) -> List[str]:
    """自动发现根下一级机位目录，跳过 vidio 与隐藏目录。"""
    try:
        with os.scandir(cameras_root) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        raise FileNotFoundError("无法列出机位根目录 {0}: {1}".format(cameras_root, exc))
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


def _iter_files(camera_dir: str) -> Iterator[Tuple[str, os.DirEntry]]:
    """遍历机位目录下的文件：目录本身一层 + 其直接子目录（小时目录）一层。"""
    try:
        with os.scandir(camera_dir) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        LOGGER.warning("scan_error 扫描机位目录失败 camera_dir=%s error=%r", camera_dir, exc)
        return
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False):
                yield camera_dir, entry
            elif entry.is_dir(follow_symlinks=False):
                if entry.name.startswith(".") or entry.name == naming.QUARANTINE_DIR_NAME:
                    continue
                try:
                    with os.scandir(entry.path) as sub_iterator:
                        sub_entries = sorted(sub_iterator, key=lambda item: item.name)
                except OSError as exc:
                    LOGGER.warning("scan_error 扫描机位目录失败 camera_dir=%s error=%r", entry.path, exc)
                    continue
                for sub_entry in sub_entries:
                    try:
                        if sub_entry.is_file(follow_symlinks=False):
                            yield entry.path, sub_entry
                    except OSError:
                        continue
        except OSError:
            continue


def _bump(counter: Dict[str, int], camera_id: str, amount: int = 1) -> None:
    """给计数器字典中指定机位累加计数（默认 +1）。"""
    counter[camera_id] = counter.get(camera_id, 0) + amount


def _scan_camera(camera_dir: str, camera_id: str, outcome: ScanOutcome) -> None:
    """扫描单个机位目录并填充 ScanOutcome。

    跳过隐藏文件/本工具产物/归档命名；stat 失败记 warning 并跳过；文件名无法解析
    计入 unparsable；成功片段计数，并统计 hint_mismatch 与父小时目录不一致
    （后者额外记 DEBUG），按 (camera_id, hour_key) 归入对应 ClipGroup。
    """
    for _dir_path, entry in _iter_files(camera_dir):
        name = entry.name
        if naming.is_skipped_file_name(name):
            continue
        try:
            stat_result = entry.stat(follow_symlinks=False)
        except OSError as exc:
            LOGGER.warning("stat_failed 读取文件状态失败 path=%s error=%r", entry.path, exc)
            continue
        clip = naming.clip_from_path(camera_id, entry.path, stat_result)
        if clip is None:
            _bump(outcome.unparsable, camera_id)
            continue
        _bump(outcome.file_counts, camera_id)
        if clip.hint_mismatch:
            _bump(outcome.hint_mismatch, camera_id)
        if clip.parent_hour is not None and clip.parent_hour != clip.hour_key:
            _bump(outcome.hour_dir_mismatch, camera_id)
            LOGGER.debug(
                "hour_dir_mismatch_file 文件所在小时目录与解析小时不一致 path=%s dir_hour=%s parsed_hour=%s",
                clip.path,
                clip.parent_hour,
                clip.hour_key,
            )
        key: GroupKey = (camera_id, clip.hour_key)
        group = outcome.groups.get(key)
        if group is None:
            group = ClipGroup(camera_id=camera_id, hour=clip.hour_key)
            outcome.groups[key] = group
        group.clips.append(clip)


def scan(cameras_root: str, camera_ids: Optional[Sequence[str]] = None) -> ScanOutcome:
    """扫描一轮。机位根不存在时抛 FileNotFoundError，由调用方记录 ERROR。

    camera_ids 为空时自动发现机位；目录不存在的机位记入 missing_cameras，
    实际扫描的机位记入 scanned_cameras；结束后按机位聚合告警小时目录不一致。
    """
    if not os.path.isdir(cameras_root):
        raise FileNotFoundError("机位根目录不存在: {0}".format(cameras_root))
    outcome = ScanOutcome()
    selected = list(camera_ids) if camera_ids else discover_cameras(cameras_root)
    for camera_id in selected:
        camera_dir = os.path.join(cameras_root, camera_id)
        if not os.path.isdir(camera_dir):
            outcome.missing_cameras.append(camera_id)
            continue
        outcome.scanned_cameras.append(camera_id)
        _scan_camera(camera_dir, camera_id, outcome)
    for camera_id in sorted(outcome.hour_dir_mismatch):
        LOGGER.warning(
            "hour_dir_mismatch 小时目录与解析小时不一致 camera=%s count=%d",
            camera_id,
            outcome.hour_dir_mismatch[camera_id],
        )
    return outcome


class Planner:
    """维护进程内 (size, mtime) 快照，用于两轮稳定性判定。"""

    def __init__(self, quiet_period_minutes: int) -> None:
        """记录静默期分钟数并初始化跨轮快照表（key=(camera_id, hour) -> signature）。"""
        self.quiet_period_minutes = int(quiet_period_minutes)
        self._snapshots: Dict[GroupKey, Signature] = {}

    def refresh(self, groups: Dict[GroupKey, ClipGroup]) -> Set[GroupKey]:
        """更新快照并返回本轮"与上一轮完全一致"的组键集合。"""
        stable: Set[GroupKey] = set()
        for key, group in groups.items():
            signature = group.signature()
            if self._snapshots.get(key) == signature:
                stable.add(key)
            self._snapshots[key] = signature
        for key in list(self._snapshots):
            if key not in groups:
                del self._snapshots[key]
        return stable

    def is_mergeable(self, group: ClipGroup, now: datetime, stable_keys: Set[GroupKey]) -> bool:
        """判定批次本轮是否可合并：先要求两轮快照一致（stable_keys），再满足时间条件。"""
        key: GroupKey = (group.camera_id, group.hour)
        if key not in stable_keys:
            return False
        return self.time_eligible(group, now)

    def time_eligible(self, group: ClipGroup, now: datetime) -> bool:
        """仅按时间判定（小时结束+静默期、组内最新 mtime 静默），不含快照稳定性。"""
        quiet = timedelta(minutes=self.quiet_period_minutes)
        if now < group.hour_end + quiet:
            return False
        # mtime 与 now 统一换算到固定 UTC+8，不依赖系统时区
        latest = naming.epoch_to_local(group.latest_mtime)
        if now - latest < quiet:
            return False
        return True

    def mergeable_batches(
        self,
        groups: Dict[GroupKey, ClipGroup],
        now: datetime,
        stable_keys: Set[GroupKey],
    ) -> List[ClipGroup]:
        """筛选本轮可合并批次（is_mergeable），按 (hour_start, camera_id) 升序排序。"""
        selected = [
            group for group in groups.values() if self.is_mergeable(group, now, stable_keys)
        ]
        selected.sort(key=lambda group: (group.hour_start, group.camera_id))
        return selected

    def eligible_batches(
        self, groups: Dict[GroupKey, ClipGroup], now: datetime
    ) -> List[ClipGroup]:
        """按时间已可合并的批次（不看两轮稳定性），仅用于 DRY_RUN 计划展示。"""
        selected = [group for group in groups.values() if self.time_eligible(group, now)]
        selected.sort(key=lambda group: (group.hour_start, group.camera_id))
        return selected


def matches_date_filter(hour: str, date_filter: str) -> bool:
    """判断小时键是否以日期过滤前缀开头（YYYYMMDD 或 YYYYMMDDHH）；空过滤返回 True。"""
    if not date_filter:
        return True
    return hour.startswith(date_filter)


def filter_by_date(groups: Dict[GroupKey, ClipGroup], date_filter: str) -> Dict[GroupKey, ClipGroup]:
    """按 CAMERA_DATE_FILTER 过滤分组字典；空过滤返回浅拷贝。"""
    if not date_filter:
        return dict(groups)
    return {
        key: group for key, group in groups.items() if matches_date_filter(group.hour, date_filter)
    }
