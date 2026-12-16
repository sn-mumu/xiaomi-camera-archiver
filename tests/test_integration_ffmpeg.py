"""真实 ffmpeg/ffprobe 集成测试 + 故障注入用例。

* RealConcatIntegrationTest：本机存在 ffmpeg/ffprobe 时**真实执行**（不 skip）：
  用 lavfi testsrc 生成 3 段 2s mpeg4，走 Merger 的真实 concat 路径，
  断言输出可 probe、时长 ≥95%、体积 ≥90%、无 .part/.concat.txt 残留。
* ProbeRetryIntegrationTest：真实 ffprobe 首次失败、第二轮重试成功（失败不缓存）。
* TimeoutCleanupTest：fake runner 抛 subprocess.TimeoutExpired，断言 .part 与列表被清理、
  源文件保留（不依赖真实 ffmpeg）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime

from app.merger import Merger, ProcessRunner
from app.naming import Clip

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

CAMERA = "607ea4c67336"
HOUR_DIR = "2025090112"


def make_test_clip(root, name, seconds=2):
    """用真实 ffmpeg 生成一段 testsrc 视频并构造 Clip。"""
    hour_dir = os.path.join(root, CAMERA, HOUR_DIR)
    os.makedirs(hour_dir, exist_ok=True)
    path = os.path.join(hour_dir, name)
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=20",
            "-t",
            str(seconds),
            "-c:v",
            "mpeg4",
            "-pix_fmt",
            "yuv420p",
            path,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )
    stat_result = os.stat(path)
    return Clip(
        path=os.path.abspath(path),
        camera_id=CAMERA,
        start=datetime(2025, 9, 1, 12, 29, 6),
        size=int(stat_result.st_size),
        mtime=float(stat_result.st_mtime),
    )


def make_alaw_test_clip(root, name, seconds=2):
    """生成带 pcm_alaw 音频的源片段（小米 1080p 机位同款编码）。

    ffmpeg 不能把 pcm_alaw 写进 mp4（mov muxer 拒绝该 tag），因此先封装为 .mov
    再重命名为 .mp4：ffprobe/ffmpeg 按内容探测，与相机实际产出的 .mp4 行为一致。
    """
    hour_dir = os.path.join(root, CAMERA, HOUR_DIR)
    os.makedirs(hour_dir, exist_ok=True)
    path = os.path.join(hour_dir, name)
    mov_path = path + ".mov"
    subprocess.run(
        [
            FFMPEG,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=640x480:rate=20",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            str(seconds),
            "-c:v",
            "mpeg4",
            "-q:v",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "pcm_alaw",
            "-ar",
            "16000",
            mov_path,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )
    os.replace(mov_path, path)
    stat_result = os.stat(path)
    return Clip(
        path=os.path.abspath(path),
        camera_id=CAMERA,
        start=datetime(2025, 9, 1, 12, 29, 6),
        size=int(stat_result.st_size),
        mtime=float(stat_result.st_mtime),
    )


def probe_streams(path):
    """直接调 ffprobe 取原始流信息（断言编码类型用，不经 Merger 缓存）。"""
    proc = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError:
        return []
    return [stream for stream in payload.get("streams") or [] if isinstance(stream, dict)]


def probe_media(path):
    """直接调 ffprobe 取流与容器信息（独立于 Merger 的解析）。"""
    proc = subprocess.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            path,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return {}
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def source_audio_bitrate_and_duration(path):
    """独立读取源片段音频码率与时长，供测试内手算转码缩减量（不调用 Merger 私有方法）。"""
    payload = probe_media(path)
    streams = [s for s in payload.get("streams") or [] if isinstance(s, dict)]
    audio = [s for s in streams if s.get("codec_type") == "audio"][0]
    bitrate = int(float(audio["bit_rate"]))
    durations = []
    fmt = payload.get("format")
    candidates = [fmt.get("duration") if isinstance(fmt, dict) else None]
    candidates.extend(stream.get("duration") for stream in streams)
    for candidate in candidates:
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if value > 0:
            durations.append(value)
    if not durations:
        raise AssertionError("ffprobe 未返回有效时长: {0}".format(path))
    return bitrate, max(durations)


@unittest.skipUnless(FFMPEG and FFPROBE, "需要本机安装真实 ffmpeg/ffprobe")
class RealConcatIntegrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.target = os.path.join(self.root, CAMERA, "20250901", "20250901_12.mp4")

    def test_three_clip_concat_output_is_valid(self):
        clips = [
            make_test_clip(self.root, "29M06S_1756700901.mp4"),
            make_test_clip(self.root, "29M08S_1756700902.mp4"),
            make_test_clip(self.root, "29M10S_1756700903.mp4"),
        ]
        merger = Merger(FFMPEG, FFPROBE)
        outcome = merger.merge(clips, self.target)

        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.target + ".part.mp4"))
        self.assertFalse(os.path.exists(self.target + ".concat.txt"))
        self.assertGreaterEqual(outcome.output_duration, outcome.source_duration * 0.95)
        self.assertGreaterEqual(outcome.output_bytes, int(outcome.source_bytes * 0.9))
        # 源文件保留（删除由编排层复核 (size, mtime) 后执行）
        for clip in clips:
            self.assertTrue(os.path.exists(clip.path))
        # 输出本身可被全新 Merger 独立 probe（不走缓存）
        probe = Merger(FFMPEG, FFPROBE).probe(self.target)
        self.assertIsNotNone(probe)
        self.assertTrue(probe.has_video)
        self.assertGreater(probe.duration, 0)


@unittest.skipUnless(FFMPEG and FFPROBE, "需要本机安装真实 ffmpeg/ffprobe")
class AlawTranscodeIntegrationTest(unittest.TestCase):
    """真实 pcm_alaw 源：仅音频回退 AAC，视频保持 copy，体积用转码阈值。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.target = os.path.join(self.root, CAMERA, "20250901", "20250901_12.mp4")

    def test_alaw_sources_transcoded_to_aac_video_kept_copy(self):
        clips = [
            make_alaw_test_clip(self.root, "29M06S_1756700901.mp4"),
            make_alaw_test_clip(self.root, "29M08S_1756700902.mp4"),
            make_alaw_test_clip(self.root, "29M10S_1756700903.mp4"),
        ]
        source_streams = probe_streams(clips[0].path)
        source_video = [s for s in source_streams if s.get("codec_type") == "video"][0]
        source_audio = [s for s in source_streams if s.get("codec_type") == "audio"][0]
        self.assertEqual(source_video.get("codec_name"), "mpeg4")
        self.assertEqual(source_audio.get("codec_name"), "pcm_alaw")

        merger = Merger(FFMPEG, FFPROBE)
        outcome = merger.merge(clips, self.target)

        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(outcome.audio_transcoded)
        self.assertIn("pcm_alaw", outcome.audio_codecs)
        self.assertAlmostEqual(outcome.size_tolerance, 0.8)
        self.assertGreaterEqual(outcome.output_duration, outcome.source_duration * 0.95)
        # 音频回退转码批次：测试内用 ffprobe 独立读取 audio bit_rate/duration 手算 expected
        reduction = 0.0
        for clip in clips:
            bitrate, duration = source_audio_bitrate_and_duration(clip.path)
            self.assertGreater(bitrate, 64000)
            self.assertGreater(duration, 0.0)
            reduction += max(0, bitrate - 64000) * duration / 8.0
        expected_bytes = outcome.source_bytes - reduction
        self.assertGreater(expected_bytes, 0.0)
        # 确认元数据自洽，未退化到 source_bytes 回退路径
        self.assertLess(reduction, outcome.source_bytes / 2.0)
        self.assertGreaterEqual(outcome.output_bytes, int(expected_bytes * outcome.size_tolerance))
        self.assertFalse(os.path.exists(self.target + ".part.mp4"))
        self.assertFalse(os.path.exists(self.target + ".concat.txt"))

        output_streams = probe_streams(self.target)
        video = [s for s in output_streams if s.get("codec_type") == "video"][0]
        audio = [s for s in output_streams if s.get("codec_type") == "audio"][0]
        # 音频回退为 AAC；视频编码未变（仍为源编码 mpeg4，未重编码）
        self.assertEqual(audio.get("codec_name"), "aac")
        self.assertEqual(video.get("codec_name"), source_video.get("codec_name"))
        # 源文件保留（删除由编排层复核 (size, mtime) 后执行）
        for clip in clips:
            self.assertTrue(os.path.exists(clip.path))


