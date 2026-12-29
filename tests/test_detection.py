"""Tests for motion detection, the person check and the alert flow.

Run: python3 -m unittest discover -s tests -v
The person-check tests need python3-opencv and the model; point HOMESEC_TEST_MODEL at
yolox_tiny.onnx and HOMESEC_TEST_IMAGES at a folder with OpenCV's sample pictures
messi5.jpg, basketball2.png, fruits.jpg and home.jpg. Without them those tests are skipped.
"""
import io
import json
import logging
import os
import sys
import shutil
import ssl
import urllib.parse
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import homesec as h  # noqa: E402

MODEL = Path(os.environ.get("HOMESEC_TEST_MODEL", "models/yolox_tiny.onnx"))
IMAGES = Path(os.environ.get("HOMESEC_TEST_IMAGES", "tests/images"))
try:
    import cv2
except ImportError:
    cv2 = None
HAVE_MODEL = cv2 is not None and MODEL.is_file() and (IMAGES / "messi5.jpg").is_file()

BASE = {"MAIL_TO": "me@example.com", "SMTP_HOST": "smtp.example.com", "WEB_PORT": "0", "OBJECT_CHECK": "off",
        "LOGIN": "no", "TLS": "off"}  # the login and https have their own tests

# ------------------------------------------------------------------ synthetic room
rng = np.random.default_rng(7)
H, W = 240, 320


def smooth(a, k):
    for _ in range(k):
        a = (a + np.roll(a, 1, 0) + np.roll(a, -1, 0) + np.roll(a, 1, 1) + np.roll(a, -1, 1)) / 5
    return a


ROOM = 110 + smooth(rng.normal(0, 1, (H, W)), 3) * 18 / 0.25  # bookshelf / curtain texture
ROOM = 110 + (ROOM - 110) / (ROOM - 110).std() * 18
ROOM[:, 170:] = 150 + smooth(rng.normal(0, 1, (H, W - 170)), 6) * 2  # a plain wall
ROOM[100:110, :] = 60
YY, XX = np.mgrid[0:H, 0:W]
PERSON = 50 + smooth(rng.normal(0, 1, (90, 35)), 2) * 25


def shot(frame, noise=2.0):
    return np.clip(frame + rng.normal(0, noise, frame.shape), 0, 255).astype(np.uint8)


def spot(cx, cy, sigma):
    return np.exp(-((XX - cx) ** 2 + (YY - cy) ** 2) / (2 * sigma * sigma))


def person_at(x, base=ROOM, y=60):
    f = base.copy()
    f[y:y + 90, x:x + 35] = PERSON
    return f


def triggers(frames, noise=2.0, **kw):
    d = h.MotionDetector(**kw)
    for _ in range(10):
        d.update(shot(ROOM, noise))
    return sum(d.update(shot(f, noise)).moving for f in frames)


class MotionDetectorTest(unittest.TestCase):
    N = 40

    def test_quiet_scene(self):
        self.assertEqual(triggers([ROOM] * self.N), 0)

    def test_night_noise(self):
        self.assertEqual(triggers([ROOM] * self.N, noise=6), 0)
        self.assertEqual(triggers([ROOM * 0.3] * self.N, noise=12), 0)

    def test_flashing_light_whole_picture(self):
        self.assertEqual(triggers([ROOM * (1.4 if i % 2 else 1) for i in range(self.N)]), 0)
        self.assertEqual(triggers([ROOM + (40 if i % 2 else 0) for i in range(self.N)]), 0)

    def test_blue_light_on_the_wall(self):
        for sigma in (25, 40, 70):
            sweep = [ROOM * (1 + 0.8 * spot(20 + i * 8, 120, sigma)) for i in range(self.N)]
            flash = [ROOM * (1 + (0.9 * spot(200, 100, sigma) if i % 2 else 0)) for i in range(self.N)]
            self.assertEqual(triggers(sweep), 0, f"sweeping spot {sigma}")
            self.assertEqual(triggers(flash), 0, f"flashing spot {sigma}")
            self.assertEqual(triggers(flash, noise=6), 0, f"flashing spot {sigma}, night")

    def test_exposure_change_and_lights_out(self):
        self.assertEqual(triggers([ROOM * (0.6 if i > 5 else 1) for i in range(self.N)]), 0)
        self.assertEqual(triggers([ROOM * (0.2 if i > 3 else 1) for i in range(self.N)], noise=8), 0)

    def test_person_walking(self):
        self.assertGreater(triggers([person_at(10 + i * 7) for i in range(self.N)]), 5)
        self.assertGreater(triggers([person_at(100 + i * 2) for i in range(self.N)]), 5)  # slowly
        self.assertGreater(triggers([person_at(175 + i * 2) for i in range(self.N)]), 5)  # plain wall
        self.assertGreater(triggers([person_at(10 + i * 7) for i in range(self.N)], noise=6), 5)  # night

    def test_person_during_police_light(self):
        frames = [person_at(10 + i * 7) * (1.4 if i % 2 else 1) for i in range(self.N)]
        self.assertGreater(triggers(frames), 5)

    def test_small_things_ignored(self):
        def insect(x):
            f = ROOM.copy()
            f[50:58, x:x + 8] = 20
            return f
        self.assertEqual(triggers([insect(20 + i * 5) for i in range(self.N)]), 0)

    def test_mask(self):
        frames = [person_at(175 + i * 2) for i in range(self.N)]
        self.assertEqual(triggers(frames, mask=((0.5, 0, 1, 1),)), 0)

    def test_result_box_is_where_the_person_is(self):
        d = h.MotionDetector()
        for _ in range(10):
            d.update(shot(ROOM))
        for i in range(3):
            r = d.update(shot(person_at(200 + i * 4)))
        self.assertTrue(r.moving)
        x0, y0, x1, y1 = r.box
        self.assertTrue(0.55 < x0 < 0.7 and 0.7 < x1 < 0.85 and 0.15 < y0 < 0.35 and 0.55 < y1 < 0.7, r.box)


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = h.Config.from_settings(BASE)
        self.assertEqual((cfg.min_area, cfg.max_area, cfg.frames, cfg.mask), (1.0, 60.0, 3, ()))
        self.assertEqual((cfg.objects, cfg.object_confidence, cfg.keep_rejected), (("person",), 0.5, False))

    def test_mask_parsing(self):
        cfg = h.Config.from_settings({**BASE, "MASK": "70,0,100,40; 0,20,15,100"})
        self.assertEqual(cfg.mask, ((0.7, 0.0, 1.0, 0.4), (0.0, 0.2, 0.15, 1.0)))
        for bad in ("1,2,3", "50,0,40,10", "0,0,120,10"):
            with self.assertRaises(h.ConfigError):
                h.Config.from_settings({**BASE, "MASK": bad})

    def test_objects(self):
        cfg = h.Config.from_settings({**BASE, "OBJECTS": "Person, cat"})
        self.assertEqual(cfg.objects, ("person", "cat"))
        with self.assertRaises(h.ConfigError):
            h.Config.from_settings({**BASE, "OBJECTS": "burglar"})

    def test_areas_and_flags(self):
        with self.assertRaises(h.ConfigError):
            h.Config.from_settings({**BASE, "MIN_AREA": "50", "MAX_AREA": "40"})
        with self.assertRaises(h.ConfigError):
            h.Config.from_settings({**BASE, "KEEP_REJECTED": "maybe"})
        self.assertTrue(h.Config.from_settings({**BASE, "KEEP_REJECTED": "yes"}).keep_rejected)

    def test_old_threshold_warns(self):
        with self.assertLogs("homesec", "WARNING") as logs:
            h.Config.from_settings({**BASE, "THRESHOLD": "7"})
        self.assertIn("no longer used", logs.output[0])

    def test_object_check_on_without_model_fails(self):
        cfg = h.Config.from_settings({**BASE, "OBJECT_CHECK": "on", "OBJECT_MODEL": "/nonexistent.onnx"})
        with self.assertRaises(h.ConfigError):
            h.open_object_check(cfg)
        cfg = h.Config.from_settings({**BASE, "OBJECT_CHECK": "auto", "OBJECT_MODEL": "/nonexistent.onnx"})
        with self.assertLogs("homesec", "WARNING"):
            self.assertIsNone(h.open_object_check(cfg))


