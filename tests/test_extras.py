"""Tests for: who is told (mail / Slack per detector), Home Assistant, the watchdog, ignore areas, backups.
Run: python3 -m unittest discover -s tests"""
import http.client
import http.server
import json
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import numpy as np

import test_detection as td  # the fakes and the synthetic room live there

h = td.h
WALK = [td.ROOM] * 5 + [td.person_at(10 + i * 7) for i in range(12)]


def make_cfg(tmp, **extra):
    return h.Config.from_settings({**td.BASE, "IMAGE_DIR": str(tmp), "STATIC_DIR": str(tmp), "WARMUP": "0",
                                   "CLIP_WIDTH": "0", "OBJECT_CHECK": "on", **extra})


class Dir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


# ----------------------------------------------------------------------------- who is told
class NotifyRoutingTests(Dir):
    def run_walk(self, prepare=None, ha=None, **cfg_extra):
        cfg = make_cfg(self.dir, **cfg_extra)
        settings = h.Settings(cfg)
        if prepare:
            prepare(settings)
        clock, stamps = [0.0], iter(datetime(2026, 11, 8, 3, 0, s) for s in range(60))
        mailer, slack = td.FakeQueue(), td.FakeQueue()
        found = h.Found("person", 0.87, (0.1, 0.2, 0.3, 0.9))
        w = h.Watcher(cfg, td.FakeCamera(WALK), mailer, clock=lambda: clock[0], now=lambda: next(stamps),
                      slack=slack, check=td.FakeCheck([found]), settings=settings, ha=ha)
        for _ in WALK:
            clock[0] += 1.0
            w.step()
        return mailer, slack

    def test_by_default_mail_and_slack_are_told(self):
        mailer, slack = self.run_walk()
        self.assertEqual((len(mailer.items), len(slack.items)), (1, 1))

    def test_mail_can_be_switched_off_for_a_detector(self):
        mailer, slack = self.run_walk(lambda s: s.set("person", notify={"mail": False}))
        self.assertEqual((len(mailer.items), len(slack.items)), (0, 1))

    def test_slack_can_be_switched_off_for_a_detector(self):
        mailer, slack = self.run_walk(lambda s: s.set("person", notify={"slack": False}))
        self.assertEqual((len(mailer.items), len(slack.items)), (1, 0))

    def test_nobody_told_but_the_alert_is_still_kept(self):
        ha = td.FakeQueue()
        mailer, slack = self.run_walk(lambda s: s.set("person", notify={"mail": False, "slack": False}), ha=ha)
        self.assertEqual((len(mailer.items), len(slack.items)), (0, 0))
        self.assertEqual(len(list(self.dir.glob("*.jpg"))), 1)     # the picture, for the console
        self.assertEqual([i["event"] for i in ha.items], ["alert"])  # Home Assistant has its own switch

    def test_the_clip_is_kept_without_mail(self):
        self.run_walk(lambda s: s.set("person", notify={"mail": False}), CLIP_WIDTH="160")
        deadline = time.time() + 5
        while time.time() < deadline and not list(self.dir.glob("*.gif")):
            time.sleep(0.05)
        self.assertEqual(len(list(self.dir.glob("*.gif"))), 1)

    def test_the_master_mail_switch_stops_every_alert_mail(self):
        mailer, slack = self.run_walk(lambda s: s.set_mail(False))
        self.assertEqual((len(mailer.items), len(slack.items)), (0, 1))     # Slack goes on
        self.assertEqual(len(list(self.dir.glob("*.jpg"))), 1)              # and the alert is kept

    def test_the_master_mail_switch_is_kept(self):
        cfg = make_cfg(self.dir)
        store = h.Store(self.dir / "t.db")
        self.assertTrue(h.Settings(cfg, store).mail_on)
        h.Settings(cfg, store).set_mail(False, "jan")
        self.assertFalse(h.Settings(cfg, store).mail_on)
        h.Settings(cfg, store).set_mail(True)
        self.assertTrue(h.Settings(cfg, store).mail_on)
        store.close()

    def test_a_visitor_with_someone_to_tell_becomes_an_alert(self):
        s = h.Settings(make_cfg(self.dir, RECORD_OBJECTS="bird,dog"))
        self.assertEqual((s.action("dog"), s.notify("dog")), ("record", (False, False)))
        s.set("dog", notify={"slack": True})
        self.assertEqual((s.action("dog"), s.notify("dog")), ("alert", (False, True)))
        s.set("dog", notify={"slack": False})
        self.assertEqual(s.action("dog"), "record")
        self.assertEqual(s.action("person"), "alert")  # these two stay alerts, whoever is told
        s.set("person", notify={"mail": False, "slack": False})
        self.assertEqual(s.action("person"), "alert")

    def test_the_choice_survives_a_restart(self):
        cfg = make_cfg(self.dir)
        store = h.Store(self.dir / "t.db")
        h.Settings(cfg, store).set("person", notify={"mail": False}, by="jan")
        again = h.Settings(cfg, store)
        self.assertEqual(again.notify("person"), (False, True))
        self.assertEqual(again.notify("motion"), (True, True))
        store.close()


