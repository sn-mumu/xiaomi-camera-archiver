"""空间预检与清理测试：不足判定、清理顺序、保护边界、清理满足即停。

使用临时目录 + 注入 fake statvfs（unlink 后可用空间增加），不触碰真实磁盘空间。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta

from app import naming
from app.space import ArchiveFile, SpaceManager

GIB = 1024 ** 3


class FakeDisk:
    """可注入的磁盘：stat 返回可用字节，unlink 删除文件并把释放的空间加回可用。"""

    def __init__(self, available):
        self.available = int(available)
        self.deleted = []
        self.unlink_calls = []

    def stat(self, path):
        return self.available

    def unlink(self, path):
        self.unlink_calls.append(path)
        size = os.path.getsize(path)
        os.unlink(path)
        self.deleted.append(os.path.basename(path))
        self.available += size


def write(path, size=100):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"x" * size)


class SpaceManagerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.camera = "607ea4c67336"
        self.camera_dir = os.path.join(self.root, self.camera)
        os.makedirs(self.camera_dir)

    def make_archive(self, day, name, size=100, mtime=None):
        path = os.path.join(self.root, self.camera, day, name)
        write(path, size=size)
        if mtime is not None:
            stamp = mtime.timestamp() if isinstance(mtime, datetime) else mtime
            os.utime(path, (stamp, stamp))
        return path

    def manager(self, disk):
        return SpaceManager(self.root, available_bytes=disk.stat, unlink=disk.unlink)


class EnoughSpaceTest(SpaceManagerTestBase):
    def test_no_cleanup_when_enough(self):
        self.make_archive("20250901", "20250901_10.mp4")
        disk = FakeDisk(10 * GIB)
        decision = self.manager(disk).ensure_space(
            self.camera_dir, required_bytes=1024, min_free_bytes=GIB, now=datetime(2025, 9, 2)
        )
        self.assertTrue(decision.ok)
        self.assertFalse(decision.cleanup_attempted)
        self.assertEqual(decision.deleted, [])
        self.assertEqual(disk.deleted, [])


class InsufficientSpaceTest(SpaceManagerTestBase):
    def test_cleanup_order_and_stop_when_enough(self):
        ten = self.make_archive("20250901", "20250901_10.mp4", size=100)
        twelve = self.make_archive("20250901", "20250901_12.mp4", size=100)
        late = self.make_archive("20250901", "20250901_13_p2.mp4", size=100)
        # 需要 40 + 800 = 840；当前 700 -> 删 10 后 800 仍不足 -> 再删 12 后 900 满足
        disk = FakeDisk(700)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=800,
            cleanup_enabled=True,
            now=datetime(2025, 9, 10),
        )
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_10.mp4", "20250901_12.mp4"])
        self.assertTrue(decision.cleanup_attempted)
        self.assertTrue(os.path.exists(late))
        self.assertFalse(os.path.exists(ten))
        self.assertFalse(os.path.exists(twelve))

    def test_candidates_limited_to_strict_archive_names(self):
        # 合法归档 900B 足以支撑 need=840，确保不会被“无收益保护”提前拦下
        self.make_archive("20250901", "20250901_10.mp4", size=900)
        # 以下文件都不是本工具生成的归档，必须保留
        noise_files = [
            os.path.join(self.camera_dir, "20250901", "29M06S_1756700946.mp4"),
            os.path.join(self.camera_dir, "20250901", "20250901_10_p1.mp4"),
            os.path.join(self.camera_dir, "20250901", "20250901_99.mp4"),
            os.path.join(self.camera_dir, "20250901", "20250902_10.mp4"),
            os.path.join(self.camera_dir, "20250901", "notes.txt"),
            os.path.join(self.camera_dir, "stray.mp4"),
        ]
        for path in noise_files:
            write(path, size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=800,
            now=datetime(2025, 9, 10),
        )
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_10.mp4"])
        for path in noise_files:
            self.assertTrue(os.path.exists(path), path)

    def test_other_camera_outside_scope_not_deleted(self):
        other = os.path.join(self.root, "E4AAECF565A0", "20250901", "20250901_09.mp4")
        write(other, size=100)
        mine = self.make_archive("20250901", "20250901_10.mp4", size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=60,
            camera_ids=[self.camera],
            now=datetime(2025, 9, 10),
        )
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_10.mp4"])
        self.assertTrue(os.path.exists(other))
        self.assertFalse(os.path.exists(mine))

    def test_protected_source_never_deleted(self):
        ten = self.make_archive("20250901", "20250901_10.mp4", size=100)
        twelve = self.make_archive("20250901", "20250901_12.mp4", size=100)
        thirteen = self.make_archive("20250901", "20250901_13.mp4", size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=10,
            min_free_bytes=100,
            protected_paths=[ten],
            now=datetime(2025, 9, 10),
        )
        self.assertTrue(decision.ok)
        self.assertTrue(os.path.exists(ten))
        self.assertFalse(os.path.exists(twelve))
        self.assertFalse(os.path.exists(thirteen))
        self.assertNotIn(os.path.abspath(ten), disk.unlink_calls)

    def test_keep_days_protects_recent_archives(self):
        self.make_archive("20250901", "20250901_10.mp4", size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=200,
            keep_days=30,
            now=datetime(2025, 9, 10),
        )
        self.assertFalse(decision.ok)
        self.assertEqual(disk.deleted, [])
        # 唯一候选受保护，删了也不够 -> 一个都不删
        self.assertEqual(decision.reason, "insufficient_no_benefit")

    def test_keep_days_protects_by_mtime_even_if_record_time_old(self):
        # 录制时间很旧，但 mtime 新鲜（如外部工具重写）-> 任一满足即保护
        self.make_archive(
            "20250101", "20250101_10.mp4", size=900, mtime=datetime.now()
        )
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=200,
            keep_days=30,
            now=datetime(2025, 9, 10),
        )
        self.assertFalse(decision.ok)
        self.assertEqual(disk.deleted, [])
        self.assertEqual(decision.reason, "insufficient_no_benefit")

    def test_keep_days_allows_old_archives(self):
        self.make_archive(
            "20250901", "20250901_10.mp4", size=100, mtime=datetime(2025, 9, 1, 10, 0)
        )
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=60,
            keep_days=1,
            now=datetime(2025, 9, 10),
        )
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_10.mp4"])

    def test_cleanup_disabled_does_not_delete(self):
        path = self.make_archive("20250901", "20250901_10.mp4", size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=200,
            cleanup_enabled=False,
            now=datetime(2025, 9, 10),
        )
        self.assertFalse(decision.ok)
        self.assertEqual(decision.reason, "cleanup_disabled")
        self.assertTrue(os.path.exists(path))

    def test_dry_run_never_deletes(self):
        path = self.make_archive("20250901", "20250901_10.mp4", size=100)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=200,
            dry_run=True,
            now=datetime(2025, 9, 10),
        )
        self.assertFalse(decision.ok)
        self.assertEqual(decision.reason, "dry_run")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(disk.unlink_calls, [])

    def test_insufficient_no_benefit_deletes_nothing(self):
        first = self.make_archive("20250901", "20250901_10.mp4", size=10)
        second = self.make_archive("20250902", "20250902_11.mp4", size=10)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=1000,
            now=datetime(2025, 9, 10),
        )
        # possible = 0 + 20 < need 1040 -> 一个都不删（避免白删）
        self.assertFalse(decision.ok)
        self.assertEqual(decision.reason, "insufficient_no_benefit")
        self.assertEqual(decision.freed_bytes, 0)
        self.assertEqual(disk.deleted, [])
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))

    def test_protect_mtime_since_skips_fresh_archives(self):
        fresh = self.make_archive("20250901", "20250901_10.mp4", size=900)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=800,
            protect_mtime_since=float(os.stat(fresh).st_mtime) - 1.0,
            now=datetime(2025, 9, 10),
        )
        # 本轮开始后修改的文件一律不删；唯一候选被保护 -> 无收益
        self.assertFalse(decision.ok)
        self.assertEqual(decision.reason, "insufficient_no_benefit")
        self.assertEqual(disk.deleted, [])
        self.assertTrue(os.path.exists(fresh))

    def test_produced_archive_in_protected_paths_never_deleted(self):
        produced = self.make_archive("20250901", "20250901_10.mp4", size=900)
        older = self.make_archive("20250901", "20250901_09.mp4", size=900)
        disk = FakeDisk(0)
        decision = self.manager(disk).ensure_space(
            self.camera_dir,
            required_bytes=40,
            min_free_bytes=800,
            protected_paths=[produced],
            now=datetime(2025, 9, 10),
        )
        # 只允许删旧归档；本轮产出的归档绝不删
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_09.mp4"])
        self.assertTrue(os.path.exists(produced))
        self.assertFalse(os.path.exists(older))

    def test_unlink_error_keeps_going(self):
        broken = self.make_archive("20250901", "20250901_10.mp4", size=100)
        good = self.make_archive("20250901", "20250901_11.mp4", size=100)
        disk = FakeDisk(0)
        real_unlink = disk.unlink

        def flaky_unlink(path):
            if os.path.abspath(path) == os.path.abspath(broken):
                disk.unlink_calls.append(path)
                raise OSError("permission denied")
            real_unlink(path)

        decision = SpaceManager(self.root, available_bytes=disk.stat, unlink=flaky_unlink).ensure_space(
            self.camera_dir, required_bytes=40, min_free_bytes=60, now=datetime(2025, 9, 10)
        )
        self.assertTrue(decision.ok)
        self.assertEqual(disk.deleted, ["20250901_11.mp4"])
        self.assertTrue(os.path.exists(broken))
        self.assertFalse(os.path.exists(good))


class ArchiveFileSortTimeTest(unittest.TestCase):
    """`ArchiveFile.sort_time` 的单元语义。

    正常归档一定能从文件名解析出录制时间，`record_time=None` 时的 mtime 回退只是
    `app/space.py` 里的防御分支；这里直接对数据类做单元测试，
    不再用“两文件排序恰好一致”的集成用例伪装成回退覆盖。
    """

    @staticmethod
    def make_archive_file(record_time, mtime):
        return ArchiveFile(
            path=os.path.join("cam", "20250901", "20250901_10.mp4"),
            rel="cam/20250901/20250901_10.mp4",
            size=10,
            record_time=record_time,
            mtime=mtime.timestamp(),
            camera_id="cam",
        )

    def test_sort_time_prefers_record_time(self):
        record_time = datetime(2025, 9, 1, 10, 0)
        item = self.make_archive_file(record_time, datetime(2025, 9, 2, 18, 0))
        self.assertEqual(item.sort_time, record_time)

    def test_sort_time_falls_back_to_mtime_when_record_time_missing(self):
        mtime = datetime(2025, 9, 2, 18, 0)
        item = self.make_archive_file(None, mtime)
        # mtime -> 本地时间统一固定 UTC+8，不依赖系统时区
        self.assertEqual(item.sort_time, naming.epoch_to_local(mtime.timestamp()))


class ListArchivesTest(SpaceManagerTestBase):
    def test_list_archives_strict(self):
        self.make_archive("20250901", "20250901_10.mp4")
        self.make_archive("20250901", "20250901_11_p2.mp4")
        write(os.path.join(self.camera_dir, "20250901", "20250901_12_p1.mp4"))
        write(os.path.join(self.camera_dir, "20250901", "other.mp4"))
        write(os.path.join(self.camera_dir, "29M06S_1756700946.mp4"))
        os.makedirs(os.path.join(self.camera_dir, "20250901", "nested"))
        write(os.path.join(self.camera_dir, "20250901", "nested", "20250901_13.mp4"))
        manager = SpaceManager(self.root, available_bytes=FakeDisk(GIB).stat)
        archives = manager.list_archives()
        names = sorted(os.path.basename(item.path) for item in archives)
        self.assertEqual(names, ["20250901_10.mp4", "20250901_11_p2.mp4"])
        self.assertEqual(len(archives), 2)


if __name__ == "__main__":
    unittest.main()