# ----------------------------------------------------------------- alert flow
class FakeCamera:
    def __init__(self, frames):
        self.frames = list(frames)
        self.color_width = 0
        self.color = None

    def read_gray(self):
        gray = shot(self.frames.pop(0))
        self.color = np.repeat(gray[::2, ::2, None], 3, axis=2) if self.color_width else None
        return gray

    def capture(self, path):
        path.write_bytes(b"\xff\xd8 fake jpeg")


class FakeQueue:
    def __init__(self):
        self.items = []

    def submit(self, item):
        self.items.append(item)


class FakeCheck:
    objects = ("person",)

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    def set_targets(self, alert, extra):
        self.targets = (alert, extra)

    def find_in_file(self, path, near=None):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def run_watcher(self, check, frames, **settings):
        settings.setdefault("CLIP_WIDTH", "0")
        cfg = h.Config.from_settings({**BASE, "OBJECT_CHECK": "on", "IMAGE_DIR": str(self.dir), "WARMUP": "0", **settings})
        clock = [0.0]
        stamps = iter(datetime(2026, 11, 8, 3, 0, s) for s in range(60))
        mailer, slack = FakeQueue(), FakeQueue()
        w = h.Watcher(cfg, FakeCamera(frames), mailer, clock=lambda: clock[0], now=lambda: next(stamps),
                      slack=slack, check=check)
        for _ in range(len(frames)):
            clock[0] += self.STEP
            w.step()
        self.watcher = w
        return mailer, slack

    STEP = 1.0

    WALK = [ROOM] * 5 + [person_at(10 + i * 7) for i in range(12)]

    def test_person_alerts_with_details(self):
        found = h.Found("person", 0.87, (0.1, 0.2, 0.3, 0.9))
        mailer, slack = self.run_watcher(FakeCheck([found]), self.WALK)
        self.assertEqual(len(mailer.items), 1)
        event = mailer.items[0]
        self.assertEqual((event.label, event.headline()), ("person", "Person detected"))
        self.assertIn("person 87% sure", event.details())
        self.assertIn("Person detected", slack.items[0])
        msg = h.build_message(h.Config.from_settings(BASE), event.path, subject=event.headline(),
                              body=h.event_body(event))
        self.assertEqual(msg["Subject"], "Person detected")

    def test_no_person_no_alert_and_picture_removed(self):
        check = FakeCheck([None] * 10)
        mailer, _ = self.run_watcher(check, self.WALK)
        self.assertEqual(mailer.items, [])
        self.assertGreaterEqual(check.calls, 1)
        self.assertEqual(list(self.dir.glob("*.jpg")), [])

    def test_rejected_pictures_kept_when_asked(self):
        self.run_watcher(FakeCheck([None] * 10), self.WALK, KEEP_REJECTED="yes")
        self.assertTrue(list((self.dir / "rejected").glob("*.jpg")))

    def test_recheck_limits_the_checks(self):
        check = FakeCheck([None] * 20)
        self.run_watcher(check, self.WALK, RECHECK="100")
        self.assertEqual(check.calls, 1)

    def test_failing_check_still_alerts(self):
        mailer, _ = self.run_watcher(FakeCheck([RuntimeError("boom")]), self.WALK)
        self.assertEqual(len(mailer.items), 1)
        self.assertEqual(mailer.items[0].headline(), "Motion detected")

    def test_without_check_every_movement_alerts(self):
        mailer, _ = self.run_watcher(None, self.WALK)
        self.assertEqual(len(mailer.items), 1)

    def test_light_show_never_reaches_the_check(self):
        frames = [ROOM * (1 + (0.9 * spot(200, 100, 40) if i % 2 else 0)) for i in range(30)]
        check = FakeCheck([])
        mailer, _ = self.run_watcher(check, frames)
        self.assertEqual((check.calls, mailer.items), (0, []))

    def test_status_reports_area_and_check(self):
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir)})
        app = h.App(cfg, h.Control(self.dir / ".paused"), "fake", objects=("person",))
        status = app.status()
        self.assertEqual(status["threshold"], 1.0)
        self.assertEqual(status["check"], {"enabled": True, "objects": ["person"]})


class ClipTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_recorder_keeps_before_and_after(self):
        rec = h.ClipRecorder(before=3, after=2, fps=2)
        done = []
        t = 0.0
        while t < 12:
            if rec.due(t):
                rec.add(t, t)
            if abs(t - 6.0) < 1e-9:
                rec.start(t, done.append)
            t = round(t + 0.2, 1)  # 5 fps detection loop
        self.assertEqual(len(done), 1)
        times = done[0]
        stamps = [x for x, _ in times]
        self.assertTrue(2.9 <= 6 - stamps[0] <= 3.1 and 1.9 <= stamps[-1] - 6 <= 2.5, stamps)
        gaps = np.diff(stamps)
        self.assertTrue(np.all(gaps > 0.35) and np.all(gaps < 0.65), gaps)

    def test_flush_hands_over_unfinished_clips(self):
        rec = h.ClipRecorder(before=3, after=10, fps=2)
        done = []
        rec.add(0.0, "a")
        rec.start(0.0, done.append)
        rec.flush()
        self.assertEqual(done, [((0.0, "a"),)])

    def test_alert_mail_gets_the_clip_slack_comes_first(self):
        found = h.Found("person", 0.9, (0.1, 0.2, 0.3, 0.9))
        wt = WatcherTest()
        wt.dir = self.dir
        wt.STEP = 0.2
        frames = [ROOM] * 20 + [person_at(10 + i * 3) for i in range(30)]
        mailer, slack = wt.run_watcher(FakeCheck([found]), frames, CLIP_WIDTH="160", WEB_PORT="8080")
        self.assertEqual(len(slack.items), 1)
        self.assertIn("View clip", slack.items[0])
        self.assertEqual(len(mailer.items), 1)
        event = mailer.items[0]
        offsets = [t - event.clip_t for t, _ in event.clip]
        self.assertLess(offsets[0], -2.5)
        self.assertGreater(offsets[-1], 1.5)

    def test_gif_and_mail(self):
        rgb = [np.full((90, 160, 3), v, np.uint8) for v in (40, 80, 120, 160)]
        event = h.Event(self.dir / "2026-11-08_030000.jpg", 4.2, "person", 0.9, datetime(2026, 11, 8, 3, 0, 0),
                        clip=tuple(zip((9.0, 9.5, 10.0, 10.5), rgb)), clip_t=10.0, clip_fps=2)
        event.path.write_bytes(b"\xff\xd8 jpeg")
        sent = []
        mailer = h.Mailer(h.Config.from_settings(BASE), sender=lambda cfg, msg: sent.append(msg))
        mailer.deliver(event)
        gif = event.path.with_suffix(".gif")
        from PIL import Image
        with Image.open(gif) as im:
            self.assertEqual(im.n_frames, 4)
            im.seek(0)
            first = im.convert("RGB").getpixel((159, 89))
            im.seek(3)
            last = im.convert("RGB").getpixel((159, 89))
        self.assertLess(first[0], 100)          # before the alert: no border
        self.assertGreater(last[0], 180)        # from the alert on: red border
        self.assertLess(last[1], 100)
        names = [part.get_filename() for part in sent[0].iter_attachments()]
        self.assertEqual(names, ["2026-11-08_030000.jpg", "2026-11-08_030000.gif"])
        self.assertIn("1 s before to 0 s after", sent[0].get_body().get_content())

    def test_web_serves_clip(self):
        (self.dir / "2026-11-08_030000.jpg").write_bytes(b"\xff\xd8")
        (self.dir / "2026-11-08_030000.gif").write_bytes(b"GIF89a")
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "WEB_PORT": "18093", "WEB_HOST": "127.0.0.1"})
        app = h.App(cfg, h.Control(self.dir / ".paused"))
        self.assertEqual(app.events()[0]["clip"], "/pictures/2026-11-08_030000.gif")
        server = h.start_web(app)
        try:
            with urllib.request.urlopen("http://127.0.0.1:18093/pictures/2026-11-08_030000.gif") as r:
                self.assertEqual((r.status, r.headers["Content-Type"]), (200, "image/gif"))
        finally:
            server.shutdown()
            server.server_close()


