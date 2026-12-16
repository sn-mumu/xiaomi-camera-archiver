"""文件名解析、小时键与归档命名。

两类机位命名规则：
* 1080p（607ea4c67336）：``^(\d{2})M(\d{2})S_(\d{10})\.mp4$``
  第 3 段是录制起始 epoch 秒；第 1/2 段是起始分/秒，仅用于一致性校验。
  epoch -> 本地时间使用固定 UTC+8 偏移（中国无夏令时），不依赖 tzdata。
* 4K（E4AAECF565A0）：``^00_(\d{14})_(\d{14})\.mp4$``，两段都是本地时间 YYYYMMDDHHMMSS。

归档命名：``<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4``，同名已存在时依次尝试 ``_p2``、``_p3``……
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence, Tuple

EPOCH = datetime(1970, 1, 1)
CST_OFFSET = timedelta(hours=8)

HD_PATTERN = re.compile(r"^(\d{2})M(\d{2})S_(\d{10})\.mp4$")
UHD_PATTERN = re.compile(r"^00_(\d{14})_(\d{14})\.mp4$")
HOUR_DIR_PATTERN = re.compile(r"^\d{10}$")
DAY_DIR_PATTERN = re.compile(r"^\d{8}$")
ARCHIVE_NAME_PATTERN = re.compile(r"^(\d{8})_(\d{2})(?:_p(\d+))?\.mp4$")

# 本工具自身产物后缀，扫描时必须忽略
SKIP_SUFFIXES = (".part.mp4", ".concat.txt")
# 损坏源片段隔离目录（<机位>/_quarantine/<YYYYMMDDHH>/<filename>），扫描时必须跳过
QUARANTINE_DIR_NAME = "_quarantine"

MAX_ARCHIVE_PART = 999


def epoch_to_local(epoch_seconds: float) -> datetime:
    """epoch 秒（可带小数）-> 固定 UTC+8 本地 naive datetime（不依赖系统时区/tzdata）。"""
    return EPOCH + timedelta(seconds=float(epoch_seconds)) + CST_OFFSET


def now_local() -> datetime:
    """当前时间：固定 UTC+8 的 naive datetime。

    全工具（静默期判定、keep_days 截止、state 时间戳）统一使用本 helper，
    不依赖宿主机/容器时区，与文件名解析的 naive 时间语义保持一致。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None) + CST_OFFSET


def hour_str(moment: datetime) -> str:
    return moment.strftime("%Y%m%d%H")


def day_str(moment: datetime) -> str:
    return moment.strftime("%Y%m%d")


def hour_of_day(moment: datetime) -> str:
    return moment.strftime("%H")


@dataclass(frozen=True)
class ParsedName:
    kind: str  # "hd" | "uhd"
    start: datetime
    end: Optional[datetime] = None
    hint_mismatch: bool = False


@dataclass(frozen=True)
class Clip:
    """一个待合并的源片段。"""

    path: str
    camera_id: str
    start: datetime
    end: Optional[datetime] = None
    size: int = 0
    mtime: float = 0.0
    hint_mismatch: bool = False
    parent_hour: Optional[str] = None

    @property
    def hour_key(self) -> str:
        return hour_str(self.start)

    @property
    def day(self) -> str:
        return day_str(self.start)

    @property
    def hour(self) -> str:
        return hour_of_day(self.start)


@dataclass(frozen=True)
class ArchiveName:
    """严格匹配到的归档相对路径信息。"""

    camera_id: str
    day: str
    hour: str
    part: int = 1

    @property
    def record_time(self) -> Optional[datetime]:
        try:
            return datetime.strptime(self.day + self.hour, "%Y%m%d%H")
        except ValueError:
            return None


def parse_hd_name(name: str) -> Optional[Tuple[datetime, Optional[datetime], bool]]:
    match = HD_PATTERN.match(name)
    if not match:
        return None
    minute = int(match.group(1))
    second = int(match.group(2))
    start = epoch_to_local(int(match.group(3)))
    mismatch = start.minute != minute or start.second != second
    return start, None, mismatch