# ----------------------------------------------------------------------------- Home Assistant
class Hook(http.server.BaseHTTPRequestHandler):
    got, status = [], 200

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Hook.got.append((self.path, json.loads(body)))
        self.send_response(Hook.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


class HomeAssistantTests(Dir):
    def start_hook(self):
        Hook.got, Hook.status = [], 200
        server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/api/webhook/secret-id"

    def test_the_event_arrives_as_json(self):
        url = self.start_hook()
        cfg = make_cfg(self.dir, HA_WEBHOOK_URL=url)
        h.post_ha(cfg, h.ha_payload(cfg, "alert", "person", confidence=0.9))
        path, body = Hook.got[0]
        self.assertEqual(path, "/api/webhook/secret-id")
        self.assertEqual((body["event"], body["label"], body["confidence"]), ("alert", "person", 0.9))
        self.assertIn("time", body)

    def test_a_refusal_is_an_error_without_the_secret(self):
        url = self.start_hook()
        Hook.status = 404
        cfg = make_cfg(self.dir, HA_WEBHOOK_URL=url)
        with self.assertRaises(OSError) as ctx:
            h.post_ha(cfg, {"event": "x"})
        self.assertNotIn("secret-id", str(ctx.exception))

    def test_the_worker_posts_and_retries_are_logged_not_fatal(self):
        url = self.start_hook()
        cfg = make_cfg(self.dir, HA_WEBHOOK_URL=url)
        worker = h.HomeAssistantNotifier(cfg)
        self.assertTrue(worker.deliver({"event": "visit", "label": "bird"}))
        self.assertEqual(Hook.got[0][1]["label"], "bird")

    def test_picture_link(self):
        cfg = make_cfg(self.dir, HA_WEBHOOK_URL="http://ha/api/webhook/x", WEB_PORT="8080", WEB_URL="https://cam.local:8080")
        p = h.ha_payload(cfg, "alert", "person", picture="2026-11-08_030000.jpg")
        self.assertEqual(p["picture_url"], "https://cam.local:8080/pictures/2026-11-08_030000.jpg")
        self.assertNotIn("picture_url", h.ha_payload(cfg, "detection", "paused"))

    def test_the_url_must_be_http(self):
        with self.assertRaises(h.ConfigError):
            make_cfg(self.dir, HA_WEBHOOK_URL="homeassistant.local/api/webhook/x")
        self.assertEqual(make_cfg(self.dir).ha_webhook, "")

    def test_the_watcher_tells_alerts_and_pausing(self):
        ha = td.FakeQueue()
        cfg = make_cfg(self.dir)
        control = mock.Mock(paused=False)
        clock, stamps = [0.0], iter(datetime(2026, 11, 8, 3, 0, s) for s in range(60))
        found = h.Found("person", 0.87, (0.1, 0.2, 0.3, 0.9))
        w = h.Watcher(cfg, td.FakeCamera(WALK), td.FakeQueue(), control=control, clock=lambda: clock[0],
                      now=lambda: next(stamps), check=td.FakeCheck([found]), ha=ha)
        for i in range(len(WALK) - 1):
            clock[0] += 1.0
            control.paused = i == 3   # paused for one round, then on again
            w.step()
        kinds = [(e["event"], e["label"]) for e in ha.items]
        self.assertEqual(kinds[:2], [("detection", "paused"), ("detection", "resumed")])
        self.assertIn(("alert", "person"), kinds)
        alert = [e for e in ha.items if e["event"] == "alert"][0]
        self.assertEqual(alert["confidence"], 0.87)
        self.assertTrue(alert["picture"].endswith(".jpg"))


# ----------------------------------------------------------------------------- the watchdog
class WatchdogTests(Dir):
    def make(self, **cfg_extra):
        self.cfg = make_cfg(self.dir, **cfg_extra)
        self.said, self.events = [], []
        self.now, self.beat, self.free = [1000.0], [1000.0], [50.0]
        self.dog = h.Watchdog(self.cfg, self.said.append, lambda: self.beat[0], lambda: self.free[0],
                              event=lambda kind, label, **x: self.events.append((kind, label)), clock=lambda: self.now[0])
        return self.dog

    def test_quiet_when_everything_is_fine(self):
        dog = self.make()
        self.now[0] += 30
        self.beat[0] = self.now[0]
        self.assertEqual(dog.check(), [])
        self.assertEqual(self.said, [])

    def test_a_stalled_loop_is_said_once_and_the_recovery_once(self):
        dog = self.make(STALL_SECONDS="60")
        self.now[0] += 59
        self.assertEqual(dog.check(), [])
        self.now[0] += 2                        # 61 s without a beat
        self.assertEqual(dog.check(), ["stalled"])
        self.now[0] += 30
        self.assertEqual(dog.check(), [])       # not again
        self.beat[0] = self.now[0]
        self.assertEqual(dog.check(), ["recovered"])
        self.assertEqual(dog.check(), [])
        self.assertEqual(len(self.said), 2)
        self.assertIn("not moved", self.said[0])
        self.assertEqual([e[1] for e in self.events], ["stalled", "recovered"])

    def test_a_low_disk_reminds_every_six_hours_and_says_when_fine(self):
        dog = self.make(DISK_LOW_GB="2")
        self.free[0] = 1.5
        self.assertEqual(dog.check(), ["disk_low"])
        self.beat[0] = self.now[0] = self.now[0] + 3600
        self.assertEqual(dog.check(), [])
        self.beat[0] = self.now[0] = self.now[0] + 6 * 3600
        self.assertEqual(dog.check(), ["disk_low"])
        self.free[0] = 9.0
        self.assertEqual(dog.check(), ["disk_ok"])
        self.assertEqual(dog.check(), [])
        self.assertIn("1.5 GB", self.said[0])

    def test_start_says_whether_the_last_stop_was_clean(self):
        dog = self.make()
        dog.started(True)
        dog.started(False)
        self.assertIn("started on", self.said[0])
        self.assertIn("not stopped cleanly", self.said[1])
        self.assertEqual([e[1] for e in self.events], ["started", "restarted"])

    def test_a_failing_message_does_not_stop_the_watchdog(self):
        dog = self.make()
        dog._notify = mock.Mock(side_effect=OSError("slack is down"))
        self.free[0] = 0.5
        self.assertEqual(dog.check(), ["disk_low"])  # no exception; the state still moved on
        self.assertEqual(dog.check(), [])

    def test_the_thread_runs_until_stopped(self):
        dog = self.make(STALL_SECONDS="10")
        stop = threading.Event()
        self.now[0] += 100                       # stalled from the start
        t = threading.Thread(target=dog.run, args=(stop, 0.01), daemon=True)
        t.start()
        deadline = time.time() + 3
        while time.time() < deadline and not self.said:
            time.sleep(0.01)
        stop.set()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(self.said), 1)

    def test_the_notifier_prefers_slack_and_falls_back_to_mail(self):
        slack, mail = mock.Mock(), mock.Mock()
        h.make_notifier(make_cfg(self.dir, SLACK_WEBHOOK_URL="https://hooks.slack.com/services/T/B/X"), slack, mail)(":warning: *homeSec* is `ok`")
        self.assertEqual((slack.call_count, mail.call_count), (1, 0))
        h.make_notifier(make_cfg(self.dir), slack, mail)(":warning: *homeSec* is `ok`")
        self.assertEqual(mail.call_count, 1)
        message = mail.call_args[0][1]
        self.assertEqual(message["Subject"], "homeSec: homeSec is ok")   # no Slack markup in a mail
        self.assertNotIn("*", message.get_content())

    def test_settings(self):
        cfg = make_cfg(self.dir)
        self.assertEqual((cfg.watchdog, cfg.stall_seconds, cfg.disk_low_gb, cfg.backup_keep), (True, 60.0, 2.0, 7))
        self.assertFalse(make_cfg(self.dir, WATCHDOG="no").watchdog)
        with self.assertRaises(h.ConfigError):
            make_cfg(self.dir, STALL_SECONDS="2")