class AlertNotesTest(unittest.TestCase):
    """The slider shows what an alert saw: notes next to the picture, read by /api/events."""

    def test_alert_notes_and_events(self):
        d = Path(tempfile.mkdtemp())
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(d), "WARMUP": "0", "CLIP_WIDTH": "0"})
        camera = FakeCamera([ROOM] * 10 + [person_at(10 + i * 7) for i in range(20)] + [ROOM] * 120)
        camera.video = FakeVideo()
        clock = [0.0]
        w = h.Watcher(cfg, camera, FakeQueue(), clock=lambda: clock[0],
                      now=lambda: datetime(2026, 11, 11, 2, 0, 0), check=FakeCheck([h.Found("person", 0.93, (0, 0, 1, 1))]))
        for _ in range(150):
            clock[0] += 0.2
            w.step()
        notes = json.loads((d / "2026-11-11_020000.json").read_text())
        self.assertEqual((notes["label"], notes["confidence"]), ("person", 0.93))
        self.assertGreater(notes["seconds"], 5)                  # added when the video was finished
        app = h.App(cfg, h.Control(d / ".paused"))
        event = app.events()[0]
        self.assertEqual((event["label"], event["confidence"], event["video"]),
                         ("person", 0.93, "/pictures/2026-11-11_020000.mp4"))
        self.assertTrue(app.delete_event("2026-11-11_020000.jpg"))
        self.assertEqual(sorted(p.name for p in d.iterdir() if p.is_file() and not p.name.startswith("homesec.db")), [])


class FilesAndStatsTest(unittest.TestCase):
    """The Files and Stats tabs: the catalog of all events, delete per event, stats, clean-up."""
    PORT = 18099

    def setUp(self):
        self.dir = d = Path(tempfile.mkdtemp())
        (d / "visits").mkdir()
        (d / "rejected").mkdir()
        now = datetime.now()
        self.today = f"{now:%Y-%m-%d}"
        old = now - h.timedelta(days=5)
        self.t1, self.t2 = f"{now:%Y-%m-%d}_010203", f"{old:%Y-%m-%d}_220311"
        for stem, label in ((self.t1, "person"), (self.t2, "person")):
            (d / f"{stem}.jpg").write_bytes(b"j" * 700)
            (d / f"{stem}.gif").write_bytes(b"g" * 1400)
            (d / f"{stem}.mp4").write_bytes(b"m" * 19000)
            (d / f"{stem}.json").write_text(json.dumps({"label": label, "confidence": 0.9, "seconds": 18}))
        self.v = f"{now:%Y-%m-%d}_075812"
        (d / "visits" / f"{self.v}.mp4").write_bytes(b"m" * 14000)
        (d / "visits" / f"{self.v}.jpg").write_bytes(b"j" * 200)
        (d / "visits" / f"{self.v}.json").write_text('{"label": "bird", "confidence": 0.46, "seconds": 14}')
        self.r = f"{old:%Y-%m-%d}_131207"
        (d / "rejected" / f"{self.r}.jpg").write_bytes(b"j" * 600)
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(d), "WEB_PORT": str(self.PORT), "WEB_HOST": "127.0.0.1"})
        self.app = h.App(cfg, h.Control(d / ".paused"))
        self.server = h.start_web(self.app)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.PORT}{path}", data=body.encode() if body else None,
                                     method="POST" if body else "GET")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, b""

    def test_catalog(self):
        data = json.loads(self.call("/api/files")[1])
        self.assertEqual(data["folders"]["alerts"], {"events": 2, "bytes": 2 * 21100})  # pictures, GIFs, videos
        ids = [e["id"] for e in data["events"]]
        self.assertEqual(ids[0], f"visits/{self.v}")           # newest first
        alert = next(e for e in data["events"] if e["id"] == f"alerts/{self.t1}")
        self.assertEqual([f["kind"] for f in alert["files"]], ["mp4", "jpg", "gif"])
        self.assertEqual(alert["files"][0]["url"], f"/pictures/{self.t1}.mp4")
        self.assertEqual((alert["label"], alert["seconds"]), ("person", 18))
        rejected = next(e for e in data["events"] if e["folder"] == "rejected")
        self.assertEqual(rejected["label"], "nothing")
        self.assertEqual(self.call(rejected["files"][0]["url"])[0], 200)    # /rejected/ is served
        self.assertEqual(self.call("/rejected/../homesec.env")[0], 404)

    def test_delete_event_any_folder(self):
        self.assertEqual(self.call("/api/files/delete", f"folder=visits&stem={self.v}")[0], 200)
        self.assertEqual(list((self.dir / "visits").iterdir()), [])
        self.assertEqual(self.call("/api/files/delete", f"folder=alerts&stem={self.t1}")[0], 200)
        self.assertFalse(any(p.name.startswith(self.t1) for p in self.dir.iterdir()))
        self.assertEqual(self.call("/api/files/delete", f"folder=alerts&stem={self.t1}")[0], 404)
        self.assertEqual(self.call("/api/files/delete", "folder=../etc&stem=x")[0], 400)

    def test_stats(self):
        stats = json.loads(self.call("/api/stats")[1])
        self.assertEqual(len(stats["days"]), 14)
        today = next(d for d in stats["days"] if d["date"] == self.today)
        self.assertEqual((today["mp4"], today["jpg"], today["gif"]), (19000 + 14000, 700 + 200, 1400))
        self.assertEqual(stats["cleanup"]["rejected"], {"count": 1, "bytes": 600})
        self.assertEqual(stats["cleanup"]["old_gifs"]["count"], 1)          # the 5-day-old alert's GIF
        self.assertEqual(stats["biggest"][0]["name"].endswith(".mp4"), True)
        self.assertEqual(stats["keep"], {"alerts": 7, "visits": 30, "rejected": 7})

    def test_cleanups(self):
        gone = json.loads(self.call("/api/cleanup", "action=rejected")[1])
        self.assertEqual(gone, {"files": 1, "bytes": 600})
        gone = json.loads(self.call("/api/cleanup", "action=old_gifs")[1])
        self.assertEqual(gone["files"], 1)
        self.assertTrue((self.dir / f"{self.t1}.gif").exists())            # today's GIF stays
        gone = json.loads(self.call("/api/cleanup", f"action=before&before={self.today}")[1])
        self.assertEqual(gone["files"], 3)                                  # the old alert: jpg, mp4, json
        self.assertTrue((self.dir / f"{self.t1}.mp4").exists())
        self.assertEqual(self.call("/api/cleanup", "action=before&before=yesterday")[0], 400)
        self.assertEqual(self.call("/api/cleanup", "action=everything")[0], 400)


class LiveFeedTest(unittest.TestCase):
    """The live view gets small copies of the camera frames, paced, apart from detection."""

    def test_small_paced_frames_only_while_watched(self):
        hub = h.FrameHub()
        shapes = []

        def encode(bgr, q):
            shapes.append(bgr.shape)
            return b"jpeg"

        feed = h.LiveFeed(hub, width=960, fps=10, quality=70, encode=encode)
        frame = np.zeros((1080, 1920, 3), np.uint8)
        self.assertFalse(feed.wants(100.0))  # nobody watching
        seq = hub.add_viewer()
        self.assertTrue(feed.wants(100.0))
        feed.offer(frame, 100.0)
        self.assertFalse(feed.wants(100.05))  # 10 fps: not yet
        self.assertTrue(feed.wants(100.1))
        got = hub.wait(seq, 2.0)
        self.assertIsNotNone(got)
        self.assertEqual(got[1], b"jpeg")
        self.assertEqual(shapes[0], (540, 960, 3))
        feed.close()

    def test_settings(self):
        cfg = h.Config.from_settings(BASE)
        self.assertEqual((cfg.live_width, cfg.live_fps, cfg.live_quality, cfg.resolution), (960, 12.0, 75, (1920, 1080)))

    def test_an_encoder_is_found(self):
        self.assertIsNotNone(h.jpeg_encoder())  # OpenCV or simplejpeg