def parse_uhd_name(name: str) -> Optional[Tuple[datetime, Optional[datetime], bool]]:
    match = UHD_PATTERN.match(name)
    if not match:
        return None
    try:
        start = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
        end = datetime.strptime(match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return start, end, False


def parse_filename(name: str) -> Optional[ParsedName]:
    if name.endswith(SKIP_SUFFIXES):
        return None
    hd = parse_hd_name(name)
    if hd is not None:
        start, end, mismatch = hd
        return ParsedName(kind="hd", start=start, end=end, hint_mismatch=mismatch)
    uhd = parse_uhd_name(name)
    if uhd is not None:
        start, end, mismatch = uhd
        return ParsedName(kind="uhd", start=start, end=end, hint_mismatch=mismatch)
    return None


def is_archive_file_name(name: str) -> bool:
    """是否是本工具生成的归档文件名（``YYYYMMDD_HH.mp4`` / ``..._pN.mp4``）。"""
    return ARCHIVE_NAME_PATTERN.match(name) is not None


def is_skipped_file_name(name: str) -> bool:
    if name.startswith("."):
        return True
    if name.endswith(SKIP_SUFFIXES):
        return True
    return is_archive_file_name(name)


def clip_from_path(camera_id: str, path: str, stat_result: Optional[os.stat_result] = None) -> Optional[Clip]:
    name = os.path.basename(path)
    parsed = parse_filename(name)
    if parsed is None:
        return None
    if stat_result is None:
        stat_result = os.stat(path)
    absolute = os.path.abspath(path)
    parent_name = os.path.basename(os.path.dirname(absolute))
    parent_hour = parent_name if HOUR_DIR_PATTERN.match(parent_name) else None
    return Clip(
        path=absolute,
        camera_id=camera_id,
        start=parsed.start,
        end=parsed.end,
        size=int(stat_result.st_size),
        mtime=float(stat_result.st_mtime),
        hint_mismatch=parsed.hint_mismatch,
        parent_hour=parent_hour,
    )


def archive_name(day: str, hour: str, part: int = 1) -> str:
    suffix = "" if part <= 1 else "_p{0}".format(part)
    return "{0}_{1}{2}.mp4".format(day, hour, suffix)


def choose_archive_name(
    camera_dir: str,
    day: str,
    hour: str,
    reserved: Optional[Sequence[str]] = None,
) -> str:
    """在同名已存在（迟到片段）时依次尝试 _p2、_p3……取第一个不存在的名字。"""
    taken = set(reserved or ())
    for part in range(1, MAX_ARCHIVE_PART + 1):
        name = archive_name(day, hour, part)
        if name in taken:
            continue
        if not os.path.exists(os.path.join(camera_dir, day, name)):
            return name
    raise RuntimeError("归档命名耗尽: {0}/{1}_{2}".format(camera_dir, day, hour))


def parse_archive_relpath(rel_path: str) -> Optional[ArchiveName]:
    """严格校验 ``<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4``。

    约束：
    * 只能是三层相对路径，禁止绝对路径与 ``..``；
    * 目录日期必须与文件名日期一致；
    * 带 ``_pN`` 时 N >= 2（``_p1`` 不是本工具生成）；
    * 小时必须 00..23，日期必须可被解析。
    """
    raw = rel_path.replace("\\", "/")
    if raw.startswith("/"):
        return None
    normalized = raw.strip("/")
    if not normalized:
        return None
    parts = normalized.split("/")
    if len(parts) != 3:
        return None
    camera, day_dir, file_name = parts
    if not camera or camera in (".", ".."):
        return None
    if not DAY_DIR_PATTERN.match(day_dir):
        return None
    match = ARCHIVE_NAME_PATTERN.match(file_name)
    if not match:
        return None
    day, hour, part_text = match.group(1), match.group(2), match.group(3)
    if day != day_dir:
        return None
    part = 1
    if part_text is not None:
        part = int(part_text)
        if part < 2:
            return None
    hour_value = int(hour)
    if hour_value < 0 or hour_value > 23:
        return None
    info = ArchiveName(camera_id=camera, day=day, hour=hour, part=part)
    if info.record_time is None:
        return None
    return info