# ----------------------------------------------------------------------------- backups
class BackupTests(Dir):
    def test_a_consistent_private_copy(self):
        store = h.Store(self.dir / "t.db")
        store.add_user("jan", "password-1", "admin")
        copy = store.backup(self.dir / "b", 7, datetime(2026, 12, 1, 3, 0))
        self.assertEqual(copy.name, "homesec-2026-12-01.db")
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)   # it holds password hashes
        db = sqlite3.connect(str(copy))
        self.assertEqual(db.execute("SELECT name FROM users").fetchall(), [("jan",)])
        db.close()
        self.assertEqual(list((self.dir / "b").glob("*.tmp")), [])
        store.close()

    def test_only_the_newest_copies_are_kept(self):
        store = h.Store(self.dir / "t.db")
        for day in range(1, 6):
            store.backup(self.dir / "b", 3, datetime(2026, 12, day, 3, 0))
        self.assertEqual([p.name for p in sorted((self.dir / "b").glob("*.db"))],
                         ["homesec-2026-12-03.db", "homesec-2026-12-04.db", "homesec-2026-12-05.db"])
        self.assertIsNone(store.backup(self.dir / "b", 0))
        store.close()

    def test_once_a_day_after_three_in_the_morning(self):
        cfg = make_cfg(self.dir, BACKUP_KEEP="2")
        app = h.App(cfg, h.Control(self.dir / ".paused"), "cam", store=h.Store(self.dir / "t.db"))
        self.addCleanup(app.store.close)
        self.assertIsNone(app.nightly_backup(datetime(2026, 12, 1, 2, 59)))
        app._backup_look = float("-inf")
        first = app.nightly_backup(datetime(2026, 12, 1, 3, 1))
        self.assertEqual(first, cfg.backup_dir / "homesec-2026-12-01.db")
        app._backup_look = float("-inf")
        self.assertIsNone(app.nightly_backup(datetime(2026, 12, 1, 23, 0)))   # done today
        app._backup_look = float("-inf")
        self.assertIsNotNone(app.nightly_backup(datetime(2026, 12, 2, 3, 0)))
        self.assertIsNone(app.nightly_backup(datetime(2026, 12, 3, 3, 0)))    # looked a moment ago: not again

    def test_backups_can_be_switched_off_and_the_command_works(self):
        cfg = make_cfg(self.dir, BACKUP_KEEP="0")
        app = h.App(cfg, h.Control(self.dir / ".paused"), "cam", store=h.Store(self.dir / "t.db"))
        self.addCleanup(app.store.close)
        self.assertIsNone(app.nightly_backup(datetime(2026, 12, 1, 4, 0)))
        app.store.close()
        with mock.patch("builtins.print") as shown:
            self.assertEqual(h.cmd_backup(cfg), 0)
        self.assertTrue(any((cfg.backup_dir).glob("homesec-*.db")))
        self.assertIn("database copied", shown.call_args[0][0])
        app.store = h.Store(self.dir / "t.db")  # so the cleanup has something to close


