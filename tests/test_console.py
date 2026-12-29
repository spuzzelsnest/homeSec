"""Tests for the settings page, the detector switches and the record button. Run: python3 -m unittest discover -s tests"""
import http.client
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np

SPEC = importlib.util.spec_from_file_location("homesec", Path(__file__).resolve().parent.parent / "homesec.py")
homesec = importlib.util.module_from_spec(SPEC)
sys.modules["homesec"] = homesec
SPEC.loader.exec_module(homesec)

BASE = {"MAIL_TO": "me@example.com", "SMTP_HOST": "smtp.example.com", "WEB_PORT": "0", "LOGIN": "no"}


def make_config(tmp, **extra):
    return homesec.Config.from_settings({**BASE, "IMAGE_DIR": str(tmp), "STATIC_DIR": str(tmp), **extra})


class FakeVideo:
    def __init__(self):
        self.opened = []
        self.closed = []
        self._current = None

    def open(self, path):
        self._current = path
        self.opened.append(path)

    def close(self, target=None):
        if self._current is None:
            return None
        path, self._current = self._current, None
        path.write_bytes(b"mp4")
        self.closed.append(path)
        return path


class FakeCamera:
    def __init__(self, video=True):
        self.video = FakeVideo() if video else None
        self.color_width = 0
        self.color = None

    def read_gray(self):
        return np.zeros((240, 320), np.uint8)

    def capture(self, path):
        Path(path).write_bytes(b"\xff\xd8jpeg\xff\xd9")


class FakeCheck:
    """Stands in for the YOLOX model: finds whatever it is told to."""

    def __init__(self):
        self.objects, self.extra = (), ()
        self.targets = ({}, {})
        self.answer = None

    def set_targets(self, alert, extra):
        self.targets = (dict(alert), dict(extra))
        self.objects, self.extra = tuple(alert), tuple(extra)

    def find_in_file(self, path, near=None):
        return self.answer


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def moving(area=5.0):
    return homesec.MotionResult(True, area, area, (0.1, 0.1, 0.5, 0.5), "", area)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = homesec.Store(self.dir / "test.db")
        self.addCleanup(self.store.close)

    def test_defaults_follow_the_env_file(self):
        s = homesec.Settings(make_config(self.dir), self.store)
        self.assertEqual({n: s.enabled(n) for n in homesec.DETECTORS},
                         {"motion": False, "person": True, "bird": True, "dog": False, "cat": False})
        self.assertEqual((s.action("person"), s.action("bird"), s.action("motion")), ("alert", "record", "alert"))
        s = homesec.Settings(make_config(self.dir, OBJECT_CHECK="off", OBJECTS="person,cat", RECORD_OBJECTS="dog"))
        self.assertTrue(s.enabled("motion"))
        self.assertEqual((s.action("cat"), s.action("dog")), ("alert", "record"))
        self.assertTrue(s.enabled("cat") and s.enabled("dog") and not s.enabled("bird"))

    def test_changes_are_kept_in_the_database(self):
        cfg = make_config(self.dir)
        s = homesec.Settings(cfg, self.store)
        v = s.version
        s.set("dog", on=True, by="jan")
        s.set("person", sens="high")
        self.assertGreater(s.version, v)
        again = homesec.Settings(cfg, self.store)  # a restart
        self.assertTrue(again.enabled("dog"))
        self.assertEqual(again.sensitivity("person"), "high")
        self.assertEqual(again.sensitivity("bird"), "normal")

    def test_bad_values_are_refused(self):
        s = homesec.Settings(make_config(self.dir), self.store)
        for kwargs in ({"name": "wolf", "on": True}, {"name": "cat", "sens": "extreme"}):
            with self.assertRaises(ValueError):
                s.set(kwargs.pop("name"), **kwargs)
        self.store.save_setting("detectors", {"cat": {"on": "yes", "sens": "ultra"}, "wolf": {"on": True}})
        s = homesec.Settings(make_config(self.dir), self.store)  # garbage in the database is ignored
        self.assertEqual((s.enabled("cat"), s.sensitivity("cat")), (False, "normal"))

    def test_sensitivity_moves_the_bars_the_right_way(self):
        cfg = make_config(self.dir)
        s = homesec.Settings(cfg, self.store)
        normal = s.targets("alert")["person"]
        self.assertEqual(normal, cfg.object_confidence)
        s.set("person", sens="high")
        high = s.targets("alert")["person"]
        s.set("person", sens="low")
        low = s.targets("alert")["person"]
        self.assertLess(high, normal)
        self.assertGreater(low, normal)
        s.set("motion", sens="high")
        self.assertLess(s.min_area(), cfg.min_area)
        s.set("motion", sens="low")
        self.assertGreater(s.min_area(), cfg.min_area)

    def test_targets_split_alerts_and_visits(self):
        s = homesec.Settings(make_config(self.dir), self.store)
        self.assertEqual(set(s.targets("alert")), {"person"})
        self.assertEqual(set(s.targets("record")), {"bird"})
        s.set("cat", on=True)
        s.set("person", on=False)
        self.assertEqual(set(s.targets("alert")), set())
        self.assertEqual(set(s.targets("record")), {"bird", "cat"})

    def test_old_database_is_upgraded(self):
        old = self.dir / "old.db"
        import sqlite3
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        db.execute("PRAGMA user_version=2")
        db.commit()
        db.close()
        # version 2 has no settings table; the migration adds it without touching the rest
        store = homesec.Store(old)
        self.addCleanup(store.close)
        store.save_setting("x", {"a": 1}, "me")
        self.assertEqual(store.load_setting("x"), {"a": 1})


class WatcherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.clock = Clock()
        self.camera = FakeCamera()
        self.mailer = mock.Mock()
        self.control = homesec.Control(self.dir / ".paused")
        self.store = homesec.Store(self.dir / "t.db")
        self.addCleanup(self.store.close)

    def watcher(self, check=None, **env):
        cfg = make_config(self.dir, WARMUP="0", COOLDOWN="60", CLIP_WIDTH="0", **env)
        self.cfg = cfg
        self.settings = homesec.Settings(cfg, self.store)
        w = homesec.Watcher(cfg, self.camera, self.mailer, clock=self.clock, now=lambda: datetime(2026, 12, 29, 10, 0, int(self.clock.t) % 60),
                            control=self.control, check=check, settings=self.settings)
        self.w = w
        return w

    def step(self, w, result=None, advance=1.0):
        self.clock.t += advance
        if result is not None:
            w.detector.update = lambda gray: result
        return w.step()

    # ---- the record button
    def test_record_button_films_for_the_chosen_time(self):
        w = self.watcher(alert_video="no") if False else self.watcher()
        self.assertIsNone(w.request_record(30))
        self.step(w, homesec.MotionResult(False, 0, 0))
        self.assertEqual(w.manual_state()["state"], "recording")
        self.assertEqual(len(self.camera.video.opened), 1)
        self.assertEqual(self.camera.video.opened[0].parent.name, "visits")
        self.assertEqual(w.request_record(30), "already recording")
        self.step(w, homesec.MotionResult(False, 0, 0), advance=20)
        self.assertEqual(self.camera.video.closed, [])
        self.step(w, advance=20)                       # 30 s + the video's 3 s lag have passed
        self.assertEqual(len(self.camera.video.closed), 1)
        self.assertEqual(w.manual_state()["state"], "idle")
        stem = self.camera.video.closed[0].with_suffix("")
        notes = json.loads(stem.with_suffix(".json").read_text())
        self.assertEqual(notes["label"], "manual")
        self.assertIsNone(w.request_record(15))        # and the next one is possible

    def test_record_button_works_while_detection_is_paused(self):
        w = self.watcher()
        self.control.set_paused(True)
        self.assertIsNone(w.request_record(15))
        self.step(w)
        self.assertEqual(w.manual_state()["state"], "recording")
        self.step(w, advance=30)
        self.assertEqual(len(self.camera.video.closed), 1)

    def test_pausing_does_not_cut_a_recording_short(self):
        w = self.watcher()
        w.request_record(60)
        self.step(w)
        self.control.set_paused(True)
        self.step(w, advance=5)
        self.assertEqual(self.camera.video.closed, [])
        self.assertEqual(w.manual_state()["state"], "recording")

    def test_no_video_encoder_means_no_recording(self):
        self.camera = FakeCamera(video=False)
        w = self.watcher()
        self.assertIn("not available", w.request_record(30))

    def test_an_alert_does_not_turn_the_recording_into_an_alert_video(self):
        check = FakeCheck()
        w = self.watcher(check)
        w.request_record(60)
        self.step(w, homesec.MotionResult(False, 0, 0))
        check.answer = homesec.Found("person", 0.9, (0.1, 0.1, 0.5, 0.5))
        self.step(w, moving())
        self.assertEqual(w.rec.kind, "manual")
        self.assertEqual(len(self.camera.video.opened), 1)
        self.mailer.submit.assert_called()             # the alert itself still goes out

    def test_the_button_extends_a_video_that_is_already_running(self):
        check = FakeCheck()
        w = self.watcher(check)
        check.answer = homesec.Found("person", 0.9, (0.1, 0.1, 0.5, 0.5))
        self.step(w, moving())
        self.assertEqual(w.rec.kind, "alert")
        until = w.rec.until
        w.request_record(120)
        self.step(w, homesec.MotionResult(False, 0, 0))
        self.assertGreaterEqual(w.rec.until, until + 100)
        self.step(w, homesec.MotionResult(True, 5, 5, (0, 0, .1, .1), "", 5), advance=30)   # more movement: VIDEO_MAX must not cut it
        self.assertGreaterEqual(w.rec.until, w.rec.hold)

    # ---- the detector switches
    def test_motion_switch(self):
        check = FakeCheck()
        w = self.watcher(check)
        self.step(w, moving())                          # nothing recognised, motion is off: no alert
        self.mailer.submit.assert_not_called()
        self.settings.set("motion", on=True)
        self.step(w, moving(), advance=5)
        event = self.mailer.submit.call_args[0][0]
        self.assertEqual(event.label, "")
        self.assertEqual(event.headline(), "Motion detected")

    def test_without_the_object_model_every_movement_alerts(self):
        w = self.watcher(None)
        self.step(w, moving())
        self.mailer.submit.assert_called_once()

    def test_switches_reach_the_model(self):
        check = FakeCheck()
        w = self.watcher(check)
        self.step(w, homesec.MotionResult(False, 0, 0))
        self.assertEqual(set(check.targets[0]), {"person"})
        self.assertEqual(set(check.targets[1]), {"bird"})
        self.settings.set("person", on=False)
        self.settings.set("dog", on=True)
        self.settings.set("bird", sens="high")
        self.step(w, homesec.MotionResult(False, 0, 0))
        self.assertEqual(check.targets[0], {})
        self.assertEqual(set(check.targets[1]), {"bird", "dog"})
        self.assertLess(check.targets[1]["bird"], self.cfg.visit_confidence)

    def test_a_dog_visit_is_recorded_not_alerted(self):
        check = FakeCheck()
        w = self.watcher(check)
        self.settings.set("dog", on=True)
        check.answer = homesec.Found("dog", 0.6, (0.1, 0.1, 0.5, 0.5))
        self.step(w, moving(2.0))
        self.mailer.submit.assert_not_called()
        self.assertEqual(w.rec.kind, "visit")
        self.assertEqual(w.rec.label, "dog")

    def test_visits_stop_when_all_visitors_are_switched_off(self):
        check = FakeCheck()
        w = self.watcher(check)
        self.assertTrue(w.visits)
        for name in ("bird", "dog", "cat"):
            self.settings.set(name, on=False)
        self.step(w, homesec.MotionResult(False, 0, 0))
        self.assertFalse(w.visits)