class SystemMonitorTest(unittest.TestCase):
    """CPU, memory and temperature come from /proc and /sys."""

    def setUp(self):
        self.dir = d = Path(tempfile.mkdtemp())
        (d / "proc" / "self").mkdir(parents=True)
        (d / "sys" / "class" / "thermal" / "thermal_zone0").mkdir(parents=True)
        (d / "proc" / "meminfo").write_text("MemTotal:        4000000 kB\nMemFree:          500000 kB\n"
                                            "MemAvailable:    3000000 kB\n")
        (d / "proc" / "self" / "status").write_text("Name:\tpython3\nVmRSS:\t  204800 kB\n")
        (d / "proc" / "self" / "stat").write_text("123 (python3 (x)) S " + " ".join(["0"] * 50))
        (d / "sys" / "class" / "thermal" / "thermal_zone0" / "temp").write_text("54321\n")
        self.mon = h.SystemMonitor(proc=str(d / "proc"), sys_dir=str(d / "sys"))

    def stat(self, user, idle):
        (self.dir / "proc" / "stat").write_text(f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\ncpu0 1 2 3 4\n")

    def test_readings(self):
        self.stat(100, 900)
        first = self.mon.sample()
        self.assertIsNone(first["cpu"])  # the processor needs two samples
        self.stat(130, 970)  # 30 busy of 100 ticks
        r = self.mon.sample()
        self.assertEqual((r["cpu"], r["ram"], r["temp"]), (30.0, 25.0, 54.3))
        self.assertEqual((r["ram_total"], r["ram_used"], r["homesec_ram"]), (4096000000, 1024000000, 209715200))
        snap = self.mon.snapshot()
        self.assertEqual([x["cpu"] for x in snap["history"]], [None, 30.0])

    def test_missing_files_are_fine(self):
        mon = h.SystemMonitor(proc=str(self.dir / "nothing"), sys_dir=str(self.dir / "nothing"))
        r = mon.sample()
        self.assertEqual((r["cpu"], r["ram"], r["temp"]), (None, None, None))
        self.assertEqual(mon.snapshot()["history"], [])


class StoreTest(unittest.TestCase):
    """The SQLite database follows the folders and keeps the history."""

    def setUp(self):
        self.dir = d = Path(tempfile.mkdtemp())
        (d / "visits").mkdir()
        self.stem = "2026-11-11_014202"
        (d / f"{self.stem}.jpg").write_bytes(b"j" * 700)
        (d / f"{self.stem}.mp4").write_bytes(b"m" * 9000)
        (d / f"{self.stem}.json").write_text('{"label": "person", "confidence": 0.93, "seconds": 18, "area": 4.2}')
        (d / "visits" / "2026-11-10_075812.mp4").write_bytes(b"m" * 5000)
        (d / "visits" / "2026-11-10_075812.json").write_text('{"label": "bird", "confidence": 0.46, "seconds": 14}')
        self.cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(d)})
        self.app = h.App(self.cfg, h.Control(d / ".paused"))

    def test_import_on_first_look(self):
        self.assertEqual([e["id"] for e in self.app.catalog()], [f"alerts/{self.stem}", "visits/2026-11-10_075812"])
        row = self.app.store.rows("SELECT * FROM events WHERE stem = ?", (self.stem,))[0]
        self.assertEqual((row["label"], row["confidence"], row["area"], row["seconds"], row["started_at"]),
                         ("person", 0.93, 4.2, 18, "2026-11-11 01:42:02"))
        self.assertEqual(self.app.store.rows("PRAGMA user_version")[0]["user_version"], h.Store.VERSION)
        self.assertEqual(oct(os.stat(self.cfg.db_file).st_mode & 0o777), "0o600")

    def test_new_files_are_noticed(self):
        self.app.catalog()
        time.sleep(0.01)
        (self.dir / f"{self.stem}.gif").write_bytes(b"g" * 1400)
        kinds = [f["kind"] for f in self.app.catalog()[0]["files"]]
        self.assertEqual(kinds, ["mp4", "jpg", "gif"])

    def test_history_survives_deleting_the_files(self):
        self.app.catalog()
        self.assertTrue(self.app.delete_event(f"{self.stem}.jpg"))
        self.assertEqual([e["folder"] for e in self.app.catalog()], ["visits"])
        history = self.app.store.history()
        self.assertEqual((history["people"], history["visits"], history["since"]), (1, 1, "2026-11-10"))
        row = self.app.store.rows("SELECT deleted_at FROM events WHERE stem = ?", (self.stem,))[0]
        self.assertIsNotNone(row["deleted_at"])
        # the same event coming back (a restored backup) is live again
        time.sleep(0.01)
        (self.dir / f"{self.stem}.jpg").write_bytes(b"j" * 700)
        self.assertIn(f"alerts/{self.stem}", [e["id"] for e in self.app.catalog()])

    def test_event_stats_count_the_files_also_after_deleting(self):
        self.app.catalog()
        self.assertTrue(self.app.delete_event(f"{self.stem}.jpg"))
        self.app.catalog()
        ev = self.app.store.event_stats()
        g = {x["key"]: x for x in ev["groups"]}
        self.assertEqual((g["people"]["events"], g["people"]["kept"], g["people"]["seconds"]), (1, 0, 18))
        self.assertEqual(g["people"]["files"]["jpg"], {"made": 1, "kept": 0, "bytes": 700, "kept_bytes": 0})
        self.assertEqual(g["people"]["files"]["mp4"]["made"], 1)
        self.assertEqual((g["birds"]["events"], g["birds"]["files"]["mp4"]["kept_bytes"]), (1, 5000))
        self.assertEqual(g["other"]["events"] + g["rejected"]["events"], 0)
        self.assertEqual((ev["hours"][1]["people"], ev["hours"][7]["birds"]), (1, 1))
        self.assertEqual(len(ev["days"]), 30)
        self.assertIn("events", self.app.stats())

    def test_the_log_says_who_deleted_what(self):
        self.app.catalog()
        self.assertEqual(self.app.delete_files("alerts", self.stem, "jan"), 3)
        files = self.app.files()
        self.assertEqual(files["folders"]["deleted"]["events"], 1)
        entry = files["deleted"][0]
        self.assertEqual((entry["folder"], entry["stem"], entry["deleted_by"]), ("alerts", self.stem, "deleted by jan"))
        self.assertEqual(sorted(f["kind"] for f in entry["gone"]), ["jpg", "mp4"])
        self.assertEqual(entry["bytes"], 9700)
        self.assertTrue(entry["log_until"])
        # gone without homeSec knowing: an old one is the automatic clean-up, a new one is unknown
        class Nov12(h.datetime):  # the test data is from November 2026: freeze the clock there
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 12, 9, 0, 0)
        with mock.patch.object(h, "datetime", Nov12):
            (self.dir / "visits" / "2026-11-10_075812.mp4").unlink()
            old = "2020-01-01_080000"
            (self.dir / f"{old}.jpg").write_bytes(b"j")
            self.app.ensure_synced(force=True)
            (self.dir / f"{old}.jpg").unlink()
            self.app.ensure_synced(force=True)
        why = {e["stem"]: e["deleted_by"] for e in self.app.files()["deleted"]}
        self.assertEqual(why["2026-11-10_075812"], "gone from disk")
        self.assertEqual(why[old], "older than 7 days, removed automatically")

    def test_a_cleanup_notes_the_files_it_removed(self):
        (self.dir / f"{self.stem}.gif").write_bytes(b"g" * 1400)
        old = "2020-01-01_080000"
        for k in ("jpg", "gif"):
            (self.dir / f"{old}.{k}").write_bytes(b"x" * 10)
        self.app.catalog()
        self.app.cleanup("old_gifs", by="jan")
        e = next(e for e in self.app.catalog() if e["stem"] == old)
        self.assertEqual([f["kind"] for f in e["files"]], ["jpg"])
        self.assertEqual([(g["kind"], g["deleted_by"]) for g in e["gone"]],
                         [("gif", "clean-up (GIFs older than 2 days) by jan")])

    def test_old_log_entries_are_forgotten(self):
        self.app.catalog()
        self.app.delete_files("alerts", self.stem)
        self.app.store.audit("delete", "jan", "", "x")
        with self.app.store.tx() as db:
            db.execute("UPDATE events SET deleted_at = '2020-01-01 00:00:00' WHERE deleted_at IS NOT NULL")
            db.execute("UPDATE audit SET at = '2020-01-01 00:00:00'")
        self.assertEqual(self.app.store.prune_history(0), 0)  # 0 = keep forever
        self.assertEqual(self.app.store.prune_history(365), 1)
        self.assertEqual(self.app.store.rows("SELECT COUNT(*) AS n FROM events")[0]["n"], 1)
        self.assertEqual(self.app.store.rows("SELECT COUNT(*) AS n FROM files")[0]["n"], 1)  # the visit
        self.assertEqual(self.app.store.rows("SELECT COUNT(*) AS n FROM audit")[0]["n"], 0)

    def test_a_version_1_database_is_updated(self):
        self.app.store.close()
        db_file = self.dir / "old.db"
        con = sqlite3.connect(str(db_file))
        for statement in h.Store.SCHEMA:
            con.execute(statement.replace("deleted_by TEXT,", "").replace("             deleted_by TEXT,                   -- why: \"deleted by jan\", \"older than 7 days\", ...\n", ""))
        con.execute("PRAGMA user_version=1")
        con.commit()
        con.close()
        store = h.Store(db_file)
        self.assertEqual(store.rows("PRAGMA user_version")[0]["user_version"], 3)
        self.assertIn("deleted_by", [r["name"] for r in store.rows("PRAGMA table_info(files)")])
        store.close()

    def test_a_second_app_reuses_the_database(self):
        self.app.catalog()
        self.app.store.close()
        again = h.App(self.cfg, h.Control(self.dir / ".paused"))
        self.assertEqual(len(again.catalog()), 2)
        self.assertEqual(again.store.rows("SELECT COUNT(*) AS n FROM events")[0]["n"], 2)

    def test_audit(self):
        self.app.store.audit("delete", "jan", "192.168.1.5", "alerts/x")
        row = self.app.store.rows("SELECT * FROM audit")[0]
        self.assertEqual((row["action"], row["user"], row["ip"], row["detail"]), ("delete", "jan", "192.168.1.5", "alerts/x"))

    def test_newer_database_is_refused(self):
        self.app.store._db.execute("PRAGMA user_version=99")
        self.app.store.close()
        with self.assertRaises(h.ConfigError):
            h.Store(self.cfg.db_file)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LoginTest(unittest.TestCase):
    """The login: users, sessions, the cookie, what is protected, lockout, roles, audit."""
    PORT = 18120

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "2026-11-11_014202.jpg").write_bytes(b"\xff\xd8 jpeg")
        self.cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "LOGIN": "yes",
                                           "WEB_PORT": str(self.PORT), "WEB_HOST": "127.0.0.1"})
        self.app = h.App(self.cfg, h.Control(self.dir / ".paused"))
        self.app.store.add_user("jan", "correct horse")
        self.app.store.add_user("guest", "watch only please", role="viewer")
        self.server = h.start_web(self.app)
        self.opener = urllib.request.build_opener(NoRedirect)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, path, body=None, cookie=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.PORT}{path}", data=body.encode() if body else None,
                                     method="POST" if body is not None else "GET")
        if cookie:
            req.add_header("Cookie", f"homesec={cookie}")
        try:
            with self.opener.open(req) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def login(self, name="jan", password="correct horse", extra=""):
        code, headers, _ = self.call("/api/login", f"name={name}&password={urllib.parse.quote(password)}{extra}")
        cookie = headers.get("Set-Cookie", "")
        token = cookie.split(";")[0].split("=", 1)[1] if cookie.startswith("homesec=") else None
        return code, headers, token

    def test_passwords_are_hashed(self):
        stored = self.app.store.rows("SELECT password FROM users WHERE name = 'jan'")[0]["password"]
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertNotIn("correct horse", stored)
        self.assertTrue(h.verify_password("correct horse", stored))
        self.assertFalse(h.verify_password("Correct horse", stored))

    def test_everything_needs_a_login(self):
        for path in ("/api/status", "/api/events", "/api/files", "/api/stats", "/stream.mjpg", "/app.js"):
            self.assertEqual(self.call(path)[0], 401, path)
        code, headers, _ = self.call("/")
        self.assertEqual((code, headers["Location"]), (303, "/login"))
        code, headers, _ = self.call("/pictures/2026-11-11_014202.jpg")   # a Slack link: back there after the login
        self.assertEqual(headers["Location"], "/login?next=/pictures/2026-11-11_014202.jpg")
        self.assertEqual(self.call("/api/files/delete", "folder=alerts&stem=2026-11-11_014202")[0], 401)
        for path in ("/login", "/style.css", "/favicon.svg"):
            self.assertEqual(self.call(path)[0], 200, path)

    def test_login_session_logout(self):
        code, headers, token = self.login(extra="&remember=on&next=/pictures/2026-11-11_014202.jpg")
        self.assertEqual((code, headers["Location"]), (303, "/pictures/2026-11-11_014202.jpg"))
        cookie = headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=2592000"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)                           # plain http here; https has it (TlsTest)
        code, _, body = self.call("/api/status", cookie=token)
        self.assertEqual((code, json.loads(body)["user"]["name"]), (200, "jan"))
        stored = self.app.store.rows("SELECT token FROM sessions")[0]["token"]
        self.assertNotEqual(stored, token)                           # only its hash is stored
        code, headers, _ = self.call("/api/logout", "", cookie=token)
        self.assertEqual((code, headers["Location"]), (303, "/login?e=out"))
        self.assertEqual(self.call("/api/status", cookie=token)[0], 401)
        actions = [r["action"] for r in self.app.store.rows("SELECT action FROM audit ORDER BY id")]
        self.assertEqual(actions, ["login", "logout"])

    def test_no_remember_is_a_browser_session(self):
        _, headers, token = self.login()
        self.assertNotIn("Max-Age", headers["Set-Cookie"])
        self.assertIsNotNone(token)

    def test_wrong_password_and_lockout(self):
        for _ in range(5):
            code, headers, token = self.login(password="wrong one")
            self.assertEqual((code, headers["Location"], token), (303, "/login?e=wrong", None))
        code, headers, token = self.login()                          # even the right password: locked now
        self.assertEqual((headers["Location"], token), ("/login?e=locked", None))
        self.assertIn("Too many tries", self.call("/login?e=locked")[2].decode())
        actions = [r["action"] for r in self.app.store.rows("SELECT action FROM audit")]
        self.assertEqual(actions.count("login_failed"), 5)
        self.assertIn("login_locked", actions)

    def test_unknown_user_and_open_redirect(self):
        self.assertEqual(self.login(name="nobody")[1]["Location"], "/login?e=wrong")
        _, headers, _ = self.login(extra="&next=//evil.example/x")
        self.assertEqual(headers["Location"], "/")

    def test_viewer_can_watch_not_delete(self):
        _, _, token = self.login("guest", "watch only please")
        self.assertEqual(self.call("/api/files", cookie=token)[0], 200)
        self.assertEqual(self.call("/api/files/delete", "folder=alerts&stem=2026-11-11_014202", token)[0], 403)
        self.assertEqual(self.call("/api/detection", "state=off", token)[0], 403)
        self.assertTrue((self.dir / "2026-11-11_014202.jpg").exists())

    def test_admin_actions_are_audited(self):
        _, _, token = self.login()
        self.assertEqual(self.call("/api/detection", "state=off", token)[0], 200)
        self.assertEqual(self.call("/api/files/delete", "folder=alerts&stem=2026-11-11_014202", token)[0], 200)
        rows = self.app.store.rows("SELECT action, user, detail FROM audit WHERE action != 'login' ORDER BY id")
        self.assertEqual([(r["action"], r["user"], r["detail"]) for r in rows],
                         [("detection", "jan", "off"), ("delete", "jan", "alerts/2026-11-11_014202")])

    def test_password_change_ends_sessions(self):
        _, _, token = self.login()
        self.assertTrue(self.app.store.set_password("jan", "another long one"))
        self.assertEqual(self.call("/api/status", cookie=token)[0], 401)

    def test_no_users_yet(self):
        self.app.store.delete_user("jan")
        self.app.store.delete_user("guest")
        self.assertIn("homesec adduser", self.call("/login")[2].decode())