# ----------------------------------------------------------------------------- ignore areas
class MaskTests(Dir):
    def test_an_area_is_ignored_and_can_be_changed_while_running(self):
        d = h.MotionDetector()
        for _ in range(10):
            d.update(td.shot(td.ROOM))
        walk = [td.person_at(10 + i * 7) for i in range(12)]
        self.assertGreater(sum(d.update(td.shot(f)).moving for f in walk), 0)
        d.set_mask([(0.0, 0.0, 0.6, 1.0)])             # the person walks in the left part: ignored
        for _ in range(10):
            d.update(td.shot(td.ROOM))
        self.assertEqual(sum(d.update(td.shot(f)).moving for f in walk), 0)
        d.set_mask([])
        for _ in range(10):
            d.update(td.shot(td.ROOM))
        self.assertGreater(sum(d.update(td.shot(f)).moving for f in walk), 0)

    def test_settings_keep_the_areas_and_the_env_file_is_the_start(self):
        cfg = make_cfg(self.dir, MASK="70,0,100,40")
        store = h.Store(self.dir / "t.db")
        s = h.Settings(cfg, store)
        self.assertEqual(s.mask(), ((0.7, 0.0, 1.0, 0.4),))
        s.set_mask([(0.1, 0.2, 0.3, 0.4)], "jan")
        self.assertEqual(h.Settings(cfg, store).mask(), ((0.1, 0.2, 0.3, 0.4),))
        s.set_mask([])                                    # "nothing ignored" wins over the env file
        self.assertEqual(h.Settings(cfg, store).mask(), ())
        store.close()

    def test_bad_areas_are_refused(self):
        s = h.Settings(make_cfg(self.dir))
        for bad in ([(0.5, 0.5, 0.4, 0.9)], [(0, 0, 1.2, 1)], [("a", 0, 1, 1)], [(0, 0, 1)], [(0, 0, 0.1, 0.1)] * 17):
            with self.assertRaises(ValueError):
                s.set_mask(bad)
        self.assertEqual(s.mask(), ())

    def test_the_watcher_takes_the_areas_over(self):
        cfg = make_cfg(self.dir)
        s = h.Settings(cfg)
        w = h.Watcher(cfg, td.FakeCamera([td.ROOM] * 3), td.FakeQueue(), settings=s)
        self.assertEqual(w.detector.mask, ())
        s.set_mask([(0.0, 0.0, 0.5, 0.5)])
        w.step()
        self.assertEqual(w.detector.mask, ((0.0, 0.0, 0.5, 0.5),))


