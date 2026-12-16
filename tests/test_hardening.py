"""Regresiones de la auditoria 1.8.3: borrado, offline, pausa, logs y concurrencia."""
import asyncio
import logging
import shutil
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import helpers  # noqa: E402

helpers.prepare()
import app  # noqa: E402
from helpers import tmpdir  # noqa: E402


class OfflineConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def _manager(self):
        m = app.Manager(None, None, None)

        async def no_sleep(user, secs):
            return None

        m._sleep = no_sleep
        return m

    def _user(self):
        u = app.UserState({"id": 1, "username": "u", "enabled": 1, "auto_record": 1})
        u.live = True
        return u

    async def test_unknown_status_does_not_end_the_live(self):
        m = self._manager()
        u = self._user()

        async def unknown(user):
            return None

        m._safe_status = unknown
        self.assertFalse(await m._confirm_offline(u))
        self.assertTrue(u.live, "sin respuesta de TikTok no se puede declarar terminado el directo")

    async def test_two_explicit_offline_answers_confirm_the_end(self):
        m = self._manager()
        u = self._user()
        calls = 0

        async def offline(user):
            nonlocal calls
            calls += 1
            return app.LiveStatus(False)

        m._safe_status = offline
        self.assertTrue(await m._confirm_offline(u))
        self.assertFalse(u.live)
        self.assertEqual(calls, 2)

    async def test_a_live_answer_wins_over_unknowns(self):
        m = self._manager()
        u = self._user()
        answers = iter([None, None, app.LiveStatus(True, "r1", 5, "", "", "")])

        async def status(user):
            return next(answers)

        m._safe_status = status
        self.assertFalse(await m._confirm_offline(u))
        self.assertTrue(u.live)


class DeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir("hardening-delete")
        self.db = app.DB(self.tmp / "t.db")
        self.s = app.Settings(self.db)
        self.s.set_many({"output_dir": str(self.tmp / "out")})
        self.uid = self.db.x("INSERT INTO users(username, added_at) VALUES(?,?)",
                             ("u", "2026-01-01T00:00:00"))
        self.m = app.Manager(self.db, self.s, None)

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rec(self, name="video.mp4", status="done"):
        p = self.tmp / "out" / "u" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 1024)
        rid = self.db.x("INSERT INTO recordings(user_id,path,started_at,status,size_bytes) "
                        "VALUES(?,?,?,?,?)",
                        (self.uid, str(p), "2026-01-01T00:00:00", status, p.stat().st_size))
        return rid, p

    def test_purge_keeps_row_when_unlink_fails(self):
        rid, p = self._rec()
        with mock.patch.object(app, "_safe_unlink", return_value=False):
            self.assertFalse(self.m._purge_recording(rid, p))
        self.assertTrue(p.exists())
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM recordings WHERE id=?", (rid,))[0]["n"], 1)
        self.assertTrue(self.m._purge_recording(rid, p))
        self.assertFalse(p.exists())
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM recordings WHERE id=?", (rid,))[0]["n"], 0)

    def test_delete_all_does_not_delete_row_if_file_fails(self):
        rid, p = self._rec()
        stub = types.SimpleNamespace(db=self.db, manager=None)
        with mock.patch.object(app, "_safe_unlink", return_value=False):
            removed, kept, failed = app.App.delete_recordings(stub, "u", keep_favorites=True)
        self.assertEqual((removed, kept, failed), (0, 0, 1))
        self.assertTrue(p.exists())
        self.assertEqual(len(self.db.q("SELECT id FROM recordings")), 1)
        removed, kept, failed = app.App.delete_recordings(stub, "u", keep_favorites=True)
        self.assertEqual((removed, kept, failed), (1, 0, 0))
        self.assertFalse(p.exists())
        self.assertEqual(self.db.q("SELECT id FROM recordings"), [])

    def test_remove_user_keeps_everything_if_a_file_cannot_be_deleted(self):
        rid, p = self._rec()
        stub = types.SimpleNamespace(db=self.db, manager=None, settings=self.s,
                                     engine=types.SimpleNamespace(drop=lambda name: None))
        with mock.patch.object(app, "_safe_unlink", return_value=False):
            with self.assertRaises(app.UserError):
                app.App.remove_user(stub, "u", delete_files=True)
        self.assertEqual(len(self.db.q("SELECT id FROM users")), 1)
        self.assertEqual(len(self.db.q("SELECT id FROM recordings")), 1)
        self.assertTrue(p.exists())


