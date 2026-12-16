"""常驻归档主流程（单进程单线程）。

每轮：获取全局锁 -> 扫描 -> 分组 -> 规划批次 -> 每批空间预检（必要时清理）
-> ffmpeg -c copy 拼接 -> ffprobe/体积校验 -> 原子改名 -> 复核源快照后删除源
-> 清理空小时目录 -> 写状态/日志。锁覆盖整轮，拿不到锁只记日志等待下一轮。

安全要点：
* 所有"当前时间"统一走 ``naming.now_local()``（固定 UTC+8，不依赖系统时区）；
* ``REQUIRE_STABLE_SNAPSHOT=false`` 时跳过两轮 (size, mtime) 快照一致性，
  但仍要求小时结束 + QUIET_PERIOD 且组内最新 mtime 静默（单轮冒烟用；
  两轮稳定性默认开启，针对生产常驻场景）；
* 清理保护：本批源/目标、本轮已产出归档、本轮开始后修改过的文件一律不删；
  ``CAMERA_DATE_FILTER`` 非空时强制关闭清理（防止小范围冒烟误删其他日期/机位）；
* 失败策略：同一 (机位, 小时) 每失败一次 ``count`` 加 1；达到 ``MAX_CONSECUTIVE_FAILURES``
  后按 ``FAILURE_BACKOFF_HOURS * 2^(count - MAX_CONSECUTIVE_FAILURES)`` 指数退避
  （封顶 48 小时）并写入 ``next_retry_at``，到期自动重试（每轮最多重试
  ``MAX_RETRIES_PER_CYCLE`` 个到期组）；达到 ``BATCH_MAX_ATTEMPTS`` 后标记终态
  ``quarantined``，不再自动重试；成功一次即清除失败记录；
* 损坏源隔离：失败原因为 ``source_probe_failed:<文件名>`` 且达
  ``QUARANTINE_AFTER_ATTEMPTS`` 时，把坏片段移入
  ``<机位>/_quarantine/<YYYYMMDDHH>/``（目标重名时在扩展名前加时间戳/序号，
  不覆盖已有隔离文件；扫描跳过 ``_quarantine``），清除该组失败记录并回收已空的
  源小时目录；隔离失败回退常规失败处理；
* 每批处理完与轮次中断（finally）都会保存 state.json；启动时不再额外做一次
  全盘扫描，``startup_archive_candidates`` 由首轮扫描记录一次；
* 注册 SIGTERM/SIGINT：置停止标志、清理当前 .part、退出（docker stop 不残留）。

兼容两种运行布局：
* 容器内：``COPY app/ /app/`` 后的扁平布局，``python3 -u /app/main.py``；
* 包内：单元测试 ``import app.main``。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
import traceback
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Set, Tuple

if __package__:
    from . import merger, naming, planner, space, store
    from .config import Config, ConfigError
else:  # pragma: no cover - 容器内扁平布局
    import merger  # type: ignore
    import naming  # type: ignore
    import planner  # type: ignore
    import space  # type: ignore
    import store  # type: ignore
    from config import Config, ConfigError  # type: ignore

LOGGER_NAME = "xiaomi-camera-archiver"
LOG_FILE_NAME = "archiver.log"
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
DRY_RUN_SAMPLE_SIZE = 10
# 连续失败指数退避封顶（小时）
MAX_FAILURE_BACKOFF_HOURS = 48


def bool_text(value: bool) -> str:
    """将布尔值转为日志字段值（小写 "true"/"false"），保持日志格式兼容。"""
    return "true" if value else "false"


def setup_logging(config: Config) -> logging.Logger:
    """配置根 logger（xiaomi-camera-archiver，不向上传播）。

    清空旧 handlers 后挂载两路输出：stdout StreamHandler 与 LOG_DIR/archiver.log
    轮转文件（10MB × 5，UTF-8）。固定 formatter 为
    "%(asctime)s %(levelname)s %(message)s"（datefmt 固定），不改级别名与格式；
    日志文件打开失败仅告警并继续使用 stdout。
    """
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, config.log_level, logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    stream = logging.StreamHandler(stream=sys.stdout)
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    try:
        os.makedirs(config.log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            os.path.join(config.log_dir, LOG_FILE_NAME),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("log_file_unavailable 日志文件不可用 dir=%s error=%r", config.log_dir, exc)
    return logger


class Runtime:
    """跨轮保持的对象（扫描快照、时长缓存、状态）。"""

    def __init__(self, config: Config, log: logging.Logger) -> None:
        """按配置构造跨轮复用组件（Planner/SpaceManager/Merger/StateStore/Heartbeat/GlobalLock）。

        dry_run 时 GlobalLock 降级为进程内锁不写盘；同时初始化停止标志与首轮候选日志标记。
        """
        self.config = config
        self.log = log
        self.planner = planner.Planner(config.quiet_period_minutes)
        self.space = space.SpaceManager(config.cameras_root)
        self.merger = merger.Merger(
            config.ffmpeg_bin,
            config.ffprobe_bin,
            log=log,
            faststart=config.faststart,
            size_tolerance=config.size_tolerance,
            audio_transcode_size_tolerance=config.audio_transcode_size_tolerance,
        )
        self.state = store.StateStore(config.state_dir)
        self.heartbeat = store.Heartbeat(config.state_dir)
        self.lock = store.GlobalLock(
            os.path.join(config.state_dir, store.LOCK_FILE_NAME),
            log=log,
            use_file_lock=not config.dry_run,
        )
        self.stop_requested = False
        self.startup_candidates_logged = False


# ---------------------------------------------------------------- 启动阶段
def _startup_check(config: Config) -> Tuple[Optional[str], List[str]]:
    """启动前置校验。返回 (错误描述 | None, 实际扫描的机位列表)。

    约束：CAMERAS_ROOT 必须存在、不能是文件系统根、至少包含一个机位目录
    （或 CAMERA_IDS 指定的目录至少存在一个）。不满足时由 main 以退出码 2 退出。
    """
    root_real = os.path.realpath(config.cameras_root)
    if not os.path.isdir(root_real):
        return "cameras_root_missing:{0}".format(root_real), []
    if os.path.dirname(root_real) == root_real:
        return "cameras_root_is_filesystem_root:{0}".format(root_real), []
    try:
        discovered = planner.discover_cameras(root_real)
    except FileNotFoundError as exc:
        return "cameras_root_unreadable:{0!r}".format(exc), []
    if config.camera_ids:
        existing = [
            camera
            for camera in config.camera_ids
            if os.path.isdir(os.path.join(root_real, camera))
        ]
        if not existing:
            return "camera_ids_not_found:{0}".format(",".join(config.camera_ids)), []
        return None, existing
    if not discovered:
        return "no_camera_dirs:{0}".format(root_real), []
    return None, discovered


def _install_signal_handlers(runtime: Runtime) -> None:
    """SIGTERM/SIGINT：置停止标志 -> 清理当前 .part -> 退出（docker stop 不残留）。"""

    def _handle(signum: int, _frame: Any) -> None:
        runtime.stop_requested = True
        runtime.log.warning("shutdown_requested 收到退出信号 signal=%s", signum)
        runtime.merger.cleanup_active_temps()
        raise SystemExit(0)

    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, _handle)
        except (ValueError, OSError, RuntimeError):
            runtime.log.debug("signal_handler_unavailable 无法注册信号处理器 signal=%s", name)


def run_once_exit_code(config: Config, result: Dict[str, Any]) -> int:
    """RUN_ONCE 退出码语义。

    DRY_RUN：成功（status=dry_run）返回 0，否则 1；
    实跑：status!=ok 或 failed>0 或 aborted 返回 1，全部成功返回 0。
    """
    if config.dry_run:
        return 0 if result.get("status") == "dry_run" else 1
    if result.get("status") != "ok":
        return 1
    if int(result.get("failed", 0)) > 0:
        return 1
    if result.get("aborted"):
        return 1
    return 0


# ---------------------------------------------------------------- 辅助函数
def _batch_state_key(batch: planner.ClipGroup) -> str:
    """批次在 state.failures 中的键："<camera_id>|<YYYYMMDDHH>"。"""
    return "{0}|{1}".format(batch.camera_id, batch.hour)


def _format_epoch(epoch: Optional[float]) -> str:
    """把 epoch 秒格式化为 UTC+8 ISO 字符串（YYYY-MM-DDTHH:MM:SS）；空值返回 "none"。"""
    if not epoch:
        return "none"
    return naming.epoch_to_local(float(epoch)).strftime("%Y-%m-%dT%H:%M:%S")


def _is_within_root(path: str, root_real: str) -> bool:
    """判断路径规范化后是否位于 root_real 目录内（含 root 本身）；跨盘符等返回 False。"""
    try:
        return os.path.commonpath([os.path.abspath(path), root_real]) == root_real
    except ValueError:
        return False


def _cleanup_empty_hour_dirs(config: Config, log: logging.Logger, batch: planner.ClipGroup) -> None:
    """1080p 源目录删空后，若目录名匹配 ^\\d{10}$ 且为空则删除该层目录（非递归）。

    仅处理 <机位>/<YYYYMMDDHH> 这一层并去重；删除成功记 info，失败仅记 debug。
    """
    seen: List[str] = []
    root = os.path.abspath(config.cameras_root)
    for clip in batch.clips:
        parent = os.path.dirname(os.path.abspath(clip.path))
        if parent in seen:
            continue
        # 只处理 <机位>/<YYYYMMDDHH> 这一层
        if os.path.dirname(os.path.dirname(parent)) != root:
            continue
        if not naming.HOUR_DIR_PATTERN.match(os.path.basename(parent)):
            continue
        seen.append(parent)
    for path in seen:
        try:
            if os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
                log.info("hour_dir_removed 已回收空小时目录 path=%s", path)
        except OSError as exc:
            log.debug("hour_dir_remove_failed 回收空小时目录失败 path=%s error=%r", path, exc)


def _quarantine_bad_source(
    config: Config,
    batch: planner.ClipGroup,
    filename: str,
    log: Optional[logging.Logger] = None,
) -> str:
    """把损坏源片段移动到 ``<camera>/_quarantine/<hour>/<filename>``，返回新路径。

    只接受 basename（拒绝路径分隔符/``..``/冒号等），防止 reason 内容造成路径穿越；
    目标已存在时不覆盖，在扩展名前加时间戳/序号生成唯一文件名并记录日志；
    同组多个同名 basename 时记录 warning 并优先选择 ``hour_key == batch.hour`` 的片段。
    os.replace 移动失败会抛出 OSError，由调用方回退常规失败处理。
    """
    logger = log or logging.getLogger(LOGGER_NAME)
    name = str(filename or "").strip()
    unsafe = (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or ":" in name
        or os.path.basename(name) != name
        or bool(os.path.splitdrive(name)[0])
    )
    if unsafe:
        raise ValueError("unsafe_filename:{0!r}".format(filename))
    matches = [clip for clip in batch.clips if os.path.basename(clip.path) == name]
    if not matches:
        raise FileNotFoundError("quarantined_clip_not_found:{0}".format(name))
    source_clip = matches[0]
    if len(matches) > 1:
        preferred = [clip for clip in matches if clip.hour_key == batch.hour]
        if preferred:
            source_clip = preferred[0]
        logger.warning(
            "source_quarantine_ambiguous 隔离源片段存在同名歧义 camera=%s hour=%s file=%s matches=%d chosen=%s",
            batch.camera_id,
            batch.hour,
            name,
            len(matches),
            source_clip.path,
        )
    source_path = source_clip.path
    camera_dir = os.path.join(config.cameras_root, batch.camera_id)
    dest_dir = os.path.join(camera_dir, naming.QUARANTINE_DIR_NAME, batch.hour)
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, name)
    if os.path.exists(dest_path):
        stem, extension = os.path.splitext(name)
        stamp = naming.now_local().strftime("%Y%m%d%H%M%S")
        for sequence in range(1, 10000):
            suffix = (
                "_{0}".format(stamp)
                if sequence == 1
                else "_{0}_{1}".format(stamp, sequence)
            )
            candidate = os.path.join(
                dest_dir, "{0}{1}{2}".format(stem, suffix, extension)
            )
            if not os.path.exists(candidate):
                dest_path = candidate
                break
        else:
            raise OSError("quarantine_name_exhausted:{0}".format(name))
        logger.warning(
            "source_quarantine_renamed 隔离目标重名，已改名保存 camera=%s hour=%s file=%s path=%s",
            batch.camera_id,
            batch.hour,
            name,
            dest_path,
        )
    os.replace(source_path, dest_path)
    return dest_path


def _execute_batch(
    config: Config,
    runtime: Runtime,
    batch: planner.ClipGroup,
    produced_archives: Set[str],
    protect_mtime_since: float,
    now: datetime,
) -> Dict[str, Any]:
    """心跳包装：每批开始/结束都 touch，长批次期间容器 HEALTHCHECK 不误杀。"""
    runtime.heartbeat.touch()
    try:
        return _process_batch(
            config, runtime, batch, produced_archives, protect_mtime_since, now
        )
    finally:
        runtime.heartbeat.touch()


def _process_batch(
    config: Config,
    runtime: Runtime,
    batch: planner.ClipGroup,
    produced_archives: Set[str],
    protect_mtime_since: float,
    now: datetime,
) -> Dict[str, Any]:
    """处理单个批次，返回 status=merged/failed/space_insufficient 及统计字段。

    流程：校验输出目录位于 CAMERAS_ROOT 内（防符号链接逃逸）-> 选择归档名 ->
    空间预检（日期过滤激活时强制关闭清理）-> 合并 -> 成功后删源（删前复核
    size/mtime，变化则跳过）-> 回收空小时目录。失败原因码保持英文兼容
    （unsafe_output_dir/archive_name_exhausted/exception/合并或空间 decision.reason）。
    """
    log = runtime.log
    camera_dir = os.path.join(config.cameras_root, batch.camera_id)
    day = batch.day
    hour = batch.hour_of_day

    # 输出目录必须是 CAMERAS_ROOT 下的真实路径（防止符号链接逃逸）
    root_real = os.path.realpath(config.cameras_root)
    output_real = os.path.realpath(camera_dir)
    if output_real == root_real or not _is_within_root(output_real, root_real):
        log.error(
            "batch_rejected 输出目录不安全，拒绝该批次 camera=%s hour=%s reason=unsafe_output_dir dir=%s",
            batch.camera_id,
            batch.hour,
            camera_dir,
        )
        return {
            "status": "failed",
            "reason": "unsafe_output_dir",
            "deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": 0,
        }

    try:
        target_name = naming.choose_archive_name(camera_dir, day, hour)
    except RuntimeError as exc:
        log.warning("batch_skipped 跳过批次：归档命名耗尽 camera=%s hour=%s reason=archive_name_exhausted error=%r", batch.camera_id, batch.hour, exc)
        return {
            "status": "failed",
            "reason": "archive_name_exhausted",
            "deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": 0,
        }
    target_path = os.path.join(camera_dir, day, target_name)

    # 日期过滤激活时强制关闭清理，避免小范围冒烟误删其他日期/机位
    cleanup_enabled = config.cleanup_enabled and not config.camera_date_filter
    required = int(batch.total_size * config.space_safety_factor)
    protected = [clip.path for clip in batch.clips] + [target_path] + sorted(produced_archives)
    decision = runtime.space.ensure_space(
        camera_dir,
        required,
        config.min_free_space_bytes,
        cleanup_enabled=cleanup_enabled,
        keep_days=config.cleanup_keep_days,
        now=now,
        protected_paths=protected,
        protect_mtime_since=protect_mtime_since,
        camera_ids=config.camera_ids or None,
    )
    log.info(
        "space_check 空间预检结果 camera=%s hour=%s required=%d avail_before=%d avail_after=%d min_free=%d ok=%s cleanup=%s freed=%d",
        batch.camera_id,
        batch.hour,
        required,
        decision.available_before,
        decision.available_after,
        config.min_free_space_bytes,
        bool_text(decision.ok),
        bool_text(decision.cleanup_attempted),
        decision.freed_bytes,
    )
    if not decision.ok:
        log.warning(
            "space_insufficient 空间不足，跳过本批 camera=%s hour=%s required=%d avail=%d min_free=%d freed=%d deleted=%d reason=%s",
            batch.camera_id,
            batch.hour,
            required,
            decision.available_after,
            config.min_free_space_bytes,
            decision.freed_bytes,
            len(decision.deleted),
            decision.reason or "unknown",
        )
        return {
            "status": "space_insufficient",
            "reason": decision.reason or "unknown",
            "deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": decision.freed_bytes,
        }

    log.info(
        "merge_start 开始合并 camera=%s hour=%s clips=%d bytes=%d target=%s",
        batch.camera_id,
        batch.hour,
        len(batch.clips),
        batch.total_size,
        target_path,
    )
    try:
        outcome = runtime.merger.merge(batch.clips, target_path)
    except Exception as exc:  # noqa: BLE001 - 单批异常不能拖垮整轮
        log.warning(
            "merge_failed 合并失败 camera=%s hour=%s reason=exception error=%r", batch.camera_id, batch.hour, exc
        )
        return {
            "status": "failed",
            "reason": "exception",
            "deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": decision.freed_bytes,
        }
    if not outcome.ok:
        log.warning(
            "merge_failed 合并失败 camera=%s hour=%s reason=%s target=%s",
            batch.camera_id,
            batch.hour,
            outcome.reason,
            target_path,
        )
        return {
            "status": "failed",
            "reason": outcome.reason,
            "deleted": 0,
            "bytes_archived": 0,
            "bytes_freed": decision.freed_bytes,
        }

    log.info(
        "merge_done 合并完成 camera=%s hour=%s clips=%d source_bytes=%d output_bytes=%d "
        "source_duration=%.2f output_duration=%.2f audio_transcoded=%s audio_codecs=%s "
        "size_tolerance=%.2f target=%s",
        batch.camera_id,
        batch.hour,
        outcome.clips,
        outcome.source_bytes,
        outcome.output_bytes,
        outcome.source_duration,
        outcome.output_duration,
        bool_text(outcome.audio_transcoded),
        ",".join(outcome.audio_codecs) or "-",
        outcome.size_tolerance,
        outcome.target_path,
    )
    if outcome.target_path:
        produced_archives.add(os.path.abspath(outcome.target_path))

    deleted = 0
    if not outcome.sources_moved:
        for clip in batch.clips:
            # 删除前复核 (size, mtime)：与扫描快照不一致说明源在合并期间被改写/追加，
            # 跳过删除（保留源，下一轮按迟到片段重新处理）
            try:
                stat_result = os.stat(clip.path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning("source_delete_failed 删除源片段失败 path=%s error=%r", clip.path, exc)
                continue
            if int(stat_result.st_size) != int(clip.size) or float(stat_result.st_mtime) != float(clip.mtime):
                log.warning(
                    "source_changed_skip 源片段已变化，跳过删除 path=%s scanned_size=%d scanned_mtime=%.3f size=%d mtime=%.3f",
                    clip.path,
                    clip.size,
                    clip.mtime,
                    int(stat_result.st_size),
                    float(stat_result.st_mtime),
                )
                continue
            try:
                os.unlink(clip.path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning("source_delete_failed 删除源片段失败 path=%s error=%r", clip.path, exc)
                continue
            deleted += 1
            log.info(
                "source_deleted 已删除源片段 path=%s size=%d batch=%s_%s",
                clip.path,
                int(clip.size),
                day,
                hour,
            )
    # 单片段直接移动、ffmpeg 合并两条路径成功后都要回收空小时目录
    _cleanup_empty_hour_dirs(config, log, batch)
    return {
        "status": "merged",
        "reason": outcome.reason,
        "deleted": deleted,
        "bytes_archived": outcome.source_bytes,
        "bytes_freed": decision.freed_bytes,
        "target_path": outcome.target_path,
    }


def _log_dry_run_summary(
    config: Config,
    runtime: Runtime,
    outcome: planner.ScanOutcome,
    groups: Dict[Any, planner.ClipGroup],
    mergeable: List[planner.ClipGroup],
    waiting: int,
) -> None:
    """干跑汇总输出（只读不改盘）。

    记录总体统计、各机位文件数、按时间可合并的批次样本（首轮 mergeable 为空时
    退回 eligible 并标 stable=false）、空间预检与截断提示。
    """
    log = runtime.log
    eligible = runtime.planner.eligible_batches(groups, naming.now_local())
    log.info(
        "dry_run_summary 干跑汇总 dry_run=true cameras=%d files=%d groups=%d mergeable=%d waiting=%d time_eligible=%d filter=%s cleanup=%s",
        len(outcome.file_counts),
        outcome.total_files,
        len(groups),
        len(mergeable),
        waiting,
        len(eligible),
        config.camera_date_filter or "none",
        bool_text(config.cleanup_enabled and not config.camera_date_filter),
    )
    for camera_id in sorted(outcome.file_counts):
        log.info("dry_run_camera 干跑机位 camera=%s files=%d", camera_id, outcome.file_counts[camera_id])
    available: Optional[int] = None
    try:
        available = runtime.space.available(config.cameras_root)
    except OSError as exc:
        log.warning("space_check 空间预检失败 ok=unknown reason=statvfs_error error=%r", exc)
    need_free = config.min_free_space_bytes
    # 首轮所有组都只记基线，严格可合并数为 0；此时退回展示"按时间已可合并"的批次，
    # 并标注 stable=false，便于观察实跑后的预期行为（绝不写盘）。
    stable_keys = {(batch.camera_id, batch.hour) for batch in mergeable}
    pool = mergeable if mergeable else eligible
    sample = pool[:DRY_RUN_SAMPLE_SIZE]
    for batch in sample:
        camera_dir = os.path.join(config.cameras_root, batch.camera_id)
        try:
            target_name = naming.choose_archive_name(camera_dir, batch.day, batch.hour_of_day)
        except RuntimeError:
            target_name = "unavailable"
        required = int(batch.total_size * config.space_safety_factor)
        log.info(
            "dry_run_batch 干跑批次 camera=%s hour=%s clips=%d bytes=%d required=%d stable=%s target=%s",
            batch.camera_id,
            batch.hour,
            len(batch.clips),
            batch.total_size,
            required,
            bool_text((batch.camera_id, batch.hour) in stable_keys),
            os.path.join(batch.camera_id, batch.day, target_name),
        )
        if available is not None:
            log.info(
                "dry_run_space 干跑空间预检 camera=%s hour=%s required=%d avail=%d min_free=%d sufficient=%s",
                batch.camera_id,
                batch.hour,
                required,
                available,
                need_free,
                bool_text(available >= required + need_free),
            )
    if len(pool) > len(sample):
        log.info("dry_run_batch_truncated 干跑批次列表已截断 shown=%d total=%d", len(sample), len(pool))


def run_round(config: Config, runtime: Runtime) -> Dict[str, Any]:
    """单轮入口：非阻塞获取全局锁；拿不到记 lock_busy 并返回 status=lock_busy。

    获取成功后执行 _run_locked_round，并在 finally 释放锁。
    """
    if not runtime.lock.acquire():
        runtime.log.info("lock_busy 未获取到全局锁，本轮跳过 path=%s mode=%s", runtime.lock.path, runtime.lock.mode)
        return {"status": "lock_busy"}
    try:
        return _run_locked_round(config, runtime)
    finally:
        runtime.lock.release()


def _run_locked_round(config: Config, runtime: Runtime) -> Dict[str, Any]:
    """持锁执行一轮。

    流程：心跳（非干跑）/清理 probe 缓存 -> 加载状态 -> 检查机位根并扫描 -> 刷新快照、
    日期过滤与可合并判定 -> 干跑汇总直接返回 -> 清理失效失败记录 -> 过滤已隔离与
    退避中批次并按重试配额选取 -> 逐批处理（每批保存状态）-> 汇总统计写 cycle_done；
    中断/异常在 finally 保存状态。
    """
    log = runtime.log
    now = naming.now_local()
    round_started_epoch = time.time()
    if not config.dry_run:
        # 干跑不写任何运行期产物（除日志）；心跳只在实跑模式下维护
        runtime.heartbeat.touch()
    runtime.merger.prune()
    state = runtime.state.load()

    if not os.path.isdir(config.cameras_root):
        log.error("error 未找到机位根目录 event=missing_cameras_root path=%s", config.cameras_root)
        return {"status": "missing_root"}

    outcome = planner.scan(config.cameras_root, config.camera_ids)
    log.info(
        "scan_summary 扫描汇总 cameras=%d files=%d groups=%d unparsable=%d hint_mismatch=%d hour_dir_mismatch=%d missing_cameras=%d",
        len(outcome.file_counts),
        outcome.total_files,
        len(outcome.groups),
        sum(outcome.unparsable.values()),
        sum(outcome.hint_mismatch.values()),
        sum(outcome.hour_dir_mismatch.values()),
        len(outcome.missing_cameras),
    )
    if not getattr(runtime, "startup_candidates_logged", False):
        runtime.startup_candidates_logged = True
        log.info("startup_archive_candidates 启动归档候选数 candidates=%d", len(outcome.groups))
    if outcome.missing_cameras:
        log.warning(
            "missing_cameras 部分机位缺失 cameras=%s count=%d",
            ",".join(outcome.missing_cameras),
            len(outcome.missing_cameras),
        )
    for camera_id in sorted(outcome.unparsable):
        count = outcome.unparsable[camera_id]
        if count:
            log.info("unparsable_files 无法解析的文件 camera=%s count=%d", camera_id, count)

    stable_keys = runtime.planner.refresh(outcome.groups)
    groups = planner.filter_by_date(outcome.groups, config.camera_date_filter)
    if config.require_stable_snapshot:
        mergeable = runtime.planner.mergeable_batches(groups, now, stable_keys)
    else:
        # 单轮/冒烟模式：跳过两轮快照一致性，但静默期约束仍然生效
        mergeable = runtime.planner.eligible_batches(groups, now)
    waiting = max(0, len(groups) - len(mergeable))
    log.info(
        "batch_plan 批次计划 candidates=%d mergeable=%d waiting=%d limit=%d filter=%s stable_required=%s",
        len(groups),
        len(mergeable),
        waiting,
        config.max_batches_per_cycle,
        config.camera_date_filter or "none",
        bool_text(config.require_stable_snapshot),
    )

    if config.dry_run:
        _log_dry_run_summary(config, runtime, outcome, groups, mergeable, waiting)
        return {
            "status": "dry_run",
            "files": outcome.total_files,
            "groups": len(groups),
            "mergeable": len(mergeable),
            "waiting": waiting,
        }

    if config.camera_date_filter:
        log.warning(
            "cleanup_disabled_by_date_filter 日期过滤已强制关闭清理 filter=%s", config.camera_date_filter
        )

    stats = state["stats"]
    failures = state.get("failures")
    if not isinstance(failures, dict):
        failures = {}
    state["failures"] = failures
    # 清理本轮实际扫描过且小时组已消失的失败记录，避免状态无限膨胀；
    # missing_cameras 与未扫描（如 CAMERA_IDS 子集之外）的机位保留其 failures。
    scanned_keys = {
        "{0}|{1}".format(camera_id, hour) for camera_id, hour in outcome.groups
    }
    scanned_cameras = set(getattr(outcome, "scanned_cameras", ()) or ())
    scanned_cameras.update(camera_id for camera_id, _hour in outcome.groups)
    scanned_cameras.update(outcome.file_counts)
    stale_keys: List[str] = []
    for key in failures:
        text_key = str(key)
        if "|" not in text_key:
            continue
        camera_id = text_key.rsplit("|", 1)[0]
        if camera_id not in scanned_cameras:
            continue
        if key not in scanned_keys:
            stale_keys.append(key)
    for key in stale_keys:
        failures.pop(key, None)
    if stale_keys:
        log.info("failures_pruned 已清理失效失败记录 count=%d", len(stale_keys))

    merged = 0
    failed = 0
    deleted = 0
    bytes_archived = 0
    bytes_freed = 0
    aborted = False
    backoff_skipped = 0
    produced_archives: Set[str] = set()
    protect_mtime_since = round_started_epoch

    def _save_progress() -> None:
        state["failures"] = failures
        state["last_run_at"] = now.strftime("%Y-%m-%dT%H:%M:%S")
        runtime.state.save()

    finalized = False
    try:
        # 连续失败退避/终态隔离：quarantined 组不进入候选；未到 next_retry_at 的组本轮跳过
        eligible: List[Tuple[planner.ClipGroup, bool]] = []
        nearest_retry_at: Optional[float] = None
        for batch in mergeable:
            entry = failures.get(_batch_state_key(batch))
            if isinstance(entry, dict):
                if entry.get("quarantined"):
                    continue
                retry_at = float(entry.get("next_retry_at", 0) or 0)
                if retry_at > round_started_epoch:
                    backoff_skipped += 1
                    if nearest_retry_at is None or retry_at < nearest_retry_at:
                        nearest_retry_at = retry_at
                    continue
                eligible.append((batch, True))
            else:
                eligible.append((batch, False))
        if backoff_skipped:
            log.info(
                "batch_backoff 退避跳过 count=%d next_retry_at=%s",
                backoff_skipped,
                _format_epoch(nearest_retry_at),
            )
        selected: List[planner.ClipGroup] = []
        retry_selected = 0
        for batch, is_retry in eligible:
            if len(selected) >= config.max_batches_per_cycle:
                break
            if is_retry:
                if retry_selected >= config.max_retries_per_cycle:
                    continue
                retry_selected += 1
            selected.append(batch)
        stats["batches_backoff"] = int(stats.get("batches_backoff", 0)) + backoff_skipped

        for index, batch in enumerate(selected):
            if aborted or runtime.stop_requested:
                break
            result = _execute_batch(
                config, runtime, batch, produced_archives, protect_mtime_since, now
            )
            status = result["status"]
            key = _batch_state_key(batch)
            deleted_delta = int(result["deleted"])
            archived_delta = int(result["bytes_archived"])
            freed_delta = int(result["bytes_freed"])
            deleted += deleted_delta
            bytes_archived += archived_delta
            bytes_freed += freed_delta
            stats["sources_deleted"] = int(stats.get("sources_deleted", 0)) + deleted_delta
            stats["bytes_archived"] = int(stats.get("bytes_archived", 0)) + archived_delta
            stats["bytes_freed"] = int(stats.get("bytes_freed", 0)) + freed_delta
            if status == "merged":
                merged += 1
                stats["batches_merged"] = int(stats.get("batches_merged", 0)) + 1
                failures.pop(key, None)
            elif status == "failed":
                failed += 1
                stats["batches_failed"] = int(stats.get("batches_failed", 0)) + 1
                reason = str(result.get("reason", "unknown"))
                entry = failures.get(key)
                if not isinstance(entry, dict):
                    entry = {"count": 0}
                entry["count"] = int(entry.get("count", 0) or 0) + 1
                entry["last_reason"] = reason
                entry["updated_at"] = now.strftime("%Y-%m-%dT%H:%M:%S")
                failures[key] = entry
                quarantined_source = False
                if (
                    reason.startswith("source_probe_failed:")
                    and entry["count"] >= config.quarantine_after_attempts
                ):
                    bad_name = reason.split(":", 1)[1]
                    try:
                        quarantined_path = _quarantine_bad_source(
                            config, batch, bad_name, log=log
                        )
                    except Exception as exc:  # noqa: BLE001 - 隔离失败回退常规失败处理
                        log.warning(
                            "source_quarantine_failed 隔离坏源失败 camera=%s hour=%s file=%s error=%r",
                            batch.camera_id,
                            batch.hour,
                            bad_name,
                            exc,
                        )
                    else:
                        failures.pop(key, None)
                        quarantined_source = True
                        log.warning(
                            "source_quarantined 已隔离坏源片段 camera=%s hour=%s file=%s path=%s",
                            batch.camera_id,
                            batch.hour,
                            bad_name,
                            quarantined_path,
                        )
                        # 隔离移走坏源后回收已空的源小时目录（失败回退分支不受影响）
                        _cleanup_empty_hour_dirs(config, log, batch)
                if not quarantined_source:
                    if entry["count"] >= config.max_consecutive_failures:
                        exponent = max(0, entry["count"] - config.max_consecutive_failures)
                        backoff_hours = min(
                            float(MAX_FAILURE_BACKOFF_HOURS),
                            float(config.failure_backoff_hours) * (2 ** min(exponent, 16)),
                        )
                        entry["next_retry_at"] = round_started_epoch + backoff_hours * 3600
                        log.error(
                            "batch_stuck 批次连续失败，进入退避 camera=%s hour=%s failures=%d reason=%s next_retry_at=%s",
                            batch.camera_id,
                            batch.hour,
                            entry["count"],
                            entry["last_reason"],
                            _format_epoch(entry["next_retry_at"]),
                        )
                    if entry["count"] >= config.batch_max_attempts:
                        entry["quarantined"] = True
                        log.error(
                            "batch_quarantined 批次达到终态隔离 camera=%s hour=%s key=%s failures=%d last_reason=%s",
                            batch.camera_id,
                            batch.hour,
                            key,
                            entry["count"],
                            reason,
                        )
            elif status == "space_insufficient":
                aborted = True
                log.warning(
                    "batch_abort 空间不足，中止本轮剩余批次 reason=space_insufficient remaining=%d",
                    max(0, len(selected) - index - 1),
                )
            _save_progress()

        stats["cycles"] = int(stats.get("cycles", 0)) + 1
        stats["last_status"] = "space_insufficient" if aborted else "ok"
        _save_progress()
        finalized = True
        log.info(
            "cycle_done 本轮完成 merged=%d failed=%d deleted=%d bytes_archived=%d bytes_freed=%d backoff=%d aborted=%s stopped=%s",
            merged,
            failed,
            deleted,
            bytes_archived,
            bytes_freed,
            backoff_skipped,
            bool_text(aborted),
            bool_text(runtime.stop_requested),
        )
        return {
            "status": "ok",
            "merged": merged,
            "failed": failed,
            "deleted": deleted,
            "aborted": aborted,
            "backoff": backoff_skipped,
            "stopped": runtime.stop_requested,
        }
    finally:
        if not finalized:
            _save_progress()


def _log_startup(config: Config, log: logging.Logger) -> None:
    """记录启动摘要：配置、保护参数（关闭两轮稳定性时告警）、路径与时区自检。"""
    log.info(
        "startup 启动配置 dry_run=%s run_once=%s interval=%d quiet=%d factor=%s min_free_gb=%s cleanup=%s keep_days=%d max_batches=%d filter=%s level=%s",
        bool_text(config.dry_run),
        bool_text(config.run_once),
        config.scan_interval_seconds,
        config.quiet_period_minutes,
        config.space_safety_factor,
        config.min_free_space_gb,
        bool_text(config.cleanup_enabled),
        config.cleanup_keep_days,
        config.max_batches_per_cycle,
        config.camera_date_filter or "none",
        config.log_level,
    )
    log.info(
        "startup_guards 启动保护参数 stability_required=%s faststart=%s max_consecutive_failures=%d backoff_hours=%d "
        "orphan_part_max_age_hours=%d size_tolerance=%s audio_transcode_size_tolerance=%s",
        bool_text(config.require_stable_snapshot),
        bool_text(config.faststart),
        config.max_consecutive_failures,
        config.failure_backoff_hours,
        config.orphan_part_max_age_hours,
        config.size_tolerance,
        config.audio_transcode_size_tolerance,
    )
    if not config.require_stable_snapshot:
        # 两轮 (size, mtime) 一致性默认开启，仅在生产常驻下有效；
        # 关闭后仍要求"小时结束 + QUIET_PERIOD"与组内最新 mtime 静默。
        log.warning(
            "stability_required=false 已跳过两轮快照一致性校验（单轮/冒烟模式），"
            "仍要求小时结束+QUIET_PERIOD 与组内最新 mtime 静默"
        )
    log.info(
        "startup_paths 启动路径 cameras_root=%s camera_ids=%s log_dir=%s state_dir=%s config_file=%s",
        config.cameras_root,
        ",".join(config.camera_ids) if config.camera_ids else "auto",
        config.log_dir,
        config.state_dir,
        config.config_file or "none",
    )
    # 时区自检：全部"当前时间"统一固定 UTC+8，避免依赖宿主机/容器时区
    log.info(
        "tz_selfcheck 时区自检 offset=+08:00 now_local=%s",
        naming.now_local().strftime("%Y-%m-%dT%H:%M:%S"),
    )


def main(argv: Optional[List[str]] = None) -> int:
    """程序入口：加载配置 -> 初始化日志 -> 启动校验 -> 构造 Runtime/信号/启动日志/清理孤儿临时文件。

    * 配置错误或启动校验失败：stderr 打印原因并返回退出码 2；
    * RUN_ONCE=true：执行单轮并返回 run_once_exit_code（异常记日志返回 1）；
    * 常驻模式：循环执行 run_round，单轮异常记日志不退出；KeyboardInterrupt 返回 0。
    """
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print("[xiaomi-camera-archiver] 配置错误: {0}".format(exc), file=sys.stderr)
        return 2
    log = setup_logging(config)

    error, cameras = _startup_check(config)
    if error:
        log.error("startup_failed 启动校验失败 reason=%s", error)
        print("[xiaomi-camera-archiver] 启动校验失败: {0}".format(error), file=sys.stderr)
        return 2

    runtime = Runtime(config, log)
    _install_signal_handlers(runtime)
    _log_startup(config, log)
    log.info("startup_cameras 启动扫描机位 cameras=%s count=%d", ",".join(cameras), len(cameras))
    if not config.dry_run:
        removed = merger.cleanup_orphan_temps(
            config.cameras_root, config.orphan_part_max_age_hours, now_epoch=time.time(), log=log
        )
        if removed:
            log.info("orphan_temp_cleanup_done 启动孤儿临时文件清理完成 removed=%d", removed)

    if config.run_once:
        try:
            result = run_round(config, runtime)
        except Exception as exc:  # noqa: BLE001 - 单轮模式异常直接非 0 退出
            log.error("error 单轮运行异常 mode=run_once error=%r\n%s", exc, traceback.format_exc())
            return 1
        exit_code = run_once_exit_code(config, result)
        log.info(
            "run_once_done 单轮运行结束 status=%s merged=%s failed=%s aborted=%s exit_code=%d",
            result.get("status"),
            result.get("merged", 0),
            result.get("failed", 0),
            bool_text(bool(result.get("aborted"))),
            exit_code,
        )
        return exit_code

    try:
        while not runtime.stop_requested:
            try:
                run_round(config, runtime)
            except Exception as exc:  # noqa: BLE001 - 常驻模式不允许退出
                log.error("error 循环轮次异常 mode=loop error=%r\n%s", exc, traceback.format_exc())
            time.sleep(config.scan_interval_seconds)
    except KeyboardInterrupt:
        log.info("shutdown 收到键盘中断退出 reason=keyboard_interrupt")
        return 0


if __name__ == "__main__":
    sys.exit(main())
