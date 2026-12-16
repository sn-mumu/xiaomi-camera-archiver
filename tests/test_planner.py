"""扫描/分组/静默期/两轮稳定性/日期过滤测试。

所有写操作限制在 tempfile 目录内；不依赖 ffmpeg。
"""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

from app import naming, planner
import app.main as main_mod


def write_file(path, size=64, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if isinstance(mtime, datetime):
        mtime = mtime.timestamp()
    if mtime is None:
        with open(path, "wb") as handle:
            handle.write(b"x" * size)
        return
    with open(path, "wb") as handle:
        handle.write(b"x" * size)
    os.utime(path, (mtime, mtime))
    return mtime


class CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):  # noqa: D401
        self.records.append(record)

    def warnings(self):
        return [record for record in self.records if record.levelno >= logging.WARNING]

    def messages(self):
        return [record.getMessage() for record in self.records]


class PlannerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.capture = CaptureHandler()
        self.logger = logging.getLogger("xiaomi-camera-archiver")
        self._old_level = self.logger.level
        self.logger.setLevel(logging.DEBUG)
        self.logger.addHandler(self.capture)
        self.addCleanup(self._restore_logger)

    def _restore_logger(self):
        self.logger.removeHandler(self.capture)
        self.logger.setLevel(self._old_level)

    def make_hd(self, camera, epoch_name, mtime):
        path = os.path.join(self.root, camera, "2025090112", epoch_name)
        write_file(path, mtime=mtime)
        return path

    def make_uhd(self, camera, name, mtime):
        path = os.path.join(self.root, camera, name)
        write_file(path, mtime=mtime)
        return path


class EmptyTreeTest(PlannerTestBase):
    def test_empty_hours_and_days_produce_no_batches_or_warnings(self):
        os.makedirs(os.path.join(self.root, "607ea4c67336"))
        os.makedirs(os.path.join(self.root, "E4AAECF565A0"))
        os.makedirs(os.path.join(self.root, "vidio", "mi_4k"))
        os.makedirs(os.path.join(self.root, ".hidden"))

        outcome = planner.scan(self.root)
        self.assertEqual(outcome.groups, {})
        self.assertEqual(outcome.file_counts, {})
        self.assertEqual(outcome.total_files, 0)
        self.assertEqual(outcome.missing_cameras, [])
        # vidio / 隐藏目录不参与自动发现
        self.assertNotIn("vidio", outcome.unparsable)
        self.assertNotIn(".hidden", outcome.unparsable)

        instance = planner.Planner(120)
        stable = instance.refresh(outcome.groups)
        self.assertEqual(stable, set())
        batches = instance.mergeable_batches({}, datetime(2026, 1, 1), stable)
        self.assertEqual(batches, [])
        self.assertEqual(self.capture.warnings(), [])

    def test_empty_root_with_missing_camera_ids(self):
        outcome = planner.scan(self.root, ["607ea4c67336"])
        self.assertEqual(outcome.missing_cameras, ["607ea4c67336"])
        self.assertEqual(outcome.groups, {})
        self.assertEqual(self.capture.warnings(), [])


class GroupingTest(PlannerTestBase):
    def test_groups_both_cameras_sorted_by_start(self):
        self.make_hd("607ea4c67336", "31M04S_1756701064.mp4", datetime(2025, 9, 1, 12, 31, 4))
        self.make_hd("607ea4c67336", "29M06S_1756700946.mp4", datetime(2025, 9, 1, 12, 29, 6))
        self.make_uhd(
            "E4AAECF565A0", "00_20251214095826_20251214103438.mp4", datetime(2025, 12, 14, 10, 40)
        )
        outcome = planner.scan(self.root)
        self.assertEqual(len(outcome.groups), 2)
        hd_group = outcome.groups[("607ea4c67336", "2025090112")]
        self.assertEqual(len(hd_group.clips), 2)
        self.assertEqual(
            [clip.start for clip in hd_group.sorted_clips()],
            [datetime(2025, 9, 1, 12, 29, 6), datetime(2025, 9, 1, 12, 31, 4)],
        )
        uhd_group = outcome.groups[("E4AAECF565A0", "2025121409")]
        self.assertEqual(len(uhd_group.clips), 1)
        self.assertEqual(hd_group.total_size, 128)
        self.assertEqual(self.capture.warnings(), [])

    def test_unparsable_counted_not_deleted(self):
        bad = os.path.join(self.root, "607ea4c67336", "2025090112", "weird.mp4")
        write_file(bad)
        keep = os.path.join(self.root, "607ea4c67336", "2025090112", "20250901_12.mp4")
        write_file(keep)
        outcome = planner.scan(self.root)
        self.assertEqual(outcome.unparsable.get("607ea4c67336"), 1)
        self.assertEqual(outcome.groups, {})
        self.assertTrue(os.path.exists(bad))
        self.assertTrue(os.path.exists(keep))  # 归档命名文件被忽略且保留
        self.assertEqual(self.capture.warnings(), [])

    def test_hour_dir_mismatch_warns_but_uses_parsed_hour(self):
        # epoch 1756700946 -> 2025090112，但放在 2025090113 目录
        path = os.path.join(self.root, "607ea4c67336", "2025090113", "29M06S_1756700946.mp4")
        write_file(path)
        outcome = planner.scan(self.root)
        self.assertIn(("607ea4c67336", "2025090112"), outcome.groups)
        self.assertEqual(outcome.hour_dir_mismatch.get("607ea4c67336"), 1)
        warnings = [record.getMessage() for record in self.capture.warnings()]
        self.assertTrue(any("hour_dir_mismatch" in message for message in warnings))


