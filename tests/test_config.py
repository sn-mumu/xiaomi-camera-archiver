"""配置加载与校验测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from app.config import DEFAULT_CAMERAS_ROOT, Config, ConfigError


class DefaultsTest(unittest.TestCase):
    def test_defaults(self):
        config = Config.from_env({})
        self.assertEqual(config.cameras_root, DEFAULT_CAMERAS_ROOT)
        self.assertEqual(config.camera_ids, [])
        self.assertEqual(config.scan_interval_seconds, 300)
        self.assertEqual(config.quiet_period_minutes, 120)
        self.assertAlmostEqual(config.space_safety_factor, 1.2)
        self.assertAlmostEqual(config.min_free_space_gb, 2.0)
        self.assertTrue(config.cleanup_enabled)
        self.assertEqual(config.cleanup_keep_days, 0)
        self.assertEqual(config.max_batches_per_cycle, 5)
        self.assertFalse(config.dry_run)
        self.assertFalse(config.run_once)
        # 新增配置默认值
        self.assertTrue(config.require_stable_snapshot)
        self.assertFalse(config.faststart)
        self.assertEqual(config.max_consecutive_failures, 5)
        self.assertEqual(config.failure_backoff_hours, 6)
        self.assertEqual(config.batch_max_attempts, 6)
        self.assertEqual(config.quarantine_after_attempts, 3)
        self.assertEqual(config.max_retries_per_cycle, 2)
        self.assertEqual(config.orphan_part_max_age_hours, 6)
        self.assertAlmostEqual(config.size_tolerance, 0.9)
        self.assertAlmostEqual(config.audio_transcode_size_tolerance, 0.8)
        self.assertEqual(config.camera_date_filter, "")
        self.assertEqual(config.log_level, "INFO")
        self.assertEqual(config.log_dir, "/app/logs")
        self.assertEqual(config.state_dir, "/app/state")
        self.assertEqual(config.ffmpeg_bin, "ffmpeg")
        self.assertEqual(config.ffprobe_bin, "ffprobe")
        self.assertEqual(config.min_free_space_bytes, 2 * 1024 ** 3)

    def test_empty_values_fall_back_to_defaults(self):
        config = Config.from_env({"SCAN_INTERVAL_SECONDS": "  ", "DRY_RUN": ""})
        self.assertEqual(config.scan_interval_seconds, 300)
        self.assertFalse(config.dry_run)


class OverrideTest(unittest.TestCase):
    def test_env_overrides(self):
        config = Config.from_env(
            {
                "CAMERAS_ROOT": "/mnt/x",
                "CAMERA_IDS": " 607ea4c67336 , E4AAECF565A0 ,",
                "SCAN_INTERVAL_SECONDS": "60",
                "QUIET_PERIOD_MINUTES": "0",
                "SPACE_SAFETY_FACTOR": "1.5",
                "MIN_FREE_SPACE_GB": "0.5",
                "CLEANUP_ENABLED": "false",
                "CLEANUP_KEEP_DAYS": "7",
                "MAX_BATCHES_PER_CYCLE": "1",
                "DRY_RUN": "true",
                "RUN_ONCE": "yes",
                "CAMERA_DATE_FILTER": "2025090100",
                "LOG_LEVEL": "debug",
                "LOG_DIR": "/tmp/logs",
                "STATE_DIR": "/tmp/state",
                "FFMPEG_BIN": "/usr/bin/ffmpeg",
                "FFPROBE_BIN": "/usr/bin/ffprobe",
            }
        )
        self.assertEqual(config.cameras_root, "/mnt/x")
        self.assertEqual(config.camera_ids, ["607ea4c67336", "E4AAECF565A0"])
        self.assertEqual(config.scan_interval_seconds, 60)
        self.assertEqual(config.quiet_period_minutes, 0)
        self.assertAlmostEqual(config.space_safety_factor, 1.5)
        self.assertAlmostEqual(config.min_free_space_gb, 0.5)
        self.assertFalse(config.cleanup_enabled)
        self.assertEqual(config.cleanup_keep_days, 7)
        self.assertEqual(config.max_batches_per_cycle, 1)
        self.assertTrue(config.dry_run)
        self.assertTrue(config.run_once)
        self.assertEqual(config.camera_date_filter, "2025090100")
        self.assertEqual(config.log_level, "DEBUG")
        self.assertEqual(config.log_dir, "/tmp/logs")
        self.assertEqual(config.ffmpeg_bin, "/usr/bin/ffmpeg")

    def test_camera_ids_deduplicated(self):
        config = Config.from_env({"CAMERA_IDS": "a,a,b"})
        self.assertEqual(config.camera_ids, ["a", "b"])

    def test_safety_related_overrides(self):
        config = Config.from_env(
            {
                "REQUIRE_STABLE_SNAPSHOT": "false",
                "SPACE_SAFETY_FACTOR": "2.0",
                "FASTSTART": "true",
                "MAX_CONSECUTIVE_FAILURES": "3",
                "FAILURE_BACKOFF_HOURS": "12",
                "BATCH_MAX_ATTEMPTS": "8",
                "QUARANTINE_AFTER_ATTEMPTS": "2",
                "MAX_RETRIES_PER_CYCLE": "0",
                "ORPHAN_PART_MAX_AGE_HOURS": "2",
                "SIZE_TOLERANCE": "0.85",
                "AUDIO_TRANSCODE_SIZE_TOLERANCE": "0.75",
            }
        )
        self.assertFalse(config.require_stable_snapshot)
        self.assertTrue(config.faststart)
        self.assertEqual(config.max_consecutive_failures, 3)
        self.assertEqual(config.failure_backoff_hours, 12)
        self.assertEqual(config.batch_max_attempts, 8)
        self.assertEqual(config.quarantine_after_attempts, 2)
        self.assertEqual(config.max_retries_per_cycle, 0)
        self.assertEqual(config.orphan_part_max_age_hours, 2)
        self.assertAlmostEqual(config.size_tolerance, 0.85)
        self.assertAlmostEqual(config.audio_transcode_size_tolerance, 0.75)

    def test_ratio_boundaries_accepted(self):
        config = Config.from_env({"SIZE_TOLERANCE": "1", "AUDIO_TRANSCODE_SIZE_TOLERANCE": "0.01"})
        self.assertAlmostEqual(config.size_tolerance, 1.0)
        self.assertAlmostEqual(config.audio_transcode_size_tolerance, 0.01)

    def test_faststart_requires_double_space_factor(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"FASTSTART": "true"})  # 默认 factor=1.2
        self.assertIn("FASTSTART", str(ctx.exception))
        self.assertIn("SPACE_SAFETY_FACTOR", str(ctx.exception))

    def test_config_file_overrides_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "MAX_BATCHES_PER_CYCLE": 2,
                        "DRY_RUN": True,
                        "quiet_period_minutes": 30,
                        "batch_max_attempts": 9,
                    },
                    handle,
                )
            config = Config.from_env(
                {"CONFIG_FILE": path, "MAX_BATCHES_PER_CYCLE": "9", "DRY_RUN": "false"}
            )
            self.assertEqual(config.max_batches_per_cycle, 2)
            self.assertTrue(config.dry_run)
            self.assertEqual(config.quiet_period_minutes, 30)
            self.assertEqual(config.batch_max_attempts, 9)
            self.assertEqual(config.config_file, path)

    def test_config_file_unknown_keys_warns_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"UNKNOWN_KEY": "x", "ALSO_UNKNOWN": 1, "DRY_RUN": True}, handle)
            with self.assertLogs("xiaomi-camera-archiver.config", level="WARNING") as captured:
                config = Config.from_env({"CONFIG_FILE": path})
            self.assertTrue(config.dry_run)
            self.assertEqual(len(captured.output), 1)
            self.assertIn("config_file_unknown_keys", captured.output[0])
            self.assertIn("配置文件包含未知键", captured.output[0])
            self.assertIn("ALSO_UNKNOWN", captured.output[0])

    def test_config_file_missing(self):
        with self.assertRaises(ConfigError):
            Config.from_env({"CONFIG_FILE": os.path.join(os.getcwd(), "no-such-config.json")})

    def test_config_file_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(ConfigError):
                Config.from_env({"CONFIG_FILE": path})


class CrossValidationTest(unittest.TestCase):
    def test_max_consecutive_failures_cannot_exceed_batch_max_attempts(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"MAX_CONSECUTIVE_FAILURES": "7", "BATCH_MAX_ATTEMPTS": "6"})
        message = str(ctx.exception)
        self.assertIn("MAX_CONSECUTIVE_FAILURES", message)
        self.assertIn("BATCH_MAX_ATTEMPTS", message)

    def test_quarantine_after_attempts_cannot_exceed_batch_max_attempts(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"QUARANTINE_AFTER_ATTEMPTS": "7", "BATCH_MAX_ATTEMPTS": "6"})
        message = str(ctx.exception)
        self.assertIn("QUARANTINE_AFTER_ATTEMPTS", message)
        self.assertIn("BATCH_MAX_ATTEMPTS", message)

    def test_equal_thresholds_are_allowed(self):
        config = Config.from_env(
            {
                "MAX_CONSECUTIVE_FAILURES": "6",
                "BATCH_MAX_ATTEMPTS": "6",
                "QUARANTINE_AFTER_ATTEMPTS": "6",
            }
        )
        self.assertEqual(config.max_consecutive_failures, 6)
        self.assertEqual(config.batch_max_attempts, 6)
        self.assertEqual(config.quarantine_after_attempts, 6)

    def test_direct_constructor_enforces_cross_validation(self):
        with self.assertRaises(ConfigError) as ctx:
            Config(max_consecutive_failures=7, batch_max_attempts=6)
        self.assertIn("MAX_CONSECUTIVE_FAILURES", str(ctx.exception))
        with self.assertRaises(ConfigError) as ctx:
            Config(quarantine_after_attempts=7, batch_max_attempts=6)
        self.assertIn("QUARANTINE_AFTER_ATTEMPTS", str(ctx.exception))


class InvalidValueTest(unittest.TestCase):
    CASES = (
        ({"SCAN_INTERVAL_SECONDS": "0"}, "SCAN_INTERVAL_SECONDS"),
        ({"SCAN_INTERVAL_SECONDS": "abc"}, "SCAN_INTERVAL_SECONDS"),
        ({"QUIET_PERIOD_MINUTES": "-1"}, "QUIET_PERIOD_MINUTES"),
        ({"SPACE_SAFETY_FACTOR": "0.5"}, "SPACE_SAFETY_FACTOR"),
        ({"SPACE_SAFETY_FACTOR": "nan"}, "SPACE_SAFETY_FACTOR"),
        ({"MIN_FREE_SPACE_GB": "-1"}, "MIN_FREE_SPACE_GB"),
        ({"CLEANUP_ENABLED": "maybe"}, "CLEANUP_ENABLED"),
        ({"CLEANUP_KEEP_DAYS": "-2"}, "CLEANUP_KEEP_DAYS"),
        ({"MAX_BATCHES_PER_CYCLE": "0"}, "MAX_BATCHES_PER_CYCLE"),
        ({"DRY_RUN": "maybe"}, "DRY_RUN"),
        ({"RUN_ONCE": "2"}, "RUN_ONCE"),
        ({"REQUIRE_STABLE_SNAPSHOT": "maybe"}, "REQUIRE_STABLE_SNAPSHOT"),
        ({"FASTSTART": "maybe"}, "FASTSTART"),
        ({"MAX_CONSECUTIVE_FAILURES": "0"}, "MAX_CONSECUTIVE_FAILURES"),
        ({"FAILURE_BACKOFF_HOURS": "-1"}, "FAILURE_BACKOFF_HOURS"),
        ({"BATCH_MAX_ATTEMPTS": "0"}, "BATCH_MAX_ATTEMPTS"),
        ({"BATCH_MAX_ATTEMPTS": "abc"}, "BATCH_MAX_ATTEMPTS"),
        ({"QUARANTINE_AFTER_ATTEMPTS": "0"}, "QUARANTINE_AFTER_ATTEMPTS"),
        ({"MAX_RETRIES_PER_CYCLE": "-1"}, "MAX_RETRIES_PER_CYCLE"),
        ({"ORPHAN_PART_MAX_AGE_HOURS": "-1"}, "ORPHAN_PART_MAX_AGE_HOURS"),
        ({"SIZE_TOLERANCE": "0"}, "SIZE_TOLERANCE"),
        ({"SIZE_TOLERANCE": "-0.1"}, "SIZE_TOLERANCE"),
        ({"SIZE_TOLERANCE": "1.1"}, "SIZE_TOLERANCE"),
        ({"SIZE_TOLERANCE": "abc"}, "SIZE_TOLERANCE"),
        ({"AUDIO_TRANSCODE_SIZE_TOLERANCE": "0"}, "AUDIO_TRANSCODE_SIZE_TOLERANCE"),
        ({"AUDIO_TRANSCODE_SIZE_TOLERANCE": "2"}, "AUDIO_TRANSCODE_SIZE_TOLERANCE"),
        ({"CAMERA_DATE_FILTER": "2025-09-01"}, "CAMERA_DATE_FILTER"),
        ({"CAMERA_DATE_FILTER": "2025090"}, "CAMERA_DATE_FILTER"),
        ({"LOG_LEVEL": "TRACE"}, "LOG_LEVEL"),
        ({"CAMERAS_ROOT": "   "}, None),  # 空值回落默认，不应报错
        ({"LOG_DIR": ""}, None),  # 空值回落默认，不应报错
    )

    def test_invalid_values_raise(self):
        for env, expected in self.CASES:
            with self.subTest(env=env):
                if expected is None:
                    Config.from_env(env)
                    continue
                with self.assertRaises(ConfigError) as ctx:
                    Config.from_env(env)
                self.assertIn(expected, str(ctx.exception))

    def test_bool_variants(self):
        for raw in ("1", "true", "TRUE", "yes", "on", "Y"):
            self.assertTrue(Config.from_env({"DRY_RUN": raw}).dry_run, raw)
        for raw in ("0", "false", "FALSE", "no", "off", "N"):
            self.assertFalse(Config.from_env({"DRY_RUN": raw}).dry_run, raw)


if __name__ == "__main__":
    unittest.main()
