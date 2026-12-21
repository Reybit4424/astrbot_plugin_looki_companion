import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_looki_companion.schedule_store import ScheduleStore


class ObserverStoreIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "store.db"
        self.store = ScheduleStore(self.path)
        self.addCleanup(self.store.close)

    def capture(self, umo="owner", cid="cid", key="key"):
        return self.store.observer_capture({
            "umo": umo, "conversation_id": cid, "source_key": key,
            "day": "2026-12-20", "user_text": "今天去散步", "bot_text": "一起记录散步",
        }, {})

    def note(self, turn_id, content="散步记录"):
        return {"source_turn_id": turn_id, "kind": "user_stated",
                "content": content, "evidence": "今天去散步"}

    def save(self, notes, day="2026-12-20", content="新日记", overwrite=False, umo="owner"):
        return self.store.diary_save_with_notes(
            day, content, day, day, umo, notes, overwrite=overwrite,
        )

    def test_first_capture_serializes_different_owners(self):
        barrier = threading.Barrier(2)
        original = self.store.observer_binding

        def binding():
            value = original()
            # Without a write lock both readers must see the empty binding.
            if not self.store.db.in_transaction:
                barrier.wait(timeout=5)
            return value

        def capture(umo):
            barrier.wait(timeout=5)
            return self.capture(umo=umo)

        with patch.object(self.store, "observer_binding", side_effect=binding):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(capture, ["one", "two"]))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM observer_turns").fetchone()[0], 1)

    def test_delete_unrelated_owner_keeps_binding(self):
        self.capture()
        self.assertEqual(self.store.observer_delete_session("other"), 0)
        self.assertEqual(self.store.observer_binding()["umo"], "owner")

    def test_delete_only_requested_conversation(self):
        first = self.capture(cid="first", key="first")
        second = self.capture(cid="second", key="second")
        self.store.observer_save_notes("owner", [self.note(first, "第一条"), self.note(second, "第二条")])
        self.assertEqual(self.store.observer_delete_session("owner", "first"), 1)
        self.assertEqual([row["id"] for row in self.store.observer_turns("owner", "2026-12-20")], [second])
        self.assertEqual([row["source_turn_id"] for row in self.store.observer_notes("owner")], [second])
        self.assertEqual(self.store.observer_binding()["umo"], "owner")
        self.assertEqual(self.store.observer_save_notes("owner", [self.note(first)])["invalid"], 1)
        self.assertEqual(self.store.observer_delete_session("owner"), 1)
        self.assertEqual(self.store.observer_binding(), {})

    def test_migration_preserves_eighteen_legacy_diaries(self):
        path = Path(self.temp.name) / "legacy.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE bot_diaries (day TEXT PRIMARY KEY, content TEXT NOT NULL, "
                       "source_start TEXT NOT NULL, source_end TEXT NOT NULL, edited INTEGER NOT NULL DEFAULT 0, "
                       "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            rows = [(f"2026-12-{day:02d}", f"历史{day}", "2026-12-01", "2026-12-01", day % 2, "created", "updated")
                    for day in range(1, 19)]
            db.executemany("INSERT INTO bot_diaries VALUES (?,?,?,?,?,?,?)", rows)
            db.execute("PRAGMA user_version=14")
        db.close()
        migrated = ScheduleStore(path)
        self.addCleanup(migrated.close)
        actual = migrated.db.execute("SELECT * FROM bot_diaries ORDER BY day").fetchall()
        self.assertEqual([tuple(row)[:7] for row in actual], rows)
        self.assertTrue(all(row["owner_umo"] == "" for row in actual))
        self.assertEqual(migrated.db.execute("PRAGMA user_version").fetchone()[0], 15)

    def test_owner_search_and_overwrite(self):
        day = "2026-12-20"
        self.assertTrue(self.store.diary_save(day, "原文", day, day, owner_umo="owner"))
        self.assertFalse(self.store.diary_save(day, "越权", day, day, overwrite=True, owner_umo="other"))
        self.assertTrue(self.store.diary_save(day, "管理编辑", day, day, overwrite=True, edited=True))
        self.assertEqual(self.store.diary_get(day)["owner_umo"], "owner")
        self.assertTrue(self.store.diary_save(day, "本人编辑", day, day, overwrite=True, owner_umo="owner"))
        legacy = "2026-12-19"
        self.store.diary_save(legacy, "历史", legacy, legacy)
        self.assertFalse(self.store.diary_save(legacy, "接管", legacy, legacy, overwrite=True, owner_umo="owner"))
        args = ("2026-12-01", "2026-12-31", "")
        self.assertEqual(len(self.store.diary_search(*args)), 2)
        self.assertEqual([row["day"] for row in self.store.diary_search(*args, owner_umo="owner")], [day])
        self.assertEqual([row["day"] for row in self.store.diary_search(*args, owner_umo="")], [legacy])
        self.assertEqual(self.store.diary_search(*args, owner_umo="other"), [])

    def test_atomic_success_counts_and_conflict_skips_notes(self):
        turn_id = self.capture()
        note = self.note(turn_id)
        result = self.save([note, note, self.note("missing")])
        self.assertEqual(result, {"saved": True, "observations": 1, "duplicates": 1, "invalid": 1})
        self.assertIs(result["saved"], True)
        self.assertEqual(self.store.diary_get("2026-12-20")["owner_umo"], "owner")
        result = self.save([self.note(turn_id, "不应保存")])
        self.assertEqual(result, {"saved": False, "observations": 0, "duplicates": 0, "invalid": 0})
        self.assertEqual(len(self.store.observer_notes("owner")), 1)

    def test_notes_failure_rolls_back_insert_and_overwrite(self):
        turn_id = self.capture()
        with self.store.db:
            self.store.db.execute("CREATE TRIGGER fail_note BEFORE INSERT ON observer_notes "
                                  "WHEN NEW.content='故障' BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        notes = [self.note(turn_id), self.note(turn_id, "故障")]
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(notes)
        self.assertIsNone(self.store.diary_get("2026-12-20"))
        self.assertEqual(self.store.observer_notes("owner"), [])
        self.store.diary_save("2026-12-20", "旧正文", "2026-12-19", "2026-12-20", edited=True, owner_umo="owner")
        before = self.store.diary_get("2026-12-20")
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(notes, overwrite=True)
        self.assertEqual(self.store.diary_get("2026-12-20"), before)
        self.assertEqual(self.store.observer_notes("owner"), [])

    def test_deleted_source_rejected_inside_atomic_save(self):
        turn_id = self.capture()
        self.store.observer_delete_turn(turn_id)
        self.assertEqual(self.save([self.note(turn_id)]),
                         {"saved": True, "observations": 0, "duplicates": 0, "invalid": 1})

    def test_stale_binding_rejects_atomic_save(self):
        turn_id = self.capture()
        self.store.observer_delete_session("owner")
        with self.assertRaises(ValueError):
            self.save([self.note(turn_id)])
        self.capture(umo="new-owner")
        with self.assertRaises(ValueError):
            self.save([self.note(turn_id)])
        self.assertIsNone(self.store.diary_get("2026-12-20"))

    def test_public_notes_lock_precedes_source_validation(self):
        turn_id = self.capture()
        statements = []
        self.store.db.set_trace_callback(statements.append)
        self.store.observer_save_notes("owner", [self.note(turn_id)])
        self.store.db.set_trace_callback(None)
        begin = next(i for i, sql in enumerate(statements) if sql.upper().startswith("BEGIN"))
        source = next(i for i, sql in enumerate(statements) if "SELECT * FROM observer_turns" in sql)
        self.assertEqual(statements[begin].upper(), "BEGIN IMMEDIATE")
        self.assertLess(begin, source)


if __name__ == "__main__":
    unittest.main()