class UserCommandsTest(unittest.TestCase):
    def test_adduser_passwd_users_deluser(self):
        d = Path(tempfile.mkdtemp())
        env = {**BASE, "IMAGE_DIR": str(d)}
        old = dict(os.environ)
        os.environ.update(env)
        saved = sys.stdin, sys.stdout
        try:
            def run(args, typed=""):
                sys.stdin, sys.stdout = io.StringIO(typed), io.StringIO()
                code = h.main([*args, "--env", os.devnull])
                return code, sys.stdout.getvalue()
            self.assertEqual(run(["users"])[1].strip(), "no logins yet: homesec adduser NAME")
            self.assertEqual(run(["adduser", "jan"], "a good password\n")[0], 0)
            self.assertEqual(run(["adduser", "jan"], "a good password\n")[0], h.EX_CONFIG)    # exists
            self.assertEqual(run(["adduser", "kid"], "short\n")[0], h.EX_CONFIG)              # too short
            self.assertEqual(run(["adduser", "guest", "--role", "viewer"], "watch only please\n")[0], 0)
            out = run(["users"])[1]
            self.assertIn("jan", out)
            self.assertIn("viewer", out)
            self.assertEqual(run(["passwd", "jan"], "another password\n")[0], 0)
            store = h.Store(d / "homesec.db")
            self.assertIsNotNone(store.check_password("jan", "another password"))
            store.close()
            self.assertEqual(run(["deluser", "guest"])[0], 0)
            self.assertNotIn("guest", run(["users"])[1])
        finally:
            sys.stdin, sys.stdout = saved
            os.environ.clear()
            os.environ.update(old)


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class TlsTest(unittest.TestCase):
    """https and plain http on one port: http gets a redirect, https a Secure cookie."""
    PORT = 18121

    def setUp(self):
        import subprocess
        d = Path(tempfile.mkdtemp())
        self.cert, self.key = d / "cert.pem", d / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(self.key), "-out", str(self.cert)], check=True, capture_output=True)
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(d), "LOGIN": "yes", "TLS": "auto",
                                      "TLS_CERT": str(self.cert), "TLS_KEY": str(self.key),
                                      "WEB_PORT": str(self.PORT), "WEB_HOST": "127.0.0.1"})
        self.app = h.App(cfg, h.Control(d / ".paused"))
        self.app.store.add_user("jan", "correct horse")
        self.server = h.start_web(self.app)
        self.ctx = ssl.create_default_context(cafile=str(self.cert))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_https_and_redirect(self):
        opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=self.ctx))
        with opener.open(f"https://127.0.0.1:{self.PORT}/login") as r:
            self.assertEqual(r.status, 200)
        try:
            opener.open(f"http://127.0.0.1:{self.PORT}/api/status?x=1")
            self.fail("plain http must be redirected")
        except urllib.error.HTTPError as exc:
            self.assertEqual((exc.code, exc.headers["Location"]), (301, f"https://127.0.0.1:{self.PORT}/api/status?x=1"))
        req = urllib.request.Request(f"https://127.0.0.1:{self.PORT}/api/login", data=b"name=jan&password=correct+horse",
                                     method="POST")
        try:
            opener.open(req)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 303)
            self.assertIn("Secure", exc.headers["Set-Cookie"])
        self.assertEqual(h.web_scheme(self.app.cfg), "https")

    def test_bad_certificate_is_a_clear_error(self):
        cfg = h.Config.from_settings({**BASE, "TLS": "on", "TLS_CERT": "/nonexistent.pem", "TLS_KEY": "/nonexistent.key"})
        with self.assertRaises(h.ConfigError):
            h.tls_context(cfg)


class DiskTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "2026-11-11_020000.jpg").write_bytes(b"x" * 3000)
        (self.dir / "2026-11-11_020000.mp4").write_bytes(b"x" * 7000)
        (self.dir / "visits").mkdir()
        (self.dir / "visits" / "2026-11-11_070000.mp4").write_bytes(b"x" * 5000)
        db = Path(tempfile.mkdtemp()) / "homesec.db"  # outside the counted folder
        self.app = h.App(h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "DB_FILE": str(db)}),
                         h.Control(self.dir / ".paused"))
        self.real = h.shutil.disk_usage

    def tearDown(self):
        h.shutil.disk_usage = self.real

    def fake_disk(self, total, free):
        h.shutil.disk_usage = lambda path: h.shutil._ntuple_diskusage(total, total - free, free)
        self.app.forget_disk()

    def test_status_shows_free_space_and_homesec_files(self):
        self.fake_disk(32e9, 20e9)
        disk = self.app.status()["disk"]
        self.assertEqual((disk["total"], disk["free"], disk["homesec"], disk["level"]), (32e9, 20e9, 15000, "ok"))
        files = disk["files"]
        self.assertEqual((files["jpg"]["count"], files["jpg"]["bytes"]), (1, 3000))
        self.assertEqual((files["mp4"]["count"], files["mp4"]["bytes"]), (2, 12000))
        self.assertEqual(files["mp4"]["folders"], {"alerts": 1, "visits": 1})
        self.assertEqual(files["gif"]["count"], 0)

    def test_levels_and_warning(self):
        self.fake_disk(32e9, 2.5e9)
        with self.assertLogs("homesec", "WARNING") as logs:
            self.assertEqual(self.app.disk()["level"], "warn")
        self.assertIn("getting low", logs.output[0])
        self.fake_disk(32e9, 0.5e9)
        self.assertEqual(self.app.disk()["level"], "low")

    def test_cached_but_recounted_after_delete(self):
        self.fake_disk(32e9, 20e9)
        self.assertEqual(self.app.disk()["homesec"], 15000)
        (self.dir / "extra.jpg").write_bytes(b"x" * 1000)
        self.assertEqual(self.app.disk()["homesec"], 15000)          # cached for 30 s
        self.assertTrue(self.app.delete_event("2026-11-11_020000.jpg"))
        self.assertEqual(self.app.disk()["homesec"], 6000)           # recounted: 5000 + the extra 1000


class PictureManagementTest(unittest.TestCase):
    PORT = 18094

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for stem in ("2026-11-08_030000", "2026-11-08_040000"):
            (self.dir / f"{stem}.jpg").write_bytes(b"\xff\xd8 jpeg")
        (self.dir / "2026-11-08_030000.gif").write_bytes(b"GIF89a")
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "WEB_PORT": str(self.PORT),
                                      "WEB_HOST": "127.0.0.1"})
        self.app = h.App(cfg, h.Control(self.dir / ".paused"))
        self.server = h.start_web(self.app)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, body, origin=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.PORT}/api/events/delete", data=body.encode(),
                                     method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"})
        if origin:
            req.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, None

    def test_delete_removes_picture_and_clip(self):
        code, data = self.post("name=2026-11-08_030000.jpg", origin=f"http://127.0.0.1:{self.PORT}")
        self.assertEqual(code, 200)
        self.assertEqual([e["name"] for e in data["events"]], ["2026-11-08_040000.jpg"])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.suffix in (".jpg", ".gif")),
                         ["2026-11-08_040000.jpg"])

    def test_delete_refuses_bad_names_other_sites_and_missing(self):
        self.assertEqual(self.post("name=../../etc/passwd")[0], 400)
        self.assertEqual(self.post("name=2026-11-08_030000.gif")[0], 400)
        self.assertEqual(self.post("name=2026-11-08_030000.jpg", origin="http://evil.example")[0], 403)
        self.assertEqual(self.post("name=2026-11-08_050000.jpg")[0], 404)
        self.assertTrue((self.dir / "2026-11-08_030000.jpg").exists())

    def test_download(self):
        url = f"http://127.0.0.1:{self.PORT}/pictures/2026-11-08_030000.jpg"
        with urllib.request.urlopen(url + "?download=1") as r:
            self.assertEqual(r.headers["Content-Disposition"], 'attachment; filename="homesec_2026-11-08_030000.jpg"')
        with urllib.request.urlopen(url) as r:
            self.assertIsNone(r.headers["Content-Disposition"])


class FakeVideo:
    """Stands in for VideoBuffer: writes a file on open, finishes it on close."""

    def __init__(self):
        self.opened = []
        self.current = None

    @property
    def recording(self):
        return self.current is not None

    def open(self, path):
        self.current = path
        self.opened.append(path)
        path.with_name(path.name + ".part").write_bytes(b"mp4 data")

    def close(self, target=None):
        path, self.current = self.current, None
        final = target or path
        path.with_name(path.name + ".part").replace(final)
        self.closed = getattr(self, "closed", []) + [final]
        return final


