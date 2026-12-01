"""Run offline behavior checks with isolated state and the image's real imports."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class MovingClock:
    def __init__(self):
        self.at, self.anchor = 1000.0, time.monotonic()

    def time(self):
        return self.at + time.monotonic() - self.anchor

    def advance(self, seconds):
        self.at, self.anchor = self.time() + seconds, time.monotonic()


class LeaseResumeTests(unittest.TestCase):
    def setUp(self):
        import hermes_state_compression
        from agent import turn_facade_lease
        from hermes_state import SessionDB

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.clock = MovingClock()
        fake_time = SimpleNamespace(time=self.clock.time, monotonic=time.monotonic, sleep=time.sleep)
        for module in (turn_facade_lease, hermes_state_compression):
            patcher = patch.object(module, "time", fake_time)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.path = Path(self.temporary.name) / "state.db"
        self.db = SessionDB(self.path)
        self.addCleanup(self.db.close)
        self.db.create_session("video", source="test")
        self.holder = f"pid={os.getpid()}:turn=before-sleep"
        self.assertTrue(self.db.try_acquire_session_turn_lease("video", self.holder))
        self.interrupts = []
        agent = SimpleNamespace(session_id="video", interrupt=lambda message, **kwargs: self.interrupts.append(message))
        self.lease = turn_facade_lease.DurableTurnLease(
            agent, self.db, "video", self.holder,
            expires_at=self.db.session_turn_lease_expires_at("video", self.holder),
        )
        self.lease.turn_active = True
        self.clock.advance(8 * 60 * 60)

    def stored(self):
        with sqlite3.connect(self.path) as connection:
            return connection.execute(
                "SELECT holder, expires_at FROM session_turn_leases WHERE conversation_id=?", ("video",),
            ).fetchone()

    def test_retained_holder_renews_after_eight_hours(self):
        self.assertLess(self.stored()[1], self.clock.time())
        self.assertIsNone(self.lease.refresh_tick())
        holder, expiry = self.stored()
        self.assertEqual(holder, self.holder)
        self.assertGreater(expiry, self.clock.time())
        self.assertLessEqual(self.lease._authority_deadline, expiry)
        self.assertEqual(self.interrupts, [])

    def test_missing_row_cannot_be_recreated(self):
        self.db.release_session_turn_lease("video", self.holder)
        self.assertIs(self.lease.refresh_tick(), False)
        self.assertIsNone(self.stored())
        self.assertEqual(len(self.interrupts), 1)

    def test_successor_cannot_be_replaced(self):
        self.assertTrue(self.db.try_acquire_session_turn_lease("video", f"pid={os.getpid()}:turn=successor"))
        before = self.stored()
        self.assertIs(self.lease.refresh_tick(), False)
        self.assertEqual(self.stored(), before)
        self.assertEqual(len(self.interrupts), 1)

    def test_locked_database_stops_bounded_renewal(self):
        before, patience, outcomes, errors = self.stored(), [], [], []
        real_refresh = self.db.refresh_session_turn_lease

        def record_refresh(*args, **kwargs):
            patience.append(kwargs.get("patience_s"))
            return real_refresh(*args, **kwargs)

        self.db.refresh_session_turn_lease = record_refresh
        blocker = sqlite3.connect(self.path, timeout=0)
        blocker.execute("BEGIN IMMEDIATE")
        finished = threading.Event()

        def refresh():
            try:
                outcomes.append(self.lease.refresh_tick())
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        worker = threading.Thread(target=refresh, daemon=True)
        worker.start()
        try:
            self.assertTrue(finished.wait(10), "renewal did not stop while database remained locked")
        finally:
            blocker.rollback()
            blocker.close()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(patience), 1)
        self.assertIsNotNone(patience[0])
        self.assertGreaterEqual(patience[0], 0)
        self.assertLessEqual(patience[0], 2)
        self.assertEqual(outcomes, [False])
        self.assertEqual(self.stored(), before)
        self.assertEqual(len(self.interrupts), 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests", type=Path, default=Path("/opt/durable-video/tests"))
    parser.add_argument("--lease-only", action="store_true", help="run lease checks without extension tests")
    args = parser.parse_args()
    # Imports occur only after isolation. Never initialize against /opt/data.
    with tempfile.TemporaryDirectory(prefix="hermes-runtime-selfcheck-") as temporary:
        os.environ["HOME"] = temporary
        os.environ["HERMES_HOME"] = temporary
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        sys.dont_write_bytecode = True
        sys.path.insert(0, "/opt/hermes")
        sys.path.insert(0, "/opt/durable-video")
        sys.path.insert(0, "/opt/durable-video/scripts")
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LeaseResumeTests)
        if not args.lease_only:
            if not args.tests.is_dir() or not any(args.tests.glob("test*.py")):
                parser.error(f"extension behavior tests are required: {args.tests}")
            extension = unittest.defaultTestLoader.discover(str(args.tests), pattern="test*.py")
            if not extension.countTestCases():
                parser.error("extension test discovery returned no tests")
            suite.addTests(extension)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        print(json.dumps({"tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors)}, sort_keys=True))
        return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