class LoggingRedactionTests(unittest.TestCase):
    def test_local_query_token_is_redacted(self):
        clean = app.redact("/api/state?t=SECRETO_PANEL&x=1")
        self.assertNotIn("SECRETO_PANEL", clean)
        self.assertIn("t=<redactado>", clean)

    def test_filter_redacts_exception_traceback(self):
        try:
            raise RuntimeError("fallo https://api.example.com/x?token=SECRETO_TRAZA")
        except RuntimeError:
            exc_info = sys.exc_info()
        record = logging.LogRecord("tkrec", logging.ERROR, __file__, 1,
                                   "fallo https://api.example.com/x?token=SECRETO_MSG", (), exc_info)
        app._RedactFilter().filter(record)
        text = logging.Formatter("%(message)s").format(record)
        self.assertNotIn("SECRETO_MSG", text)
        self.assertNotIn("SECRETO_TRAZA", text)
        self.assertIn("<redactado>", text)


class EnabledRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_during_in_flight_check_prevents_automatic_recording(self):
        tmp = tmpdir("hardening-enabled")
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        db.x("INSERT INTO users(username, added_at) VALUES(?,?)", ("u", "2026-01-01T00:00:00"))

        class FakeEngine:
            def __init__(self):
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def status(self, username):
                self.entered.set()
                await self.release.wait()
                return app.LiveStatus(True, "room1", 10, "titulo", "nick", "")

        engine = FakeEngine()
        m = app.Manager(db, s, engine)
        m.load_users()
        u = m.users["u"]
        started: list[str] = []
        m._start_recording = lambda user: started.append(user.username)
        m._on_profile = lambda user, status: None
        task = asyncio.create_task(m._check(u))
        await engine.entered.wait()
        u.enabled = False                             # lo que hace load_users al pulsar Pausar
        engine.release.set()
        await task
        self.assertEqual(started, [], "un usuario pausado no debe empezar a grabarse por una carrera")
        db.conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


class MediaSlotTests(unittest.IsolatedAsyncioTestCase):
    async def test_media_work_is_bounded(self):
        m = app.Manager(None, None, None)
        m.MEDIA_SLOTS = 2
        active = peak = 0
        lock = threading.Lock()

        def work():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1

        await asyncio.gather(*[m._run_media(work) for _ in range(6)])
        self.assertLessEqual(peak, 2)
        self.assertGreaterEqual(peak, 1)


class PusherQueueTests(unittest.TestCase):
    def test_send_uses_a_single_bounded_worker(self):
        settings = types.SimpleNamespace(
            get=lambda key: "1" if key in ("push_saved", "push_ntfy_topic") else "")
        p = app.Pusher(settings)
        done = threading.Event()
        titles: list[str] = []

        def fake_send(kind, title, msg, image):
            titles.append(title)
            if len(titles) == 3:
                done.set()

        p.send_sync = fake_send
        for i in range(3):
            p.send("saved", f"t{i}", "mensaje")
        self.assertTrue(done.wait(2))
        self.assertEqual(titles, ["t0", "t1", "t2"])
        self.assertIsNotNone(p._worker)
        self.assertTrue(p._worker.daemon)
        self.assertEqual(p._queue.qsize(), 0)


class BindWaitTests(unittest.TestCase):
    def test_restarted_instance_waits_for_the_old_shutdown(self):
        """El reinicio por actualizacion no puede rendirse a los 20 s si el viejo sigue cerrando."""
        a = app.App.__new__(app.App)
        a.restarted, a.port, a.minimized, a.quitting = True, 8123, True, False
        clock = [0.0]
        sleeps: list[float] = []

        def fake_sleep(secs):
            sleeps.append(secs)
            clock[0] += secs

        class NoServer:
            def __init__(self, *args, **kwargs):
                raise OSError("puerto ocupado por la instancia anterior")

        with mock.patch.object(app, "Server", NoServer), \
                mock.patch.object(app, "probe_instance", return_value=True), \
                mock.patch.object(app.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(app.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(SystemExit) as ctx:
                a._bind()
        self.assertEqual(ctx.exception.code, 0)
        self.assertGreaterEqual(len(sleeps), 170,
                                "debe esperar al menos el watchdog de cierre, no solo 20 s")


if __name__ == "__main__":
    unittest.main(verbosity=2)
