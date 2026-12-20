import json
import logging
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.config import AppConfig, load_config
from app.frameo_output import FrameoController, FrameoTransport
from app.indexer import LibraryIndex, PhotoRecord


class CallbackTransport(FrameoTransport):
    def __init__(self, callback):
        self.callback = callback

    def push_image(self, local_path):
        self.callback(local_path)


class PhotoShuffleTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.config = AppConfig(
            source="immich",
            selection_mode="photo_shuffle",
            cache_dir=self.tempdir.name,
            random_seed=41,
        )
        start = datetime(2026, 1, 1, 12)
        self.records = [
            PhotoRecord(str(i), start + timedelta(minutes=minute), "", "TEST", "TEST")
            for i, minute in enumerate([0, 1, 2, 3, 4, 5, 60, 120])
        ]

    def build_index(self, records=None):
        index = LibraryIndex(self.config)
        self.rebuild(index, self.records if records is None else records)
        return index

    def rebuild(self, index, records):
        source = SimpleNamespace(
            fetch_records=lambda: list(records),
            missing_paths=0,
            total_assets=len(records),
            scanned_assets=len(records),
            matched_assets=len(records),
        )
        with patch("app.indexer.ImmichSource", return_value=source):
            index.rebuild()

    def draw(self, index, count):
        return [index.pick_next()[1].uuid for _ in range(count)]

    def test_config_can_keep_rotation_state_outside_image_cache(self):
        state_dir = Path(self.tempdir.name) / "durable-state"
        config_path = Path(self.tempdir.name) / "config.json"
        config_path.write_text(json.dumps({
            "source": "immich", "selection_mode": "photo_shuffle",
            "cache_dir": str(Path(self.tempdir.name) / "cache"),
            "selection_state_dir": str(state_dir),
        }))
        self.config = load_config(str(config_path))
        self.assertEqual(getattr(self.config, "selection_state_dir", None), str(state_dir))
        index = self.build_index()
        self.draw(index, 1)
        self.assertEqual(len(list(state_dir.glob("*.json"))), 1)

    def test_failed_frame_push_is_retried_after_restart_without_consuming_photo(self):
        index = self.build_index()
        attempted = []

        def fail_push(path):
            attempted.append(path)
            raise RuntimeError("frame unreachable")

        controller = FrameoController(
            self.config, index, CallbackTransport(fail_push), logging.getLogger("test")
        )
        with patch.object(index, "ensure_cached", side_effect=lambda record, *a, **kw: record.uuid):
            with self.assertRaisesRegex(RuntimeError, "frame unreachable"):
                controller.send_next()

        resumed = self.build_index()
        controller = FrameoController(
            self.config, resumed, CallbackTransport(lambda path: None), logging.getLogger("test")
        )
        with patch.object(resumed, "ensure_cached", side_effect=lambda record, *a, **kw: record.uuid):
            successful = [controller.send_next()["photo_id"] for _ in self.records]
        self.assertEqual(successful[0], attempted[0])
        self.assertEqual(set(successful), {record.uuid for record in self.records})

    def test_progress_survives_reindex_and_new_index_instance(self):
        index = self.build_index()
        first = self.draw(index, 3)
        self.rebuild(index, self.records)
        resumed = self.build_index()
        remaining = self.draw(resumed, len(self.records) - len(first))

        self.assertEqual(len(set(first + remaining)), len(self.records))

    def test_photo_shuffle_visits_every_photo_before_repeating(self):
        index = self.build_index()
        expected = {record.uuid for record in self.records}

        self.assertEqual(set(self.draw(index, len(self.records))), expected)
        self.assertEqual(set(self.draw(index, len(self.records))), expected)

    def test_pool_changes_keep_seen_photos_out_and_add_new_photos(self):
        index = self.build_index()
        first = self.draw(index, 3)
        unseen = [record for record in self.records if record.uuid not in first]
        removed = unseen[0]
        added = PhotoRecord("new", self.records[0].date, "", "TEST", "TEST")
        updated = [record for record in self.records if record.uuid != removed.uuid] + [added]
        self.rebuild(index, updated)

        remaining = self.draw(index, len(updated) - len(first))
        self.assertEqual(set(remaining), {record.uuid for record in updated} - set(first))

    def test_empty_refresh_does_not_forget_progress(self):
        index = self.build_index()
        first = self.draw(index, 3)
        self.rebuild(index, [])
        self.assertIsNone(index.pick_next())
        resumed = self.build_index()
        self.assertEqual(len(set(first + self.draw(resumed, 5))), 8)

    def test_cycles_do_not_repeat_the_previous_cycle_last_photo_immediately(self):
        index = self.build_index()
        previous = None
        for _ in range(20):
            cycle = self.draw(index, len(self.records))
            self.assertEqual(len(set(cycle)), len(self.records))
            self.assertNotEqual(cycle[0], previous)
            previous = cycle[-1]

    def test_filter_scopes_keep_separate_progress(self):
        index = self.build_index()
        first = self.draw(index, 3)
        self.config.date_start = "2026-01-01"
        alternate = self.build_index()
        self.assertEqual(alternate.stats["shuffle_remaining"], len(self.records))
        self.config.date_start = ""
        resumed = self.build_index()
        self.assertEqual(len(set(first + self.draw(resumed, 5))), 8)
        self.assertEqual(len(list(Path(self.tempdir.name).glob("*.json"))), 2)

    def test_failed_atomic_write_does_not_consume_the_candidate(self):
        index = self.build_index()
        reserved = index.reserve_next()
        assert reserved is not None
        candidate = reserved[1].uuid
        with patch("app.indexer.os.replace", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                index.pick_next()
        resumed = self.build_index()
        picked = resumed.pick_next()
        assert picked is not None
        self.assertEqual(picked[1].uuid, candidate)
        self.assertFalse(list(Path(self.tempdir.name).glob("*.tmp")))
        state_file = next(Path(self.tempdir.name).glob("*.json"))
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)

    def test_invalid_state_fails_closed_instead_of_forgetting_progress(self):
        index = self.build_index()
        self.draw(index, 1)
        state_file = next(Path(self.tempdir.name).glob("*.json"))
        state = json.loads(state_file.read_text())
        state["remaining"].append(state["seen"][0])
        state_file.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "refusing to forget progress"):
            self.build_index()

    def test_single_photo_pool_and_empty_pool_are_supported(self):
        index = self.build_index(self.records[:1])
        self.assertEqual(self.draw(index, 3), [self.records[0].uuid] * 3)
        self.rebuild(index, [])
        self.assertIsNone(index.reserve_next())


if __name__ == "__main__":
    unittest.main()