class QuarantineDirTest(PlannerTestBase):
    def test_quarantine_dir_is_skipped_by_scan(self):
        mtime = datetime(2025, 9, 1, 12, 30)
        # 隔离目录内的嵌套文件与直接文件都不得被当作小时目录/源片段扫描
        nested = os.path.join(
            self.root, "607ea4c67336", "_quarantine", "2025090112", "29M06S_1756700946.mp4"
        )
        direct = os.path.join(
            self.root, "607ea4c67336", "_quarantine", "29M06S_1756700946.mp4"
        )
        write_file(nested, mtime=mtime)
        write_file(direct, mtime=mtime)
        outcome = planner.scan(self.root)
        self.assertEqual(outcome.groups, {})
        self.assertEqual(outcome.total_files, 0)
        self.assertEqual(outcome.unparsable, {})
        self.assertEqual(self.capture.warnings(), [])


class MergeabilityTest(PlannerTestBase):
    def setUp(self):
        super().setUp()
        self.mtime = datetime(2025, 9, 1, 12, 31, 0)
        self.path = self.make_hd("607ea4c67336", "31M04S_1756701064.mp4", self.mtime)
        self.instance = planner.Planner(120)

    def test_first_round_only_records_baseline(self):
        outcome = planner.scan(self.root)
        stable = self.instance.refresh(outcome.groups)
        self.assertEqual(stable, set())
        now = datetime(2025, 9, 1, 16, 0)
        self.assertEqual(self.instance.mergeable_batches(outcome.groups, now, stable), [])
        # 干跑展示：首轮严格可合并为 0，但“按时间可合并”应能看到候选
        self.assertEqual(len(self.instance.eligible_batches(outcome.groups, now)), 1)

    def test_second_identical_round_is_stable_and_mergeable(self):
        first = planner.scan(self.root)
        self.instance.refresh(first.groups)
        second = planner.scan(self.root)
        stable = self.instance.refresh(second.groups)
        keys = {("607ea4c67336", "2025090112")}
        self.assertEqual(stable, keys)
        batches = self.instance.mergeable_batches(second.groups, datetime(2025, 9, 1, 16, 0), stable)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].camera_id, "607ea4c67336")

    def test_changed_group_is_not_stable(self):
        first = planner.scan(self.root)
        self.instance.refresh(first.groups)
        # 追加一个片段 -> (size, mtime) 变化
        write_file(
            os.path.join(self.root, "607ea4c67336", "2025090112", "32M04S_1756701124.mp4"),
            mtime=datetime(2025, 9, 1, 12, 32, 4),
        )
        second = planner.scan(self.root)
        stable = self.instance.refresh(second.groups)
        self.assertEqual(stable, set())

    def test_quiet_period_not_elapsed(self):
        first = planner.scan(self.root)
        self.instance.refresh(first.groups)
        second = planner.scan(self.root)
        stable = self.instance.refresh(second.groups)
        # 小时结束 13:00 + 120min = 15:00，此刻仍未到
        self.assertEqual(
            self.instance.mergeable_batches(second.groups, datetime(2025, 9, 1, 14, 59), stable), []
        )
        # 刚过静默期
        self.assertEqual(
            len(self.instance.mergeable_batches(second.groups, datetime(2025, 9, 1, 15, 0), stable)), 1
        )

    def test_recent_mtime_blocks_merge(self):
        first = planner.scan(self.root)
        self.instance.refresh(first.groups)
        # 把 mtime 推到很新的时间点（例如上传刚结束），签名随之变化
        fresh = datetime(2025, 9, 1, 15, 30)
        os.utime(self.path, (fresh.timestamp(), fresh.timestamp()))
        second = planner.scan(self.root)
        self.assertEqual(self.instance.refresh(second.groups), set())
        third = planner.scan(self.root)
        stable = self.instance.refresh(third.groups)
        self.assertEqual(stable, {("607ea4c67336", "2025090112")})
        # 小时静默期已过（13:00+120min），但文件 mtime 距今不足静默期 -> 继续等待且不告警
        self.assertEqual(
            self.instance.mergeable_batches(third.groups, datetime(2025, 9, 1, 16, 0), stable), []
        )
        # 再等满静默期后可以合并
        self.assertEqual(
            len(self.instance.mergeable_batches(third.groups, datetime(2025, 9, 1, 17, 31), stable)),
            1,
        )

    def test_batches_sorted_by_hour_across_cameras(self):
        write_file(
            os.path.join(self.root, "E4AAECF565A0", "00_20250901083000_20250901090000.mp4"),
            mtime=datetime(2025, 9, 1, 12, 40),
        )
        instance = planner.Planner(0)
        first = planner.scan(self.root)
        instance.refresh(first.groups)
        second = planner.scan(self.root)
        stable = instance.refresh(second.groups)
        batches = instance.mergeable_batches(second.groups, datetime(2025, 9, 2), stable)
        self.assertEqual([batch.hour for batch in batches], ["2025090108", "2025090112"])