# ----------------------------------------------------------------------------- the web side
class WebCase(Dir):
    def setUp(self):
        super().setUp()
        self.cfg = make_cfg(self.dir, LOGIN="yes", TLS="off", WEB_HOST="127.0.0.1")
        self.store = h.Store(self.dir / "t.db")
        self.store.add_user("boss", "boss-password", "admin")
        self.store.add_user("guest", "guest-password", "viewer")
        self.app = h.App(self.cfg, h.Control(self.dir / ".paused"), "cam", store=self.store, names_ttl=0)
        self.app.run_job = lambda job, timeout=25: job()   # no detection loop here: run it right away
        self.start()

    def start(self):
        self.server = h.WebServer(("127.0.0.1", 0), h.make_handler(self.app))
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


class MaskWebTests(WebCase):
    def test_areas_are_saved_and_shown(self):
        page = self.json("POST", "/api/mask", {"areas": "70,0,100,40; 0,20,15.5,100"})
        self.assertEqual(page["mask"], [[70.0, 0.0, 100.0, 40.0], [0.0, 20.0, 15.5, 100.0]])
        self.assertEqual(self.app.settings.mask()[1], (0.0, 0.2, 0.155, 1.0))
        self.assertEqual(self.store.load_setting("mask")[0], [0.7, 0.0, 1.0, 0.4])
        self.assertEqual(self.json("POST", "/api/mask", {"areas": ""})["mask"], [])
        self.assertEqual(len(self.store.rows("SELECT 1 FROM audit WHERE action = 'setting'")), 2)

    def test_bad_input_is_refused(self):
        for bad in ("50,50,40,60", "0,0,120,10", "x", "1,2,3"):
            response, _ = self.call("POST", "/api/mask", {"areas": bad}, self.boss)
            self.assertEqual(response.status, 400, bad)
        self.assertEqual(self.app.settings.mask(), ())

    def test_viewers_cannot_and_nothing_changes_while_detection_is_off(self):
        self.assertEqual(self.call("POST", "/api/mask", {"areas": "0,0,10,10"}, self.guest)[0].status, 403)
        self.assertEqual(self.call("GET", "/snapshot.jpg", cookie=self.guest)[0].status, 403)
        self.app.control.set_paused(True)
        self.assertEqual(self.call("POST", "/api/mask", {"areas": "0,0,10,10"}, self.boss)[0].status, 409)
        self.assertEqual(self.app.settings.mask(), ())
        self.app.control.set_paused(False)
        self.json("POST", "/api/mask", {"areas": "0,0,10,10"})

    def test_the_picture_for_the_editor(self):
        self.assertEqual(self.call("GET", "/snapshot.jpg", cookie=self.boss)[0].status, 503)   # no camera yet
        self.app.snapshot = lambda: b"\xff\xd8jpeg\xff\xd9"
        response, data = self.call("GET", "/snapshot.jpg", cookie=self.boss)
        self.assertEqual((response.status, response.getheader("Content-Type"), data), (200, "image/jpeg", b"\xff\xd8jpeg\xff\xd9"))
        self.app.snapshot = mock.Mock(side_effect=OSError("camera busy"))
        self.assertEqual(self.call("GET", "/snapshot.jpg", cookie=self.boss)[0].status, 503)
        self.assertEqual(self.call("GET", "/snapshot.jpg", cookie="")[0].status, 401)


