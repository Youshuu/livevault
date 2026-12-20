"""Regresiones de la auditoria: permiso de Telegram, soporte, reanudar, finalizacion y sesion."""
import asyncio
import io
import json
import shutil
import sys
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import helpers  # noqa: E402

helpers.prepare()
import app  # noqa: E402
from helpers import tmpdir  # noqa: E402


def stub_app(**attrs):
    a = app.App.__new__(app.App)
    a.manager = None
    a.bot = None
    a.tray = None
    a.jobs = {}
    a._jobs_lock = threading.Lock()
    for key, value in attrs.items():
        setattr(a, key, value)
    return a


def route_json(a, method, path):
    H = app.make_handler(a)
    h = H.__new__(H)
    out = {}
    h._json = lambda obj, code=200: out.update(obj=obj, code=code)
    h.route(method, path, {})
    return out


class SupportBundleTests(unittest.TestCase):
    def test_ajustes_json_scrubs_paths_and_masks_chat(self):
        tmp = tmpdir("audit-support")
        out = tmp / "Carpeta privada" / "grabaciones"
        out.mkdir(parents=True)
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        s.set_many({"output_dir": str(out), "push_tg_chat": "123456789",
                    "push_tg_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWX"})
        a = stub_app(db=db, settings=s, pusher=app.Pusher(s))
        try:
            with mock.patch.object(app, "find_ffmpeg", return_value=None):
                data = app.build_support(a)
            z = zipfile.ZipFile(io.BytesIO(data))
            raw = z.read("ajustes.json").decode("utf-8")
            cfg = json.loads(raw)
            self.assertNotEqual(cfg["output_dir"], str(out))
            self.assertNotIn(str(Path.home()), cfg["output_dir"])
            self.assertNotIn(Path.home().name, cfg["output_dir"])
            self.assertEqual(cfg["push_tg_chat"], "…6789")
            self.assertNotIn("123456789", raw)
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", raw)
        finally:
            db.conn.close()
            shutil.rmtree(tmp, ignore_errors=True)


class TelegramDetectTests(unittest.TestCase):
    def test_detect_only_returns_candidate_and_does_not_save_it(self):
        tmp = tmpdir("audit-detect")
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        s.set_many({"push_tg_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWX", "push_tg_chat": "111"})
        a = stub_app(db=db, settings=s, pusher=app.Pusher(s),
                     bot=SimpleNamespace(running=True, detect_chat=lambda timeout=35: ("777", "Ajeno")))
        try:
            out = route_json(a, "POST", "/api/push/tg-detect")
            self.assertEqual(out["code"], 200)
            self.assertEqual(out["obj"]["chat_id"], "777")
            self.assertEqual(s.get("push_tg_chat"), "111", "detectar no debe autorizar hasta confirmar")
        finally:
            db.conn.close()
            shutil.rmtree(tmp, ignore_errors=True)


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_during_live_clears_suppress_and_starts_recording(self):
        tmp = tmpdir("audit-resume")
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        db.x("INSERT INTO users(username, added_at, enabled) VALUES(?,?,?)",
             ("demo", "2026-01-01T00:00:00", 0))

        class FakeEngine:
            async def status(self, username):
                return app.LiveStatus(True, "room1", 10, "titulo", "nick", "")

        m = app.Manager(db, s, FakeEngine())
        m.load_users()
        m._on_profile = lambda u, st: None
        u = m.users["demo"]
        u.suppress, u.cooldown_until = True, time.time() + 60
        started = []
        m._start_recording = lambda user: started.append(user.username)
        a = stub_app(db=db, settings=s, manager=m)
        try:
            app.App.set_user_flag(a, "demo", "enabled", True)
            u = m.users["demo"]
            self.assertTrue(u.enabled)
            self.assertFalse(u.suppress)
            self.assertEqual(u.cooldown_until, 0.0)
            await m._check(u)
            self.assertEqual(started, ["demo"])
        finally:
            db.conn.close()
            shutil.rmtree(tmp, ignore_errors=True)


class RecordingsFinalizingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir("audit-finalizing")
        self.db = app.DB(self.tmp / "t.db")
        self.s = app.Settings(self.db)
        self.uid = self.db.x("INSERT INTO users(username, added_at) VALUES(?,?)",
                             ("demo", "2026-01-01T00:00:00"))
        self.m = app.Manager(self.db, self.s, None)
        self.m.load_users()
        self.a = stub_app(db=self.db, settings=self.s, manager=self.m)

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rec(self, name):
        p = self.tmp / "out" / "demo" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 1024)
        return self.db.x(
            "INSERT INTO recordings(user_id,path,started_at,ended_at,duration_sec,size_bytes,status,session_id,quality) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (self.uid, str(p), "2026-01-01T00:00:00", "2026-01-01T00:01:00", 60, 1024, "done", "sess1", "hd"))

    def test_finalizing_rows_and_sessions_are_marked_and_block_merge(self):
        r1, r2 = self._rec("a.mp4"), self._rec("b.mp4")
        self.m._finalizing.add(r1)
        out = route_json(self.a, "GET", "/api/users/demo/recordings")
        self.assertEqual(out["code"], 200)
        recs = {r["id"]: r for r in out["obj"]["recordings"]}
        self.assertTrue(recs[r1]["finalizing"])
        self.assertFalse(recs[r2]["finalizing"])
        group = next(g for g in out["obj"]["sessions"] if g["id"] == "sess1")
        self.assertTrue(group["finalizing"])
        self.assertFalse(group["can_merge"])

        self.m._finalizing.discard(r1)
        out = route_json(self.a, "GET", "/api/users/demo/recordings")
        group = next(g for g in out["obj"]["sessions"] if g["id"] == "sess1")
        self.assertFalse(group["finalizing"])
        self.assertTrue(group["can_merge"])


class SessionReportTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_waits_past_the_old_180s_limit(self):
        tmp = tmpdir("audit-session-report")
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        uid = db.x("INSERT INTO users(username, added_at) VALUES(?,?)", ("demo", "2026-01-01T00:00:00"))
        r1 = db.x("INSERT INTO recordings(user_id,path,started_at,status,duration_sec,size_bytes,session_id) "
                  "VALUES(?,?,?,?,?,?,?)",
                  (uid, str(tmp / "a.mp4"), "2026-01-01T00:00:00", "done", 10, 100, "sess1"))
        r2 = db.x("INSERT INTO recordings(user_id,path,started_at,status,session_id) VALUES(?,?,?,?,?)",
                  (uid, str(tmp / "b.mp4"), "2026-01-01T00:00:10", "processing", "sess1"))
        m = app.Manager(db, s, None)
        m.load_users()
        u = m.users["demo"]
        m._finalizing = {r2}                        # el primer trozo ya termino; el segundo sigue procesandose
        notices = []
        m.notify = lambda *args, **kwargs: notices.append(args[1])
        real_sleep = asyncio.sleep
        calls = 0

        async def fake_sleep(_):
            nonlocal calls
            calls += 1
            if calls == 200:
                db.x("UPDATE recordings SET status='done', duration_sec=?, size_bytes=? WHERE id=?", (20, 200, r2))
                m._finalizing.discard(r2)
            await real_sleep(0)

        try:
            with mock.patch.object(app.asyncio, "sleep", fake_sleep):
                await asyncio.wait_for(m._session_report(u, "sess1", [r1, r2], None), 5)
            self.assertEqual(u.session_reported, "sess1")
            self.assertEqual(len(notices), 1)
            self.assertIn("2 archivo(s)", notices[0])
            self.assertIn("0:00:30", notices[0])
        finally:
            db.conn.close()
            shutil.rmtree(tmp, ignore_errors=True)


class AnalyzeLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir("audit-analyze")
        self.db = app.DB(self.tmp / "t.db")
        self.s = app.Settings(self.db)
        uid = self.db.x("INSERT INTO users(username, added_at) VALUES(?,?)", ("demo", "2026-01-01T00:00:00"))
        self.path = self.tmp / "v.mp4"
        self.path.write_bytes(b"x" * 1024)
        self.rid = self.db.x(
            "INSERT INTO recordings(user_id,path,started_at,status,duration_sec,size_bytes,quality) VALUES(?,?,?,?,?,?,?)",
            (uid, str(self.path), "2026-01-01T00:00:00", "done", 60, 1024, "hd"))
        self.m = app.Manager(self.db, self.s, None)
        self.a = stub_app(db=self.db, settings=self.s, manager=self.m)

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _result():
        return {"codec": "h264", "size": "320x240", "fps": "30", "frames": 10, "frozen": False,
                "freezes": [], "frozen_secs": 0.0, "ts_backwards": 0, "ts_maxgap": 0.0,
                "av_start": 0.0, "av_end": 0.0, "ts_bad": False, "duration": 60}

    def test_manual_analyze_is_rejected_while_another_video_job_runs(self):
        self.assertTrue(app.VIDEO_JOB_LOCK.acquire(blocking=False))
        try:
            with mock.patch.object(app, "find_ffmpeg", return_value="ffmpeg"), \
                    mock.patch.object(app, "analyze_video", side_effect=AssertionError("no debe ejecutarse")):
                out = route_json(self.a, "POST", f"/api/recordings/{self.rid}/analyze")
        finally:
            app.VIDEO_JOB_LOCK.release()
        self.assertEqual(out["code"], 409)

    def test_manual_analyze_releases_the_lock_when_it_finishes(self):
        with mock.patch.object(app, "find_ffmpeg", return_value="ffmpeg"), \
                mock.patch.object(app, "analyze_video", return_value=self._result()):
            out = route_json(self.a, "POST", f"/api/recordings/{self.rid}/analyze")
        self.assertEqual(out["code"], 200)
        self.assertEqual(out["obj"]["codec"], "h264")
        self.assertFalse(app.VIDEO_JOB_LOCK.locked())


class SessionRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_check_result_is_discarded_after_cookie_change(self):
        tmp = tmpdir("audit-session-race")
        db = app.DB(tmp / "t.db")
        s = app.Settings(db)
        s.set_many({"session_id": "vieja"})
        m = app.Manager(db, s, None)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake_check(sid, proxy):
            calls.append(sid)
            if sid == "vieja":
                entered.set()
                release.wait(5)
                return {"state": "ok", "account": "cuenta_vieja", "nickname": "Vieja"}
            return {"state": "ok", "account": "cuenta_nueva", "nickname": "Nueva"}

        task = None
        try:
            with mock.patch.object(app, "check_session_info", side_effect=fake_check), \
                    mock.patch.object(app, "GATE", app.NetGate(4, 0.0)):
                task = asyncio.create_task(m._session_loop())
                self.assertTrue(await asyncio.to_thread(entered.wait, 2), "no empezo la comprobacion vieja")
                s.set_many({"session_id": "nueva"})
                m.session_reset()
                release.set()
                for _ in range(200):
                    if m.session_account == "cuenta_nueva" and m.session_state == "ok":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(m.session_account, "cuenta_nueva")
                self.assertEqual(m.session_state, "ok")
                self.assertEqual(calls[:2], ["vieja", "nueva"])
                m.stopping = True
                m._stop.set()
                await asyncio.wait_for(task, 2)
        finally:
            release.set()
            if task is not None and not task.done():
                m.stopping = True
                m._stop.set()
                task.cancel()
            db.conn.close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
