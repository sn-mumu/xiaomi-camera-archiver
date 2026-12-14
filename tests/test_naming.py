"""命名解析测试：两类正则、epoch -> UTC+8、非法名、归档命名与严格路径校验。"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime

from app import naming


class ParseFilenameTest(unittest.TestCase):
    def test_hd_filename_epoch_to_utc8(self):
        parsed = naming.parse_filename("29M06S_1756700946.mp4")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "hd")
        # 1756700946 -> 2025-09-01T04:29:06Z -> +08:00 == 2025-09-01 12:29:06
        self.assertEqual(parsed.start, datetime(2025, 9, 1, 12, 29, 6))
        self.assertEqual(naming.hour_str(parsed.start), "2025090112")
        self.assertIsNone(parsed.end)
        self.assertFalse(parsed.hint_mismatch)

    def test_hd_filename_hint_mismatch(self):
        # 文件名里的分/秒与 epoch 换算结果不一致时，仅打标记，仍以 epoch 为准
        parsed = naming.parse_filename("11M06S_1756700946.mp4")
        assert parsed is not None
        self.assertTrue(parsed.hint_mismatch)
        self.assertEqual(parsed.start, datetime(2025, 9, 1, 12, 29, 6))

    def test_uhd_filename(self):
        parsed = naming.parse_filename("00_20251214095826_20251214103438.mp4")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "uhd")
        self.assertEqual(parsed.start, datetime(2025, 12, 14, 9, 58, 26))
        self.assertEqual(parsed.end, datetime(2025, 12, 14, 10, 34, 38))
        self.assertEqual(naming.hour_str(parsed.start), "2025121409")

    def test_invalid_names(self):
        for name in (
            "foo.mp4",
            "29M6S_1756700946.mp4",       # 秒必须两位
            "29M06S_175670094.mp4",       # epoch 必须 10 位
            "29M06S_1756700946.MP4",      # 大小写敏感
            "29M06S_1756700946.mp4.part.mp4",
            "00_20251214095826.mp4",      # 缺第二段时间
            "00_20251314995826_20251214103438.mp4",  # 非法月
            "20250901_14.mp4",            # 归档命名，不是源片段
            "notes.txt",
        ):
            self.assertIsNone(naming.parse_filename(name), name)

    def test_is_skipped_file_name(self):
        self.assertTrue(naming.is_skipped_file_name("20250901_14.mp4"))
        self.assertTrue(naming.is_skipped_file_name("20250901_14_p2.mp4"))
        self.assertTrue(naming.is_skipped_file_name("29M06S_1756700946.mp4.part.mp4"))
        self.assertTrue(naming.is_skipped_file_name("20250901_14.mp4.concat.txt"))
        self.assertTrue(naming.is_skipped_file_name(".hidden"))
        self.assertFalse(naming.is_skipped_file_name("29M06S_1756700946.mp4"))
        self.assertFalse(naming.is_skipped_file_name("00_20251214095826_20251214103438.mp4"))


class ClipFromPathTest(unittest.TestCase):
    def test_parent_hour_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            hour_dir = os.path.join(tmp, "607ea4c67336", "2025090112")
            os.makedirs(hour_dir)
            path = os.path.join(hour_dir, "29M06S_1756700946.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x" * 32)
            clip = naming.clip_from_path("607ea4c67336", path)
            assert clip is not None
            self.assertEqual(clip.hour_key, "2025090112")
            self.assertEqual(clip.size, 32)
            self.assertEqual(clip.parent_hour, "2025090112")
            self.assertTrue(os.path.isabs(clip.path))

    def test_flat_uhd_has_no_parent_hour(self):
        with tempfile.TemporaryDirectory() as tmp:
            camera_dir = os.path.join(tmp, "E4AAECF565A0")
            os.makedirs(camera_dir)
            path = os.path.join(camera_dir, "00_20251214095826_20251214103438.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x")
            clip = naming.clip_from_path("E4AAECF565A0", path)
            assert clip is not None
            self.assertIsNone(clip.parent_hour)
            self.assertEqual(clip.hour_key, "2025121409")


class ArchiveNameTest(unittest.TestCase):
    def test_archive_name_parts(self):
        self.assertEqual(naming.archive_name("20250901", "14"), "20250901_14.mp4")
        self.assertEqual(naming.archive_name("20250901", "14", 2), "20250901_14_p2.mp4")

    def test_choose_archive_name_increments(self):
        with tempfile.TemporaryDirectory() as tmp:
            camera_dir = os.path.join(tmp, "607ea4c67336")
            day_dir = os.path.join(camera_dir, "20250901")
            os.makedirs(day_dir)
            self.assertEqual(naming.choose_archive_name(camera_dir, "20250901", "14"), "20250901_14.mp4")
            open(os.path.join(day_dir, "20250901_14.mp4"), "wb").close()
            self.assertEqual(naming.choose_archive_name(camera_dir, "20250901", "14"), "20250901_14_p2.mp4")
            open(os.path.join(day_dir, "20250901_14_p2.mp4"), "wb").close()
            self.assertEqual(naming.choose_archive_name(camera_dir, "20250901", "14"), "20250901_14_p3.mp4")

    def test_parse_archive_relpath_accepts_generated_names(self):
        info = naming.parse_archive_relpath("607ea4c67336/20250901/20250901_14.mp4")
        assert info is not None
        self.assertEqual((info.camera_id, info.day, info.hour, info.part), ("607ea4c67336", "20250901", "14", 1))
        self.assertEqual(info.record_time, datetime(2025, 9, 1, 14, 0))
        info = naming.parse_archive_relpath("607ea4c67336/20250901/20250901_14_p3.mp4")
        assert info is not None
        self.assertEqual(info.part, 3)

    def test_parse_archive_relpath_rejects(self):
        for rel in (
            "607ea4c67336/20250901/20250902_14.mp4",     # 目录日期 != 文件名日期
            "607ea4c67336/20250901/20250901_14_p1.mp4",  # _p1 不是本工具生成
            "607ea4c67336/20250901/20250901_24.mp4",     # 非法小时
            "607ea4c67336/20250901/sub/20250901_14.mp4", # 层级过深
            "607ea4c67336/20250901/notes.txt",
            "../20250901/20250901_14.mp4",
            "/607ea4c67336/20250901/20250901_14.mp4",
            "607ea4c67336/20251301/20251301_14.mp4",     # 非法月
            "607ea4c67336/20250901/20250901_14.MP4",
        ):
            self.assertIsNone(naming.parse_archive_relpath(rel), rel)


if __name__ == "__main__":
    unittest.main()