class NotifyWebTests(WebCase):
    def test_the_choice_is_saved_audited_and_shown(self):
        page = self.json("POST", "/api/settings", {"detector": "person", "mail": "off"})
        self.assertEqual(page["detectors"]["person"]["notify"], {"mail": False, "slack": True})
        self.assertEqual(self.app.settings.notify("person"), (False, True))
        page = self.json("POST", "/api/settings", {"detector": "dog", "slack": "on", "mail": "on"})
        self.assertEqual((page["detectors"]["dog"]["action"], page["detectors"]["dog"]["notify"]), ("alert", {"mail": True, "slack": True}))
        details = [r["detail"] for r in self.store.rows("SELECT detail FROM audit WHERE action = 'setting' ORDER BY id")]
        self.assertEqual(details[0], "person mail off")

    def test_bad_values_and_the_lock(self):
        response, _ = self.call("POST", "/api/settings", {"detector": "person", "mail": "maybe"}, self.boss)
        self.assertEqual(response.status, 400)
        self.assertEqual(self.app.settings.notify("person"), (True, True))
        self.app.control.set_paused(True)
        response, _ = self.call("POST", "/api/settings", {"detector": "person", "mail": "off"}, self.boss)
        self.assertEqual(response.status, 409)
        self.assertEqual(self.app.settings.notify("person"), (True, True))

    def test_the_page_says_which_channels_exist(self):
        self.assertEqual(self.json("GET", "/api/settings")["channels"], {"mail": True, "slack": False, "ha": False})


class MailSwitchWebTests(WebCase):
    def test_switch_audit_and_status(self):
        self.assertTrue(self.json("GET", "/api/settings")["mail"])
        page = self.json("POST", "/api/mail", {"state": "off"})
        self.assertFalse(page["mail"])
        self.assertFalse(self.app.settings.mail_on)
        self.assertIs(self.store.load_setting("mail"), False)
        self.assertFalse(self.json("GET", "/api/status")["mail"])           # the Live tab says "Mail off"
        self.assertEqual(self.store.rows("SELECT detail FROM audit WHERE action = 'setting'")[0]["detail"], "mail off")
        self.assertTrue(self.json("POST", "/api/mail", {"state": "on"})["mail"])

    def test_bad_values_viewers_and_while_detection_is_off(self):
        for bad in ("", "maybe"):
            self.assertEqual(self.call("POST", "/api/mail", {"state": bad}, self.boss)[0].status, 400)
        self.assertEqual(self.call("POST", "/api/mail", {"state": "off"}, self.guest)[0].status, 403)
        self.assertTrue(self.app.settings.mail_on)
        self.app.control.set_paused(True)                                    # about sending, not detecting
        self.assertFalse(self.json("POST", "/api/mail", {"state": "off"})["mail"])


class HomeAssistantWebTests(WebCase):
    def setUp(self):
        Hook.got, Hook.status = [], 200
        hook = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=hook.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(hook.server_close)
        self.addCleanup(hook.shutdown)
        self.url = f"http://127.0.0.1:{hook.server_address[1]}/api/webhook/abc"
        super().setUp()

    def test_tile_and_test_button(self):
        self.app.cfg = h.replace(self.cfg, ha_webhook=self.url)
        health = {x["name"]: x for x in self.json("GET", "/api/settings")["health"]}
        self.assertTrue(health["Home Assistant"]["ok"])
        self.assertNotIn("abc", json.dumps(health))            # the webhook id is a secret
        result = self.json("POST", "/api/validate/homeassistant")
        self.assertTrue(result["ok"])
        self.assertEqual(Hook.got[0][1]["event"], "test")
        self.assertTrue(self.json("GET", "/api/settings")["channels"]["ha"])

    def test_without_a_webhook_there_is_no_tile_and_the_test_says_why(self):
        self.assertNotIn("Home Assistant", [x["name"] for x in self.json("GET", "/api/settings")["health"]])
        response, data = self.call("POST", "/api/validate/homeassistant", {}, self.boss)
        self.assertEqual(response.status, 400)
        self.assertIn("HA_WEBHOOK_URL", json.loads(data)["detail"])


class HealthTests(WebCase):
    def test_the_watchdog_tile_and_the_disk_limit(self):
        health = {x["name"]: x for x in self.json("GET", "/api/settings")["health"]}
        self.assertTrue(health["Watchdog"]["ok"])
        self.app.cfg = h.replace(self.cfg, watchdog=False)
        health = {x["name"]: x for x in self.json("GET", "/api/settings")["health"]}
        self.assertFalse(health["Watchdog"]["ok"])
        self.app.cfg = h.replace(self.cfg, disk_low_gb=10 ** 6)   # more than any disk has
        health = {x["name"]: x for x in self.json("GET", "/api/settings")["health"]}
        self.assertFalse(health["Disk"]["ok"])


if __name__ == "__main__":
    unittest.main()
