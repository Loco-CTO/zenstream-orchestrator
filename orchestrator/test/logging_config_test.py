import logging
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import logging_config
from app.logging_config import TimestampedLogHandler, log_directory
from app.paths import PROJECT_ROOT, metadata_directory


class MetadataPathTest(unittest.TestCase):
    def test_default_metadata_directory_is_the_project_sqlite_directory(self):
        with patch.dict(os.environ, {"METADATA_PATH": ""}):
            self.assertEqual(metadata_directory(), PROJECT_ROOT / "sqlite")

    def test_absolute_metadata_path_is_used_directly(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"METADATA_PATH": directory}),
        ):
            self.assertEqual(metadata_directory(), Path(directory))
            self.assertEqual(log_directory(), metadata_directory() / "logs")

    def test_relative_metadata_path_is_resolved_from_the_project_root(self):
        with patch.dict(os.environ, {"METADATA_PATH": "persistent-data"}):
            self.assertEqual(metadata_directory(), PROJECT_ROOT / "persistent-data")


class LoggingConfigurationTest(unittest.TestCase):
    def test_rotating_log_is_created_under_metadata_path(self):
        root = logging.getLogger("zenstream")
        lumi_logger = logging.getLogger("lumi")
        existing_handlers = list(root.handlers)
        existing_lumi_handlers = list(lumi_logger.handlers)
        existing_lumi_level = lumi_logger.level
        existing_lumi_propagate = lumi_logger.propagate
        root.handlers.clear()
        lumi_logger.handlers.clear()
        try:
            with tempfile.TemporaryDirectory() as directory:
                try:
                    with (
                        patch.dict(
                            os.environ,
                            {"METADATA_PATH": directory, "ZENSTREAM_LOG_LEVEL": "INFO"},
                        ),
                        patch.object(logging_config, "_configured", False),
                    ):
                        logging_config.configure_logging()

                        self.assertEqual(lumi_logger.level, logging.INFO)
                        self.assertFalse(lumi_logger.propagate)
                        self.assertEqual(lumi_logger.handlers, root.handlers)

                        logging.getLogger("lumi.runtime.llama_cpp").info(
                            "Lumi runtime request started turn_id=test"
                        )
                        for handler in lumi_logger.handlers:
                            handler.flush()
                        (log_path,) = (Path(directory) / "logs").glob("*.log")
                        self.assertRegex(
                            log_path.name, r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.log$"
                        )
                        self.assertIn(
                            "lumi.runtime.llama_cpp Lumi runtime request started turn_id=test",
                            log_path.read_text(encoding="utf-8"),
                        )
                finally:
                    configured_handlers = list(root.handlers)
                    root.handlers.clear()
                    lumi_logger.handlers.clear()
                    for handler in configured_handlers:
                        handler.close()
        finally:
            root.handlers[:] = existing_handlers
            lumi_logger.handlers[:] = existing_lumi_handlers
            lumi_logger.setLevel(existing_lumi_level)
            lumi_logger.propagate = existing_lumi_propagate


class TimestampedLogHandlerTest(unittest.TestCase):
    def handle(self, handler, message):
        handler.handle(
            logging.LogRecord("zenstream.test", logging.INFO, "", 0, message, (), None)
        )

    def test_rollover_uses_current_time_with_a_reader_on_the_previous_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            handler = TimestampedLogHandler(path, max_bytes=10, backup_count=5)
            try:
                with patch.object(logging_config, "datetime") as clock:
                    clock.now.return_value = datetime(2026, 8, 16, 17, 38, 36)
                    self.handle(handler, "first")
                    first_log = path / "2026-08-16_17-38-36.log"
                    with first_log.open("r", encoding="utf-8") as reader:
                        clock.now.return_value = datetime(2026, 8, 16, 17, 40, 15)
                        self.handle(handler, "second")
                        self.assertEqual(reader.read(), "first\n")
                self.assertEqual(
                    (path / "2026-08-16_17-40-15.log").read_text(encoding="utf-8"),
                    "second\n",
                )
                self.assertEqual(len(list(path.iterdir())), 2)
            finally:
                handler.close()

    def test_same_second_preserves_other_writers_and_prunes_only_closed_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            legacy_log = path / "orchestrator.log"
            legacy_log.write_text("legacy", encoding="utf-8")
            first = TimestampedLogHandler(path, max_bytes=6, backup_count=1)
            second = TimestampedLogHandler(path, max_bytes=6, backup_count=1)
            try:
                with patch.object(logging_config, "datetime") as clock:
                    clock.now.return_value = datetime(2026, 8, 16, 17, 38, 36)
                    self.handle(first, "first")
                    self.handle(second, "one")
                    self.handle(second, "two")
                    self.assertEqual(
                        (path / "2026-08-16_17-38-36.log").read_text(encoding="utf-8"),
                        "first\n",
                    )
                    self.assertEqual(
                        (path / "2026-08-16_17-38-36_001.log").read_text(
                            encoding="utf-8"
                        ),
                        "one\n",
                    )
                    first.close()
                    self.handle(second, "last")
                    self.assertFalse((path / "2026-08-16_17-38-36.log").exists())
                    self.handle(second, "final")
                    clock.now.return_value = datetime(2026, 8, 16, 17, 40, 15)
                    self.handle(second, "three")
                self.assertEqual(
                    {entry.name for entry in path.iterdir()},
                    {
                        "2026-08-16_17-38-36_004.log",
                        "2026-08-16_17-40-15.log",
                        "orchestrator.log",
                    },
                )
            finally:
                first.close()
                second.close()


if __name__ == "__main__":
    unittest.main()
