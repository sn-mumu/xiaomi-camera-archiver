"""文件名解析、小时键与归档命名。

两类机位命名规则：
* 1080p（607ea4c67336）：``^(\d{2})M(\d{2})S_(\d{10})\.mp4$``
  第 3 段是录制起始 epoch 秒；第 1/2 段是起始分/秒，仅用于一致性校验。
  epoch -> 本地时间使用固定 UTC+8 偏移（中国无夏令时），不依赖 tzdata。
* 4K（E4AAECF565A0）：``^00_(\d{14})_(\d{14})\.mp4$``，两段都是本地时间 YYYYMMDDHHMMSS。

归档命名：``<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4``，同名已存在时依次尝试 ``_p2``、``_p3``……
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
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
HOUR_DIR_PATTERN = re.compile(r"^\d{10}$")  # 小时目录名 YYYYMMDDHH
DAY_DIR_PATTERN = re.compile(r"^\d{8}$")  # 日期目录名 YYYYMMDD
ARCHIVE_NAME_PATTERN = re.compile(r"^(\d{8})_(\d{2})(?:_p(\d+))?\.mp4$")  # 归档文件名 YYYYMMDD_HH[_pN].mp4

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
    """格式化为小时键 YYYYMMDDHH。"""
    return moment.strftime("%Y%m%d%H")


def day_str(moment: datetime) -> str:
    """格式化为日期目录名 YYYYMMDD。"""
    return moment.strftime("%Y%m%d")


def hour_of_day(moment: datetime) -> str:
    """格式化为两位小时 HH。"""
    return moment.strftime("%H")


@dataclass(frozen=True)
class ParsedName:
    """文件名解析结果。

    kind：来源命名规则，"hd"（1080p）或 "uhd"（4K）；
    start：录制开始时间（固定 UTC+8 naive datetime）；
    end：录制结束时间（仅 UHD 文件名提供，HD 为 None）；
    hint_mismatch：HD 文件名内嵌的分钟/秒提示与 epoch 解析结果不一致。
    """

    kind: str  # "hd" | "uhd"
    start: datetime
    end: Optional[datetime] = None
    hint_mismatch: bool = False


@dataclass(frozen=True)
class Clip:
    """一个待合并的源片段。"""

    path: str  # 片段绝对路径
    camera_id: str  # 所属机位目录名
    start: datetime  # 录制开始时间（固定 UTC+8 naive）
    end: Optional[datetime] = None  # 录制结束时间（仅 UHD 文件名提供）
    size: int = 0  # 文件字节数
    mtime: float = 0.0  # 文件修改时间（epoch 秒）
    hint_mismatch: bool = False  # HD 文件名分/秒提示与 epoch 解析不一致
    parent_hour: Optional[str] = None  # 父目录为 YYYYMMDDHH 小时目录时的目录名

    @property
    def hour_key(self) -> str:
        """小时键 YYYYMMDDHH。"""
        return hour_str(self.start)

    @property
    def day(self) -> str:
        """日期字符串 YYYYMMDD。"""
        return day_str(self.start)

    @property
    def hour(self) -> str:
        """两位小时 HH。"""
        return hour_of_day(self.start)


@dataclass(frozen=True)
class ArchiveName:
    """严格匹配到的归档相对路径信息。

    camera_id：第一层机位目录名；day：YYYYMMDD 日期目录/文件名日期；
    hour：两位小时 HH；part：分片序号（默认 1，带 ``_pN`` 时 N>=2）。
    """

    camera_id: str
    day: str
    hour: str
    part: int = 1

    @property
    def record_time(self) -> Optional[datetime]:
        """由 day+hour 组合出录制小时起始时间；日期非法时返回 None。"""
        try:
            return datetime.strptime(self.day + self.hour, "%Y%m%d%H")
        except ValueError:
            return None


def parse_hd_name(name: str) -> Optional[Tuple[datetime, Optional[datetime], bool]]:
    """解析 1080p 文件名 ``^(\d{2})M(\d{2})S_(\d{10})\.mp4$``。

    返回 (start, None, hint_mismatch)；不匹配正则返回 None。
    第 3 段 epoch 秒按固定 UTC+8（无夏令时）换算，第 1/2 段分/秒仅作一致性校验。
    """
    match = HD_PATTERN.match(name)
    if not match:
        return None
    minute = int(match.group(1))
    second = int(match.group(2))
    start = epoch_to_local(int(match.group(3)))
    mismatch = start.minute != minute or start.second != second
    return start, None, mismatch


def parse_uhd_name(name: str) -> Optional[Tuple[datetime, Optional[datetime], bool]]:
    """解析 4K 文件名 ``^00_(\d{14})_(\d{14})\.mp4$``（两段均为本地时间 YYYYMMDDHHMMSS）。

    返回 (start, end, False)；不匹配正则或日期非法返回 None。
    """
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
    """解析源片段文件名（仅 basename）：先跳过本工具产物后缀，再依次尝试 HD/UHD 规则。

    * 以 SKIP_SUFFIXES（.part.mp4/.concat.txt）结尾或两种正则都不匹配时返回 None；
    * 时间统一为固定 UTC+8、无夏令时的 naive datetime（不依赖系统时区/tzdata）。
    """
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
    """扫描时跳过的文件名：隐藏文件、本工具临时产物后缀、本工具归档命名文件。"""
    if name.startswith("."):
        return True
    if name.endswith(SKIP_SUFFIXES):
        return True
    return is_archive_file_name(name)


def clip_from_path(camera_id: str, path: str, stat_result: Optional[os.stat_result] = None) -> Optional[Clip]:
    """由路径构造 Clip：解析 basename 并读取 stat 信息。

    文件名不匹配或应跳过时返回 None；未传 stat_result 时内部调用 os.stat。
    父目录名匹配 YYYYMMDDHH 时记录为 parent_hour 供目录/解析小时一致性检查。
    """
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
    """生成归档文件名：part<=1 为 ``YYYYMMDD_HH.mp4``，part>1 为 ``YYYYMMDD_HH_pN.mp4``。"""
    suffix = "" if part <= 1 else "_p{0}".format(part)
    return "{0}_{1}{2}.mp4".format(day, hour, suffix)


def choose_archive_name(
    camera_dir: str,
    day: str,
    hour: str,
    reserved: Optional[Sequence[str]] = None,
) -> str:
    """在同名已存在（迟到片段）时依次尝试无后缀、_p2、_p3……取第一个未被占用的名字。

    reserved 为额外保留名集合；从 part=1 递增到 MAX_ARCHIVE_PART（999），
    全部耗尽时抛 RuntimeError（消息以“归档命名耗尽”开头）。
    """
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

    任何校验失败均返回 None。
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