class ObjectScoringTests(unittest.TestCase):
    """The per-object bars, without loading the model."""

    def make(self, alert, extra=None):
        check = homesec.ObjectCheck.__new__(homesec.ObjectCheck)
        check._cv2 = None
        check._grid = np.zeros((2, 2), np.float32)
        check._stride = np.ones((2, 1), np.float32)
        check.set_targets(alert, extra or {})
        return check

    def run_of(self, scores):
        """Two cells; `scores` maps a COCO name to its class score in cell 0 (objectness 1)."""
        out = np.zeros((2, 85), np.float32)
        out[:, 4] = 1.0
        out[:, 2:4] = np.log(10)
        for name, value in scores.items():
            out[0, 5 + homesec.COCO_NAMES.index(name)] = value
        return out, 1.0, 100, 100

    def test_each_object_has_its_own_bar(self):
        check = self.make({"person": 0.5, "cat": 0.3})
        run = self.run_of({"person": 0.4, "cat": 0.35})
        found = check._best(run, {"person": 0.5, "cat": 0.3})
        self.assertEqual(found.label, "cat")        # the person is below its bar, the cat is above its own
        self.assertIsNone(check._best(self.run_of({"person": 0.4}), {"person": 0.5, "cat": 0.3}))

    def test_changing_targets_changes_the_names(self):
        check = self.make({"person": 0.5})
        check.set_targets({}, {"bird": 0.2})
        self.assertEqual((check.objects, check.extra), ((), ("bird",)))
        self.assertEqual(check._targets, ({}, {"bird": 0.2}))


