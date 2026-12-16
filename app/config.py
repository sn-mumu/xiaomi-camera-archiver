"""配置加载与校验。

所有配置项均来自环境变量，可选用 CONFIG_FILE 指向的 JSON 文件覆盖（JSON 优先）。
任何数值/枚举非法都抛出 ConfigError，由入口打印明确错误并以非 0 退出码退出。
交叉约束：MAX_CONSECUTIVE_FAILURES <= BATCH_MAX_ATTEMPTS，
QUARANTINE_AFTER_ATTEMPTS <= BATCH_MAX_ATTEMPTS。

本模块无本地依赖，可在包内导入（tests）或容器内扁平导入（/app/config.py）两种布局下工作。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

LOGGER = logging.getLogger("xiaomi-camera-archiver.config")

DEFAULT_CAMERAS_ROOT = (
    "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos"
)

DATE_FILTER_PATTERN = re.compile(r"^(?:\d{8}|\d{10})$")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
TRUE_VALUES = frozenset({"1", "true", "t", "yes", "y", "on"})
FALSE_VALUES = frozenset({"0", "false", "f", "no", "n", "off"})

# 变量名 -> 默认值（统一按字符串保存，解析时再转类型）
DEFAULT_VALUES: Dict[str, str] = {
    "CAMERAS_ROOT": DEFAULT_CAMERAS_ROOT,
    "CAMERA_IDS": "",
    "SCAN_INTERVAL_SECONDS": "300",
    "QUIET_PERIOD_MINUTES": "120",
    "SPACE_SAFETY_FACTOR": "1.2",
    "MIN_FREE_SPACE_GB": "2",
    "CLEANUP_ENABLED": "true",
    "CLEANUP_KEEP_DAYS": "0",
    "MAX_BATCHES_PER_CYCLE": "5",
    "DRY_RUN": "false",
    "RUN_ONCE": "false",
    "REQUIRE_STABLE_SNAPSHOT": "true",
    "FASTSTART": "false",
    "MAX_CONSECUTIVE_FAILURES": "5",
    "FAILURE_BACKOFF_HOURS": "6",
    "BATCH_MAX_ATTEMPTS": "6",
    "QUARANTINE_AFTER_ATTEMPTS": "3",
    "MAX_RETRIES_PER_CYCLE": "2",
    "ORPHAN_PART_MAX_AGE_HOURS": "6",
    "SIZE_TOLERANCE": "0.9",
    "AUDIO_TRANSCODE_SIZE_TOLERANCE": "0.8",
    "CAMERA_DATE_FILTER": "",
    "LOG_LEVEL": "INFO",
    "LOG_DIR": "/app/logs",
    "STATE_DIR": "/app/state",
    "FFMPEG_BIN": "ffmpeg",
    "FFPROBE_BIN": "ffprobe",
}


class ConfigError(ValueError):
    """配置项非法。"""


def _parse_bool(name: str, raw: str) -> bool:
    """解析布尔配置（1/true/t/yes/y/on 与 0/false/f/no/n/off，大小写不敏感）；非法抛 ConfigError。"""
    value = str(raw).strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ConfigError("{0} 必须是布尔值 (true/false)，当前值: {1!r}".format(name, raw))


def _parse_int(name: str, raw: str, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    """解析十进制整数并按可选上下界校验；非法抛 ConfigError。"""
    text = str(raw).strip()
    try:
        value = int(text, 10)
    except (TypeError, ValueError):
        raise ConfigError("{0} 必须是整数，当前值: {1!r}".format(name, raw))
    if minimum is not None and value < minimum:
        raise ConfigError("{0} 不能小于 {1}，当前值: {2}".format(name, minimum, value))
    if maximum is not None and value > maximum:
        raise ConfigError("{0} 不能大于 {1}，当前值: {2}".format(name, maximum, value))
    return value


def _parse_float(name: str, raw: str, minimum: Optional[float] = None, maximum: Optional[float] = None) -> float:
    """解析有限浮点数并按可选上下界校验（拒绝 nan/inf）；非法抛 ConfigError。"""
    text = str(raw).strip()
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ConfigError("{0} 必须是数字，当前值: {1!r}".format(name, raw))
    if value != value or value in (float("inf"), float("-inf")):
        raise ConfigError("{0} 必须是有限数字，当前值: {1!r}".format(name, raw))
    if minimum is not None and value < minimum:
        raise ConfigError("{0} 不能小于 {1}，当前值: {2}".format(name, minimum, value))
    if maximum is not None and value > maximum:
        raise ConfigError("{0} 不能大于 {1}，当前值: {2}".format(name, maximum, value))
    return value


def _parse_ratio(name: str, raw: str) -> float:
    """比例型配置：必须满足 0 < 值 <= 1。"""
    value = _parse_float(name, raw)
    if not (0.0 < value <= 1.0):
        raise ConfigError("{0} 必须满足 0 < 值 <= 1，当前值: {1}".format(name, value))
    return value


def _parse_str(name: str, raw: str) -> str:
    """去除首尾空白后的非空字符串；为空抛 ConfigError。"""
    value = str(raw).strip()
    if not value:
        raise ConfigError("{0} 不能为空".format(name))
    return value


def _parse_ids(raw: str) -> List[str]:
    """解析逗号分隔的机位 ID 列表（去空白、去重、保持首次出现顺序）；空串返回空列表。"""
    result: List[str] = []
    for part in str(raw).split(","):
        item = part.strip()
        if item and item not in result:
            result.append(item)
    return result


def _apply_config_file(raw: Dict[str, str], path: str) -> Dict[str, str]:
    """读取 CONFIG_FILE 并合并覆盖到环境变量结果上（JSON 优先）。

    * 文件不存在、读取/解析失败或内容不是 JSON 对象时抛 ConfigError；
    * 键名统一转大写匹配已知配置，未知键聚合为一条告警日志后忽略（不中断启动）；
    * 布尔值转为 "true"/"false" 字符串，null 重置为该项默认值，其余转为去空白字符串。
    """
    if not os.path.isfile(path):
        raise ConfigError("CONFIG_FILE 指定的文件不存在: {0}".format(path))
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConfigError("CONFIG_FILE 读取/解析失败: {0}: {1}".format(path, exc))
    if not isinstance(data, dict):
        raise ConfigError("CONFIG_FILE 内容必须是 JSON 对象: {0}".format(path))
    merged = dict(raw)
    unknown: List[str] = []
    for key, value in data.items():
        name = str(key).strip().upper()
        if name not in DEFAULT_VALUES:
            unknown.append(name)
            continue
        if isinstance(value, bool):
            merged[name] = "true" if value else "false"
        elif value is None:
            merged[name] = DEFAULT_VALUES[name]
        else:
            merged[name] = str(value).strip()
    if unknown:
        # 未知键只提示一次（整个 CONFIG_FILE 聚合一行），不中断启动
        LOGGER.warning("config_file_unknown_keys 配置文件包含未知键 keys=%s", ",".join(sorted(unknown)))
    return merged


@dataclass
class Config:
    """运行期配置（全部已校验）。

    字段按用途分为：
    * 路径与机位：cameras_root、camera_ids、log_dir、state_dir、config_file；
    * 调度与扫描：scan_interval_seconds、quiet_period_minutes、max_batches_per_cycle、
      dry_run、run_once、require_stable_snapshot、camera_date_filter；
    * 空间与清理：space_safety_factor、min_free_space_gb、cleanup_enabled、cleanup_keep_days；
    * 合并与校验：faststart、orphan_part_max_age_hours、size_tolerance、
      audio_transcode_size_tolerance、ffmpeg_bin、ffprobe_bin；
    * 失败退避与隔离：max_consecutive_failures、failure_backoff_hours、batch_max_attempts、
      quarantine_after_attempts、max_retries_per_cycle；
    * 日志：log_level。

    交叉约束（见 __post_init__）：MAX_CONSECUTIVE_FAILURES <= BATCH_MAX_ATTEMPTS，
    QUARANTINE_AFTER_ATTEMPTS <= BATCH_MAX_ATTEMPTS。
    """

    cameras_root: str = DEFAULT_CAMERAS_ROOT
    camera_ids: List[str] = field(default_factory=list)
    scan_interval_seconds: int = 300
    quiet_period_minutes: int = 120
    space_safety_factor: float = 1.2
    min_free_space_gb: float = 2.0
    cleanup_enabled: bool = True
    cleanup_keep_days: int = 0
    max_batches_per_cycle: int = 5
    dry_run: bool = False
    run_once: bool = False
    require_stable_snapshot: bool = True
    faststart: bool = False
    max_consecutive_failures: int = 5
    failure_backoff_hours: int = 6
    batch_max_attempts: int = 6
    quarantine_after_attempts: int = 3
    max_retries_per_cycle: int = 2
    orphan_part_max_age_hours: int = 6
    size_tolerance: float = 0.9
    audio_transcode_size_tolerance: float = 0.8
    camera_date_filter: str = ""
    log_level: str = "INFO"
    log_dir: str = "/app/logs"
    state_dir: str = "/app/state"
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    config_file: str = ""

    def __post_init__(self) -> None:
        """交叉校验：MAX_CONSECUTIVE_FAILURES 与 QUARANTINE_AFTER_ATTEMPTS 均不得大于
        BATCH_MAX_ATTEMPTS，否则抛 ConfigError。
        """
        if self.max_consecutive_failures > self.batch_max_attempts:
            raise ConfigError(
                "MAX_CONSECUTIVE_FAILURES 不能大于 BATCH_MAX_ATTEMPTS，当前值: {0} > {1}".format(
                    self.max_consecutive_failures, self.batch_max_attempts
                )
            )
        if self.quarantine_after_attempts > self.batch_max_attempts:
            raise ConfigError(
                "QUARANTINE_AFTER_ATTEMPTS 不能大于 BATCH_MAX_ATTEMPTS，当前值: {0} > {1}".format(
                    self.quarantine_after_attempts, self.batch_max_attempts
                )
            )

    @property
    def min_free_space_bytes(self) -> int:
        """最小保留空闲空间（字节）：MIN_FREE_SPACE_GB 按 1 GiB = 1024^3 字节换算后取整。"""
        return int(self.min_free_space_gb * (1024 ** 3))

    def as_dict(self) -> Dict[str, Any]:
        """返回已校验配置的字典快照（仅含配置项，不含 CONFIG_FILE 路径）。"""
        return {
            "cameras_root": self.cameras_root,
            "camera_ids": list(self.camera_ids),
            "scan_interval_seconds": self.scan_interval_seconds,
            "quiet_period_minutes": self.quiet_period_minutes,
            "space_safety_factor": self.space_safety_factor,
            "min_free_space_gb": self.min_free_space_gb,
            "cleanup_enabled": self.cleanup_enabled,
            "cleanup_keep_days": self.cleanup_keep_days,
            "max_batches_per_cycle": self.max_batches_per_cycle,
            "dry_run": self.dry_run,
            "run_once": self.run_once,
            "require_stable_snapshot": self.require_stable_snapshot,
            "faststart": self.faststart,
            "max_consecutive_failures": self.max_consecutive_failures,
            "failure_backoff_hours": self.failure_backoff_hours,
            "batch_max_attempts": self.batch_max_attempts,
            "quarantine_after_attempts": self.quarantine_after_attempts,
            "max_retries_per_cycle": self.max_retries_per_cycle,
            "orphan_part_max_age_hours": self.orphan_part_max_age_hours,
            "size_tolerance": self.size_tolerance,
            "audio_transcode_size_tolerance": self.audio_transcode_size_tolerance,
            "camera_date_filter": self.camera_date_filter,
            "log_level": self.log_level,
            "log_dir": self.log_dir,
            "state_dir": self.state_dir,
            "ffmpeg_bin": self.ffmpeg_bin,
            "ffprobe_bin": self.ffprobe_bin,
        }

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        """按“环境变量 -> 默认值 -> CONFIG_FILE(JSON 优先)”加载并校验配置。

        未设置或为空白的环境变量回退到 DEFAULT_VALUES；CONFIG_FILE 非空时再应用其中的键
        覆盖环境变量结果；最终由 _build 完成类型解析与校验。
        """
        source: Mapping[str, str] = os.environ if env is None else env
        raw: Dict[str, str] = {}
        for name, default in DEFAULT_VALUES.items():
            value = source.get(name)
            if value is None or str(value).strip() == "":
                raw[name] = default
            else:
                raw[name] = str(value).strip()
        config_file = source.get("CONFIG_FILE")
        config_file = "" if config_file is None else str(config_file).strip()
        if config_file:
            raw = _apply_config_file(raw, config_file)
        config = cls._build(raw)
        config.config_file = config_file
        return config

    @classmethod
    def _build(cls, raw: Dict[str, str]) -> "Config":
        """把原始字符串配置字典解析为已校验的 Config；非法项抛 ConfigError。

        额外校验：LOG_LEVEL 属于 LOG_LEVELS；CAMERA_DATE_FILTER 为 YYYYMMDD/YYYYMMDDHH
        或空；FASTSTART=true 时要求 SPACE_SAFETY_FACTOR >= 2.0（+faststart 会全量重写
        输出，峰值需约两份源大小）。
        """
        level = _parse_str("LOG_LEVEL", raw["LOG_LEVEL"]).upper()
        if level not in LOG_LEVELS:
            raise ConfigError(
                "LOG_LEVEL 必须是 {0} 之一，当前值: {1!r}".format("/".join(LOG_LEVELS), raw["LOG_LEVEL"])
            )
        date_filter = str(raw["CAMERA_DATE_FILTER"]).strip()
        if date_filter and not DATE_FILTER_PATTERN.match(date_filter):
            raise ConfigError(
                "CAMERA_DATE_FILTER 必须是 YYYYMMDD 或 YYYYMMDDHH，或留空表示不过滤，当前值: {0!r}".format(
                    raw["CAMERA_DATE_FILTER"]
                )
            )
        space_safety_factor = _parse_float("SPACE_SAFETY_FACTOR", raw["SPACE_SAFETY_FACTOR"], 1.0, 10.0)
        faststart = _parse_bool("FASTSTART", raw["FASTSTART"])
        if faststart and space_safety_factor < 2.0:
            # faststart 需要再全量重写一次输出文件，峰值空间需至少两份源大小
            raise ConfigError(
                "FASTSTART=true 需要 SPACE_SAFETY_FACTOR >= 2.0（+faststart 会全量重写输出，"
                "峰值需约两份源大小），当前值: {0}".format(space_safety_factor)
            )
        return cls(
            cameras_root=_parse_str("CAMERAS_ROOT", raw["CAMERAS_ROOT"]),
            camera_ids=_parse_ids(raw["CAMERA_IDS"]),
            scan_interval_seconds=_parse_int("SCAN_INTERVAL_SECONDS", raw["SCAN_INTERVAL_SECONDS"], 1, 86400),
            quiet_period_minutes=_parse_int("QUIET_PERIOD_MINUTES", raw["QUIET_PERIOD_MINUTES"], 0, 60 * 24 * 30),
            space_safety_factor=space_safety_factor,
            min_free_space_gb=_parse_float("MIN_FREE_SPACE_GB", raw["MIN_FREE_SPACE_GB"], 0.0, 100000.0),
            cleanup_enabled=_parse_bool("CLEANUP_ENABLED", raw["CLEANUP_ENABLED"]),
            cleanup_keep_days=_parse_int("CLEANUP_KEEP_DAYS", raw["CLEANUP_KEEP_DAYS"], 0, 3650),
            max_batches_per_cycle=_parse_int("MAX_BATCHES_PER_CYCLE", raw["MAX_BATCHES_PER_CYCLE"], 1, 1000),
            dry_run=_parse_bool("DRY_RUN", raw["DRY_RUN"]),
            run_once=_parse_bool("RUN_ONCE", raw["RUN_ONCE"]),
            require_stable_snapshot=_parse_bool("REQUIRE_STABLE_SNAPSHOT", raw["REQUIRE_STABLE_SNAPSHOT"]),
            faststart=faststart,
            max_consecutive_failures=_parse_int("MAX_CONSECUTIVE_FAILURES", raw["MAX_CONSECUTIVE_FAILURES"], 1, 1000),
            failure_backoff_hours=_parse_int("FAILURE_BACKOFF_HOURS", raw["FAILURE_BACKOFF_HOURS"], 0, 8760),
            batch_max_attempts=_parse_int("BATCH_MAX_ATTEMPTS", raw["BATCH_MAX_ATTEMPTS"], 1, 1000),
            quarantine_after_attempts=_parse_int("QUARANTINE_AFTER_ATTEMPTS", raw["QUARANTINE_AFTER_ATTEMPTS"], 1, 1000),
            max_retries_per_cycle=_parse_int("MAX_RETRIES_PER_CYCLE", raw["MAX_RETRIES_PER_CYCLE"], 0, 1000),
            orphan_part_max_age_hours=_parse_int("ORPHAN_PART_MAX_AGE_HOURS", raw["ORPHAN_PART_MAX_AGE_HOURS"], 0, 8760),
            size_tolerance=_parse_ratio("SIZE_TOLERANCE", raw["SIZE_TOLERANCE"]),
            audio_transcode_size_tolerance=_parse_ratio(
                "AUDIO_TRANSCODE_SIZE_TOLERANCE", raw["AUDIO_TRANSCODE_SIZE_TOLERANCE"]
            ),
            camera_date_filter=date_filter,
            log_level=level,
            log_dir=_parse_str("LOG_DIR", raw["LOG_DIR"]),
            state_dir=_parse_str("STATE_DIR", raw["STATE_DIR"]),
            ffmpeg_bin=_parse_str("FFMPEG_BIN", raw["FFMPEG_BIN"]),
            ffprobe_bin=_parse_str("FFPROBE_BIN", raw["FFPROBE_BIN"]),
        )
