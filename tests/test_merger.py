"""拼接/校验/命名与 .part 清理测试（fake 子进程，不依赖真实 ffmpeg）。"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

from app.merger import (
    AUDIO_FALLBACK_TARGET_BPS,
    Merger,
    audio_fallback_args,
    build_concat_line,
    cleanup_orphan_temps,
    escape_concat_path,
    incompatible_audio_codecs,
    is_mp4_safe_audio,
    parse_bitrate_bps,
)
from app.naming import Clip


class FakeRunner:
    """模拟 ffprobe/ffmpeg：

    * ffprobe：按文件类型返回 JSON（源片段默认 60s，.part 用 output_duration）；
    * ffmpeg：按 ffmpeg_rc 返回，可选在最后参数位置创建 .part 文件（part_size 字节）。
    """

    def __init__(
        self,
        ffmpeg_rc=0,
        output_duration=120.0,
        video=True,
        create_part=True,
        source_duration=60.0,
        fail_probe=(),
        part_size=1024,
        audio_codec=None,
        audio_bitrate=None,
        aac_coder_supported=True,
        ffmpeg_stderr="ffmpeg boom",
    ):
        self.ffmpeg_rc = ffmpeg_rc
        self.output_duration = output_duration
        self.video = video
        self.create_part = create_part
        self.source_duration = source_duration
        self.fail_probe = set(fail_probe)
        self.part_size = int(part_size)
        self.audio_codec = audio_codec
        self.audio_bitrate = audio_bitrate
        self.aac_coder_supported = bool(aac_coder_supported)
        self.ffmpeg_stderr = ffmpeg_stderr
        self.calls = []

    def run(self, cmd):
        command = list(cmd)
        self.calls.append(command)
        binary = os.path.basename(str(command[0]))
        if binary.startswith("ffprobe"):
            path = command[-1]
            if os.path.basename(path) in self.fail_probe:
                return subprocess.CompletedProcess(command, 1, "", "probe boom")
            if path.endswith(".part.mp4"):
                duration, has_video = self.output_duration, self.video
            else:
                duration, has_video = self.source_duration, True
            payload = {
                "streams": [
                    {
                        "codec_type": "video" if has_video else "audio",
                        "duration": str(duration),
                    }
                ],
                "format": {"duration": str(duration)},
            }
            if self.audio_codec:
                audio_stream = {
                    "codec_type": "audio",
                    "codec_name": self.audio_codec,
                    "duration": str(duration),
                }
                if self.audio_bitrate is not None:
                    audio_stream["bit_rate"] = str(self.audio_bitrate)
                payload["streams"].append(audio_stream)
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if binary.startswith("ffmpeg"):
            if "-h" in command:
                # 能力探测：ffmpeg -h encoder=aac
                help_text = (
                    "  -aac_coder <int> Coding algorithm (twoloop fast)"
                    if self.aac_coder_supported
                    else "  -b <int> bitrate"
                )
                return subprocess.CompletedProcess(command, 0, help_text, "")
            if self.create_part:
                target = command[-1]
                with open(target, "wb") as handle:
                    handle.write(b"m" * self.part_size)
            return subprocess.CompletedProcess(command, self.ffmpeg_rc, "", self.ffmpeg_stderr)
        raise AssertionError("unexpected binary: {0}".format(binary))

    def ffmpeg_calls(self):
        return [call for call in self.calls if os.path.basename(str(call[0])).startswith("ffmpeg")]

    def merge_calls(self):
        """真实的合并调用（排除 -h 能力探测）。"""
        return [call for call in self.ffmpeg_calls() if "-h" not in call]


def make_clip(root, name, size=100, start=None):
    path = os.path.join(root, "607ea4c67336", "2025090112", name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"x" * size)
    return Clip(
        path=os.path.abspath(path),
        camera_id="607ea4c67336",
        start=start or datetime(2025, 9, 1, 12, 29, 6),
        size=size,
        mtime=datetime(2025, 9, 1, 12, 30).timestamp(),
    )


class ConcatListTest(unittest.TestCase):
    def test_single_quote_escaping(self):
        self.assertEqual(escape_concat_path("/tmp/a.mp4"), "/tmp/a.mp4")
        self.assertEqual(escape_concat_path("a'b.mp4"), "a'\\''b.mp4")
        self.assertEqual(build_concat_line("a'b.mp4"), "file 'a'\\''b.mp4'")
        self.assertEqual(build_concat_line("/abs/path x/29M06S.mp4"), "file '/abs/path x/29M06S.mp4'")

    def test_concat_list_written_with_absolute_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            list_path = os.path.join(tmp, "list.txt")
            from app.merger import write_concat_list

            write_concat_list(list_path, ["clip1.mp4", os.path.join(tmp, "clip2.mp4")])
            with open(list_path, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith("file '"))
            self.assertTrue(lines[0].endswith("clip1.mp4'"))
            self.assertIn(os.path.abspath(os.path.join(tmp, "clip2.mp4")), lines[1])


class MergeTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.target = os.path.join(self.root, "607ea4c67336", "20250901", "20250901_12.mp4")

    def merger(self, runner):
        return Merger("ffmpeg", "ffprobe", runner=runner)

    def part(self):
        return self.target + ".part.mp4"

    def list_file(self):
        return self.target + ".concat.txt"


class MultiClipMergeTest(MergeTestBase):
    def test_success_renames_part_to_target(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        runner = FakeRunner(output_duration=120.0)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.list_file()))
        self.assertFalse(outcome.sources_moved)
        self.assertEqual(outcome.clips, 2)
        ffmpeg_calls = runner.ffmpeg_calls()
        self.assertEqual(len(ffmpeg_calls), 1)
        cmd = ffmpeg_calls[0]
        self.assertIn("-c", cmd)
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
        self.assertIn("-safe", cmd)
        # FASTSTART 默认关闭：不追加 -movflags +faststart（避免全量重写与峰值空间翻倍）
        self.assertNotIn("-movflags", cmd)
        self.assertEqual(cmd[-1], self.part())
        # 源文件必须仍在（由主流程在成功后才删除）
        self.assertTrue(os.path.exists(clip1.path))
        self.assertTrue(os.path.exists(clip2.path))

    def test_duration_short_fails_and_cleans_part(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        runner = FakeRunner(output_duration=100.0)  # 源合计 120s，输出 100s < 95%
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("duration_short", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.list_file()))
        self.assertTrue(os.path.exists(clip1.path))
        self.assertTrue(os.path.exists(clip2.path))

    def test_ffmpeg_failure_cleans_part(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        # fake ffmpeg 先写出 .part 再以非 0 退出，验证失败后 .part 被清理
        runner = FakeRunner(ffmpeg_rc=1, create_part=True)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("ffmpeg_rc", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.exists(clip1.path))
        self.assertTrue(os.path.exists(clip2.path))

    def test_no_video_stream_fails(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        outcome = self.merger(FakeRunner(video=False)).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "no_video_stream")
        self.assertFalse(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.part()))

    def test_source_probe_failure_leaves_everything(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        runner = FakeRunner(fail_probe={"30M06S_1756701006.mp4"})
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("source_probe_failed", outcome.reason)
        self.assertEqual(runner.ffmpeg_calls(), [])
        self.assertFalse(os.path.exists(self.target))


class SingleClipMergeTest(MergeTestBase):
    def test_single_clip_is_moved_without_ffmpeg(self):
        clip = make_clip(self.root, "29M06S_1756700946.mp4", size=64)
        runner = FakeRunner()
        outcome = self.merger(runner).merge([clip], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(outcome.sources_moved)
        self.assertEqual(outcome.reason, "moved_single")
        self.assertFalse(os.path.exists(clip.path))
        self.assertTrue(os.path.exists(self.target))
        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), b"x" * 64)
        self.assertEqual(runner.ffmpeg_calls(), [])

    def test_existing_target_is_not_overwritten(self):
        clip = make_clip(self.root, "29M06S_1756700946.mp4", size=8)
        os.makedirs(os.path.dirname(self.target))
        with open(self.target, "wb") as handle:
            handle.write(b"old")
        outcome = self.merger(FakeRunner()).merge([clip], self.target)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "target_exists")
        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), b"old")
        self.assertTrue(os.path.exists(clip.path))


class EmptyClipTest(MergeTestBase):
    def test_no_clips(self):
        outcome = self.merger(FakeRunner()).merge([], self.target)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.reason, "no_clips")


class FlakyProbeRunner(FakeRunner):
    """指定文件名首次 ffprobe 失败、之后成功（用于验证失败不缓存）。"""

    def __init__(self, flaky_name, **kwargs):
        super().__init__(**kwargs)
        self.flaky_name = flaky_name
        self.failed_once = False

    def run(self, cmd):
        command = list(cmd)
        binary = os.path.basename(str(command[0]))
        if (
            binary.startswith("ffprobe")
            and os.path.basename(command[-1]) == self.flaky_name
            and not self.failed_once
        ):
            self.failed_once = True
            self.calls.append(command)
            return subprocess.CompletedProcess(command, 1, "", "probe boom once")
        return super().run(cmd)


class ProbeCacheTest(MergeTestBase):
    def test_probe_failure_is_not_cached_and_retried_next_round(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        runner = FlakyProbeRunner("29M06S_1756700946.mp4")
        merger = self.merger(runner)

        first = merger.merge([clip1, clip2], self.target)
        self.assertFalse(first.ok)
        self.assertIn("source_probe_failed", first.reason)
        self.assertFalse(os.path.exists(self.target))

        # 下一轮：失败结果未缓存，重新 probe 后正常合并
        second = merger.merge([clip1, clip2], self.target)
        self.assertTrue(second.ok, second.reason)
        self.assertTrue(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.list_file()))
        self.assertEqual(len(runner.ffmpeg_calls()), 1)


class InterruptRunner(FakeRunner):
    """ffmpeg 阶段写出 .part 后模拟 KeyboardInterrupt（如用户 Ctrl-C）。"""

    def run(self, cmd):
        command = list(cmd)
        binary = os.path.basename(str(command[0]))
        if binary.startswith("ffmpeg"):
            self.calls.append(command)
            with open(command[-1], "wb") as handle:
                handle.write(b"partial")
            raise KeyboardInterrupt()
        return super().run(cmd)


class InterruptCleanupTest(MergeTestBase):
    def test_keyboard_interrupt_removes_part_and_concat_list(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        with self.assertRaises(KeyboardInterrupt):
            self.merger(InterruptRunner()).merge([clip1, clip2], self.target)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.list_file()))
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.exists(clip1.path))
        self.assertTrue(os.path.exists(clip2.path))


class SizeShortTest(MergeTestBase):
    def test_size_short_fails_and_keeps_sources(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=100)
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", size=100, start=datetime(2025, 9, 1, 12, 30, 6))
        # 源合计 200B（阈值 180B），输出仅 50B
        runner = FakeRunner(output_duration=120.0, part_size=50)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.exists(clip1.path))
        self.assertTrue(os.path.exists(clip2.path))

    def test_output_bytes_reported_on_success(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=100)
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", size=100, start=datetime(2025, 9, 1, 12, 30, 6))
        outcome = self.merger(FakeRunner(part_size=300)).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertEqual(outcome.source_bytes, 200)
        self.assertEqual(outcome.output_bytes, 300)


class AudioFallbackTranscodeTest(MergeTestBase):
    """MP4 不支持的音频编码（如小米 1080p 的 pcm_alaw）仅音频回退 aac，视频仍 copy。"""

    def _two_clips(self, size=100):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=size)
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", size=size, start=datetime(2025, 9, 1, 12, 30, 6)
        )
        return clip1, clip2

    def test_pcm_alaw_audio_triggers_aac_fallback(self):
        clip1, clip2 = self._two_clips()
        runner = FakeRunner(audio_codec="pcm_alaw")
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(outcome.audio_transcoded)
        self.assertEqual(outcome.audio_codecs, ("pcm_alaw",))
        self.assertAlmostEqual(outcome.size_tolerance, 0.8)
        cmd = runner.merge_calls()[0]
        # 视频始终 -c copy；仅音频覆盖为 aac 64k + fast 编码器
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertEqual(cmd[cmd.index("-b:a") + 1], "64k")
        self.assertEqual(cmd[cmd.index("-aac_coder") + 1], "fast")

    def test_aac_coder_unsupported_degrades_without_param(self):
        clip1, clip2 = self._two_clips()
        runner = FakeRunner(audio_codec="pcm_alaw", aac_coder_supported=False)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(outcome.audio_transcoded)
        cmd = runner.merge_calls()[0]
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertEqual(cmd[cmd.index("-b:a") + 1], "64k")
        self.assertNotIn("-aac_coder", cmd)

    def test_mp4_safe_audio_keeps_pure_copy(self):
        for codec in ("aac", "opus"):
            with self.subTest(codec=codec):
                clip1, clip2 = self._two_clips()
                target = self.target.replace(".mp4", "_{0}.mp4".format(codec))
                runner = FakeRunner(audio_codec=codec)
                outcome = self.merger(runner).merge([clip1, clip2], target)
                self.assertTrue(outcome.ok, outcome.reason)
                self.assertFalse(outcome.audio_transcoded)
                self.assertEqual(outcome.audio_codecs, ())
                self.assertAlmostEqual(outcome.size_tolerance, 0.9)
                self.assertNotIn("-c:a", runner.merge_calls()[0])

    def test_unknown_audio_keeps_pure_copy(self):
        clip1, clip2 = self._two_clips()
        runner = FakeRunner()
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertNotIn("-c:a", runner.merge_calls()[0])


class AudioFallbackSizeToleranceTest(MergeTestBase):
    """体积下限分级：非转码 90%；音频转码批次按音频码率差校正预期大小后 ×80%。"""

    def _two_clips(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=1000)
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", size=1000, start=datetime(2025, 9, 1, 12, 30, 6)
        )
        return clip1, clip2

    def test_transcoded_batch_accepts_85_percent(self):
        clip1, clip2 = self._two_clips()  # 源合计 2000B，转码阈值 1600B
        runner = FakeRunner(audio_codec="pcm_alaw", part_size=1700)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertEqual(outcome.output_bytes, 1700)

    def test_non_transcoded_batch_rejects_85_percent(self):
        clip1, clip2 = self._two_clips()  # 源合计 2000B，普通阈值 1800B
        runner = FakeRunner(part_size=1700)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.exists(clip1.path))

    def test_transcoded_batch_rejects_75_percent(self):
        clip1, clip2 = self._two_clips()  # 源合计 2000B，转码阈值 1600B
        runner = FakeRunner(audio_codec="pcm_alaw", part_size=1500)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))

    def test_low_video_bitrate_pcm_alaw_ratio_072_to_078_passes(self):
        # 每片段 60s：视频 128kbps + pcm_alaw 128kbps => 1,920,000B/片段
        # 2 片段源合计 3,840,000B；回退 AAC 64k 缩减 2*(128000-64000)*60/8 = 960,000B
        # expected=2,880,000B，下限 int(2,880,000*0.8)=2,304,000B（源大小的 60%）
        # 输出/源 0.72~0.78（旧阈值 source*0.8=3,072,000 会误拒）均应通过
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=1920000)
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", size=1920000, start=datetime(2025, 9, 1, 12, 30, 6)
        )
        source_bytes = 3840000
        for index, ratio in enumerate((0.72, 0.75, 0.78)):
            with self.subTest(ratio=ratio):
                target = self.target.replace(".mp4", "_{0}.mp4".format(index))
                runner = FakeRunner(
                    audio_codec="pcm_alaw",
                    audio_bitrate=128000,
                    part_size=int(source_bytes * ratio),
                )
                outcome = self.merger(runner).merge([clip1, clip2], target)
                self.assertTrue(outcome.ok, outcome.reason)

    def test_bitrate_aware_expected_rejects_truncated_output(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=1920000)
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", size=1920000, start=datetime(2025, 9, 1, 12, 30, 6)
        )
        # expected=2,880,000B，下限 2,304,000B；2,200,000B 明显截断
        runner = FakeRunner(
            audio_codec="pcm_alaw", audio_bitrate=128000, part_size=2200000
        )
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertIn("2304000", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))

    def test_missing_audio_bitrate_falls_back_to_source_ratio(self):
        clip1, clip2 = self._two_clips()  # 无 bit_rate 信息 -> 旧逻辑 2000B*0.8=1600B
        runner = FakeRunner(audio_codec="pcm_alaw", part_size=1500)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertIn("1600", outcome.reason)

    def test_inflated_audio_bitrate_falls_back_to_source_threshold(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4", size=1920000)
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", size=1920000, start=datetime(2025, 9, 1, 12, 30, 6)
        )
        # bit_rate 虚高（999Mbps）与 60s/片段、1.92MB clip 不自洽（估算音频字节 > clip.size），
        # 必须回退 source_bytes 阈值语义（3,840,000 * 0.8 = 3,072,000），不能把 expected 降到 1.0
        # 进而让 minimum_size=0 关闭截断检查。
        runner = FakeRunner(
            audio_codec="pcm_alaw", audio_bitrate=999000000, part_size=2500000
        )
        merger_under_test = self.merger(runner)
        self.assertEqual(
            merger_under_test._expected_transcoded_bytes([clip1, clip2], 3840000),
            3840000.0,
        )
        outcome = merger_under_test.merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertIn("size_short", outcome.reason)
        self.assertIn("3072000", outcome.reason)
        self.assertFalse(os.path.exists(self.part()))
        self.assertFalse(os.path.exists(self.target))


class AudioCompatFunctionTest(unittest.TestCase):
    """兼容判定集中在纯函数：固定安全集合，pcm_* 一律不兼容。"""

    def test_mp4_safe_set_is_explicit(self):
        for codec in ("aac", "mp3", "mp2", "ac3", "eac3", "opus", "alac", "flac"):
            self.assertTrue(is_mp4_safe_audio(codec), codec)
        for codec in ("pcm_alaw", "pcm_s16le", "vorbis", "wmav2", "", None):
            self.assertFalse(is_mp4_safe_audio(codec), codec)

    def test_incompatible_filter_dedupes_and_lowercases(self):
        self.assertEqual(
            incompatible_audio_codecs(["pcm_alaw", "AAC", "pcm_alaw", "vorbis"]),
            ("pcm_alaw", "vorbis"),
        )
        self.assertEqual(incompatible_audio_codecs(["aac", "opus"]), ())

    def test_audio_fallback_args(self):
        self.assertEqual(
            audio_fallback_args(True), ["-c:a", "aac", "-b:a", "64k", "-aac_coder", "fast"]
        )
        self.assertEqual(audio_fallback_args(False), ["-c:a", "aac", "-b:a", "64k"])

    def test_audio_fallback_target_bitrate_parsed_from_args_constant(self):
        self.assertEqual(parse_bitrate_bps("64k"), 64000)
        self.assertEqual(parse_bitrate_bps("128000"), 128000)
        self.assertEqual(parse_bitrate_bps("1.5m"), 1500000)
        self.assertIsNone(parse_bitrate_bps(""))
        self.assertIsNone(parse_bitrate_bps("abc"))
        self.assertEqual(AUDIO_FALLBACK_TARGET_BPS, parse_bitrate_bps("64k"))
        self.assertEqual(audio_fallback_args(True)[3], "64k")

    def test_parse_bitrate_rejects_non_finite_and_overflow(self):
        for raw in ("nan", "NaN", "inf", "-inf", "1e309", "1e308m", "64k" + "9" * 400):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_bitrate_bps(raw))


class FfmpegStderrTailTest(MergeTestBase):
    def test_ffmpeg_rc_reason_keeps_stderr_tail_compacted(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(
            self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6)
        )
        stderr = (
            "x" * 300
            + "\n[concat] noisy line\n"
            + "Error while decoding stream #0:1: Invalid data found\nwhen processing input\n"
        )
        runner = FakeRunner(ffmpeg_rc=1, ffmpeg_stderr=stderr)
        outcome = self.merger(runner).merge([clip1, clip2], self.target)
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.reason.startswith("ffmpeg_rc:1:"))
        excerpt = outcome.reason.split(":", 2)[2]
        self.assertNotIn("\n", excerpt)
        self.assertLessEqual(len(excerpt), 200)
        self.assertIn("Invalid data found when processing input", excerpt)


class FaststartTest(MergeTestBase):
    def test_faststart_true_appends_movflags(self):
        clip1 = make_clip(self.root, "29M06S_1756700946.mp4")
        clip2 = make_clip(self.root, "30M06S_1756701006.mp4", start=datetime(2025, 9, 1, 12, 30, 6))
        runner = FakeRunner()
        merger = Merger("ffmpeg", "ffprobe", runner=runner, faststart=True)
        outcome = merger.merge([clip1, clip2], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        cmd = runner.ffmpeg_calls()[0]
        index = cmd.index("-movflags")
        self.assertEqual(cmd[index + 1], "+faststart")
        self.assertEqual(cmd[-1], self.part())


class CrossDeviceMoveTest(MergeTestBase):
    def test_exdev_falls_back_to_copy_then_replace(self):
        clip = make_clip(self.root, "29M06S_1756700946.mp4", size=64)
        real_replace = os.replace
        state = {"count": 0}

        def fake_replace(src, dst):
            state["count"] += 1
            if state["count"] == 1:
                raise OSError(errno.EXDEV, "cross-device link")
            return real_replace(src, dst)

        with mock.patch("app.merger.os.replace", side_effect=fake_replace):
            outcome = self.merger(FakeRunner()).merge([clip], self.target)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertEqual(outcome.reason, "copied_single")
        self.assertFalse(outcome.sources_moved)
        self.assertTrue(os.path.exists(clip.path))  # 源由主流程复核 (size,mtime) 后删除
        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), b"x" * 64)
        self.assertFalse(os.path.exists(self.part()))


class OrphanTempCleanupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.day_dir = os.path.join(self.root, "607ea4c67336", "20250901")
        os.makedirs(self.day_dir)

    def make_file(self, name, age_hours=10.0):
        path = os.path.join(self.day_dir, name)
        with open(path, "wb") as handle:
            handle.write(b"temp")
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_removes_only_old_wellformed_temp_files(self):
        old_part = self.make_file("20250901_12.mp4.part.mp4", age_hours=10)
        old_list = self.make_file("20250901_12.mp4.concat.txt", age_hours=10)
        fresh = self.make_file("20250901_13.mp4.part.mp4", age_hours=1)
        wrong_day = self.make_file("20250902_12.mp4.part.mp4", age_hours=10)
        plain = self.make_file("random.part.mp4", age_hours=10)
        removed = cleanup_orphan_temps(self.root, 6)
        self.assertEqual(removed, 2)
        self.assertFalse(os.path.exists(old_part))
        self.assertFalse(os.path.exists(old_list))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.exists(wrong_day))
        self.assertTrue(os.path.exists(plain))

    def test_zero_age_disables_cleanup(self):
        path = self.make_file("20250901_12.mp4.part.mp4", age_hours=10)
        self.assertEqual(cleanup_orphan_temps(self.root, 0), 0)
        self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