class WebTests(unittest.TestCase):
    """The real web handler, with logins: who may do what."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cfg = make_config(self.dir, LOGIN="yes", TLS="off", WEB_HOST="127.0.0.1")
        self.store = homesec.Store(self.dir / "t.db")
        self.store.add_user("boss", "boss-password", "admin")
        self.store.add_user("guest", "guest-password", "viewer")
        self.app = homesec.App(self.cfg, homesec.Control(self.dir / ".paused"), "test camera", store=self.store, names_ttl=0)
        self.asked = []
        self.app.can_record = True
        self.app.record_request = lambda s: self.asked.append(s) or (None if len(self.asked) == 1 else "already recording")
        self.server = homesec.WebServer(("127.0.0.1", 0), homesec.make_handler(self.app))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.store.close)
        self.port = self.server.server_address[1]
        self.boss, self.guest = self.login("boss", "boss-password"), self.login("guest", "guest-password")

    def call(self, method, path, body=None, cookie=""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Cookie": cookie} if cookie else {}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        from urllib.parse import urlencode
        conn.request(method, path, urlencode(body, encoding="utf-8") if body is not None else None, headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def login(self, name, password):
        response, _ = self.call("POST", "/api/login", {"name": name, "password": password})
        return response.getheader("Set-Cookie").split(";")[0]

    def json(self, method, path, body=None, cookie=None, status=200):
        response, data = self.call(method, path, body, self.boss if cookie is None else cookie)
        self.assertEqual(response.status, status, data)
        return json.loads(data) if data else {}

    # ---- who may
    def test_settings_are_for_admins(self):
        self.assertEqual(self.call("GET", "/api/settings", cookie="")[0].status, 401)
        self.assertEqual(self.call("GET", "/api/settings", cookie=self.guest)[0].status, 403)
        self.assertEqual(self.call("GET", "/check.jpg", cookie=self.guest)[0].status, 403)
        for path, body in (("/api/settings", {"detector": "cat", "on": "on"}), ("/api/record", {"seconds": "30"}),
                           ("/api/users/add", {"name": "x", "password": "password1", "role": "viewer"}),
                           ("/api/validate/mail", {})):
            self.assertEqual(self.call("POST", path, body, cookie=self.guest)[0].status, 403, path)
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.store.users()), 2)

    def test_the_page_data(self):
        page = self.json("GET", "/api/settings")
        self.assertEqual(page["me"], "boss")
        self.assertEqual({u["name"]: u["role"] for u in page["users"]}, {"boss": "admin", "guest": "viewer"})
        self.assertEqual(set(page["detectors"]), set(homesec.DETECTORS))
        self.assertNotIn("password", json.dumps(page))
        self.assertIn("Camera", [h["name"] for h in page["health"]])

    # ---- detectors
    def test_a_switch_is_saved_and_audited(self):
        page = self.json("POST", "/api/settings", {"detector": "cat", "on": "on"})
        self.assertTrue(page["detectors"]["cat"]["on"])
        self.json("POST", "/api/settings", {"detector": "cat", "sens": "high"})
        self.assertTrue(self.app.settings.enabled("cat"))
        self.assertEqual(self.store.load_setting("detectors")["cat"],
                         {"on": True, "sens": "high", "notify": {"mail": False, "slack": False}})
        actions = [r["detail"] for r in self.store.rows("SELECT detail FROM audit WHERE action = 'setting'")]
        self.assertEqual(len(actions), 2)

    def test_detectors_are_locked_while_detection_is_off(self):
        self.app.control.set_paused(True)
        for body in ({"detector": "cat", "on": "on"}, {"detector": "person", "on": "off"}, {"detector": "bird", "sens": "high"}):
            response, data = self.call("POST", "/api/settings", body, self.boss)
            self.assertEqual(response.status, 409, body)
        self.assertFalse(self.app.settings.enabled("cat"))
        self.assertEqual(self.store.rows("SELECT 1 FROM audit WHERE action = 'setting'"), [])
        self.assertEqual(len(self.store.rows("SELECT 1 FROM audit WHERE action = 'setting_refused'")), 3)
        self.app.control.set_paused(False)
        self.json("POST", "/api/settings", {"detector": "cat", "on": "on"})
        self.assertTrue(self.app.settings.enabled("cat"))

    def test_bad_switches_are_refused(self):
        for body in ({"detector": "wolf", "on": "on"}, {"detector": "cat"}, {"detector": "cat", "on": "maybe"},
                     {"detector": "cat", "sens": "extreme"}):
            response, _ = self.call("POST", "/api/settings", body, self.boss)
            self.assertIn(response.status, (400,), body)
        self.assertFalse(self.app.settings.enabled("cat"))

    # ---- the record button
    def test_record_button_checks_the_time(self):
        for bad in ("0", "10", "25", "195", "x", ""):
            self.assertEqual(self.call("POST", "/api/record", {"seconds": bad}, self.boss)[0].status, 400, bad)
        self.assertEqual(self.asked, [])
        status = self.json("POST", "/api/record", {"seconds": "45"})
        self.assertEqual(self.asked, [45])
        self.assertEqual(status["record"]["state"], "starting")
        answer = self.json("POST", "/api/record", {"seconds": "45"}, status=409)
        self.assertIn("already", answer["error"])

    def test_record_button_without_video(self):
        self.app.can_record = False
        answer = self.json("POST", "/api/record", {"seconds": "30"}, status=503)
        self.assertIn("cannot record", answer["error"])
        self.assertFalse(self.json("GET", "/api/status")["record"]["available"])

    def test_status_carries_the_record_state(self):
        self.app.manual = {"state": "recording", "remaining": 12.0}
        record = self.json("GET", "/api/status", cookie=self.guest)["record"]
        self.assertEqual((record["state"], record["remaining"], record["seconds"]), ("recording", 12.0, 30))

    # ---- users
    def test_add_a_user(self):
        for body, why in (({"name": "a b", "password": "longenough", "role": "viewer"}, "name"),
                          ({"name": "ok", "password": "short", "role": "viewer"}, "password"),
                          ({"name": "ok", "password": "longenough", "role": "root"}, "role"),
                          ({"name": "BOSS", "password": "longenough", "role": "viewer"}, "exists")):
            response, data = self.call("POST", "/api/users/add", body, self.boss)
            self.assertEqual(response.status, 400, why)
            self.assertIn("error", json.loads(data))
        page = self.json("POST", "/api/users/add", {"name": "anna", "password": "pässword-ü-1", "role": "viewer"})
        self.assertIn("anna", [u["name"] for u in page["users"]])
        self.assertIsNotNone(self.store.check_password("anna", "pässword-ü-1"))   # UTF-8 survives
        self.assertNotIn("pässword", json.dumps(page))

    def test_change_a_password(self):
        self.json("POST", "/api/users/password", {"name": "guest", "password": "brand-new-pw"})
        self.assertIsNone(self.store.check_password("guest", "guest-password"))
        self.assertIsNotNone(self.store.check_password("guest", "brand-new-pw"))
        self.assertEqual(self.call("GET", "/api/status", cookie=self.guest)[0].status, 401)  # its sessions ended
        self.assertEqual(self.call("GET", "/api/status", cookie=self.boss)[0].status, 200)
        page = self.json("POST", "/api/users/password", {"name": "boss", "password": "another-pw-1"}, cookie=self.boss)
        self.assertTrue(page["result"]["relogin"])
        self.json("POST", "/api/users/password", {"name": "nobody", "password": "another-pw-1"}, cookie=self.login("boss", "another-pw-1"), status=400)

    def test_remove_a_user(self):
        self.store.add_user("second", "second-password", "admin")                  # so "the last admin" is not the reason
        self.assertIn("you are using", self.json("POST", "/api/users/remove", {"name": "boss"}, status=400)["error"])
        self.assertEqual(self.json("POST", "/api/users/remove", {"name": "guest"})["result"], {"removed": "guest"})
        self.assertEqual(self.call("GET", "/api/status", cookie=self.guest)[0].status, 401)
        self.json("POST", "/api/users/remove", {"name": "guest"}, status=400)      # already gone

    def test_the_last_admin_stays(self):
        with self.assertRaises(ValueError):
            self.app.change_user("remove", {"name": ["boss"]}, "someone-else")
        self.assertEqual(self.store.admins(), 1)

    # ---- validation
    def test_validation_tests(self):
        with mock.patch.object(homesec, "send_message") as send, mock.patch.object(homesec, "post_slack") as slack:
            self.assertTrue(self.json("POST", "/api/validate/mail")["ok"])
            send.assert_called_once()
            self.json("POST", "/api/validate/slack", status=400)           # no webhook set
            self.app.cfg = homesec.replace(self.cfg, slack_webhook="https://hooks.slack.com/services/T/B/X")
            self.assertTrue(self.json("POST", "/api/validate/slack")["ok"])
            slack.assert_called_once()
            send.side_effect = OSError("connection refused")
            result = self.json("POST", "/api/validate/mail")
            self.assertEqual((result["ok"], result["detail"]), (False, "connection refused"))
        self.json("POST", "/api/validate/nonsense", status=400)

    def test_detector_check_runs_on_the_loop_thread(self):
        self.json("POST", "/api/validate/detectors", status=400)               # no object model
        ran = []
        self.app.frame_checker = lambda: ran.append(threading.current_thread().name) or {"ok": True, "objects": []}
        stop = threading.Event()
        loop = threading.Thread(target=lambda: [self.app.run_jobs() or stop.wait(0.01) for _ in iter(stop.is_set, True)], name="loop", daemon=True)
        loop.start()
        self.addCleanup(stop.set)
        self.assertTrue(self.json("POST", "/api/validate/detectors")["ok"])
        self.assertEqual(ran, ["loop"])


class FrameCheckTests(unittest.TestCase):
    """The real model, if it is on this machine (deploy.sh downloads it): a blank picture has nothing in it."""

    def test_blank_picture(self):
        model = homesec.default_model_file()
        for candidate in (model, Path("/tmp/work/yolox_tiny.onnx")):
            if candidate.is_file():
                model = candidate
                break
        else:
            self.skipTest("no model file")
        check = homesec.ObjectCheck(model, ("person",), 0.5, ("bird",), 0.3)
        image = np.full((480, 640, 3), 120, np.uint8)
        self.assertIsNone(check.find(image))
        names = [n for n, score, box in check.scan(image, ("person", "bird", "dog", "cat"))]
        self.assertEqual(names, ["person", "bird", "dog", "cat"])
        check.set_targets({"dog": 0.5}, {})
        self.assertEqual(check.objects, ("dog",))
        self.assertIsNone(check.find(image))


if __name__ == "__main__":
    unittest.main()
