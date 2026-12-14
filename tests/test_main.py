"""编排层（app/main.py）测试：用 fake ffmpeg/ffprobe/磁盘 + 临时目录，Windows 可跑。

覆盖范围（不只 merger/space 单层）：
* 成功合并：输出经 ffprobe 校验后才 unlink 源片段；
* 单片段移动：源被移走且源小时目录被删除（回归：清理曾漏掉 sources_moved 分支）；
* 失败路径：ffmpeg 失败 / 校验失败都保留全部源、无 .part 残留、无归档文件；
* 空间不足：本批 space_insufficient 后跳过本轮剩余批次（不再调用 ffmpeg），下一轮可重试；
* DRY_RUN：仅写 LOG_DIR 日志，不建 STATE_DIR/归档目录、不写 state.json/心跳；
* _pN 耗尽：批次被跳过并记 WARN，不删除源；
* 迟到片段：concat 写入 _p2，原有归档字节不变、不被覆盖。

不使用任何真实视频或真实路径。
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from app import main as main_mod
from app import merger, naming, space
from app.config import Config

GIB = 1024 ** 3
CAMERA = "607ea4c67336"
HOUR10 = "2025090110"
HOUR11 = "2025090111"
HOUR12 = "2025090112"
DAY = "20250901"


class FakeRunner:
    """模拟 ffprobe/ffmpeg（与 tests/test_merger.py 同约定，独立一份便于本文件自洽）。

    * ffprobe：源片段返回 source_duration，.part 返回 output_duration；
    * ffmpeg：按 ffmpeg_rc 返回，create_part 时在最后参数（.part 路径）写出字节。
    """

    def __init__(
        self,
        ffmpeg_rc=0,
        output_duration=120.0,
        video=True,
        create_part=True,
        source_duration=60.0,
        part_size=1024,
    ):
        self.ffmpeg_rc = ffmpeg_rc
        self.output_duration = output_duration
        self.video = video
        self.create_part = create_part
        self.source_duration = source_duration
        self.part_size = int(part_size)
        self.calls = []

    def run(self, cmd):
        command = list(cmd)
        self.calls.append(command)
        binary = os.path.basename(str(command[0]))
        if binary.startswith("ffprobe"):
            path = command[-1]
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
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if binary.startswith("ffmpeg"):
            if self.create_part:
                with open(command[-1], "wb") as handle:
                    handle.write(b"m" * self.part_size)
            return subprocess.CompletedProcess(command, self.ffmpeg_rc, "", "ffmpeg boom")
        raise AssertionError("unexpected binary: {0}".format(binary))

    def ffmpeg_calls(self):
        return [call for call in self.calls if os.path.basename(str(call[0])).startswith("ffmpeg")]


class FakeDisk:
    """可注入磁盘：stat 返回 available；unlink 真删文件并把大小加回 available。"""

    def __init__(self, available):
        self.available = int(available)
        self.deleted = []

    def stat(self, path):
        return self.available

    def unlink(self, path):
        size = os.path.getsize(path)
        os.unlink(path)
        self.deleted.append(os.path.basename(path))
        self.available += size


class OrchestrationTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # 先注册日志句柄回收，LIFO 保证它在临时目录清理前执行（Windows 上文件句柄会阻塞删除）
        self.addCleanup(self._close_log_handlers)
        self.root = os.path.join(self._tmp.name, "cameras")
        self.log_dir = os.path.join(self._tmp.name, "logs")
        self.state_dir = os.path.join(self._tmp.name, "state")
        os.makedirs(self.root)

    @staticmethod
    def _close_log_handlers():
        logger = logging.getLogger(main_mod.LOGGER_NAME)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - 清理阶段忽略
                pass

    # ---------------------------------------------------------------- helpers
    def make_config(self, **overrides):
        values = dict(
            cameras_root=self.root,
            log_dir=self.log_dir,
            state_dir=self.state_dir,
            quiet_period_minutes=0,
            min_free_space_gb=0.0,
            cleanup_enabled=True,
            cleanup_keep_days=0,
            max_batches_per_cycle=5,
            dry_run=False,
            run_once=False,
            camera_date_filter="",
        )
        values.update(overrides)
        return Config(**values)

    def make_runtime(self, config, runner=None, disk=None):
        log = main_mod.setup_logging(config)
        runtime = main_mod.Runtime(config, log)
        runtime.merger = merger.Merger(
            config.ffmpeg_bin, config.ffprobe_bin, runner=runner or FakeRunner()
        )
        disk = disk or FakeDisk(10 * GIB)
        runtime.space = space.SpaceManager(
            self.root, available_bytes=disk.stat, unlink=disk.unlink
        )
        return runtime

    def clip_path(self, hour_dir, name):
        return os.path.join(self.root, CAMERA, hour_dir, name)

    def make_clip(self, hour_dir, name, size=100, payload=None):
        path = self.clip_path(hour_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(payload if payload is not None else b"x" * size)
        return path

    def make_archive(self, day, name, payload=b"old-archive", mtime=None):
        path = os.path.join(self.root, CAMERA, day, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(payload)
        if mtime is not None:
            stamp = mtime.timestamp() if hasattr(mtime, "timestamp") else float(mtime)
            os.utime(path, (stamp, stamp))
        return path

    def archive_path(self, name):
        return os.path.join(self.root, CAMERA, DAY, name)

    def log_text(self):
        path = os.path.join(self.log_dir, main_mod.LOG_FILE_NAME)
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def read_bytes(self, path):
        with open(path, "rb") as handle:
            return handle.read()


class MergeOrchestrationTest(OrchestrationTestBase):
    def test_successful_merge_deletes_sources_after_validation(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config()
        runner = FakeRunner(output_duration=120.0)
        runtime = self.make_runtime(config, runner=runner)

        baseline = main_mod.run_round(config, runtime)
        self.assertEqual(baseline["status"], "ok")
        self.assertEqual(baseline["merged"], 0)  # 首轮只记基线快照
        self.assertTrue(os.path.exists(first))

        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 1, self.log_text())
        self.assertEqual(result["failed"], 0)

        archive = self.archive_path("20250901_12.mp4")
        self.assertTrue(os.path.exists(archive))
        self.assertEqual(self.read_bytes(archive), b"m" * 1024)
        self.assertEqual(len(runner.ffmpeg_calls()), 1)
        cmd = runner.ffmpeg_calls()[0]
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")

        # ffprobe 校验通过后才 unlink 源，且空的小时目录被回收
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(second))
        self.assertFalse(os.path.exists(os.path.join(self.root, CAMERA, HOUR12)))
        self.assertFalse(os.path.exists(archive + ".part.mp4"))
        self.assertFalse(os.path.exists(archive + ".concat.txt"))

        # 实跑模式正常写心跳与 state.json
        self.assertTrue(os.path.exists(os.path.join(self.state_dir, "heartbeat")))
        with open(os.path.join(self.state_dir, "state.json"), "r", encoding="utf-8") as handle:
            state = json.load(handle)
        stats = state["stats"]
        self.assertEqual(stats["cycles"], 2)
        self.assertEqual(stats["batches_merged"], 1)
        self.assertEqual(stats["sources_deleted"], 2)

        log = self.log_text()
        self.assertIn("merge_done", log)
        # merge_done 记录音频转码与体积阈值（无音频源：未转码、用默认 90% 阈值）
        self.assertIn("audio_transcoded=false", log)
        self.assertIn("size_tolerance=0.90", log)
        self.assertEqual(log.count("source_deleted"), 2)
        self.assertIn("hour_dir_removed", log)

    def test_single_clip_move_removes_source_hour_dir(self):
        # 回归：单片段直接移动（sources_moved=True）后也必须回收空的 YYYYMMDDHH 目录
        source = self.make_clip(HOUR12, "29M06S_1756700946.mp4", payload=b"single-clip")
        config = self.make_config()
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 1, self.log_text())
        self.assertEqual(result["deleted"], 0)  # 移动不是删除

        archive = self.archive_path("20250901_12.mp4")
        self.assertTrue(os.path.exists(archive))
        self.assertEqual(self.read_bytes(archive), b"single-clip")
        self.assertFalse(os.path.exists(source))
        self.assertFalse(os.path.exists(os.path.join(self.root, CAMERA, HOUR12)))
        self.assertEqual(runner.ffmpeg_calls(), [])
        self.assertIn("hour_dir_removed", self.log_text())


class FailureOrchestrationTest(OrchestrationTestBase):
    def test_ffmpeg_failure_keeps_sources_and_cleans_part(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config()
        # fake ffmpeg 先写出 .part 再以非 0 退出，验证编排层不留残留
        runner = FakeRunner(ffmpeg_rc=1, create_part=True)
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertFalse(result["aborted"])

        archive = self.archive_path("20250901_12.mp4")
        self.assertFalse(os.path.exists(archive))
        self.assertFalse(os.path.exists(archive + ".part.mp4"))
        self.assertFalse(os.path.exists(archive + ".concat.txt"))
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))
        self.assertTrue(os.path.isdir(os.path.join(self.root, CAMERA, HOUR12)))

        log = self.log_text()
        self.assertIn("merge_failed", log)
        self.assertIn("ffmpeg_rc", log)
        self.assertNotIn("source_deleted", log)

    def test_validation_failure_keeps_sources_and_no_archive(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config()
        runner = FakeRunner(output_duration=100.0)  # 源合计 120s，输出 100s < 95%
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["failed"], 1)

        archive = self.archive_path("20250901_12.mp4")
        self.assertFalse(os.path.exists(archive))
        self.assertFalse(os.path.exists(archive + ".part.mp4"))
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))

        log = self.log_text()
        self.assertIn("merge_failed", log)
        self.assertIn("duration_short", log)
        self.assertNotIn("source_deleted", log)


class SpaceInsufficientTest(OrchestrationTestBase):
    def test_aborts_remaining_batches_then_retries_next_round(self):
        hour_10 = [
            self.make_clip(HOUR10, "29M06S_1756693746.mp4"),
            self.make_clip(HOUR10, "30M06S_1756693806.mp4"),
        ]
        hour_11 = [
            self.make_clip(HOUR11, "29M06S_1756697346.mp4"),
            self.make_clip(HOUR11, "30M06S_1756697406.mp4"),
        ]
        config = self.make_config(min_free_space_gb=1.0)
        runner = FakeRunner()
        disk = FakeDisk(0)
        runtime = self.make_runtime(config, runner=runner, disk=disk)

        main_mod.run_round(config, runtime)  # 基线
        result = main_mod.run_round(config, runtime)
        self.assertTrue(result["aborted"])
        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["failed"], 0)
        # 第一批 space_insufficient 后，本轮剩余批次一律不调用 ffmpeg
        self.assertEqual(runner.ffmpeg_calls(), [])

        for path in hour_10 + hour_11:
            self.assertTrue(os.path.exists(path), path)
        log = self.log_text()
        self.assertIn("space_insufficient", log)
        self.assertIn("batch_abort", log)

        # 空间恢复后，下一轮重试并成功
        disk.available = 10 * GIB
        result = main_mod.run_round(config, runtime)
        self.assertFalse(result["aborted"])
        self.assertEqual(result["merged"], 2, self.log_text())
        self.assertEqual(len(runner.ffmpeg_calls()), 2)
        self.assertTrue(os.path.exists(self.archive_path("20250901_10.mp4")))
        self.assertTrue(os.path.exists(self.archive_path("20250901_11.mp4")))
        for path in hour_10 + hour_11:
            self.assertFalse(os.path.exists(path), path)


class DryRunOrchestrationTest(OrchestrationTestBase):
    def test_dry_run_writes_only_logs(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config(dry_run=True)
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner)

        first_round = main_mod.run_round(config, runtime)
        self.assertEqual(first_round["status"], "dry_run")
        log = self.log_text()
        self.assertIn("dry_run_summary", log)
        self.assertIn("time_eligible=1", log)
        self.assertIn("stable=false", log)

        second_round = main_mod.run_round(config, runtime)
        self.assertEqual(second_round["status"], "dry_run")
        log = self.log_text()
        self.assertIn("stable=true", log)  # 第二轮快照一致但仍不执行
        self.assertNotIn("merge_start", log)

        # 仅写 LOG_DIR 日志：STATE_DIR 完全不存在（无锁文件/state.json/心跳）
        self.assertFalse(os.path.exists(self.state_dir))
        # 不创建归档目录、不动任何视频
        self.assertFalse(os.path.exists(os.path.join(self.root, CAMERA, DAY)))
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))
        self.assertEqual(runner.calls, [])
        self.assertTrue(
            os.path.isfile(os.path.join(self.log_dir, main_mod.LOG_FILE_NAME))
        )


class ArchiveNameExhaustionTest(OrchestrationTestBase):
    def test_exhausted_parts_skips_batch_and_keeps_sources(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        # 预置 _p1、_p2；把上限压到 2，choose_archive_name 必然耗尽
        self.make_archive(DAY, "20250901_12.mp4")
        self.make_archive(DAY, "20250901_12_p2.mp4")
        config = self.make_config()
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)
        with mock.patch.object(naming, "MAX_ARCHIVE_PART", 2):
            result = main_mod.run_round(config, runtime)

        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(runner.calls, [])
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))
        self.assertFalse(os.path.exists(self.archive_path("20250901_12_p3.mp4")))

        log = self.log_text()
        self.assertIn("WARNING", log)
        self.assertIn("batch_skipped", log)
        self.assertIn("archive_name_exhausted", log)
        self.assertNotIn("source_deleted", log)


class LateClipTest(OrchestrationTestBase):
    def test_late_clips_write_p2_without_touching_existing_archive(self):
        original = b"original-archive-bytes"
        existing = self.make_archive(DAY, "20250901_12.mp4", payload=original)
        late1 = self.make_clip(HOUR12, "31M06S_1756701066.mp4")
        late2 = self.make_clip(HOUR12, "32M06S_1756701126.mp4")
        config = self.make_config()
        runner = FakeRunner(output_duration=120.0)
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 1, self.log_text())

        # concat 路径：目标名已存在 -> 写入 _p2
        p2 = self.archive_path("20250901_12_p2.mp4")
        self.assertTrue(os.path.exists(p2))
        self.assertEqual(self.read_bytes(p2), b"m" * 1024)
        # 原有归档字节不变、未被覆盖
        self.assertEqual(self.read_bytes(existing), original)
        ffmpeg_calls = runner.ffmpeg_calls()
        self.assertEqual(len(ffmpeg_calls), 1)
        self.assertTrue(ffmpeg_calls[0][-1].endswith("20250901_12_p2.mp4.part.mp4"))
        self.assertTrue(os.path.exists(existing))

        self.assertFalse(os.path.exists(late1))
        self.assertFalse(os.path.exists(late2))
        self.assertFalse(os.path.exists(os.path.join(self.root, CAMERA, HOUR12)))


class StabilityDisabledTest(OrchestrationTestBase):
    def test_single_round_merges_when_stability_disabled(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        # quiet=0 时判定为 now-latest>=0；文件刚写入与 now 取值的毫秒级差值可能为负，
        # 把 mtime 回拨 1 秒以消除 flaky，不改变用例意图（关闭两轮稳定性后首轮即合并）
        stamp = time.time() - 1.0
        os.utime(first, (stamp, stamp))
        os.utime(second, (stamp, stamp))
        config = self.make_config(require_stable_snapshot=False)
        runtime = self.make_runtime(config, runner=FakeRunner(output_duration=120.0))

        result = main_mod.run_round(config, runtime)  # 无基线轮，首轮即合并
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["merged"], 1, self.log_text())
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(second))
        self.assertTrue(os.path.exists(self.archive_path("20250901_12.mp4")))
        self.assertIn("stable_required=false", self.log_text())

    def test_quiet_period_still_applies_when_stability_disabled(self):
        self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        # 刚写入的文件必须等静默期，即使关闭了两轮稳定性要求
        config = self.make_config(require_stable_snapshot=False, quiet_period_minutes=120)
        runtime = self.make_runtime(config, runner=FakeRunner())
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 0, self.log_text())
        self.assertEqual(runtime.merger._runner.ffmpeg_calls(), [])


class ProducedArchiveProtectionTest(OrchestrationTestBase):
    def test_previous_batch_archive_never_deleted_in_same_round(self):
        # 批次1：hour10 单片段 100B（required 120）-> need 620
        self.make_clip(HOUR10, "29M06S_1756693746.mp4", size=100)
        # 预置旧归档 620B 且 mtime 很旧，供批次1清理
        old = self.make_archive(
            DAY, "20250901_09.mp4", payload=b"x" * 620, mtime=time.time() - 30 * 86400
        )
        # 批次2：hour11 两片段 100B（required 240）-> need 740
        h11 = [
            self.make_clip(HOUR11, "29M06S_1756697346.mp4", size=100),
            self.make_clip(HOUR11, "30M06S_1756697406.mp4", size=100),
        ]
        config = self.make_config(min_free_space_gb=500.0 / GIB)
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner, disk=FakeDisk(0))

        main_mod.run_round(config, runtime)  # 基线
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 1, self.log_text())
        self.assertTrue(result["aborted"], self.log_text())

        # 批次1产出的归档绝不能被批次2清理掉
        produced = self.archive_path("20250901_10.mp4")
        self.assertTrue(os.path.exists(produced))
        self.assertFalse(os.path.exists(old))
        log = self.log_text()
        self.assertIn("insufficient_no_benefit", log)
        for path in h11:
            self.assertTrue(os.path.exists(path), path)


class DateFilterCleanupTest(OrchestrationTestBase):
    def test_date_filter_forces_cleanup_off(self):
        self.make_clip(HOUR12, "29M06S_1756700946.mp4", size=100)
        self.make_clip(HOUR12, "30M06S_1756701006.mp4", size=100)
        old = self.make_archive(
            DAY, "20250901_09.mp4", payload=b"x" * 620, mtime=time.time() - 30 * 86400
        )
        config = self.make_config(min_free_space_gb=500.0 / GIB, camera_date_filter=DAY)
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner, disk=FakeDisk(0))

        main_mod.run_round(config, runtime)
        result = main_mod.run_round(config, runtime)
        self.assertTrue(result["aborted"])
        self.assertEqual(result["merged"], 0)
        self.assertEqual(runner.ffmpeg_calls(), [])
        self.assertTrue(os.path.exists(old))  # 日期过滤下绝不清理
        log = self.log_text()
        self.assertIn("cleanup_disabled_by_date_filter", log)
        self.assertIn("reason=cleanup_disabled", log)


class SourceChangedSkipTest(OrchestrationTestBase):
    def test_source_changed_after_merge_is_kept(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config()
        runtime = self.make_runtime(config, runner=FakeRunner(output_duration=120.0))

        original_merge = runtime.merger.merge

        def mutating_merge(clips, target_path):
            outcome = original_merge(clips, target_path)
            if outcome.ok:
                # 模拟合并期间源被追加（迟到片段）-> 删前复核必须跳过该源
                with open(first, "ab") as handle:
                    handle.write(b"late-bytes")
            return outcome

        runtime.merger.merge = mutating_merge
        main_mod.run_round(config, runtime)  # 基线
        result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 1, self.log_text())
        self.assertEqual(result["deleted"], 1)
        self.assertTrue(os.path.exists(first))
        self.assertFalse(os.path.exists(second))
        self.assertIn("source_changed_skip", self.log_text())


class UnsafeOutputDirTest(OrchestrationTestBase):
    def test_output_dir_outside_root_rejects_batch(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config()
        runner = FakeRunner()
        runtime = self.make_runtime(config, runner=runner)

        main_mod.run_round(config, runtime)  # 基线
        real_realpath = os.path.realpath
        camera_real = real_realpath(os.path.join(self.root, CAMERA))
        outside = os.path.join(self._tmp.name, "outside")

        def fake_realpath(path):
            resolved = real_realpath(path)
            if resolved == camera_real:
                return outside
            return resolved

        with mock.patch("os.path.realpath", side_effect=fake_realpath):
            result = main_mod.run_round(config, runtime)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(runner.ffmpeg_calls(), [])
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))
        self.assertIn("unsafe_output_dir", self.log_text())


class BackoffTest(OrchestrationTestBase):
    def test_consecutive_failures_trigger_stuck_and_backoff(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        config = self.make_config(max_consecutive_failures=2, failure_backoff_hours=6)
        failing = FakeRunner(ffmpeg_rc=1, create_part=True)
        runtime = self.make_runtime(config, runner=failing)

        main_mod.run_round(config, runtime)  # R1 基线
        self.assertEqual(main_mod.run_round(config, runtime)["failed"], 1)  # R2 失败1
        self.assertEqual(main_mod.run_round(config, runtime)["failed"], 1)  # R3 失败2 -> stuck
        self.assertIn("batch_stuck", self.log_text())

        state_path = os.path.join(self.state_dir, "state.json")
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        key = "{0}|{1}".format(CAMERA, HOUR12)
        self.assertEqual(state["failures"][key]["count"], 2)
        self.assertGreater(state["failures"][key]["next_retry_at"], time.time())

        calls_before = len(failing.ffmpeg_calls())
        result = main_mod.run_round(config, runtime)  # R4 退避期跳过
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["backoff"], 1)
        self.assertEqual(len(failing.ffmpeg_calls()), calls_before)
        with open(state_path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["stats"]["batches_backoff"], 1)

        # 到期后自动重试；成功则清零
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        state["failures"][key]["next_retry_at"] = time.time() - 1
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        runtime.merger._runner = FakeRunner(output_duration=120.0)
        result = main_mod.run_round(config, runtime)  # R5 重试成功
        self.assertEqual(result["merged"], 1, self.log_text())
        with open(state_path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["failures"], {})
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(second))


class RunOnceExitCodeTest(unittest.TestCase):
    def test_exit_codes(self):
        dry = Config(dry_run=True, run_once=True)
        real = Config(dry_run=False, run_once=True)
        self.assertEqual(main_mod.run_once_exit_code(dry, {"status": "dry_run"}), 0)
        self.assertEqual(main_mod.run_once_exit_code(dry, {"status": "ok"}), 1)
        self.assertEqual(
            main_mod.run_once_exit_code(real, {"status": "ok", "failed": 0, "aborted": False}), 0
        )
        self.assertEqual(
            main_mod.run_once_exit_code(real, {"status": "ok", "failed": 1, "aborted": False}), 1
        )
        self.assertEqual(
            main_mod.run_once_exit_code(real, {"status": "ok", "failed": 0, "aborted": True}), 1
        )
        self.assertEqual(main_mod.run_once_exit_code(real, {"status": "missing_root"}), 1)
        self.assertEqual(main_mod.run_once_exit_code(real, {"status": "lock_busy"}), 1)


class MainEntryTest(OrchestrationTestBase):
    def _run_main(self, overrides):
        env = {
            "CAMERAS_ROOT": self.root,
            "LOG_DIR": self.log_dir,
            "STATE_DIR": self.state_dir,
            "CAMERA_IDS": "",
            "QUIET_PERIOD_MINUTES": "0",
            "MIN_FREE_SPACE_GB": "0",
            "RUN_ONCE": "true",
            "DRY_RUN": "false",
            "REQUIRE_STABLE_SNAPSHOT": "false",
            "LOG_LEVEL": "INFO",
        }
        env.update(overrides)
        saved = {}
        for name in ("SIGTERM", "SIGINT"):
            signum = getattr(signal, name, None)
            if signum is not None:
                saved[signum] = signal.getsignal(signum)
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                return main_mod.main()
        finally:
            for signum, handler in saved.items():
                signal.signal(signum, handler)

    @staticmethod
    def _fake_runtime_factory(runner, root):
        real_runtime_cls = main_mod.Runtime  # 先捕获原类，避免 patch 后自递归

        def factory(config, log):
            runtime = real_runtime_cls(config, log)
            runtime.merger = merger.Merger(
                config.ffmpeg_bin, config.ffprobe_bin, runner=runner
            )
            disk = FakeDisk(10 * GIB)
            runtime.space = space.SpaceManager(
                root, available_bytes=disk.stat, unlink=disk.unlink
            )
            return runtime

        return factory

    def test_dry_run_exit_code_zero(self):
        self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        code = self._run_main({"DRY_RUN": "true"})
        self.assertEqual(code, 0, self.log_text())
        self.assertFalse(os.path.exists(self.state_dir))
        log = self.log_text()
        self.assertIn("dry_run_summary", log)
        self.assertIn("stability_required=false", log)  # 启动 WARN 落地
        self.assertIn("tz_selfcheck", log)

    def test_failed_merge_exit_code_one(self):
        self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        factory = self._fake_runtime_factory(FakeRunner(ffmpeg_rc=1), self.root)
        with mock.patch.object(main_mod, "Runtime", factory):
            code = self._run_main({})
        self.assertEqual(code, 1, self.log_text())
        self.assertIn("exit_code=1", self.log_text())

    def test_all_success_exit_code_zero(self):
        first = self.make_clip(HOUR12, "29M06S_1756700946.mp4")
        second = self.make_clip(HOUR12, "30M06S_1756701006.mp4")
        factory = self._fake_runtime_factory(
            FakeRunner(output_duration=120.0), self.root
        )
        with mock.patch.object(main_mod, "Runtime", factory):
            code = self._run_main({})
        self.assertEqual(code, 0, self.log_text())
        self.assertTrue(os.path.exists(self.archive_path("20250901_12.mp4")))
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(second))
        self.assertIn("exit_code=0", self.log_text())

    def test_missing_cameras_root_exit_code_two(self):
        missing = os.path.join(self._tmp.name, "no-such-root")
        code = self._run_main({"CAMERAS_ROOT": missing})
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.state_dir))


if __name__ == "__main__":
    unittest.main()