class VisitTest(unittest.TestCase):
    STEP = 0.2

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def run_frames(self, answers, frames, **settings):
        cfg = h.Config.from_settings({**BASE, "OBJECT_CHECK": "on", "IMAGE_DIR": str(self.dir), "WARMUP": "0", "CLIP_WIDTH": "0",
                                      "RECHECK": "1", **settings})
        camera = FakeCamera(frames)
        camera.video = FakeVideo()
        clock = [0.0]
        stamps = iter(datetime(2026, 11, 10, 7, 30, 0) + h.timedelta(seconds=s) for s in range(10_000))
        mailer = FakeQueue()
        w = h.Watcher(cfg, camera, mailer, clock=lambda: clock[0], now=lambda: next(stamps),
                      check=FakeCheck(answers))
        self.assertTrue(w.visits)
        for _ in range(len(frames)):
            clock[0] += self.STEP
            w.step()
        return w, camera.video, mailer

    @staticmethod
    def bird(x, y=40):
        f = ROOM.copy()
        f[y:y + 14, x:x + 14] = 30  # a small dark bird
        return f

    def test_bird_is_recorded_not_alerted(self):
        bird = h.Found("bird", 0.4, (0.1, 0.1, 0.15, 0.15))
        frames = [ROOM] * 10 + [self.bird(20 + (i % 10) * 6) for i in range(30)] + [ROOM] * 80
        w, video, mailer = self.run_frames([bird] * 50, frames)
        self.assertEqual(mailer.items, [])
        self.assertEqual(len(video.opened), 1)               # one visit, extended while the bird stays
        self.assertIsNone(w.visit)                            # finished after it left
        base = video.opened[0].with_suffix("")
        self.assertTrue(base.with_suffix(".mp4").is_file() and base.with_suffix(".jpg").is_file())
        notes = json.loads(base.with_suffix(".json").read_text())
        self.assertEqual(notes["label"], "bird")
        self.assertGreaterEqual(notes["seconds"], 10)
        self.assertEqual(list(self.dir.glob("*.jpg")), [])    # no alert pictures

    def test_small_movement_is_checked_for_visitors_only(self):
        # the bird is smaller than MIN_AREA (1%) but bigger than RECORD_MIN_AREA (0.5%)
        check_calls = []
        frames = [ROOM] * 10 + [self.bird(20 + i * 6) for i in range(20)]
        w, video, mailer = self.run_frames([None] * 20, frames)
        self.assertEqual(mailer.items, [])
        self.assertEqual(video.opened, [])

    def test_person_during_a_visit_still_alerts(self):
        bird = h.Found("bird", 0.4, (0.1, 0.1, 0.15, 0.15))
        person = h.Found("person", 0.9, (0.1, 0.2, 0.3, 0.9))
        frames = [ROOM] * 10 + [self.bird(20 + i * 6) for i in range(8)] + [person_at(10 + i * 7) for i in range(12)] \
            + [ROOM] * 80
        w, video, mailer = self.run_frames([bird, bird, person, person, person], frames)
        self.assertEqual(len(mailer.items), 1)
        self.assertEqual(mailer.items[0].label, "person")
        self.assertEqual(len(video.opened), 1)

    def test_visit_stops_at_video_max(self):
        bird = h.Found("bird", 0.4, (0.1, 0.1, 0.15, 0.15))
        frames = [ROOM] * 10 + [self.bird(20 + (i % 10) * 6) for i in range(200)]
        w, video, _ = self.run_frames([bird] * 100, frames, VIDEO_MAX="10", VIDEO_AFTER="5")
        self.assertGreaterEqual(len(video.opened), 2)         # the first video ended at 10 s, a new one began

    def test_settings(self):
        self.assertEqual(h.Config.from_settings(BASE).record_objects, ("bird",))
        self.assertEqual(h.Config.from_settings({**BASE, "RECORD_OBJECTS": "none"}).record_objects, ())
        with self.assertRaises(h.ConfigError):
            h.Config.from_settings({**BASE, "RECORD_OBJECTS": "person"})   # also an alert object
        with self.assertRaises(h.ConfigError):
            h.Config.from_settings({**BASE, "RECORD_OBJECTS": "robin"})

    def test_no_visits_without_video_or_check(self):
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir)})
        self.assertFalse(h.Watcher(cfg, FakeCamera([]), FakeQueue(), check=FakeCheck([])).visits)  # no camera.video
        camera = FakeCamera([])
        camera.video = FakeVideo()
        self.assertFalse(h.Watcher(cfg, camera, FakeQueue(), check=None).visits)