class FlakyOnceRunner:
    """第一次 ffprobe 指定后缀文件时返回失败，之后委托真实 ProcessRunner。"""

    def __init__(self, flaky_suffix):
        self._real = ProcessRunner()
        self.flaky_suffix = flaky_suffix
        self.failed_once = False

    def run(self, cmd):
        command = list(cmd)
        binary = os.path.basename(str(command[0]))
        if (
            binary.startswith("ffprobe")
            and command[-1].endswith(self.flaky_suffix)
            and not self.failed_once
        ):
            self.failed_once = True
            return subprocess.CompletedProcess(command, 1, "", "probe boom once")
        return self._real.run(command)


@unittest.skipUnless(FFMPEG and FFPROBE, "需要本机安装真实 ffmpeg/ffprobe")
class ProbeRetryIntegrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.target = os.path.join(self.root, CAMERA, "20250901", "20250901_12.mp4")

    def test_probe_failure_retried_on_next_round(self):
        clips = [
            make_test_clip(self.root, "29M06S_1756700901.mp4"),
            make_test_clip(self.root, "29M08S_1756700902.mp4"),
        ]
        runner = FlakyOnceRunner("29M06S_1756700901.mp4")
        merger = Merger(FFMPEG, FFPROBE, runner=runner)

        first = merger.merge(clips, self.target)
        self.assertFalse(first.ok)
        self.assertIn("source_probe_failed", first.reason)
        self.assertFalse(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.target + ".part.mp4"))

        second = merger.merge(clips, self.target)
        self.assertTrue(second.ok, second.reason)
        self.assertTrue(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.target + ".part.mp4"))
        self.assertFalse(os.path.exists(self.target + ".concat.txt"))