class DateFilterTest(PlannerTestBase):
    def test_filter_matches_day_and_hour_prefix(self):
        write_file(
            os.path.join(self.root, "607ea4c67336", "2025090112", "29M06S_1756700946.mp4"),
            mtime=datetime(2025, 9, 1, 12, 30),
        )
        write_file(
            os.path.join(self.root, "607ea4c67336", "2025090212", "29M06S_1756787346.mp4"),
            mtime=datetime(2025, 9, 2, 12, 30),
        )
        outcome = planner.scan(self.root)
        self.assertEqual(len(outcome.groups), 2)
        only_day = planner.filter_by_date(outcome.groups, "20250901")
        self.assertEqual(list(only_day), [("607ea4c67336", "2025090112")])
        only_hour = planner.filter_by_date(outcome.groups, "2025090212")
        self.assertEqual(list(only_hour), [("607ea4c67336", "2025090212")])
        self.assertEqual(len(planner.filter_by_date(outcome.groups, "")), 2)

    def test_filter_applies_before_mergeable(self):
        write_file(
            os.path.join(self.root, "607ea4c67336", "2025090112", "29M06S_1756700946.mp4"),
            mtime=datetime(2025, 9, 1, 12, 30),
        )
        write_file(
            os.path.join(self.root, "607ea4c67336", "2025090212", "29M06S_1756787346.mp4"),
            mtime=datetime(2025, 9, 2, 12, 30),
        )
        instance = planner.Planner(0)
        first = planner.scan(self.root)
        instance.refresh(first.groups)
        second = planner.scan(self.root)
        stable = instance.refresh(second.groups)
        filtered = planner.filter_by_date(second.groups, "20250902")
        batches = instance.mergeable_batches(filtered, datetime(2025, 9, 3), stable)
        self.assertEqual([batch.hour for batch in batches], ["2025090212"])


class HourDirCleanupTest(unittest.TestCase):
    """1080p 空小时目录回收（只删 <机位>/<YYYYMMDDHH> 这一层，不递归）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.camera_dir = os.path.join(self.root, "607ea4c67336")
        os.makedirs(self.camera_dir)
        self.config = SimpleNamespace(cameras_root=self.root)
        self.log = logging.getLogger("xiaomi-camera-archiver.test.cleanup")

    def _group(self, paths, hour="2025090112"):
        clips = [
            naming.Clip(path=path, camera_id="607ea4c67336", start=datetime(2025, 9, 1, 12, 29, 6))
            for path in paths
        ]
        return planner.ClipGroup(camera_id="607ea4c67336", hour=hour, clips=clips)

    def test_empty_hour_dir_removed(self):
        hour_dir = os.path.join(self.camera_dir, "2025090112")
        os.makedirs(hour_dir)
        group = self._group([os.path.join(hour_dir, "29M06S_1756700946.mp4")])
        main_mod._cleanup_empty_hour_dirs(self.config, self.log, group)
        self.assertFalse(os.path.isdir(hour_dir))
        self.assertTrue(os.path.isdir(self.camera_dir))

    def test_non_empty_hour_dir_kept(self):
        hour_dir = os.path.join(self.camera_dir, "2025090112")
        os.makedirs(hour_dir)
        with open(os.path.join(hour_dir, "later.mp4"), "wb") as handle:
            handle.write(b"x")
        group = self._group([os.path.join(hour_dir, "29M06S_1756700946.mp4")])
        main_mod._cleanup_empty_hour_dirs(self.config, self.log, group)
        self.assertTrue(os.path.isdir(hour_dir))

    def test_non_hour_named_dir_kept(self):
        odd_dir = os.path.join(self.camera_dir, "2025090112x")
        os.makedirs(odd_dir)
        group = self._group([os.path.join(odd_dir, "29M06S_1756700946.mp4")])
        main_mod._cleanup_empty_hour_dirs(self.config, self.log, group)
        self.assertTrue(os.path.isdir(odd_dir))

    def test_flat_uhd_camera_dir_kept(self):
        uhd = os.path.join(self.camera_dir, "00_20251214095826_20251214103438.mp4")
        with open(uhd, "wb") as handle:
            handle.write(b"x")
        group = self._group([uhd], hour="2025121409")
        main_mod._cleanup_empty_hour_dirs(self.config, self.log, group)
        self.assertTrue(os.path.isdir(self.camera_dir))


if __name__ == "__main__":
    unittest.main()