class AlertVideoTest(unittest.TestCase):
    """Alerts: the mail with the GIF goes out quickly; the full video records until the movement stops."""

    STEP = 0.2  # 5 fps

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def run_frames(self, answers, frames, **settings):
        settings.setdefault("CLIP_WIDTH", "160")
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "WARMUP": "0", "RECHECK": "1",
                                      "WEB_PORT": "8080", **settings})
        camera = FakeCamera(frames)
        camera.video = FakeVideo()
        clock = [0.0]
        stamps = iter(datetime(2026, 11, 11, 2, 0, 0) + h.timedelta(seconds=s) for s in range(10_000))
        mailer, slack = FakeQueue(), FakeQueue()
        w = h.Watcher(cfg, camera, mailer, clock=lambda: clock[0], now=lambda: next(stamps),
                      slack=slack, check=FakeCheck(answers))
        self.mail_times, self.video_end = [], None
        for _ in range(len(frames)):
            clock[0] += self.STEP
            mails, filming = len(mailer.items), w.rec is not None
            w.step()
            if len(mailer.items) > mails:
                self.mail_times.append(clock[0])
            if filming and w.rec is None:
                self.video_end = clock[0]
        return w, camera.video, mailer, slack

    PERSON = h.Found("person", 0.9, (0.1, 0.2, 0.3, 0.9))
    WALK = [person_at(10 + (i % 40) * 6) for i in range(50)]  # 10 s of walking

    def test_quick_mail_with_gif_and_link_video_until_movement_stops(self):
        frames = [ROOM] * 10 + self.WALK + [person_at(10 + 49 % 40 * 6)] * 150   # then standing still
        w, video, mailer, slack = self.run_frames([self.PERSON] * 5, frames)
        self.assertIn("View video", slack.items[0])
        self.assertEqual(len(mailer.items), 1)
        self.assertLess(self.mail_times[0], 6)                    # alert at ~2.6 s + CLIP_AFTER (2 s)
        event = mailer.items[0]
        self.assertTrue(event.clip)                               # the GIF frames
        self.assertEqual(event.video, event.path.with_suffix(".mp4"))
        self.assertEqual(len(video.opened), 1)
        self.assertTrue(20 <= self.video_end <= 24, self.video_end)  # walking ends at 12 s, + 7 + 3
        self.assertTrue(event.video.is_file())

    def test_leaving_is_movement_too(self):
        frames = [ROOM] * 10 + self.WALK + [person_at(10 + 49 % 40 * 6)] * 30 + [ROOM] * 150  # leaves at 18 s
        self.run_frames([self.PERSON] * 5, frames)
        self.assertTrue(26 <= self.video_end <= 30, self.video_end)

    def test_long_movement_stops_at_video_max(self):
        frames = [ROOM] * 10 + [person_at(10 + (i % 40) * 6) for i in range(400)]  # 80 s of walking
        self.run_frames([self.PERSON] * 5, frames, VIDEO_MAX="20")
        self.assertTrue(24 <= self.video_end <= 27, self.video_end)  # alert ~2.6 s + 20 s + 3 s

    def test_visit_turns_into_alert(self):
        bird = h.Found("bird", 0.4, (0.1, 0.1, 0.15, 0.15))
        frames = [ROOM] * 10 + [VisitTest.bird(20 + i * 6) for i in range(10)] + \
                 [person_at(10 + i * 7) for i in range(20)] + [ROOM] * 80
        w, video, mailer, _ = self.run_frames([bird, bird, self.PERSON] + [self.PERSON] * 5, frames)
        self.assertEqual(len(video.opened), 1)                    # one continuous video
        self.assertEqual(len(mailer.items), 1)
        self.assertEqual(video.closed[0].parent, self.dir)        # saved with the alert, not under visits/
        self.assertEqual(list((self.dir / "visits").glob("*")), [])

    def test_alert_video_off(self):
        frames = [ROOM] * 10 + [person_at(10 + i * 6) for i in range(20)] + [ROOM] * 20
        w, video, mailer, slack = self.run_frames([self.PERSON] * 5, frames, ALERT_VIDEO="no", RECORD_OBJECTS="none")
        self.assertFalse(w.alert_videos)
        self.assertEqual(video.opened, [])
        self.assertIn("View clip", slack.items[0])
        self.assertIsNone(mailer.items[0].video)

    def test_mail_has_gif_and_link_not_the_video(self):
        jpg = self.dir / "2026-11-11_020000.jpg"
        jpg.write_bytes(b"\xff\xd8")
        rgb = [np.full((90, 160, 3), v, np.uint8) for v in (40, 80, 120)]
        event = h.Event(jpg, 4.0, "person", 0.9, datetime(2026, 11, 11, 2, 0, 0),
                        clip=tuple(zip((9.0, 9.5, 10.0), rgb)), clip_t=10.0, clip_fps=2, video=jpg.with_suffix(".mp4"))
        cfg = h.Config.from_settings({**BASE, "WEB_PORT": "8080", "WEB_URL": "http://pycam.local:8080"})
        sent = []
        h.Mailer(cfg, sender=lambda c, m: sent.append(m)).deliver(event)
        self.assertEqual([p.get_filename() for p in sent[0].iter_attachments()], [jpg.name, "2026-11-11_020000.gif"])
        self.assertIn("http://pycam.local:8080/pictures/2026-11-11_020000.mp4", sent[0].get_body().get_content())

    def test_web_plays_and_deletes_alert_video(self):
        stem = "2026-11-11_020000"
        (self.dir / f"{stem}.jpg").write_bytes(b"\xff\xd8")
        (self.dir / f"{stem}.mp4").write_bytes(bytes(range(256)) * 8)
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "WEB_PORT": "18098", "WEB_HOST": "127.0.0.1"})
        app = h.App(cfg, h.Control(self.dir / ".paused"))
        self.assertEqual(app.events()[0]["video"], f"/pictures/{stem}.mp4")
        server = h.start_web(app)
        try:
            req = urllib.request.Request(f"http://127.0.0.1:18098/pictures/{stem}.mp4", headers={"Range": "bytes=0-9"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual((r.status, r.headers["Content-Type"], len(r.read())), (206, "video/mp4", 10))
            self.assertTrue(app.delete_event(f"{stem}.jpg"))
            self.assertFalse((self.dir / f"{stem}.mp4").exists())
        finally:
            server.shutdown()
            server.server_close()


class VideoBufferTest(unittest.TestCase):
    """VideoBuffer against stand-ins for picamera2 and PyAV (the real ones only exist on the Pi)."""

    def setUp(self):
        import types
        self.dir = Path(tempfile.mkdtemp())
        log = self.log = []

        class Output:
            def __init__(self, name, format=None, options=None):
                self.name, self.format, self.options = name, format, options
                log.append(("output", Path(name).name, format, options))

        class Circular:
            def __init__(self, buffer_duration_ms):
                log.append(("buffer", buffer_duration_ms))
                self.out = None

            def open_output(self, out):
                self.out = out
                Path(out.name).write_bytes(b"mp4")

            def close_output(self):
                log.append(("closed", Path(self.out.name).name))

        class Encoder:
            def __init__(self, bitrate, iperiod, repeat):
                log.append(("encoder", bitrate, iperiod))

        self.modules = {"picamera2": types.ModuleType("picamera2"),
                        "picamera2.encoders": types.SimpleNamespace(H264Encoder=Encoder),
                        "picamera2.outputs": types.SimpleNamespace(CircularOutput2=Circular, PyavOutput=Output),
                        "av": types.ModuleType("av")}
        self.saved = {k: sys.modules.get(k) for k in self.modules}
        sys.modules.update(self.modules)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def test_open_close(self):
        cam = types_cam = type("Cam", (), {"start_encoder": lambda self, *a, **k: self.calls.append(("start", k)),
                                           "stop_encoder": lambda self, e: self.calls.append(("stop",))})()
        cam.calls = []
        v = h.VideoBuffer(cam, before=3, kbps=4000, fps=15)
        v.start()
        self.assertEqual(cam.calls, [("start", {"name": "main"})])
        self.assertIn(("buffer", 3000), self.log)
        self.assertIn(("encoder", 4_000_000, 15), self.log)
        target = self.dir / "2026-11-10_073000.mp4"
        v.open(target)
        self.assertTrue(v.recording)
        self.assertIn(("output", "2026-11-10_073000.mp4.part", "mp4", {"movflags": "+faststart"}), self.log)
        self.assertFalse(target.exists())                    # only the .part while recording
        self.assertEqual(v.close(), target)
        self.assertTrue(target.is_file() and not v.recording)
        v.stop()
        self.assertEqual(cam.calls[-1], ("stop",))


class VisitWebTest(unittest.TestCase):
    PORT = 18096

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        visits = self.dir / "visits"
        visits.mkdir()
        self.data = bytes(range(256)) * 40  # 10 240 bytes "video"
        (visits / "2026-11-10_073000.mp4").write_bytes(self.data)
        (visits / "2026-11-10_073000.jpg").write_bytes(b"\xff\xd8")
        (visits / "2026-11-10_073000.json").write_text('{"label": "bird", "confidence": 0.4, "seconds": 12}')
        (visits / "2026-11-10_080000.mp4.part").write_bytes(b"half")
        cfg = h.Config.from_settings({**BASE, "IMAGE_DIR": str(self.dir), "WEB_PORT": str(self.PORT),
                                      "WEB_HOST": "127.0.0.1"})
        self.app = h.App(cfg, h.Control(self.dir / ".paused"))
        self.app.record = ("bird",)
        self.server = h.start_web(self.app)
        self.base = f"http://127.0.0.1:{self.PORT}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), b""

    def test_list_and_status(self):
        visits = json.loads(self.get("/api/visits")[2])["visits"]
        self.assertEqual(len(visits), 1)                     # not the .part
        v = visits[0]
        self.assertEqual((v["label"], v["seconds"], v["confidence"], v["thumb"]),
                         ("bird", 12, 0.4, "/videos/2026-11-10_073000.jpg"))
        status = json.loads(self.get("/api/status")[2])
        self.assertEqual(status["visits"]["last"], "2026-11-10_073000.mp4")
        self.assertIn("media-src 'self'", self.get("/")[1]["Content-Security-Policy"])

    def test_video_ranges(self):
        code, headers, body = self.get("/videos/2026-11-10_073000.mp4")
        self.assertEqual((code, headers["Content-Type"], headers["Accept-Ranges"], body), (200, "video/mp4", "bytes", self.data))
        code, headers, body = self.get("/videos/2026-11-10_073000.mp4", {"Range": "bytes=100-199"})
        self.assertEqual((code, headers["Content-Range"], body), (206, "bytes 100-199/10240", self.data[100:200]))
        code, headers, body = self.get("/videos/2026-11-10_073000.mp4", {"Range": "bytes=-10"})
        self.assertEqual((code, body), (206, self.data[-10:]))
        code, headers, body = self.get("/videos/2026-11-10_073000.mp4", {"Range": "bytes=99999-"})
        self.assertEqual(code, 416)
        code, headers, _ = self.get("/videos/2026-11-10_073000.mp4?download=1")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(self.get("/videos/../homesec.env")[0], 404)
        self.assertEqual(self.get("/videos/2026-11-10_080000.mp4.part")[0], 404)

    def test_delete_visit(self):
        req = urllib.request.Request(self.base + "/api/visits/delete", data=b"name=2026-11-10_073000.mp4", method="POST")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(json.loads(r.read())["visits"], [])
        self.assertEqual(sorted(p.name for p in (self.dir / "visits").iterdir()), ["2026-11-10_080000.mp4.part"])


@unittest.skipUnless(HAVE_MODEL, "needs OpenCV, HOMESEC_TEST_MODEL and HOMESEC_TEST_IMAGES")
class ObjectCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.check = h.ObjectCheck(MODEL)

    def test_people_found(self):
        for name in ("messi5.jpg", "basketball2.png"):
            found = self.check.find_in_file(IMAGES / name)
            self.assertIsNotNone(found, name)
            self.assertEqual(found.label, "person")
            self.assertGreater(found.confidence, 0.7)

    def test_no_people(self):
        for name in ("fruits.jpg", "home.jpg"):
            self.assertIsNone(self.check.find_in_file(IMAGES / name), name)

    def test_small_far_away_person_found_by_the_closeup(self):
        person = cv2.imread(str(IMAGES / "messi5.jpg"))
        small = cv2.resize(person, (person.shape[1] // 5, person.shape[0] // 5))
        scene = np.full((1080, 1920, 3), 90, np.uint8)
        y, x = 700, 1500
        scene[y:y + small.shape[0], x:x + small.shape[1]] = small
        near = (x / 1920, y / 1080, (x + small.shape[1]) / 1920, (y + small.shape[0]) / 1080)
        found = self.check.find(scene, near)
        self.assertIsNotNone(found)
        self.assertTrue(near[0] - 0.05 < found.box[0] and found.box[2] < near[2] + 0.05, found.box)

    def test_check_command(self):
        env = {**BASE, "OBJECT_MODEL": str(MODEL)}
        old = dict(os.environ)
        os.environ.update(env)
        try:
            out = io.StringIO()
            sys.stdout, saved = out, sys.stdout
            try:
                code = h.main(["check", str(IMAGES / "messi5.jpg"), "--env", os.devnull])
            finally:
                sys.stdout = saved
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(code, 0)
        self.assertIn("person", out.getvalue())


if __name__ == "__main__":
    unittest.main()