class TimeoutRunner:
    """ffprobe 返回正常 JSON；ffmpeg 先写出 .part 再抛 TimeoutExpired。"""

    def __init__(self, source_duration=60.0):
        self.source_duration = source_duration

    def run(self, cmd):
        command = list(cmd)
        binary = os.path.basename(str(command[0]))
        if binary.startswith("ffprobe"):
            payload = {
                "streams": [{"codec_type": "video", "duration": str(self.source_duration)}],
                "format": {"duration": str(self.source_duration)},
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if "-h" in command:  # aac 能力探测
            return subprocess.CompletedProcess(command, 0, "  -aac_coder <int> (twoloop fast)", "")
        with open(command[-1], "wb") as handle:
            handle.write(b"partial-output")
        raise subprocess.TimeoutExpired(command, 1)


class TimeoutCleanupTest(unittest.TestCase):
    def test_timeout_expired_removes_part_and_concat_list(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tmp.name
        hour_dir = os.path.join(root, CAMERA, HOUR_DIR)
        os.makedirs(hour_dir)
        clips = []
        for name in ("29M06S_1756700901.mp4", "29M08S_1756700902.mp4"):
            path = os.path.join(hour_dir, name)
            with open(path, "wb") as handle:
                handle.write(b"x" * 100)
            stat_result = os.stat(path)
            clips.append(
                Clip(
                    path=os.path.abspath(path),
                    camera_id=CAMERA,
                    start=datetime(2025, 9, 1, 12, 29, 6),
                    size=int(stat_result.st_size),
                    mtime=float(stat_result.st_mtime),
                )
            )
        target = os.path.join(root, CAMERA, "20250901", "20250901_12.mp4")

        with self.assertRaises(subprocess.TimeoutExpired):
            Merger("ffmpeg", "ffprobe", runner=TimeoutRunner()).merge(clips, target)

        self.assertFalse(os.path.exists(target + ".part.mp4"))
        self.assertFalse(os.path.exists(target + ".concat.txt"))
        self.assertFalse(os.path.exists(target))
        for clip in clips:
            self.assertTrue(os.path.exists(clip.path))


if __name__ == "__main__":
    unittest.main()
