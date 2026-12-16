"""拼接、校验与原子改名。

约束：
* 视频流只允许 ``-c copy``，禁止任何滤波/重编码参数；
* 音频例外：某些机位音频为 ``pcm_alaw`` 等 MP4 容器不支持的编码（小米 1080p 机位即如此），
  此时仅对音频回退 ``-c:a aac -b:a 64k``（原生编码器支持时追加 ``-aac_coder fast`` 提速），
  视频仍保持 copy；由 probe 探测决定，兼容 MP4 的音频（aac/mp3/mp2/ac3/eac3/opus/alac/flac）永不转码；
* concat 列表使用绝对路径，``file '<path>'``，单引号按 ffmpeg 规则转义（``'`` -> ``'\''``）；
* 先写 ``<target>.part.mp4``，ffprobe 校验（时长 ≥95%，体积下限分转码分级：默认 90%、
  音频转码批次 80%）通过才 ``os.replace`` 成正式名；
* 单片段不调用 ffmpeg，直接移动；跨文件系统（EXDEV）时复制到 .part 校验大小后改名；
* 任何失败/异常（含 TimeoutExpired、KeyboardInterrupt）都删除 .part 与列表，保留全部源文件；
* ffprobe 失败不缓存，下一轮自动重试；
* 启动时清理疑似孤儿 ``*.part.mp4`` / ``*.concat.txt``（仅限归档命名目录内）。
日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

if __package__:
    from . import naming
    from .naming import Clip
else:  # pragma: no cover - 容器内扁平布局
    import naming  # type: ignore
    from naming import Clip  # type: ignore

LOGGER = logging.getLogger("xiaomi-camera-archiver.merger")

DURATION_TOLERANCE = 0.95
# 输出体积下限（Merger 默认值，可由配置覆盖）：非转码批次 / 音频回退转码批次
DEFAULT_SIZE_TOLERANCE = 0.9
DEFAULT_AUDIO_TRANSCODE_SIZE_TOLERANCE = 0.8
FFMPEG_TIMEOUT_SECONDS = 3600
# MP4 容器可直接容纳、无需重编码的音频编码（opus 由 movenc 以 'Opus' 标签写入）；
# 其余编码（尤其 pcm_*，如 pcm_alaw）一律视为不兼容，需音频回退转码
MP4_SAFE_AUDIO_CODECS = frozenset({"aac", "mp3", "mp2", "ac3", "eac3", "opus", "alac", "flac"})
# 音频回退转码参数：AAC 64k + fast 编码器选项（ffmpeg 5.1+ 原生 aac 支持 -aac_coder fast）
AUDIO_FALLBACK_BITRATE = "64k"


def parse_bitrate_bps(value: str) -> Optional[int]:
    """解析 ffmpeg 风格码率文本为 bits/s（k=1000、m=1000000，支持小数）；非法返回 None。

    空串、非数字、nan/inf、非正值或溢出均返回 None。
    """
    text = str(value or "").strip().lower()
    if not text:
        return None
    multiplier = 1
    if text.endswith("k"):
        multiplier = 1000
        text = text[:-1]
    elif text.endswith("m"):
        multiplier = 1000000
        text = text[:-1]
    try:
        amount = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount):
        return None
    scaled = amount * multiplier
    if not math.isfinite(scaled):
        return None
    try:
        bps = int(scaled)
    except (ValueError, OverflowError):
        return None
    return bps if bps > 0 else None


# 回退目标码率（bits/s）由实际回退参数常量解析，避免与 -b:a 硬编码失配
AUDIO_FALLBACK_TARGET_BPS = parse_bitrate_bps(AUDIO_FALLBACK_BITRATE) or 0


def is_mp4_safe_audio(codec: str) -> bool:
    """音频编码能否直接 copy 进 MP4 容器；``pcm_*``（如 pcm_alaw）一律不兼容。"""
    name = str(codec or "").strip().lower()
    if not name or name.startswith("pcm_"):
        return False
    return name in MP4_SAFE_AUDIO_CODECS


def incompatible_audio_codecs(codecs: Sequence[str]) -> Tuple[str, ...]:
    """从探测到的音频编码集合中筛出 MP4 不兼容项（去重、排序）。"""
    found = set()
    for codec in codecs:
        name = str(codec or "").strip().lower()
        if name and not is_mp4_safe_audio(name):
            found.add(name)
    return tuple(sorted(found))


def audio_fallback_args(aac_coder_fast_supported: bool) -> List[str]:
    """音频回退参数：只对音频转码，视频由全局 ``-c copy`` 保持不重编码。"""
    args = ["-c:a", "aac", "-b:a", AUDIO_FALLBACK_BITRATE]
    if aac_coder_fast_supported:
        args.extend(["-aac_coder", "fast"])
    return args


# 孤儿临时文件：<YYYYMMDD>_<HH>[_pN].mp4.part.mp4 / .concat.txt
ORPHAN_TEMP_PATTERN = re.compile(r"^(\d{8})_(\d{2})(?:_p\d+)?\.mp4(?:\.part\.mp4|\.concat\.txt)$")


def escape_concat_path(path: str) -> str:
    """ffmpeg concat 单引号转义：``'`` -> ``'\\''``。"""
    return path.replace("'", "'\\''")


def build_concat_line(path: str) -> str:
    """生成 ffmpeg concat 列表的一行：``file '<转义后的路径>'``。"""
    return "file '{0}'".format(escape_concat_path(path))


def write_concat_list(list_path: str, paths: Sequence[str]) -> None:
    """以 UTF-8 写出 concat 列表文件（每行一个绝对路径的 build_concat_line）。"""
    with open(list_path, "w", encoding="utf-8") as handle:
        for path in paths:
            handle.write(build_concat_line(os.path.abspath(path)) + "\n")


def stderr_tail(text: Optional[str], limit: int = 200) -> str:
    """压缩空白并保留尾部，避免多行 ffmpeg 错误的关键信息被头部截断。"""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= limit:
        return compact
    return compact[-limit:]


@dataclass
class ProbeResult:
    """ffprobe 探测结果。

    has_video：是否存在视频流；duration：探测时长（秒，取 format/stream 最大值，缺失为 0）；
    audio_codecs：音频流编码名元组（小写、非空）；audio_bitrate：首个有效音频码率 bits/s。
    """

    has_video: bool
    duration: float
    audio_codecs: Tuple[str, ...] = ()
    audio_bitrate: Optional[int] = None


@dataclass
class MergeOutcome:
    """单批合并结果；reason 为内部原因码契约（调用方/tests 依赖）。

    失败原因码：no_clips、target_exists、move_failed:<err>、mkdir_failed:<err>、
    source_probe_failed:<文件名>、ffmpeg_rc:<rc>:<stderr尾>、probe_output_failed、
    no_video_stream、zero_duration、duration_short:实际<下限、
    output_stat_failed:<err>、size_short:实际<下限、os_error:<err>；
    成功原因码：moved_single（单片段移动）、copied_single（跨设备复制）、merged（ffmpeg 拼接）。
    """

    ok: bool
    reason: str
    target_path: Optional[str] = None
    part_path: Optional[str] = None
    clips: int = 0
    source_bytes: int = 0
    source_duration: float = 0.0
    output_duration: float = 0.0
    output_bytes: int = 0
    sources_moved: bool = False
    audio_transcoded: bool = False
    audio_codecs: Tuple[str, ...] = ()
    size_tolerance: float = 0.0


class ProcessRunner:
    """真实子进程执行器；测试可注入同名接口的 fake。"""

    def run(self, cmd: Sequence[str]) -> subprocess.CompletedProcess:
        """执行外部命令并捕获 stdout/stderr（文本模式，超时 FFMPEG_TIMEOUT_SECONDS）。"""
        return subprocess.run(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )


class Merger:
    """视频合并器：单片段移动、多片段 concat -c copy、校验与临时文件登记。"""

    def __init__(
        self,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        runner: Optional[ProcessRunner] = None,
        log: logging.Logger = LOGGER,
        faststart: bool = False,
        size_tolerance: float = DEFAULT_SIZE_TOLERANCE,
        audio_transcode_size_tolerance: float = DEFAULT_AUDIO_TRANSCODE_SIZE_TOLERANCE,
    ) -> None:
        """初始化合并器（可注入 runner/logger 及 faststart、两档体积容差）。

        初始化 probe 缓存、活动临时文件集合与 -aac_coder fast 能力缓存；
        失败探测不写入 _probes（下一轮自动重试）。
        """
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self._runner = runner or ProcessRunner()
        self._probes: Dict[str, Optional[ProbeResult]] = {}
        self._active_temps: Set[str] = set()
        self.faststart = bool(faststart)
        self.size_tolerance = float(size_tolerance)
        self.audio_transcode_size_tolerance = float(audio_transcode_size_tolerance)
        self._aac_coder_fast_cache: Optional[bool] = None
        self.log = log

    # --------------------------------------------------------- 活动临时文件
    def _register_temp(self, path: str) -> None:
        """登记活动临时文件绝对路径，供信号中断时 cleanup_active_temps 清理。"""
        self._active_temps.add(os.path.abspath(path))

    def _unregister_temp(self, path: str) -> None:
        """从活动集合注销临时文件绝对路径（正常清理完成后调用）。"""
        self._active_temps.discard(os.path.abspath(path))

    def cleanup_active_temps(self) -> None:
        """删除当前正在使用的 .part/.concat 临时文件（信号处理用）。"""
        for path in list(self._active_temps):
            self._remove_file(path)
        self._active_temps.clear()

    # -------------------------------------------------------------- ffprobe 探测
    def probe(self, path: str) -> Optional[ProbeResult]:
        """探测媒体信息。失败结果**不缓存**，下一轮（或下次调用）会重新尝试。"""
        key = os.path.abspath(path)
        if key in self._probes:
            return self._probes[key]
        result = self._probe_uncached(key)
        if result is not None:
            self._probes[key] = result
        return result

    def prune(self) -> None:
        """丢弃已不存在文件的时长缓存（常驻进程内存友好）。"""
        for key in list(self._probes):
            if not os.path.exists(key):
                del self._probes[key]

    def _probe_uncached(self, path: str) -> Optional[ProbeResult]:
        """直接调用 ffprobe 探测媒体信息（不读写缓存）。

        由 probe 缓存成功结果；失败/异常/输出非法返回 None 且不缓存，下一轮自动重试。
        """
        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            path,
        ]
        try:
            proc = self._runner.run(cmd)
        except Exception as exc:  # noqa: BLE001 - 子进程异常统一降级为探测失败
            self.log.warning("probe_failed ffprobe 探测失败 path=%s error=%r", path, exc)
            return None
        if proc.returncode != 0:
            self.log.warning(
                "probe_failed ffprobe 探测失败 path=%s rc=%s stderr=%s",
                path,
                proc.returncode,
                (proc.stderr or "").strip()[:200],
            )
            return None
        try:
            payload = json.loads(proc.stdout or "{}")
        except ValueError:
            self.log.warning("probe_failed ffprobe 输出不是有效 JSON path=%s reason=bad_json", path)
            return None
        if not isinstance(payload, dict):
            self.log.warning("probe_failed ffprobe 返回数据结构异常 path=%s reason=bad_payload", path)
            return None
        streams = payload.get("streams") or []
        has_video = any(
            isinstance(stream, dict) and stream.get("codec_type") == "video" for stream in streams
        )
        audio_codecs = tuple(
            str(stream.get("codec_name") or "").strip().lower()
            for stream in streams
            if isinstance(stream, dict)
            and stream.get("codec_type") == "audio"
            and str(stream.get("codec_name") or "").strip()
        )
        audio_bitrate: Optional[int] = None
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("codec_type") != "audio":
                continue
            raw_bitrate = stream.get("bit_rate")
            if raw_bitrate is None:
                continue
            try:
                candidate_bitrate = int(float(str(raw_bitrate).strip()))
            except (TypeError, ValueError):
                continue
            if candidate_bitrate > 0:
                audio_bitrate = candidate_bitrate
                break
        duration = 0.0
        candidates = []
        fmt = payload.get("format")
        if isinstance(fmt, dict):
            candidates.append(fmt.get("duration"))
        for stream in streams:
            if isinstance(stream, dict):
                candidates.append(stream.get("duration"))
        for candidate in candidates:
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if value > 0 and value > duration:
                duration = value
        return ProbeResult(
            has_video=has_video,
            duration=duration,
            audio_codecs=audio_codecs,
            audio_bitrate=audio_bitrate,
        )

    def _incompatible_audio_codecs(self, clips: Sequence[Clip]) -> Tuple[str, ...]:
        """返回源片段中无法直接 copy 进 MP4 的音频编码（去重、排序）。

        probe 结果未知（无 codec_name / 探测失败）时按兼容处理，保持纯 copy 行为。
        """
        codecs: List[str] = []
        for clip in clips:
            result = self.probe(clip.path)
            if result is not None and result.audio_codecs:
                codecs.extend(result.audio_codecs)
        return incompatible_audio_codecs(codecs)

    def _supports_aac_coder_fast(self) -> bool:
        """ffmpeg 原生 aac 是否支持 ``-aac_coder fast``。

        ffmpeg 5.1+ 原生编码器支持该选项；不支持（或探测失败）时降级为默认编码参数并记一条
        WARN，避免因未知参数导致整批 ffmpeg 失败。结果在实例内缓存（常驻进程只探测一次）。
        """
        if self._aac_coder_fast_cache is not None:
            return self._aac_coder_fast_cache
        supported = False
        cmd = [self.ffmpeg_bin, "-hide_banner", "-h", "encoder=aac"]
        try:
            proc = self._runner.run(cmd)
            text = "{0}\n{1}".format(proc.stdout or "", proc.stderr or "").lower()
            supported = (
                proc.returncode == 0
                and "aac_coder" in text
                and re.search(r"\bfast\b", text) is not None
            )
        except Exception as exc:  # noqa: BLE001 - 探测失败一律按不支持降级
            self.log.warning("audio_fallback_aac_coder_probe_failed 探测 -aac_coder fast 支持失败 error=%r", exc)
        if not supported:
            self.log.warning(
                "audio_fallback_aac_coder_unsupported 当前 ffmpeg 原生 aac 不支持 -aac_coder fast，"
                "已降级为默认编码参数（速度较慢，输出仍有效）"
            )
        self._aac_coder_fast_cache = supported
        return supported

    def _source_durations(self, clips: Sequence[Clip]) -> Tuple[Optional[float], Optional[str]]:
        """串行探测各片段时长并累加（probe 结果带缓存）；失败返回 (None, 该片段路径)。"""
        total = 0.0
        for clip in clips:
            result = self.probe(clip.path)
            if result is None or result.duration <= 0:
                return None, clip.path
            total += result.duration
        return total, None

    def _expected_transcoded_bytes(self, clips: Sequence[Clip], source_bytes: int) -> float:
        """音频回退转码后的预期体积基线。

        按每个源片段的音频码率与当前回退目标码率（AUDIO_FALLBACK_TARGET_BPS）之差
        估算缩减量：reduction = sum(max(0, src_audio_bps - target_bps) * duration / 8)。
        任一 clip 缺少/非法音频码率或时长、或元数据不自洽（按码率×时长估算的音频
        原始字节超过片段总大小）时，回退为原始 source_bytes（保持旧阈值语义）；
        若估算缩减量 >= source_bytes（同样说明元数据异常），也回退 source_bytes，
        绝不返回极小值导致 minimum_size 归零而关闭截断检查。
        """
        target_bps = AUDIO_FALLBACK_TARGET_BPS
        fallback = float(source_bytes)
        if target_bps <= 0 or source_bytes <= 0:
            return fallback
        reduction = 0.0
        for clip in clips:
            result = self.probe(clip.path)
            if result is None:
                return fallback
            audio_bitrate = result.audio_bitrate
            duration = result.duration
            if audio_bitrate is None:
                return fallback
            try:
                bitrate_value = float(audio_bitrate)
                duration_value = float(duration)
            except (TypeError, ValueError):
                return fallback
            if (
                not math.isfinite(bitrate_value)
                or bitrate_value <= 0
                or not math.isfinite(duration_value)
                or duration_value <= 0
            ):
                return fallback
            estimated_audio_bytes = bitrate_value * duration_value / 8.0
            if (
                not math.isfinite(estimated_audio_bytes)
                or estimated_audio_bytes > float(clip.size)
            ):
                return fallback
            reduction += max(0.0, bitrate_value - target_bps) * duration_value / 8.0
        if not math.isfinite(reduction) or reduction >= fallback:
            return fallback
        expected = fallback - reduction
        if not math.isfinite(expected) or expected <= 0:
            return fallback
        return expected

    # ------------------------------------------------------------------ 合并执行
    def merge(self, clips: Sequence[Clip], target_path: str) -> MergeOutcome:
        """合并入口：空片段返回 no_clips；单片段直接移动，多片段走 ffmpeg concat。"""
        items = list(clips)
        if not items:
            return MergeOutcome(ok=False, reason="no_clips")
        target = os.path.abspath(target_path)
        source_bytes = sum(int(clip.size) for clip in items)
        if len(items) == 1:
            return self._move_single(items[0], target, source_bytes)
        return self._concat(items, target, source_bytes)

    def _move_single(self, clip: Clip, target: str, source_bytes: int) -> MergeOutcome:
        """单片段合并：直接 os.replace 移动到目标（不调用 ffmpeg）。

        创建输出目录、目标已存在返回 target_exists、EXDEV 回退 _copy_across_devices；
        失败记 move_failed 并返回 reason=move_failed:<err>，成功返回 moved_single。
        """
        out_dir = os.path.dirname(target)
        try:
            os.makedirs(out_dir, exist_ok=True)
            if os.path.exists(target):
                return MergeOutcome(
                    ok=False, reason="target_exists", target_path=target, clips=1, source_bytes=source_bytes
                )
            try:
                os.replace(clip.path, target)
            except OSError as exc:
                if getattr(exc, "errno", None) != errno.EXDEV:
                    raise
                return self._copy_across_devices(clip, target, source_bytes)
        except OSError as exc:
            self.log.warning("move_failed 移动文件失败 source=%s target=%s error=%r", clip.path, target, exc)
            return MergeOutcome(
                ok=False,
                reason="move_failed:{0}".format(exc),
                target_path=target,
                clips=1,
                source_bytes=source_bytes,
            )
        return MergeOutcome(
            ok=True,
            reason="moved_single",
            target_path=target,
            clips=1,
            source_bytes=source_bytes,
            source_duration=0.0,
            output_duration=0.0,
            output_bytes=source_bytes,
            sources_moved=True,
            size_tolerance=self.size_tolerance,
        )

    def _copy_across_devices(self, clip: Clip, target: str, source_bytes: int) -> MergeOutcome:
        """EXDEV：复制到 ``<target>.part.mp4`` -> 校验大小 -> 原子改名；失败删 part。

        源文件保留，由主流程在成功后复核 (size, mtime) 再 unlink。
        """
        part = target + ".part.mp4"
        self._register_temp(part)
        try:
            source_size = os.path.getsize(clip.path)
            shutil.copy2(clip.path, part)
            if os.path.getsize(part) != source_size:
                raise OSError("copy_size_mismatch:{0}!={1}".format(os.path.getsize(part), source_size))
            os.replace(part, target)
        except BaseException:
            self._remove_file(part)
            raise
        finally:
            self._unregister_temp(part)
        return MergeOutcome(
            ok=True,
            reason="copied_single",
            target_path=target,
            part_path=part,
            clips=1,
            source_bytes=source_bytes,
            output_bytes=source_bytes,
            sources_moved=False,
            size_tolerance=self.size_tolerance,
        )

    def _concat(self, clips: Sequence[Clip], target: str, source_bytes: int) -> MergeOutcome:
        """多片段拼接：ffmpeg concat ``-c copy`` 写入 .part，校验通过后原子改名。

        流程：创建输出目录 -> 串行探测源时长 -> 写 concat 列表 -> 探测不兼容音频并
        仅对音频回退转码（视频始终 copy，支持时追加 -aac_coder fast）-> 执行 ffmpeg ->
        校验视频流/时长（>=95%）/体积（音频转码批次用 _expected_transcoded_bytes 估算基线，
        否则用 source_bytes）-> os.replace 成正式名并更新 probe 缓存。
        失败/异常统一删除 .part 与 concat 列表并保留源文件；OSError 返回 os_error，
        其他异常清理后重抛；失败原因码见 MergeOutcome。
        """
        out_dir = os.path.dirname(target)
        part = target + ".part.mp4"
        list_path = target + ".concat.txt"
        base = MergeOutcome(
            ok=False,
            reason="",
            target_path=target,
            part_path=part,
            clips=len(clips),
            source_bytes=source_bytes,
        )
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            base.reason = "mkdir_failed:{0}".format(exc)
            return base

        total_duration, bad_source = self._source_durations(clips)
        if total_duration is None:
            base.reason = "source_probe_failed:{0}".format(os.path.basename(bad_source or ""))
            return base
        base.source_duration = total_duration

        self._register_temp(list_path)
        self._register_temp(part)
        try:
            write_concat_list(list_path, [os.path.abspath(clip.path) for clip in clips])
            cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "warning",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                list_path,
                "-c",
                "copy",
            ]
            bad_audio = self._incompatible_audio_codecs(clips)
            audio_transcoded = bool(bad_audio)
            size_tolerance = (
                self.audio_transcode_size_tolerance if audio_transcoded else self.size_tolerance
            )
            if audio_transcoded:
                # 仅音频回退转码：视频保持 copy；避免 pcm_alaw 等无法封装进 MP4 导致整批失败。
                # 64k + fast 编码器选项控制耗时（1080p 每批明显提速），体积下限用转码阈值。
                fallback_args = audio_fallback_args(self._supports_aac_coder_fast())
                self.log.warning(
                    "audio_transcode_fallback 触发音频回退转码 camera_clip=%s codecs=%s args=%s size_tolerance=%s",
                    os.path.basename(items_first_path(clips)),
                    ",".join(bad_audio),
                    " ".join(fallback_args),
                    size_tolerance,
                )
                cmd.extend(fallback_args)
            if self.faststart:
                # 默认关闭：本地归档无需网络渐进播放，避免一次全量重写与峰值空间翻倍
                cmd.extend(["-movflags", "+faststart"])
            cmd.append(part)
            self.log.debug("ffmpeg_cmd 执行 ffmpeg 命令 cmd=%s", " ".join(cmd))
            proc = self._runner.run(cmd)
            if proc.returncode != 0:
                self._remove_file(part)
                base.reason = "ffmpeg_rc:{0}:{1}".format(proc.returncode, stderr_tail(proc.stderr))
                return base
            probe = self.probe(part)
            if probe is None:
                self._remove_file(part)
                base.reason = "probe_output_failed"
                return base
            if not probe.has_video:
                self._remove_file(part)
                base.reason = "no_video_stream"
                return base
            if probe.duration <= 0:
                self._remove_file(part)
                base.reason = "zero_duration"
                return base
            minimum = total_duration * DURATION_TOLERANCE
            if probe.duration < minimum:
                self._remove_file(part)
                base.reason = "duration_short:{0:.2f}<{1:.2f}".format(probe.duration, minimum)
                return base
            try:
                output_size = int(os.path.getsize(part))
            except OSError as exc:
                self._remove_file(part)
                base.reason = "output_stat_failed:{0}".format(exc)
                return base
            expected_bytes = (
                self._expected_transcoded_bytes(clips, source_bytes)
                if audio_transcoded
                else float(source_bytes)
            )
            minimum_size = int(expected_bytes * size_tolerance)
            if source_bytes > 0 and output_size < minimum_size:
                self._remove_file(part)
                base.reason = "size_short:{0}<{1}".format(output_size, minimum_size)
                return base
            os.replace(part, target)
            self._probes.pop(os.path.abspath(part), None)
            self._probes[target] = probe
            return MergeOutcome(
                ok=True,
                reason="merged",
                target_path=target,
                part_path=part,
                clips=len(clips),
                source_bytes=source_bytes,
                source_duration=total_duration,
                output_duration=probe.duration,
                output_bytes=output_size,
                audio_transcoded=audio_transcoded,
                audio_codecs=bad_audio,
                size_tolerance=size_tolerance,
            )
        except OSError as exc:
            self._remove_file(part)
            base.reason = "os_error:{0}".format(exc)
            return base
        except BaseException:
            # TimeoutExpired / KeyboardInterrupt / 其他任意异常：不得泄漏 .part，保留全部源
            self._remove_file(part)
            raise
        finally:
            self._remove_file(list_path)
            self._unregister_temp(part)
            self._unregister_temp(list_path)

    @staticmethod
    def _remove_file(path: str) -> None:
        """静默删除文件（不存在或删除失败均忽略），用于清理 .part/列表临时文件。"""
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError:
            return


def items_first_path(clips: Sequence[Clip]) -> str:
    """取首片段路径（仅用于日志标识）。"""
    return clips[0].path if clips else ""


def cleanup_orphan_temps(
    cameras_root: str,
    max_age_hours: float,
    now_epoch: Optional[float] = None,
    log: logging.Logger = LOGGER,
) -> int:
    """清理归档目录中的孤儿临时文件（启动时调用一次）。

    严格限定在本工具归档命名目录内：``<root>/<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4.part.mp4|.concat.txt``。
    ``*.part.mp4`` 只在实际成功时原子改名，崩溃/断电/被 kill -9 时可能残留；
    只清理 mtime 早于 ``max_age_hours`` 的文件，避免误删正在进行中的合并。
    返回删除数量。
    """
    if max_age_hours is None or float(max_age_hours) <= 0:
        return 0
    reference = float(now_epoch) if now_epoch is not None else time.time()
    cutoff = reference - float(max_age_hours) * 3600.0
    removed = 0
    try:
        cameras = sorted(os.listdir(cameras_root))
    except OSError as exc:
        log.warning("orphan_cleanup_scan_failed 扫描孤儿临时文件失败 root=%s error=%r", cameras_root, exc)
        return 0
    for camera in cameras:
        camera_dir = os.path.join(cameras_root, camera)
        if camera.startswith(".") or not os.path.isdir(camera_dir):
            continue
        try:
            days = sorted(os.listdir(camera_dir))
        except OSError:
            continue
        for day in days:
            if not naming.DAY_DIR_PATTERN.match(day):
                continue
            day_dir = os.path.join(camera_dir, day)
            if not os.path.isdir(day_dir):
                continue
            try:
                names = sorted(os.listdir(day_dir))
            except OSError:
                continue
            for name in names:
                match = ORPHAN_TEMP_PATTERN.match(name)
                if not match:
                    continue
                if match.group(1) != day:  # 目录日期与文件名日期必须一致
                    continue
                path = os.path.join(day_dir, name)
                try:
                    stat_result = os.stat(path)
                except OSError:
                    continue
                if stat_result.st_mtime >= cutoff:
                    continue
                try:
                    os.unlink(path)
                except OSError as exc:
                    log.warning("orphan_temp_remove_failed 删除孤儿临时文件失败 path=%s error=%r", path, exc)
                    continue
                removed += 1
                age_hours = (reference - stat_result.st_mtime) / 3600.0
                log.info("orphan_temp_removed 已清理孤儿临时文件 path=%s age_hours=%.1f", path, age_hours)
    return removed
