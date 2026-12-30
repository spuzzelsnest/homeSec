#!/usr/bin/python3
"""homeSec - mail a picture when the camera sees movement.

Commands:
  homesec run          watch the camera and mail a picture on movement (the service)
  homesec adduser NAME add a login for the web console (asks for the password; --role viewer: watch only)
  homesec passwd NAME  change a password      homesec deluser NAME  remove a login
  homesec users        list the logins
  homesec snapshot     take one picture now and mail it (stop the service first)
  homesec mailtest     send a test mail without using the camera
  homesec slacktest    post a test message to Slack
  homesec check IMAGE  run the person check on a picture and show what it finds

Settings are read from the first of these files that exists:
  --env FILE, $HOMESEC_ENV, ./.env, /etc/homesec/homesec.env
Environment variables override the file. See homesec.env.example.

Needs only Raspberry Pi OS packages: python3-picamera2, python3-numpy and python3-pil (the alert
clip), plus python3-opencv for the person check (and for a USB webcam), python3-av for the visit videos. No pip. The person check also needs a model file, which
deploy.sh downloads (YOLOX-tiny, Apache-2.0 licence).
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import secrets
import errno
import io
import ipaddress
import json
import logging
import mimetypes
import os
import queue
import re
import select
import shutil
import signal
import smtplib
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

import numpy as np

log = logging.getLogger("homesec")

EX_CONFIG = 78  # the systemd unit does not restart the service on this exit code
DEFAULT_ENV_FILE = "/etc/homesec/homesec.env"
STATIC_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")  # one file name, no folders
MAX_VIEWERS = 4  # live views at the same time; every one costs the Pi a JPEG encode per frame
MODEL_NAME = "yolox_tiny.onnx"

# The 80 object classes the YOLOX model knows (COCO), in model order.
COCO_NAMES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
)


def default_static_dir() -> Path:
    """The web console files: the "static" folder next to this file, or where deploy.sh installs them."""
    here = Path(__file__).resolve().parent / "static"
    return here if here.is_dir() else Path("/usr/local/share/homesec/static")


def default_model_file() -> Path:
    """The person-check model: in "models" next to this file, or where deploy.sh installs it."""
    here = Path(__file__).resolve().parent / "models" / MODEL_NAME
    return here if here.is_file() else Path("/usr/local/share/homesec/models") / MODEL_NAME


class ConfigError(Exception):
    """A setting is missing or invalid."""


class CameraError(Exception):
    """The camera cannot be opened or gives no pictures."""


# --------------------------------------------------------------------------- settings


def parse_env_file(text: str) -> dict:
    """Parse KEY=value lines (# comments, optional quotes, optional "export ")."""
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def read_settings(env_file: Optional[str], environ: Mapping[str, str]) -> dict:
    """Settings from the env file (if any), overridden by real environment variables."""
    if env_file:
        candidates = [env_file]
    else:
        candidates = [environ.get("HOMESEC_ENV"), ".env", DEFAULT_ENV_FILE]
    settings = {}
    for candidate in candidates:
        if not candidate:
            continue
        try:
            settings = parse_env_file(Path(candidate).read_text(encoding="utf-8"))
            log.debug("settings read from %s", candidate)
            break
        except FileNotFoundError:
            if env_file:
                raise ConfigError(f"settings file {candidate} not found") from None
        except PermissionError:
            if candidate == ".env" and not env_file:
                # The optional ./.env in a folder the service user may not enter (your home folder):
                # skip it and use the real settings file.
                log.debug("cannot look for ./.env here (no permission), skipping it")
                continue
            raise ConfigError(
                f"no permission to read {candidate} (run as the service user: sudo -u homesec homesec ...)"
            ) from None
    settings.update(environ)
    return settings


def parse_areas(text: str, key: str = "MASK") -> tuple:
    """Rectangles in percent of the picture ("x0,y0,x1,y1; ..."), returned as fractions. Raises ConfigError."""
    rects = []
    for part in text.replace("|", ";").split(";"):
        if not part.strip():
            continue
        try:
            x0, y0, x1, y1 = (float(v) for v in part.split(","))
        except ValueError:
            raise ConfigError(f"{key} must look like 0,0,30,50; 70,0,100,20 (left,top,right,bottom in %), "
                              f"got {part.strip()!r}") from None
        if not (0 <= x0 < x1 <= 100 and 0 <= y0 < y1 <= 100):
            raise ConfigError(f"{key}: {part.strip()!r} needs 0 <= left < right <= 100 and 0 <= top < bottom <= 100")
        rects.append((x0 / 100, y0 / 100, x1 / 100, y1 / 100))
    return tuple(rects)


class _Reader:
    """Typed access to the settings, with clear error messages."""

    def __init__(self, settings: Mapping[str, str]):
        self._s = settings

    def text(self, key: str, default: str = "", legacy: tuple = (), strip: bool = True) -> str:
        for name in (key, *legacy):
            value = self._s.get(name)
            if value is not None and value.strip() != "":
                return value.strip() if strip else value
        return default

    def number(self, key: str, default, kind, minimum=None, maximum=None):
        raw = self.text(key)
        if raw == "":
            return default
        try:
            value = kind(raw)
        except ValueError:
            raise ConfigError(f"{key} must be a number, got {raw!r}") from None
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ConfigError(f"{key} must be between {minimum} and {maximum}, got {raw}")
        return value

    def choice(self, key: str, default: str, options: tuple) -> str:
        value = self.text(key, default).lower()
        if value not in options:
            raise ConfigError(f"{key} must be one of {', '.join(options)}, got {value!r}")
        return value

    def flag(self, key: str, default: bool) -> bool:
        value = self.text(key, "yes" if default else "no").lower()
        if value in ("yes", "true", "on", "1"):
            return True
        if value in ("no", "false", "off", "0"):
            return False
        raise ConfigError(f"{key} must be yes or no, got {value!r}")

    def areas(self, key: str) -> tuple:
        """Rectangles in percent of the picture: "x0,y0,x1,y1; x0,y0,x1,y1". Returned as fractions."""
        return parse_areas(self.text(key), key)

    def size(self, key: str, default: str) -> tuple:
        raw = self.text(key, default).lower()
        try:
            width, height = (int(part) for part in raw.split("x"))
        except ValueError:
            raise ConfigError(f"{key} must look like 1920x1080, got {raw!r}") from None
        if width < 64 or height < 64 or width % 2 or height % 2:
            raise ConfigError(f"{key} must be at least 64x64 with even numbers, got {raw}")
        return width, height


@dataclass(frozen=True)
class Config:
    mail_to: tuple
    mail_from: str
    mail_subject: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str = field(repr=False)  # secrets stay out of repr(), so they cannot end up in a log
    smtp_security: str
    smtp_timeout: int
    image_dir: Path
    camera: str
    video_device: str
    resolution: tuple
    detect_size: tuple
    fps: float
    buffer_count: int
    min_area: float
    max_area: float
    frames: int
    mask: tuple
    object_check: str
    objects: tuple
    object_confidence: float
    object_model: Path
    recheck: float
    keep_rejected: bool
    clip_before: float
    clip_after: float
    clip_fps: float
    clip_width: int
    record_objects: tuple
    visit_confidence: float
    record_min_area: float
    video_before: float
    video_after: float
    video_max: float
    video_fps: float
    video_kbps: int
    visit_keep_days: int
    alert_video: bool
    manual_record: bool
    record_seconds: int
    db_file: Path
    login: bool
    session_hours: int
    history_days: int
    tls: str
    tls_cert: Path
    tls_key: Path
    warmup: float
    cooldown: float
    keep_days: int
    jpeg_quality: int
    web_host: str
    web_port: int
    live_width: int
    live_fps: float
    live_quality: int
    web_url: str
    web_allowed_hosts: tuple
    static_dir: Path
    slack_webhook: str = field(repr=False)
    slack_channel: str
    ha_webhook: str = field(repr=False)   # Home Assistant webhook URL ("" = off)
    ha_verify_tls: bool
    watchdog: bool
    stall_seconds: float
    disk_low_gb: float
    backup_keep: int
    backup_dir: Path
    log_level: str

    @classmethod
    def from_settings(cls, settings: Mapping[str, str]) -> "Config":
        r = _Reader(settings)

        recipients = tuple(a.strip() for a in r.text("MAIL_TO", legacy=("EMAIL",)).split(",") if a.strip())
        if not recipients:
            raise ConfigError("MAIL_TO is not set (the address the pictures are mailed to)")
        if any("@" not in a for a in recipients):
            raise ConfigError(f"MAIL_TO has an invalid address: {', '.join(recipients)}")

        smtp_host = r.text("SMTP_HOST")
        if not smtp_host:
            raise ConfigError("SMTP_HOST is not set (for example smtp.gmail.com)")
        smtp_user = r.text("SMTP_USER")
        smtp_password = r.text("SMTP_PASSWORD", strip=False)
        if smtp_user and not smtp_password:
            raise ConfigError("SMTP_USER is set but SMTP_PASSWORD is not")
        security = r.choice("SMTP_SECURITY", "starttls", ("starttls", "ssl", "none"))
        default_port = 465 if security == "ssl" else 587
        mail_from = r.text("MAIL_FROM") or (smtp_user if "@" in smtp_user else f"homesec@{socket.gethostname()}")

        resolution = r.size("RESOLUTION", "1920x1080")
        detect_size = r.size("DETECT_SIZE", "320x240")
        if detect_size[0] > resolution[0] or detect_size[1] > resolution[1]:
            raise ConfigError("DETECT_SIZE must not be larger than RESOLUTION")

        slack_webhook = r.text("SLACK_WEBHOOK_URL")
        slack_channel = r.text("SLACK_CHANNEL")
        if slack_webhook and not slack_webhook.startswith("https://"):
            raise ConfigError("SLACK_WEBHOOK_URL must start with https://")
        if slack_channel and not slack_webhook:
            raise ConfigError("SLACK_CHANNEL is set but SLACK_WEBHOOK_URL is not")
        ha_webhook = r.text("HA_WEBHOOK_URL")
        if ha_webhook and not ha_webhook.startswith(("http://", "https://")):
            raise ConfigError("HA_WEBHOOK_URL must start with http:// or https://")
        db_path = Path(r.text("DB_FILE")) if r.text("DB_FILE") else Path(r.text("IMAGE_DIR", "/var/lib/homesec")) / "homesec.db"
        web_url = r.text("WEB_URL").rstrip("/")
        if web_url and not web_url.startswith(("http://", "https://")):
            raise ConfigError("WEB_URL must start with http:// or https://")
        allowed_hosts = tuple(h.strip().lower() for h in r.text("WEB_ALLOWED_HOSTS").split(",") if h.strip())
        static_dir = Path(r.text("STATIC_DIR")) if r.text("STATIC_DIR") else default_static_dir()

        min_area = r.number("MIN_AREA", 1.0, float, 0.1, 100)
        max_area = r.number("MAX_AREA", 60.0, float, 1, 100)
        if max_area <= min_area:
            raise ConfigError("MAX_AREA must be larger than MIN_AREA")
        if r.text("THRESHOLD"):
            log.warning("THRESHOLD is no longer used: movement is now measured as the part of the picture that "
                        "changed (MIN_AREA, in %). Remove THRESHOLD from the settings file.")
        objects = tuple(o.strip().lower() for o in r.text("OBJECTS", "person").split(",") if o.strip())
        unknown = [o for o in objects if o not in COCO_NAMES]
        if unknown or not objects:
            raise ConfigError(f"OBJECTS: unknown name(s) {', '.join(unknown) or '(empty)'}; use names like "
                              "person, cat, dog, car (the COCO object names)")
        object_model = Path(r.text("OBJECT_MODEL")) if r.text("OBJECT_MODEL") else default_model_file()
        record_objects = tuple(o.strip().lower() for o in r.text("RECORD_OBJECTS", "bird").split(",")
                               if o.strip() and o.strip().lower() != "none")
        unknown = [o for o in record_objects if o not in COCO_NAMES]
        if unknown:
            raise ConfigError(f"RECORD_OBJECTS: unknown name(s) {', '.join(unknown)}; use names like bird, cat, dog")
        both = [o for o in record_objects if o in objects]
        if both:
            raise ConfigError(f"{', '.join(both)} is in both OBJECTS (alert) and RECORD_OBJECTS (record); choose one")

        return cls(
            mail_to=recipients,
            mail_from=mail_from,
            mail_subject=r.text("MAIL_SUBJECT", legacy=("SUBJECT",)),  # empty: "Person detected" etc.
            smtp_host=smtp_host,
            smtp_port=r.number("SMTP_PORT", default_port, int, 1, 65535),
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_security=security,
            smtp_timeout=r.number("SMTP_TIMEOUT", 30, int, 1, 600),
            image_dir=Path(r.text("IMAGE_DIR", "/var/lib/homesec")),
            camera=r.choice("CAMERA", "auto", ("auto", "picamera2", "opencv")),
            video_device=r.text("VIDEO_DEVICE", "0"),
            resolution=resolution,
            detect_size=detect_size,
            fps=r.number("FPS", 5.0, float, 0.5, 30),
            buffer_count=r.number("BUFFER_COUNT", 3, int, 2, 12),
            min_area=min_area,
            max_area=max_area,
            frames=r.number("FRAMES", 3, int, 1, 100),
            mask=r.areas("MASK"),
            object_check=r.choice("OBJECT_CHECK", "auto", ("auto", "on", "off")),
            objects=objects,
            object_confidence=r.number("OBJECT_CONFIDENCE", 0.5, float, 0.05, 0.99),
            object_model=object_model,
            recheck=r.number("RECHECK", 2.0, float, 0, 600),
            keep_rejected=r.flag("KEEP_REJECTED", False),
            clip_before=r.number("CLIP_BEFORE", 3.0, float, 0, 10),
            clip_after=r.number("CLIP_AFTER", 2.0, float, 0, 10),
            clip_fps=r.number("CLIP_FPS", 2.0, float, 0.5, 10),
            clip_width=r.number("CLIP_WIDTH", 640, int, 0, 1920),  # 0 = no clip
            record_objects=record_objects,
            visit_confidence=r.number("VISIT_CONFIDENCE", 0.3, float, 0.05, 0.99),
            record_min_area=r.number("RECORD_MIN_AREA", 0.3, float, 0.1, 100),
            video_before=r.number("VIDEO_BEFORE", 3.0, float, 0, 10),
            video_after=r.number("VIDEO_AFTER", 7.0, float, 1, 120),
            video_max=r.number("VIDEO_MAX", 60.0, float, 5, 600),
            video_fps=r.number("VIDEO_FPS", 15.0, float, 1, 30),
            video_kbps=r.number("VIDEO_KBPS", 8000, int, 500, 25000),
            visit_keep_days=r.number("VISIT_KEEP_DAYS", 30, int, 1, 3650),
            alert_video=r.flag("ALERT_VIDEO", True),
            manual_record=r.flag("RECORD_BUTTON", True),  # the "Motion detected" record button in the console
            record_seconds=r.number("RECORD_SECONDS", 30, int, 15, 180),  # its default length
            db_file=db_path,
            login=r.flag("LOGIN", True),
            session_hours=r.number("SESSION_HOURS", 720, int, 1, 8760),  # 30 days with "keep me signed in"
            history_days=r.number("HISTORY_DAYS", 365, int, 0, 36500),  # the log outlives the files; 0 = forever
            tls=r.choice("TLS", "auto", ("auto", "on", "off")),
            tls_cert=Path(r.text("TLS_CERT", "/etc/homesec/tls/cert.pem")),
            tls_key=Path(r.text("TLS_KEY", "/etc/homesec/tls/key.pem")),
            warmup=r.number("WARMUP", 5.0, float, 0, 600),
            cooldown=r.number("COOLDOWN", 300.0, float, 1, 86400),
            keep_days=r.number("KEEP_DAYS", 7, int, 1, 3650),
            jpeg_quality=r.number("JPEG_QUALITY", 90, int, 10, 100),
            web_host=r.text("WEB_HOST", "0.0.0.0"),
            web_port=r.number("WEB_PORT", 8080, int, 0, 65535),  # 0 = no web page
            live_width=r.number("LIVE_WIDTH", 960, int, 160, 3840),      # the live view only; recordings keep RESOLUTION
            live_fps=r.number("LIVE_FPS", 12.0, float, 1, 30),
            live_quality=r.number("LIVE_QUALITY", 75, int, 10, 95),
            web_url=web_url,
            web_allowed_hosts=allowed_hosts,
            static_dir=static_dir,
            slack_webhook=slack_webhook,
            slack_channel=slack_channel,
            ha_webhook=ha_webhook,
            ha_verify_tls=r.flag("HA_VERIFY_TLS", True),
            watchdog=r.flag("WATCHDOG", True),
            stall_seconds=r.number("STALL_SECONDS", 60.0, float, 10, 3600),
            disk_low_gb=r.number("DISK_LOW_GB", 2.0, float, 0.1, 100000),
            backup_keep=r.number("BACKUP_KEEP", 7, int, 0, 365),  # nightly copies of the database; 0 = none
            backup_dir=Path(r.text("BACKUP_DIR")) if r.text("BACKUP_DIR") else db_path.parent / "backups",
            log_level=r.choice("LOG_LEVEL", "info", ("debug", "info", "warning", "error")),
        )

    @classmethod
    def load(cls, env_file: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> "Config":
        return cls.from_settings(read_settings(env_file, os.environ if environ is None else environ))


# ----------------------------------------------------------------------------- mail


def build_message(cfg: Config, image: Optional[Path] = None, subject: Optional[str] = None,
                  body: Optional[str] = None, extra: tuple = ()) -> EmailMessage:
    kinds = {".gif": ("image", "gif"), ".mp4": ("video", "mp4")}
    msg = EmailMessage()
    msg["Subject"] = subject or cfg.mail_subject or "Motion detected"
    msg["From"] = cfg.mail_from
    msg["To"] = ", ".join(cfg.mail_to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=socket.gethostname())
    msg.set_content(body or f"Motion detected on {socket.gethostname()} at {datetime.now():%Y-%m-%d %H:%M:%S}.")
    for attachment in ((image,) if image is not None else ()) + tuple(extra):
        maintype, subtype = kinds.get(attachment.suffix.lower(), ("image", "jpeg"))
        msg.add_attachment(attachment.read_bytes(), maintype=maintype, subtype=subtype, filename=attachment.name)
    return msg


def send_message(cfg: Config, msg: EmailMessage) -> None:
    """Send over SMTP with certificate checking. Raises OSError (incl. smtplib errors) on failure."""
    context = ssl.create_default_context()
    if cfg.smtp_security == "ssl":
        server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=cfg.smtp_timeout, context=context)
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=cfg.smtp_timeout)
    with server:
        if cfg.smtp_security == "starttls":
            server.starttls(context=context)
        if cfg.smtp_user:
            server.login(cfg.smtp_user, cfg.smtp_password)
        server.send_message(msg)


class _RetryWorker:
    """Delivers items from a background thread, with retries, so a slow server never blocks detection."""

    NAME = "worker"
    ATTEMPTS = 3
    RETRY_DELAYS = (10, 60)  # seconds before attempt 2 and 3

    def __init__(self, cfg: Config, sender: Callable):
        self._cfg = cfg
        self._send = sender
        self._queue: queue.Queue = queue.Queue()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._work, name=self.NAME, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, item) -> None:
        self._queue.put(item)

    def close(self, timeout: float = 30) -> None:
        """Finish the delivery in progress (without waiting for retries) and stop."""
        self._stopping.set()
        self._queue.put(None)
        self._thread.join(timeout)

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            self.deliver(item)

    def deliver(self, item) -> bool:
        for attempt in range(1, self.ATTEMPTS + 1):
            try:
                self._deliver_once(item)
                return True
            except OSError as exc:
                log.error("%s attempt %d/%d failed: %s", self.NAME, attempt, self.ATTEMPTS, exc)
            if attempt < self.ATTEMPTS and self._stopping.wait(self.RETRY_DELAYS[attempt - 1]):
                break
        log.error("giving up on %s", self._describe(item))
        return False

    def _deliver_once(self, item) -> None:
        raise NotImplementedError

    def _describe(self, item) -> str:
        return str(item)


@dataclass(frozen=True)
class Event:
    """One alert: the saved picture and why it was sent."""

    path: Path
    area: float = 0.0          # moving part of the picture, percent
    label: str = ""            # what the object check saw ("person"); empty without object check
    confidence: float = 0.0    # how sure the object check is, 0..1
    when: datetime = field(default_factory=datetime.now)
    clip: tuple = field(default=(), repr=False, compare=False)  # ((clock time, small RGB frame), ...)
    clip_t: float = 0.0        # clock time of the alert, to mark it in the clip
    clip_fps: float = 2.0
    video: Optional[Path] = None   # the alert video (MP4) being recorded, linked from the mail

    def headline(self) -> str:
        return f"{self.label.capitalize()} detected" if self.label else "Motion detected"

    def details(self) -> str:
        parts = [f"movement over {self.area:.1f}% of the picture"]
        if self.label:
            parts.insert(0, f"{self.label} {self.confidence:.0%} sure")
        return ", ".join(parts)


def web_scheme(cfg: Config) -> str:
    """https when the certificate is there (TLS=auto) or TLS=on."""
    if cfg.tls == "on" or (cfg.tls == "auto" and cfg.tls_cert.is_file()):
        return "https"
    return "http"


def console_link(cfg: Config, path: str = "/") -> str:
    host = socket.gethostname()
    return (cfg.web_url or f"{web_scheme(cfg)}://{host}.local:{cfg.web_port}") + path


def event_body(event: Event, clip: Optional[Path] = None, cfg: Optional[Config] = None) -> str:
    text = (f"{event.headline()} on {socket.gethostname()} at {event.when:%Y-%m-%d %H:%M:%S}\n"
            f"({event.details()}).")
    if clip is not None and event.clip:
        first, last = event.clip[0][0] - event.clip_t, event.clip[-1][0] - event.clip_t
        text += (f"\n\nThe animation ({clip.name}) runs from {-first:.0f} s before to {last:.0f} s after the alert; "
                 "frames from the alert on have a red border.")
    if event.video is not None:
        where = (console_link(cfg, f"/pictures/{event.video.name}") if cfg is not None and cfg.web_port
                 else str(event.video))
        text += ("\n\nThe full video, from a few seconds before the alert until the movement stops, is being "
                 f"recorded: {where} (ready when the movement has stopped).")
    return text


def write_clip(path: Path, event: Event) -> Path:
    """The frames around an alert as an animated GIF, with the time on each frame and a red border from
    the moment of the alert. Written under a temporary name first, so the web page never shows half."""
    from PIL import Image, ImageDraw, ImageFont

    height, width = event.clip[0][1].shape[:2]
    try:
        font = ImageFont.load_default(size=max(12, width // 36))
    except TypeError:  # Pillow before 10.1 has one small font only
        font = ImageFont.load_default()
    adaptive = getattr(Image, "Palette", Image).ADAPTIVE
    images = []
    for t, rgb in event.clip:
        image = Image.fromarray(rgb)
        draw = ImageDraw.Draw(image)
        offset = t - event.clip_t
        label = f"{event.when + timedelta(seconds=offset):%H:%M:%S}  {offset:+.1f}s"
        x0, y0, x1, y1 = draw.textbbox((6, 4), label, font=font)
        draw.rectangle((0, 0, x1 + 6, y1 + 4), fill=(0, 0, 0))
        draw.text((6, 4), label, fill=(255, 255, 255), font=font)
        if offset >= -1e-6:
            draw.rectangle((0, 0, width - 1, height - 1), outline=(230, 40, 40), width=max(3, width // 160))
        images.append(image.convert("P", palette=adaptive, colors=192))
    tmp = path.with_name(path.name + ".tmp")
    images[0].save(tmp, format="GIF", save_all=True, append_images=images[1:],
                   duration=int(1000 / event.clip_fps), loop=0)
    tmp.replace(path)
    return path


class Mailer(_RetryWorker):
    """Mails pictures."""

    NAME = "mail"

    def __init__(self, cfg: Config, sender: Callable = send_message):
        super().__init__(cfg, sender)

    def _deliver_once(self, event: Event) -> None:
        clip = None
        if event.clip:
            clip = event.path.with_suffix(".gif")
            if not clip.exists():  # made once, also when the mail is retried
                try:
                    write_clip(clip, event)
                except Exception as exc:  # no clip is better than no mail
                    log.warning("could not make the clip %s: %s", clip.name, exc)
                    clip = None
        msg = build_message(self._cfg, event.path, subject=self._cfg.mail_subject or event.headline(),
                            body=event_body(event, clip, self._cfg), extra=(clip,) if clip else ())
        self._send(self._cfg, msg)
        log.info("mailed %s to %s", event.path.name, ", ".join(self._cfg.mail_to))

    def _describe(self, event: Event) -> str:
        return f"{event.path.name} (the picture stays in {self._cfg.image_dir})"


# ---------------------------------------------------------------------------- slack


class SlackError(OSError):
    """Slack refused the message."""


def _slack_post(url: str, payload: dict, timeout: float = 10) -> None:
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, body = response.status, response.read(200).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:  # Slack explains itself in the body, e.g. "channel_not_found"
        raise SlackError(f"Slack answered {exc.code}: {exc.read(200).decode('utf-8', 'replace').strip()}") from None
    if status != 200 or body != "ok":
        raise SlackError(f"Slack answered {status}: {body}")


def post_slack(cfg: Config, text: str) -> None:
    """Post to the incoming webhook. The webhook URL is a secret and is never logged.

    Slack-app webhooks always post to the channel chosen when the webhook was created and may refuse
    a different one; legacy webhooks honour SLACK_CHANNEL. So if Slack complains about the channel,
    post again without it, and say so.
    """
    payload = {"text": text}
    if cfg.slack_channel:
        payload["channel"] = cfg.slack_channel
    try:
        _slack_post(cfg.slack_webhook, payload)
    except SlackError as exc:
        if "channel" not in payload or "channel" not in str(exc).lower():
            raise
        log.warning("Slack did not accept the channel %s (%s); posting to the channel the webhook was "
                    "created for instead", cfg.slack_channel, exc)
        _slack_post(cfg.slack_webhook, {"text": text})


def slack_text(cfg: Config, event: Event, video: bool = False) -> str:
    host = socket.gethostname()
    text = (f":rotating_light: *{event.headline()}* on `{host}` at {event.when:%Y-%m-%d %H:%M:%S} "
            f"({event.details()})")
    if cfg.web_port:
        base = cfg.web_url or f"{web_scheme(cfg)}://{host}.local:{cfg.web_port}"
        links = [f"<{base}/pictures/{event.path.name}|View picture>"]
        if video:  # ready when the movement has stopped
            links.append(f"<{base}/pictures/{event.path.stem}.mp4|View video>")
        elif cfg.clip_width:
            links.append(f"<{base}/pictures/{event.path.stem}.gif|View clip>")
        text += "\n" + "  ·  ".join(links + [f"<{base}/|Open console>"])
    return text


class SlackNotifier(_RetryWorker):
    """Posts motion alerts to Slack."""

    NAME = "slack"

    def __init__(self, cfg: Config, sender: Callable = post_slack):
        super().__init__(cfg, sender)

    def _deliver_once(self, text: str) -> None:
        self._send(self._cfg, text)
        log.info("posted to Slack%s", f" ({self._cfg.slack_channel})" if self._cfg.slack_channel else "")

    def _describe(self, text: str) -> str:
        return "the Slack message"


# ----------------------------------------------------------------- Home Assistant and notices


def post_ha(cfg: Config, payload: dict, timeout: float = 10) -> None:
    """POST an event to the Home Assistant webhook. The URL holds the webhook id (a secret): never logged."""
    context = None
    if cfg.ha_webhook.startswith("https://") and not cfg.ha_verify_tls:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    request = urllib.request.Request(cfg.ha_webhook, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            response.read(200)
    except urllib.error.HTTPError as exc:
        raise OSError(f"Home Assistant answered {exc.code}") from None


def ha_payload(cfg: Config, kind: str, label: str = "", **extra) -> dict:
    """What Home Assistant gets: an automation reads trigger.json.event, .label, ..."""
    host = socket.gethostname()
    payload = {"event": kind, "label": label, "host": host, "time": f"{datetime.now():%Y-%m-%d %H:%M:%S}"}
    payload.update(extra)
    name = payload.get("picture")
    if name and cfg.web_port:
        base = cfg.web_url or f"{web_scheme(cfg)}://{host}.local:{cfg.web_port}"
        payload["picture_url"] = f"{base}/pictures/{name}"
    return payload


class HomeAssistantNotifier(_RetryWorker):
    """Tells Home Assistant what homeSec sees, from a background thread like mail and Slack."""

    NAME = "homeassistant"

    def __init__(self, cfg: Config, sender: Callable = post_ha):
        super().__init__(cfg, sender)

    def _deliver_once(self, payload: dict) -> None:
        self._send(self._cfg, payload)
        log.info("told Home Assistant: %s %s", payload.get("event"), payload.get("label", ""))

    def _describe(self, payload: dict) -> str:
        return f"the Home Assistant message ({payload.get('event')})"


def plain_text(text: str) -> str:
    """A Slack message without its markup, for a mail."""
    text = re.sub(r":[a-z_]+:", "", text)
    return re.sub(r"[*`_]", "", text).strip()


def make_notifier(cfg: Config, slack: Callable = post_slack, mail: Callable = send_message) -> Callable:
    """A function that sends a short system message (the watchdog's): to Slack when it is set up, else by mail.
    Raises OSError when it cannot."""
    def notify(text: str) -> None:
        if cfg.slack_webhook:
            slack(cfg, text)
        else:
            body = plain_text(text)
            mail(cfg, build_message(cfg, None, subject=f"homeSec: {body.splitlines()[0][:60]}", body=body))
    return notify


# --------------------------------------------------------------------------- cameras


def describe_camera_error(exc: Exception, cfg: Config) -> str:
    """Turn a low-level camera exception into advice the user can act on."""
    if isinstance(exc, OSError) and exc.errno == errno.ENOMEM:
        return (
            f"the camera could not get enough contiguous memory (CMA) for {cfg.resolution[0]}x{cfg.resolution[1]} "
            f"pictures with {cfg.buffer_count} buffers. Lower RESOLUTION (try 1280x720) or BUFFER_COUNT in "
            "the settings file, or give the camera more CMA memory; see 'Out of camera memory' in the README."
        )
    return f"camera setup failed: {exc}"


def shrink_rgb(bgr: np.ndarray, width: int) -> np.ndarray:
    """A small RGB copy of a BGR picture (every n-th pixel; plenty for an alert clip)."""
    step = max(1, round(bgr.shape[1] / width))
    return np.ascontiguousarray(bgr[::step, ::step, 2::-1])


def jpeg_encoder() -> Optional[Callable]:
    """encode(bgr array, quality) -> JPEG bytes, with simplejpeg (comes with picamera2) or OpenCV."""
    try:
        import simplejpeg

        return lambda bgr, q: simplejpeg.encode_jpeg(bgr, quality=q, colorspace="BGR", fastdct=True)
    except ImportError:
        pass
    try:
        import cv2

        def encode(bgr, q):
            ok, data = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, q])
            if not ok:
                raise RuntimeError("JPEG encoding failed")
            return data.tobytes()
        return encode
    except ImportError:
        return None


class LiveFeed:
    """Smooth live view, apart from detection: the camera hands over a small copy of every frame
    (every n-th pixel of the main stream, so the recordings keep their full size), at most LIVE_FPS
    a second and only while someone watches; this thread turns the newest one into a JPEG for the
    page. Frames that arrive while it is still busy are skipped, never queued."""

    def __init__(self, hub, width: int, fps: float, quality: int, encode: Callable):
        self.hub = hub
        self.width = width
        self.interval = 1.0 / fps
        self.quality = quality
        self._encode = encode
        self._cond = threading.Condition()
        self._frame: Optional[np.ndarray] = None
        self._next = 0.0
        self._closed = False
        self._failed = False
        self.sent = 0
        self.last_sent = 0.0     # time.monotonic() of the last picture
        self._thread = threading.Thread(target=self._run, name="live", daemon=True)
        self._thread.start()

    def wants(self, now: float) -> bool:
        """Cheap check for the camera thread: is a frame needed right now?"""
        return self.hub.viewers > 0 and now >= self._next and not self._closed

    def offer(self, bgr: np.ndarray, now: float) -> None:
        """Called from the camera thread with the full-size picture (BGR); copies a small version."""
        step = max(1, round(bgr.shape[1] / self.width))
        small = np.ascontiguousarray(bgr[::step, ::step, :3])
        # keep the pace steady; after a pause start again from now
        self._next = self._next + self.interval if now - self._next < self.interval else now + self.interval
        with self._cond:
            self._frame = small
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._frame is not None or self._closed)
                if self._closed:
                    return
                frame, self._frame = self._frame, None
            try:
                self.hub.publish(self._encode(frame, self.quality))
                self.sent += 1
                self.last_sent = time.monotonic()
                self._failed = False
            except Exception as exc:  # the live view must never stop the alarm
                if not self._failed:
                    log.warning("live view picture failed: %s", exc)
                    self._failed = True

    def stalled(self, now: float, after: float = 3.0) -> bool:
        """No picture for a while although someone watches: the caller falls back to the old way."""
        return now - self.last_sent > after

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()


class VideoBuffer:
    """The last few seconds of video, encoded in hardware (H.264) and kept in memory, so a recording
    can start before the moment something was seen. open() writes them, and what follows, to an MP4
    until close(). Needs picamera2's CircularOutput2 and PyavOutput (python3-av).

    The buffer delays the output by `before` seconds, so a recording closed at time T ends at
    T - before: callers close `before` seconds after the last moment they want in the video.
    """

    def __init__(self, cam, before: float, kbps: int, fps: float):
        from picamera2.encoders import H264Encoder
        from picamera2.outputs import CircularOutput2, PyavOutput
        import av  # noqa: F401  (python3-av; PyavOutput imports it only when used)

        self._cam = cam
        self._pyav = PyavOutput
        self._circular = CircularOutput2(buffer_duration_ms=int(before * 1000))
        # a keyframe every second: a recording can only start at a keyframe
        self._encoder = H264Encoder(bitrate=kbps * 1000, iperiod=max(1, round(fps)), repeat=True)
        self._current: Optional[tuple] = None

    def start(self) -> None:
        self._cam.start_encoder(self._encoder, self._circular, name="main")

    @property
    def recording(self) -> bool:
        return self._current is not None

    def open(self, path: Path) -> None:
        part = path.with_name(path.name + ".part")  # renamed when complete, so the web page never shows half
        try:  # faststart: the index at the front, so a browser can play while it downloads
            output = self._pyav(str(part), format="mp4", options={"movflags": "+faststart"})
            self._circular.open_output(output)
        except Exception as exc:
            log.debug("mp4 with faststart failed (%s), trying without", exc)
            output = self._pyav(str(part), format="mp4")
            self._circular.open_output(output)
        output.error_callback = lambda exc: log.error("writing %s failed: %s", path.name, exc)
        self._current = (part, path)

    def close(self, target: Optional[Path] = None) -> Optional[Path]:
        """Finish the recording; it is saved as `target`, or the name given to open()."""
        if self._current is None:
            return None
        part, path = self._current
        self._current = None
        self._circular.close_output()
        if part.is_file() and part.stat().st_size > 0:
            path = target or path
            part.replace(path)
            return path
        part.unlink(missing_ok=True)
        return None

    def stop(self) -> None:
        self.close()
        self._cam.stop_encoder(self._encoder)


class PiCamera:
    """Raspberry Pi camera (ribbon cable, and USB cameras libcamera supports) via picamera2.

    Two streams: "main" (full size, saved as JPEG) and "lores" (small YUV420, used for detection;
    the first plane of YUV420 is the grey image, so no conversion is needed).
    """

    NAME = "picamera2"

    def __init__(self, cfg: Config):
        try:
            from picamera2 import Picamera2
        except ImportError as exc:
            raise CameraError(f"picamera2 is not installed ({exc}); run: sudo apt install python3-picamera2") from None
        try:
            self._cam = Picamera2()
        except Exception as exc:  # picamera2 raises RuntimeError and others
            raise CameraError(
                f"cannot open the camera: {exc}. Is it connected ('rpicam-hello --list-cameras'), "
                "or already used by another program (sudo systemctl stop homesec)?"
            ) from None
        self._cfg = cfg
        self._width, self._height = cfg.detect_size
        self.color_width = 0  # when set, read_gray also keeps a small colour copy in .color
        self.color: Optional[np.ndarray] = None
        self.video: Optional[VideoBuffer] = None
        # the video encoder also serves the record button and visits that are switched on later in the console
        video = cfg.alert_video or cfg.manual_record or cfg.object_check != "off"
        try:
            model = str(self._cam.camera_properties.get("Model", "")).upper()  # e.g. IMX477
        except Exception:  # not every camera reports a model
            model = ""
        self.label = f"{model} · picamera2" if model else self.NAME
        try:
            config = self._cam.create_video_configuration(
                main={"size": cfg.resolution, "format": "RGB888"},
                lores={"size": cfg.detect_size, "format": "YUV420"},
                # With visit videos the camera runs at up to VIDEO_FPS, but may slow down to FPS in the
                # dark (longer exposure); detection still looks at FPS frames per second.
                # The live view gets its frames from the same stream, up to LIVE_FPS.
                controls={"FrameDurationLimits": (int(1e6 / max(cfg.video_fps if video else 0, cfg.live_fps, cfg.fps)),
                                                  int(1e6 / cfg.fps))},
                # picamera2 default is 6; every buffer is a full picture in CMA memory. The video encoder
                # holds one more.
                buffer_count=cfg.buffer_count + (1 if video else 0),
            )
            self._cam.configure(config)
            self._cam.options["quality"] = cfg.jpeg_quality
            self._stride = self._cam.stream_configuration("lores")["stride"]
        except Exception as exc:
            self._release()
            raise CameraError(describe_camera_error(exc, cfg)) from None
        if video:
            try:
                self.video = VideoBuffer(self._cam, cfg.video_before, cfg.video_kbps, cfg.video_fps)
            except ImportError as exc:
                log.warning("no videos: %s (sudo apt install python3-av, or run ./deploy.sh)", exc)

    def _release(self) -> None:
        try:
            self._cam.close()
        except Exception as exc:  # already failing; do not hide the original error
            log.debug("closing the camera failed: %s", exc)

    def start(self) -> None:
        if self.video is not None:
            try:
                self.video.start()
            except Exception as exc:  # the alarm matters more than the videos
                log.warning("no videos: the video encoder did not start (%s)", exc)
                self.video = None
        try:
            self._cam.start()
        except Exception as exc:
            self._release()
            raise CameraError(describe_camera_error(exc, self._cfg)) from None

    def read_gray(self) -> np.ndarray:
        request = self._cam.capture_request()  # both streams of the same frame
        try:
            buf = request.make_buffer("lores")
            # "RGB888" arrives in B, G, R order
            self.color = shrink_rgb(request.make_array("main"), self.color_width) if self.color_width else None
        finally:
            request.release()
        plane = buf[: self._stride * self._height].reshape(self._height, self._stride)
        return np.ascontiguousarray(plane[:, : self._width])

    def capture(self, path: Path) -> None:
        self._cam.capture_file(str(path))

    def jpeg(self) -> bytes:
        """The current picture as JPEG bytes, for the live view."""
        buffer = io.BytesIO()
        self._cam.capture_file(buffer, format="jpeg")
        return buffer.getvalue()

    def attach_live(self, hub) -> Optional[LiveFeed]:
        """Feed the live view from every camera frame (a picamera2 callback), instead of a separate
        full-size capture per picture in the detection loop. None when no JPEG encoder is installed."""
        encode = jpeg_encoder()
        if encode is None:
            return None
        try:
            from picamera2 import MappedArray
        except ImportError:
            return None
        cfg = self._cfg
        feed = LiveFeed(hub, cfg.live_width, cfg.live_fps, cfg.live_quality, encode)

        def on_frame(request):
            now = time.monotonic()
            if not feed.wants(now):
                return
            try:
                with MappedArray(request, "main") as m:
                    feed.offer(m.array, now)
            except Exception as exc:  # never disturb the camera
                log.debug("live frame skipped: %s", exc)

        self._cam.post_callback = on_frame
        self.live = feed
        return feed

    def close(self) -> None:
        if getattr(self, "live", None) is not None:
            self.live.close()
        try:
            if self.video is not None:
                try:
                    self.video.stop()
                except Exception as exc:
                    log.warning("stopping the video encoder failed: %s", exc)
            self._cam.stop()
        finally:
            self._cam.close()


class UsbCamera:
    """USB webcam via OpenCV (python3-opencv)."""

    NAME = "opencv"
    label = "USB camera · opencv"

    def __init__(self, cfg: Config):
        try:
            import cv2
        except ImportError as exc:
            raise CameraError(f"OpenCV is not installed ({exc}); run: sudo apt install python3-opencv") from None
        self._cv2 = cv2
        self._detect_size = cfg.detect_size
        self._quality = cfg.jpeg_quality
        self._last = None
        self.color_width = 0
        self.color: Optional[np.ndarray] = None
        device = int(cfg.video_device) if cfg.video_device.isdigit() else cfg.video_device
        self._cap = cv2.VideoCapture(device)
        if not self._cap.isOpened():
            raise CameraError(f"cannot open USB camera {cfg.video_device} (check 'lsusb' and 'ls /dev/video*')")
        self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, cfg.resolution[0])
        self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg.resolution[1])
        self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    def start(self) -> None:
        pass

    def read_gray(self) -> np.ndarray:
        ok, frame = self._cap.read()
        if not ok or frame is None:
            raise CameraError("the USB camera returned no picture")
        self._last = frame
        self.color = shrink_rgb(frame, self.color_width) if self.color_width else None
        gray = self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2GRAY)
        return self._cv2.resize(gray, self._detect_size, interpolation=self._cv2.INTER_AREA)

    def capture(self, path: Path) -> None:
        if self._last is None:
            self.read_gray()
        if not self._cv2.imwrite(str(path), self._last, [self._cv2.IMWRITE_JPEG_QUALITY, self._quality]):
            raise CameraError(f"could not write {path}")

    def jpeg(self) -> bytes:
        """A fresh picture as JPEG bytes, for the live view."""
        self.read_gray()
        ok, data = self._cv2.imencode(".jpg", self._last, [self._cv2.IMWRITE_JPEG_QUALITY, self._quality])
        if not ok:
            raise CameraError("could not encode the picture")
        return data.tobytes()

    def close(self) -> None:
        self._cap.release()


def open_camera(cfg: Config):
    choice = cfg.camera
    if choice == "auto":
        choice = "opencv"
        try:
            from picamera2 import Picamera2

            if Picamera2.global_camera_info():
                choice = "picamera2"
        except Exception as exc:  # no picamera2 or no libcamera: fall back to a USB webcam
            log.debug("picamera2 not usable (%s), trying a USB webcam", exc)
    log.info("using camera backend %s", choice)
    return PiCamera(cfg) if choice == "picamera2" else UsbCamera(cfg)


# ------------------------------------------------------------------ motion detection


@dataclass(frozen=True)
class MotionResult:
    moving: bool                 # movement seen in enough successive frames
    area: float                  # largest moving region, percent of the watched picture
    changed: float               # all changed blocks together, percent
    box: Optional[tuple] = None  # (left, top, right, bottom) of the largest region, fractions 0..1
    reason: str = ""             # why nothing counts: "learning", "light change"
    active: float = 0.0          # part of the picture that changed since the previous frame, percent:
                                 # something is moving right now (someone standing still is not)


class MotionDetector:
    """Finds things that move, not light that changes.

    The small grey picture is halved (less noise) and cut into blocks of 8x8. Every block is compared
    with a background picture that slowly follows the scene. Per block, the brightness and any smooth
    light gradient are removed first, so only the pattern is compared (normalised correlation): a
    blue light on the wall, a lamp, the camera adjusting its exposure make the pattern brighter or
    darker but do not change it. A person walking in front of the wall does.

    Changed blocks that touch form a region. Movement is reported when the largest region covers at
    least min_area percent of the picture in `frames_needed` successive frames. When more than
    max_area percent changes at once (lights on/off, camera bumped), the background starts over.
    The noise level is measured continuously, so grain at night does not count as a pattern.
    """

    BLOCK = 8              # block size in pixels, after halving the detection picture
    TEXTURE = 2.5          # grey levels: flatter than this (or than 2.5x the noise) has no pattern
    MATCH = 0.5            # pattern correlation below this means the block changed
    ADAPT = 0.08           # background follows quiet blocks quickly (about 2.5 s at 5 fps)
    ADAPT_CHANGED = 0.02   # ... and changed blocks slowly (about 10 s), so a parked object fades in

    def __init__(self, min_area: float = 1.0, max_area: float = 60.0, frames_needed: int = 3,
                 mask: tuple = ()):
        self.min_area = min_area
        self.max_area = max_area
        self.frames_needed = frames_needed
        self.mask = tuple(mask)
        self.noise: Optional[float] = None
        self._bg: Optional[np.ndarray] = None
        self._hits = 0
        self._grid = (0, 0)
        self._watched: Optional[np.ndarray] = None
        self._basis: tuple = ()
        self._prev: Optional[np.ndarray] = None  # pattern of the previous frame

    def reset(self) -> None:
        self._bg = None
        self._prev = None
        self._hits = 0

    def set_mask(self, mask: tuple) -> None:
        """Change the ignored areas while running; the background starts over."""
        mask = tuple(tuple(m) for m in mask)
        if mask != self.mask:
            self.mask = mask
            self.reset()

    def _prepare(self, gray: np.ndarray) -> np.ndarray:
        g = gray.astype(np.float32)
        h, w = g.shape
        g = g[: h - h % 2, : w - w % 2]
        g = (g[0::2, 0::2] + g[1::2, 0::2] + g[0::2, 1::2] + g[1::2, 1::2]) * 0.25
        b = self.BLOCK
        h, w = g.shape
        return g[: h - h % b, : w - w % b]

    def _blocks(self, img: np.ndarray) -> np.ndarray:
        b = self.BLOCK
        rows, cols = img.shape[0] // b, img.shape[1] // b
        return img.reshape(rows, b, cols, b).transpose(0, 2, 1, 3).reshape(rows, cols, b * b)

    def _setup(self, img: np.ndarray) -> None:
        b = self.BLOCK
        rows, cols = img.shape[0] // b, img.shape[1] // b
        self._grid = (rows, cols)
        c = np.arange(b, dtype=np.float32) - (b - 1) / 2
        x, y = np.tile(c, b), np.repeat(c, b)
        self._basis = (x / np.dot(x, x), x, y / np.dot(y, y), y)
        watched = np.ones((rows, cols), bool)
        for x0, y0, x1, y1 in self.mask:  # MASK areas are ignored
            watched[int(y0 * rows):int(np.ceil(y1 * rows)), int(x0 * cols):int(np.ceil(x1 * cols))] = False
        self._watched = watched

    def _pattern(self, blocks: np.ndarray) -> np.ndarray:
        """Each block minus its mean brightness and its smooth slope: what is left is its pattern."""
        xs, x, ys, y = self._basis
        p = blocks - blocks.mean(axis=2, keepdims=True)
        p = p - (p @ xs)[..., None] * x
        return p - (p @ ys)[..., None] * y

    def update(self, gray: np.ndarray) -> MotionResult:
        img = self._prepare(gray)
        if self._bg is None or self._bg.shape != img.shape:
            self._setup(img)
            self._bg = img.copy()
            self._hits = 0
            self.noise = noise_level(img)
            return MotionResult(False, 0.0, 0.0, reason="learning")
        self.noise = 0.8 * self.noise + 0.2 * noise_level(img)
        cur = self._pattern(self._blocks(img))
        ref = self._pattern(self._blocks(self._bg))
        n = cur.shape[2]
        var_c = np.einsum("ijk,ijk->ij", cur, cur) / n
        var_r = np.einsum("ijk,ijk->ij", ref, ref) / n
        cov = np.einsum("ijk,ijk->ij", cur, ref) / n
        floor = max(self.TEXTURE, 2.5 * self.noise) ** 2
        # Only a block that shows a pattern now can show something new. A pattern that sank into the
        # dark and the noise (lights out), or a flat wall that stayed flat, is not movement.
        visible = var_c >= floor
        match = cov / np.sqrt(var_c * np.maximum(var_r, floor) + 1e-6)
        changed = visible & (match < self.MATCH) & self._watched
        active = 0.0
        if self._prev is not None:  # the same comparison with the previous frame instead of the background
            var_p = np.einsum("ijk,ijk->ij", self._prev, self._prev) / n
            cov_p = np.einsum("ijk,ijk->ij", cur, self._prev) / n
            match_p = cov_p / np.sqrt(var_c * np.maximum(var_p, floor) + 1e-6)
            now = ((var_c >= floor) | (var_p >= floor)) & (match_p < self.MATCH) & self._watched
            active = 100.0 * int(now.sum()) / max(1, int(self._watched.sum()))
        self._prev = cur

        rate = np.where(changed, self.ADAPT_CHANGED, self.ADAPT).astype(np.float32)
        b = self.BLOCK
        self._bg += np.repeat(np.repeat(rate, b, axis=0), b, axis=1) * (img - self._bg)

        total = max(1, int(self._watched.sum()))
        changed_pct = 100.0 * int(changed.sum()) / total
        if changed_pct > self.max_area:
            self._bg = img.copy()
            self._hits = 0
            return MotionResult(False, 0.0, changed_pct, reason="light change", active=active)
        size, box = largest_region(changed)
        area = 100.0 * size / total
        self._hits = self._hits + 1 if area >= self.min_area else 0
        moving = self._hits >= self.frames_needed
        if moving:
            self._hits = 0
        rows, cols = self._grid
        frac = None if box is None else (box[1] / cols, box[0] / rows, (box[3] + 1) / cols, (box[2] + 1) / rows)
        return MotionResult(moving, area, changed_pct, frac, active=active)


def noise_level(img: np.ndarray) -> float:
    """Camera noise (standard deviation in grey levels) estimated from the picture itself: the median
    of a 3x3 second-derivative filter. Smooth surfaces and soft light give about 0, grain does not,
    and the median ignores the few sharp edges."""
    lap = (img[:-2, :-2] - 2 * img[:-2, 1:-1] + img[:-2, 2:]
           - 2 * img[1:-1, :-2] + 4 * img[1:-1, 1:-1] - 2 * img[1:-1, 2:]
           + img[2:, :-2] - 2 * img[2:, 1:-1] + img[2:, 2:])
    return float(np.median(np.abs(lap))) * 1.4826 / 6.0


def largest_region(cells: np.ndarray) -> tuple:
    """Size and (row0, col0, row1, col1) of the largest group of touching True cells (8 neighbours)."""
    rows, cols = cells.shape
    seen = np.zeros_like(cells)
    best, best_box = 0, None
    for r0, c0 in zip(*np.nonzero(cells)):
        if seen[r0, c0]:
            continue
        seen[r0, c0] = True
        stack = [(r0, c0)]
        size, top, left, bottom, right = 0, r0, c0, r0, c0
        while stack:
            r, c = stack.pop()
            size += 1
            top, bottom, left, right = min(top, r), max(bottom, r), min(left, c), max(right, c)
            for rr in (r - 1, r, r + 1):
                for cc in (c - 1, c, c + 1):
                    if 0 <= rr < rows and 0 <= cc < cols and cells[rr, cc] and not seen[rr, cc]:
                        seen[rr, cc] = True
                        stack.append((rr, cc))
        if size > best:
            best, best_box = size, (int(top), int(left), int(bottom), int(right))
    return best, best_box


# ---------------------------------------------------------------------- object check


@dataclass(frozen=True)
class Found:
    label: str
    confidence: float
    box: tuple  # (left, top, right, bottom), fractions of the picture


class ObjectCheck:
    """Looks for a person (or other OBJECTS) in a picture with the YOLOX-tiny model via OpenCV.

    Run only when the motion detector reports movement: on the full picture and, when the movement
    is small, once more on a crop around it (far-away people are small). Optionally it also looks for
    `extra` objects (RECORD_OBJECTS, e.g. birds) that are recorded instead of alerted. Those are small
    and fast, so they get a tight square zoom on the movement and their own, lower confidence.
    The alert objects always win: a person next to a bird is an alert.
    """

    SIZE = 416  # model input, pixels

    def __init__(self, model: Path, objects: tuple = ("person",), confidence: float = 0.5,
                 extra: tuple = (), extra_confidence: float = 0.25):
        try:
            import cv2
        except ImportError as exc:
            raise ConfigError(f"the object check needs OpenCV ({exc}); run: sudo apt install python3-opencv") from None
        if not model.is_file():
            raise ConfigError(f"model file {model} not found; run ./deploy.sh again, which downloads it")
        self._cv2 = cv2
        try:
            self._net = cv2.dnn.readNetFromONNX(str(model))
        except Exception as exc:  # cv2.error
            raise ConfigError(f"cannot load the model {model}: {exc}") from None
        self.set_targets({o: confidence for o in objects}, {o: extra_confidence for o in extra})
        grids, strides = [], []
        for stride in (8, 16, 32):
            n = self.SIZE // stride
            xv, yv = np.meshgrid(np.arange(n), np.arange(n))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), stride))
        self._grid = np.concatenate(grids).astype(np.float32)
        self._stride = np.concatenate(strides).astype(np.float32)

    def set_targets(self, alert: dict, extra: dict) -> None:
        """What to look for, name -> the confidence that is needed. Called from the web page while the
        detection thread runs: both dictionaries are swapped in one assignment, so a check never sees half."""
        self._targets = (dict(alert), dict(extra))
        self.objects, self.extra = tuple(alert), tuple(extra)

    def _run(self, image: np.ndarray) -> tuple:
        """The model's raw answer for a BGR picture, plus what is needed to map boxes back."""
        cv2, size = self._cv2, self.SIZE
        h, w = image.shape[:2]
        scale = min(size / h, size / w)
        canvas = np.full((size, size, 3), 114, np.uint8)
        canvas[: int(h * scale), : int(w * scale)] = cv2.resize(image, (int(w * scale), int(h * scale)))
        self._net.setInput(cv2.dnn.blobFromImage(canvas))
        return self._net.forward()[0], scale, w, h  # rows: cx, cy, w, h, objectness, 80 class scores

    def _best(self, run: tuple, wanted: dict) -> Optional[Found]:
        """The best of the `wanted` objects (name -> confidence needed), or None."""
        out, scale, w, h = run
        if not wanted:
            return None
        names = tuple(wanted)
        ids = np.array([COCO_NAMES.index(n) for n in names])
        needed = np.array([wanted[n] for n in names], dtype=np.float32)
        scores = out[:, 4:5] * out[:, 5:][:, ids]
        row, col = np.unravel_index(int(np.argmax(scores / needed)), scores.shape)  # each against its own bar
        best = float(scores[row, col])
        if best < wanted[names[col]]:
            return None
        cx, cy = (out[row, :2] + self._grid[row]) * self._stride[row]
        bw, bh = np.exp(out[row, 2:4]) * self._stride[row]
        box = ((cx - bw / 2) / scale / w, (cy - bh / 2) / scale / h, (cx + bw / 2) / scale / w, (cy + bh / 2) / scale / h)
        return Found(names[col], best, tuple(float(min(1.0, max(0.0, v))) for v in box))

    def scan(self, image: np.ndarray, names: tuple) -> list:
        """How sure the model is of each of `names` in a BGR picture, for the settings page: a list of
        (name, score, box) for every name, whether or not it passes its bar."""
        run = self._run(image)
        found = []
        for name in names:
            best = self._best(run, {name: 1e-6})
            found.append((name, best.confidence if best else 0.0, best.box if best else None))
        return found

    @staticmethod
    def _crop(image: np.ndarray, near: tuple, factor: float, minimum: float, square: bool) -> tuple:
        """A crop around `near` (fractions), `factor` times its size, at least `minimum` of the picture."""
        h, w = image.shape[:2]
        x0, y0, x1, y1 = near
        cx, cy = (x0 + x1) / 2 * w, (y0 + y1) / 2 * h
        if square:  # in pixels: small things are compared at their real shape
            side = max(max((x1 - x0) * w, (y1 - y0) * h) * factor, minimum * min(w, h))
            half_w = half_h = side / 2
        else:
            side = max(max(x1 - x0, y1 - y0) * factor, minimum)
            half_w, half_h = side * w / 2, side * h / 2
        left, top = int(max(0, cx - half_w)), int(max(0, cy - half_h))
        right, bottom = int(min(w, cx + half_w)), int(min(h, cy + half_h))
        return image[top:bottom, left:right], (left, top, right, bottom)

    @staticmethod
    def _uncrop(found: Optional[Found], frame: tuple, w: int, h: int) -> Optional[Found]:
        if found is None:
            return None
        left, top, right, bottom = frame
        bx0, by0, bx1, by1 = found.box
        cw, ch = right - left, bottom - top
        box = ((left + bx0 * cw) / w, (top + by0 * ch) / h, (left + bx1 * cw) / w, (top + by1 * ch) / h)
        return Found(found.label, found.confidence, box)

    def find(self, image: np.ndarray, near: Optional[tuple] = None) -> Optional[Found]:
        h, w = image.shape[:2]
        alert, extra = self._targets  # a consistent pair, even if the page changes them meanwhile
        full = self._run(image)
        found = self._best(full, alert)
        if found is not None:
            return found
        small = near is not None and not (near[2] - near[0] > 0.5 and near[3] - near[1] > 0.5)
        if small:  # some room around the movement, at least a third of the picture
            crop, frame = self._crop(image, near, 2.5, 1 / 3, square=False)
            found = self._uncrop(self._best(self._run(crop), alert), frame, w, h)
            if found is not None:
                return found
        if not extra:
            return None
        found = self._best(full, extra)
        if found is None and small:  # tight zoom: a bird is a few dozen pixels in the full picture
            crop, frame = self._crop(image, near, 2.0, 0.12, square=True)
            found = self._uncrop(self._best(self._run(crop), extra), frame, w, h)
        if found is not None and near is not None and not overlaps(found.box, near):
            return None  # the model is less sure of these: it must be where the movement is
        return found

    def find_in_file(self, path: Path, near: Optional[tuple] = None) -> Optional[Found]:
        image = self._cv2.imread(str(path))
        if image is None:
            raise OSError(f"cannot read the picture {path}")
        return self.find(image, near)


def overlaps(box: tuple, near: tuple, margin: float = 0.5) -> bool:
    """Whether box touches `near` grown by `margin` of its size on every side (all fractions)."""
    x0, y0, x1, y1 = near
    gx, gy = (x1 - x0) * margin + 0.01, (y1 - y0) * margin + 0.01
    return box[0] <= x1 + gx and box[2] >= x0 - gx and box[1] <= y1 + gy and box[3] >= y0 - gy


def open_object_check(cfg: Config) -> Optional[ObjectCheck]:
    """The object check, or None when it is off. With OBJECT_CHECK=auto a missing OpenCV or model
    only gives a warning: then every movement is alerted, as before."""
    if cfg.object_check == "off":
        return None
    try:
        check = ObjectCheck(cfg.object_model, cfg.objects, cfg.object_confidence,
                            cfg.record_objects, cfg.visit_confidence)
    except ConfigError as exc:
        if cfg.object_check == "on":
            raise
        log.warning("object check not available (%s); alerting on every movement", exc)
        return None
    log.info("object check on: alerting only for %s%s (model %s)", ", ".join(cfg.objects),
             f", recording visits of {', '.join(cfg.record_objects)}" if cfg.record_objects else "",
             cfg.object_model.name)
    return check


def prune_visits(visit_dir: Path, keep_days: int) -> int:
    """Delete visit videos (and their picture and notes) older than keep_days, and stale half files."""
    now = time.time()
    removed = 0
    for path in [*visit_dir.glob("*.mp4"), *visit_dir.glob("*.jpg"), *visit_dir.glob("*.json"),
                 *visit_dir.glob("*.part")]:
        try:
            age = now - path.stat().st_mtime
            if age > keep_days * 86400 or (path.suffix == ".part" and age > 3600):
                path.unlink()
                removed += 1
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)
    return removed


def prune(image_dir: Path, keep_days: int) -> int:
    """Delete pictures older than keep_days so the SD card does not fill up."""
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for path in [*image_dir.glob("*.jpg"), *image_dir.glob("*.gif"), *image_dir.glob("*.mp4"), *image_dir.glob("*.json"),
                 *image_dir.glob("*.mp4.part"), *image_dir.glob("rejected/*.jpg")]:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)
    return removed


class ClipRecorder:
    """Keeps the last `before` seconds as small frames, and after an alert collects `after` seconds
    more; then hands the whole sequence over (to the mailer, which turns it into a GIF)."""

    def __init__(self, before: float, after: float, fps: float):
        self.before = before
        self.after = after
        self.interval = 1.0 / fps
        self._ring: deque = deque()
        self._next = float("-inf")
        self._open: list = []  # [until, frames, done]

    def due(self, t: float) -> bool:
        return t >= self._next

    def add(self, t: float, frame: np.ndarray) -> None:
        late = t - self._next
        self._next = self._next + self.interval if 0 <= late < self.interval else t + self.interval
        self._ring.append((t, frame))
        while self._ring and self._ring[0][0] < t - self.before - 1e-6:
            self._ring.popleft()
        for clip in self._open:
            clip[1].append((t, frame))
        self._finish([c for c in self._open if t >= c[0] - 1e-6])

    def start(self, t: float, done: Callable) -> None:
        clip = [t + self.after, list(self._ring), done]
        self._open.append(clip)
        if self.after <= 0:
            self._finish([clip])

    def flush(self) -> None:
        """Hand over the clips in progress as they are (when pausing or stopping)."""
        self._finish(list(self._open))

    def _finish(self, clips: list) -> None:
        for clip in clips:
            self._open.remove(clip)
            clip[2](tuple(clip[1]))


DETECTORS = ("motion", "person", "bird", "dog", "cat")  # what the settings page can switch
SENSITIVITY = ("low", "normal", "high")
SENS_FACTOR = {"low": 1.35, "normal": 1.0, "high": 0.65}  # times the bar a detector has to pass: higher = less sensitive


class Settings:
    """What the admin changes on the web page while the service runs: which detectors are on, and how
    sensitive each one is. The env file gives the starting values (OBJECTS, RECORD_OBJECTS, OBJECT_CHECK,
    MIN_AREA, ...); changes are kept in the database and win from then on.

    motion  plain movement that no detector recognised: an alert "Motion detected"
    person  alert, with a picture, a GIF and a video (OBJECTS)
    bird, dog, cat   a recorded visit, no alert (RECORD_OBJECTS); or an alert when listed in OBJECTS

    `version` goes up with every change, so the detection loop notices cheaply.
    """

    KEY = "detectors"
    MAIL_KEY = "mail"
    MASK_KEY = "mask"
    MAX_AREAS = 16

    def __init__(self, cfg: Config, store: Optional[Store] = None):
        self.cfg = cfg
        self.store = store
        self.version = 1
        self._lock = threading.Lock()
        self._d = {
            "motion": {"on": cfg.object_check == "off", "sens": "normal"},
            **{name: {"on": name in cfg.objects or name in cfg.record_objects, "sens": "normal"}
               for name in DETECTORS[1:]},
        }
        for name, d in self._d.items():  # who is told: mail and Slack, for what was always an alert
            alerting = name in ("motion", "person") or name in cfg.objects
            d["notify"] = {"mail": alerting, "slack": alerting}
        self._mail = True  # the master switch for alert mails (test mails and the watchdog's fallback are not alerts)
        saved_mail = store.load_setting(self.MAIL_KEY) if store is not None else None
        if isinstance(saved_mail, bool):
            self._mail = saved_mail
        self._mask = tuple(cfg.mask)  # MASK from the env file, until the console saves its own
        stored_mask = store.load_setting(self.MASK_KEY) if store is not None else None
        if isinstance(stored_mask, list):
            try:
                self._mask = tuple(self._clean_mask(stored_mask))
            except ValueError:
                log.warning("the saved ignore areas are not valid; using MASK from the settings file")
        saved = store.load_setting(self.KEY) if store is not None else None
        if isinstance(saved, dict):
            for name, values in saved.items():
                if name in self._d and isinstance(values, dict):
                    if isinstance(values.get("on"), bool):
                        self._d[name]["on"] = values["on"]
                    if values.get("sens") in SENSITIVITY:
                        self._d[name]["sens"] = values["sens"]
                    if isinstance(values.get("notify"), dict):
                        for channel in ("mail", "slack"):
                            if isinstance(values["notify"].get(channel), bool):
                                self._d[name]["notify"][channel] = values["notify"][channel]

    def action(self, name: str) -> str:
        """What a detector does when it sees something: alert, or record a visit."""
        if name in ("motion", "person") or name in self.cfg.objects:
            return "alert"
        return "alert" if any(self._d[name]["notify"].values()) else "record"

    def enabled(self, name: str) -> bool:
        return self._d[name]["on"]

    def sensitivity(self, name: str) -> str:
        return self._d[name]["sens"]

    @classmethod
    def _clean_mask(cls, rects) -> list:
        out = []
        for r in rects:
            try:
                x0, y0, x1, y1 = (float(v) for v in r)
            except (TypeError, ValueError):
                raise ValueError("an ignore area needs four numbers") from None
            if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
                raise ValueError("an ignore area must lie inside the picture")
            out.append((round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)))
        if len(out) > cls.MAX_AREAS:
            raise ValueError(f"at most {cls.MAX_AREAS} ignore areas")
        return out

    @property
    def mail_on(self) -> bool:
        return self._mail

    def set_mail(self, on: bool, by: str = "") -> None:
        """Send alert mails or not, for every detector. Slack and the console are not affected."""
        with self._lock:
            self._mail = bool(on)
            self.version += 1
        if self.store is not None:
            self.store.save_setting(self.MAIL_KEY, bool(on), by)

    def mask(self) -> tuple:
        """Parts of the picture where movement is ignored: (left, top, right, bottom) as fractions."""
        return self._mask

    def set_mask(self, rects, by: str = "") -> None:
        clean = self._clean_mask(rects)
        with self._lock:
            self._mask = tuple(clean)
            self.version += 1
        if self.store is not None:
            self.store.save_setting(self.MASK_KEY, [list(r) for r in clean], by)

    def notify(self, name: str) -> tuple:
        """(mail, slack): whether an alert of this detector is mailed and posted to Slack."""
        n = self._d.get(name, {}).get("notify")
        return (n["mail"], n["slack"]) if n else (True, True)

    def set(self, name: str, on: Optional[bool] = None, sens: Optional[str] = None, by: str = "",
            notify: Optional[dict] = None) -> None:
        if name not in self._d:
            raise ValueError(f"unknown detector {name}")
        if sens is not None and sens not in SENSITIVITY:
            raise ValueError(f"sensitivity must be one of {', '.join(SENSITIVITY)}")
        with self._lock:
            if on is not None:
                self._d[name]["on"] = bool(on)
            if sens is not None:
                self._d[name]["sens"] = sens
            for channel, value in (notify or {}).items():
                if channel in ("mail", "slack") and value is not None:
                    self._d[name]["notify"][channel] = bool(value)
            self.version += 1
            snapshot = {n: dict(v) for n, v in self._d.items()}
        if self.store is not None:
            self.store.save_setting(self.KEY, snapshot, by)

    def _confidence(self, name: str, base: float) -> float:
        return round(min(0.99, max(0.05, base * SENS_FACTOR[self.sensitivity(name)])), 3)

    def targets(self, action: str) -> dict:
        """The objects to look for with this action, name -> confidence needed."""
        base = self.cfg.object_confidence if action == "alert" else self.cfg.visit_confidence
        return {n: self._confidence(n, base) for n in DETECTORS[1:]
                if self.enabled(n) and self.action(n) == action}

    def bar(self, name: str) -> float:
        """How sure the model has to be before this detector counts."""
        return self._confidence(name, self.cfg.object_confidence if self.action(name) == "alert"
                                else self.cfg.visit_confidence)

    def min_area(self) -> float:
        """Smallest moving part of the picture (percent) that counts as movement."""
        return round(min(100.0, max(0.1, self.cfg.min_area * SENS_FACTOR[self.sensitivity("motion")])), 3)

    def public(self) -> dict:
        return {n: {"on": self.enabled(n), "sens": self.sensitivity(n), "action": self.action(n),
                    "notify": dict(self._d[n]["notify"])} for n in DETECTORS}


@dataclass
class Recording:
    """A video being recorded: an alert (until the movement stops) or a visit (while the visitor is seen)."""

    kind: str           # "alert", "visit" or "manual" (the record button)
    base: Path          # where it ends up, without suffix: 2026-11-10_073012 (.mp4, .jpg, .json)
    label: str
    confidence: float
    start: float        # clock times
    until: float
    event: Optional[Event] = None
    hold: float = 0.0   # a record request on the web page: film at least until then, whatever VIDEO_MAX says


class Watcher:
    """One detection step per camera frame; alerts with a picture and a video when something moves."""

    def __init__(self, cfg: Config, camera, mailer: Mailer,
                 clock: Callable = time.monotonic, now: Callable = datetime.now,
                 control: Optional["Control"] = None, slack: Optional["SlackNotifier"] = None,
                 check: Optional[ObjectCheck] = None, settings: Optional[Settings] = None,
                 ha: Optional["HomeAssistantNotifier"] = None):
        self.cfg = cfg
        self.ha = ha
        self.settings = settings if settings is not None else Settings(cfg)
        self.camera = camera
        self.mailer = mailer
        self.control = control
        self.slack = slack
        self.check = check
        self.last_score = 0.0  # moving part of the picture in percent, for the meter on the web page
        self.video = getattr(camera, "video", None)  # VideoBuffer, or None: no videos
        self.alert_videos = self.video is not None and cfg.alert_video
        self.rec: Optional[Recording] = None
        self.manual_until = 0.0              # clock time the record button's video runs until (0: none)
        self._manual: Optional[float] = None  # a request from the web page: seconds, waiting for the loop
        self._manual_lock = threading.Lock()
        self.detector = MotionDetector(cfg.min_area, cfg.max_area, cfg.frames, cfg.mask)
        self._applied = 0
        self._apply()
        # the animated GIF around the alert, for the mail (CLIP_*)
        self.recorder = ClipRecorder(cfg.clip_before, cfg.clip_after, cfg.clip_fps) if cfg.clip_width else None
        self._clock = clock
        self._now = now
        self._started = clock()
        self._last_trigger: Optional[float] = None
        self._last_check: Optional[float] = None
        self._was_paused = False

    def _apply(self) -> None:
        """Take over the detector settings from the settings page (cheap when nothing changed)."""
        s = self.settings
        if s.version == self._applied:
            return
        self._applied = s.version
        alert, record = s.targets("alert"), s.targets("record")
        if self.check is not None:
            self.check.set_targets(alert, record)
        self._record_on = bool(record) and self.video is not None and self.check is not None
        # without an object check every movement is an alert, whatever the switch says
        self._motion_on = s.enabled("motion") or self.check is None
        self._min_area = s.min_area()
        self.detector.set_mask(s.mask())
        # birds are small: with visits on, smaller movements are looked at too (the check decides)
        self.detector.min_area = min(self._min_area, self.cfg.record_min_area) if self._record_on else self._min_area
        log.info("detectors: motion %s (%.1f%%), %s", "on" if self._motion_on else "off", self._min_area,
                 ", ".join(f"{n} {c:.2f}" for n, c in {**alert, **record}.items()) or "no objects")

    @property
    def visits(self) -> bool:
        """Whether visitors (bird, dog, cat) are recorded right now."""
        return self._record_on

    @property
    def visit(self) -> Optional[Recording]:
        """The visit or record-button video being made, if any (for the web page)."""
        return self.rec if self.rec is not None and self.rec.kind in ("visit", "manual") else None

    def step(self) -> Optional[Path]:
        self._apply()
        t = self._clock()
        self._start_manual(t)
        # the video lags VIDEO_BEFORE seconds behind (it starts that early), so it is closed that much later
        if self.rec is not None and t >= self.rec.until + self.cfg.video_before:
            self._finish(t)
        if self.control is not None and self.control.paused:
            if not self._was_paused:
                log.info("detection paused")
                self._tell("detection", "paused")
                self._was_paused = True
                self.flush(keep_manual=True)
            self.last_score = 0.0
            return None  # frames are not even read
        if self._was_paused:
            log.info("detection resumed")
            self._tell("detection", "resumed")
            self._was_paused = False
            self.detector.reset()  # the background is stale
        grab = self.recorder is not None and self.recorder.due(t)
        if grab:
            self.camera.color_width = self.cfg.clip_width
        try:
            gray = self.camera.read_gray()
        finally:
            if grab:
                self.camera.color_width = 0
        frame = getattr(self.camera, "color", None) if grab else None
        if frame is not None:
            self.recorder.add(t, frame)
        result = self.detector.update(gray)
        self.last_score = result.area
        if result.reason == "light change":
            log.debug("light change over %.0f%% of the picture ignored", result.changed)
        alert_running = self.rec is not None and self.rec.kind == "alert"
        if alert_running and result.active >= self.detector.min_area:
            self._extend(t)  # an alert video runs until the movement has stopped
        if not result.moving:
            return None
        if t - self._started < self.cfg.warmup:
            log.debug("movement (%.1f%%) ignored during warm-up", result.area)
            return None
        if alert_running:
            return None  # being filmed already; nothing more to decide
        cooldown = self._last_trigger is not None and t - self._last_trigger < self.cfg.cooldown
        if cooldown and not self.visits:
            log.debug("movement (%.1f%%) ignored, cooldown active", result.area)
            return None
        if self.check is not None and self._last_check is not None and t - self._last_check < self.cfg.recheck:
            return None  # checked a moment ago; do not keep the CPU busy during a long light show
        stamp = self._now()
        path = self.cfg.image_dir / f"{stamp:%Y-%m-%d_%H%M%S}.jpg"
        self.camera.capture(path)
        found = None
        if self.check is not None:
            self._last_check = t
            try:
                found = self.check.find_in_file(path, result.box)
            except Exception as exc:  # a failing check must not silence the alarm
                log.error("object check failed (%s); alerting anyway", exc)
            else:
                if found is not None and self.settings.action(found.label) == "record":
                    self._seen_visitor(t, path, found)
                    return None
                if found is None:
                    if result.area < self._min_area:  # smaller ones are only looked at for visitors
                        log.debug("small movement (%.1f%%), nothing recognised", result.area)
                        self._reject(path)
                        return None
                    if not self._motion_on:
                        log.info("movement over %.1f%% of the picture, but no %s seen: no alert",
                                 result.area, " or ".join(self.check.objects) or "object")
                        self._reject(path)
                        return None
                    # plain movement, and "motion" is switched on: an alert without a label
        if cooldown:  # a person again, within the cooldown: no new alert
            log.debug("%s seen again (%.1f%%), cooldown active", found.label if found else "movement", result.area)
            path.unlink(missing_ok=True)
            return None
        event = Event(path, result.area, found.label if found else "", found.confidence if found else 0.0, stamp)
        self._alert(t, event)
        return path

    # ---- alerts
    @staticmethod
    def _notes(base: Path, **values) -> None:
        """Small JSON notes next to an alert or visit (what was seen, how sure, video length), for the console."""
        path = base.with_suffix(".json")
        try:
            notes = json.loads(path.read_text()) if path.exists() else {}
        except (OSError, ValueError):
            notes = {}
        notes.update(values)
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(notes))
            tmp.replace(path)  # a rename changes the folder's mtime: the database notices
        except OSError as exc:
            log.warning("could not save the notes %s: %s", path.name, exc)

    def _alert(self, t: float, event: Event) -> None:
        cfg = self.cfg
        self._notes(event.path.with_suffix(""), label=event.label or "motion",
                    confidence=round(event.confidence, 2), area=round(event.area, 1))
        self._last_trigger = t
        log.info("%s (%s), saved %s", event.headline().lower(), event.details(), event.path.name)
        filming = self.alert_videos and self._film_alert(t, event)
        if filming:  # the mail links to it; the video itself is watched in the console
            event = replace(event, video=event.path.with_suffix(".mp4"))
        to_mail, to_slack = self.settings.notify(event.label or "motion")  # the detector's own choice
        if to_mail and not self.settings.mail_on:  # the master switch on the Settings tab
            to_mail = False
            log.info("alert mail not sent: mails are switched off in the settings")
        self._tell("alert", event.label or "motion", confidence=round(event.confidence, 2),
                   area=round(event.area, 1), picture=event.path.name)
        if self.recorder is not None:  # the mail goes out when the GIF is complete, CLIP_AFTER seconds on
            def clip_ready(frames, e=event, send=to_mail):
                ready = replace(e, clip=frames, clip_t=t, clip_fps=cfg.clip_fps)
                if send:
                    self.mailer.submit(ready)
                else:  # no mail, but the clip is still kept for the console (and the Slack link)
                    threading.Thread(target=self._keep_clip, args=(ready,), name="clip", daemon=True).start()
            self.recorder.start(t, clip_ready)
        elif to_mail:
            self.mailer.submit(event)
        if self.slack is not None and to_slack:  # Slack straight away
            self.slack.submit(slack_text(cfg, event, video=filming))
        if not (to_mail or to_slack):
            log.info("no mail or Slack for %s (switched off for this detector)", event.label or "motion")
        prune(cfg.image_dir, cfg.keep_days)

    @staticmethod
    def _keep_clip(event: Event) -> None:
        try:
            write_clip(event.path.with_suffix(".gif"), event)
        except Exception as exc:
            log.warning("could not make the clip %s: %s", event.path.name, exc)

    def _tell(self, kind: str, label: str = "", **extra) -> None:
        """Tell Home Assistant (when it is set up); never raises."""
        if self.ha is not None:
            self.ha.submit(ha_payload(self.cfg, kind, label, **extra))

    def _film_alert(self, t: float, event: Event) -> bool:
        cfg = self.cfg
        base = event.path.with_suffix("")
        rec = self.rec
        if rec is not None and rec.kind == "manual":
            return False  # the record button's video goes on as it is; the alert is the picture and the GIF
        if rec is not None:  # a visit was being filmed: it becomes the alert video
            rec.base.with_suffix(".jpg").unlink(missing_ok=True)
            rec.kind, rec.base, rec.event = "alert", base, event
            rec.label, rec.confidence = event.label, event.confidence
            self._extend(t)
            log.info("the %s video continues as the alert video %s.mp4", "visit", base.name)
            return True
        try:
            self.video.open(base.with_suffix(".mp4"))
        except Exception as exc:
            log.error("could not start the alert video (%s); mailing the picture now", exc)
            return False
        self.rec = Recording("alert", base, event.label, event.confidence, t, t + cfg.video_after, event)
        return True

    def _extend(self, t: float) -> None:
        rec = self.rec
        if rec.kind == "manual":
            return  # exactly as long as it was asked for
        rec.until = max(rec.hold, min(rec.start + self.cfg.video_max, max(rec.until, t + self.cfg.video_after)))

    # ---- the record button on the web page
    def request_record(self, seconds: int) -> Optional[str]:
        """Called from the web thread. Returns why it cannot be done, or None when the loop will start it."""
        if self.video is None:
            return "videos are not available on this camera (see the log: python3-av, ALERT_VIDEO, RECORD_BUTTON)"
        with self._manual_lock:
            if self._manual is not None or self.manual_until > self._clock():
                return "already recording"
            self._manual = float(seconds)
        return None

    def manual_state(self) -> dict:
        with self._manual_lock:
            pending = self._manual is not None
        left = max(0.0, self.manual_until - self._clock())
        return {"state": "starting" if pending else "recording" if left > 0 else "idle", "remaining": round(left, 1)}

    def _start_manual(self, t: float) -> None:
        with self._manual_lock:
            seconds, self._manual = self._manual, None
        if seconds is None or self.video is None:
            return
        until = t + seconds
        if self.rec is not None:  # an alert or a visit is being filmed: it just goes on for at least as long
            self.rec.hold = max(self.rec.hold, until)
            self.rec.until = max(self.rec.until, until)
            self.manual_until = until
            log.info("record button: the %s video now runs for at least %d s", self.rec.kind, seconds)
            return
        stamp = self._now()
        visit_dir = self.cfg.image_dir / "visits"
        base = visit_dir / f"{stamp:%Y-%m-%d_%H%M%S}"
        try:
            visit_dir.mkdir(exist_ok=True)
            self.video.open(base.with_suffix(".mp4"))
        except Exception as exc:
            log.error("could not start the recording: %s", exc)
            return
        try:
            self.camera.capture(base.with_suffix(".jpg"))  # the thumbnail
        except Exception as exc:
            log.debug("no thumbnail for %s: %s", base.name, exc)
        self.rec = Recording("manual", base, "manual", 1.0, t, until, hold=until)
        self._tell("recording", "manual", seconds=round(seconds))
        self.manual_until = until
        log.info("recording %s.mp4 for %d s (record button)", base.name, seconds)

    # ---- visits (RECORD_OBJECTS): a video, no alert
    def _seen_visitor(self, t: float, path: Path, found: Found) -> None:
        cfg = self.cfg
        if self.rec is not None:  # still there: keep recording, up to VIDEO_MAX
            self._extend(t)
            self.rec.confidence = max(self.rec.confidence, found.confidence)
            path.unlink(missing_ok=True)
            return
        visit_dir = cfg.image_dir / "visits"
        base = visit_dir / path.stem
        try:
            visit_dir.mkdir(exist_ok=True)
            self.video.open(base.with_suffix(".mp4"))
            path.replace(base.with_suffix(".jpg"))  # the moment it was recognised, as a thumbnail
        except Exception as exc:
            log.error("could not start the visit video: %s", exc)
            path.unlink(missing_ok=True)
            return
        self.rec = Recording("visit", base, found.label, found.confidence, t, t + cfg.video_after)
        self._tell("visit", found.label, confidence=round(found.confidence, 2))
        log.info("%s visiting (%.0f%% sure): recording %s.mp4", found.label, found.confidence * 100, base.name)
        prune_visits(visit_dir, cfg.visit_keep_days)

    def _finish(self, t: float) -> None:
        rec, self.rec = self.rec, None
        if rec.hold:
            self.manual_until = 0.0
        # the video covers start - VIDEO_BEFORE .. until (or less, when closed early)
        seconds = round(min(t - self.cfg.video_before, rec.until) - rec.start + self.cfg.video_before)
        try:
            video = self.video.close(rec.base.with_suffix(".mp4"))
        except Exception as exc:
            log.error("could not finish the video %s.mp4: %s", rec.base.name, exc)
            video = None
        if rec.kind == "alert":
            if video is None:
                log.warning("the alert video %s.mp4 came out empty", rec.base.name)
            else:
                log.info("alert video saved: %s (about %d s, %.1f MB)", video.name, seconds, video.stat().st_size / 1e6)
                self._notes(rec.base, seconds=seconds)
            return
        if video is None:
            log.warning("the visit video %s.mp4 came out empty", rec.base.name)
            rec.base.with_suffix(".jpg").unlink(missing_ok=True)
            return
        self._notes(rec.base, label=rec.label, confidence=round(rec.confidence, 2), seconds=seconds)
        log.info("%s video saved: %s (about %d s, %.1f MB)", "manual" if rec.kind == "manual" else f"{rec.label} visit",
                 video.name, seconds, video.stat().st_size / 1e6)
        if rec.kind == "manual":
            self.manual_until = 0.0

    def flush(self, keep_manual: bool = False) -> None:
        """Send alerts whose GIF is still being made, and finish a video now (pause, shutdown).
        Pausing detection does not stop a recording that was asked for with the record button."""
        if self.recorder is not None:
            self.recorder.flush()
        if self.rec is not None and not (keep_manual and self.rec.hold):
            self._finish(self._clock())

    def _reject(self, path: Path) -> None:
        """Keep the picture of a rejected movement in rejected/ (KEEP_REJECTED=yes), else delete it."""
        try:
            if self.cfg.keep_rejected:
                target = path.parent / "rejected"
                target.mkdir(exist_ok=True)
                path.replace(target / path.name)
            else:
                path.unlink()
        except OSError as exc:
            log.warning("could not move or remove %s: %s", path.name, exc)


# --------------------------------------------------------------------------- database


USER_NAME = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
SCRYPT = (2 ** 14, 8, 1)  # n, r, p: about 16 MB and 0.1 s per check on a Pi 4


def hash_password(password: str) -> str:
    """scrypt with a random salt, stored as scrypt$n$r$p$salt$hash; never the password itself."""
    n, r, p = SCRYPT
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return "$".join(["scrypt", str(n), str(r), str(p), base64.b64encode(salt).decode(), base64.b64encode(digest).decode()])


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        check = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                               dklen=len(base64.b64decode(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(check, base64.b64decode(digest))


def token_hash(token: str) -> str:
    """Sessions are stored hashed: a stolen database does not give working cookies."""
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    """The SQLite database (one file, IMAGE_DIR/homesec.db): the index of all events and their files, plus
    users, sessions and an audit log. The pictures and videos stay files on disk; the database follows
    the disk (sync) and keeps the history of events whose files are long gone.

    One connection, shared by the web threads and the detection loop behind a lock; WAL mode, so reads
    do not wait for writes."""

    VERSION = 3
    SCHEMA = (
        """CREATE TABLE events (
             id INTEGER PRIMARY KEY,
             folder TEXT NOT NULL,              -- alerts, visits, rejected
             stem TEXT NOT NULL,                -- 2026-11-11_014202
             label TEXT NOT NULL DEFAULT '',    -- person, bird, motion, ...
             confidence REAL,
             area REAL,
             seconds INTEGER,                   -- video length
             started_at TEXT NOT NULL,          -- local time, 2026-11-11 01:42:02
             created_at TEXT NOT NULL,
             deleted_at TEXT,                   -- set when all its files are gone; the row stays as history
             deleted_by TEXT,                   -- why: "deleted by jan", "older than 7 days", ...
             UNIQUE (folder, stem))""",
        "CREATE INDEX events_started ON events (started_at)",
        """CREATE TABLE files (
             id INTEGER PRIMARY KEY,
             event_id INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
             name TEXT NOT NULL,
             kind TEXT NOT NULL,                -- jpg, gif, mp4
             bytes INTEGER NOT NULL,
             created_at TEXT NOT NULL,
             deleted_at TEXT,
             deleted_by TEXT,
             UNIQUE (event_id, name))""",
        """CREATE TABLE users (
             id INTEGER PRIMARY KEY,
             name TEXT NOT NULL UNIQUE COLLATE NOCASE,
             password TEXT NOT NULL,            -- scrypt hash, never the password
             role TEXT NOT NULL DEFAULT 'admin',
             created_at TEXT NOT NULL,
             last_login TEXT)""",
        """CREATE TABLE sessions (
             token TEXT PRIMARY KEY,            -- sha256 of the cookie value
             user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
             created_at TEXT NOT NULL,
             expires_at TEXT NOT NULL,
             last_seen TEXT NOT NULL,
             ip TEXT,
             agent TEXT)""",
        """CREATE TABLE audit (
             id INTEGER PRIMARY KEY,
             at TEXT NOT NULL,
             user TEXT,
             ip TEXT,
             action TEXT NOT NULL,              -- login, login_failed, logout, delete, cleanup, detection, ...
             detail TEXT)""",
        """CREATE TABLE settings (
             key TEXT PRIMARY KEY,              -- what the settings page changed: detectors, ...
             value TEXT NOT NULL,               -- JSON
             changed_at TEXT NOT NULL,
             changed_by TEXT)""",
    )

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        try:
            os.chmod(path, 0o600)  # password hashes and sessions: for the service user only
        except OSError:
            pass

    @staticmethod
    def now() -> str:
        return f"{datetime.now():%Y-%m-%d %H:%M:%S}"

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > self.VERSION:
            raise ConfigError(f"{self.path} is from a newer homeSec (database version {version}); update homeSec")
        if version < 1:
            with self.tx() as db:
                for statement in self.SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={self.VERSION}")
            log.info("database created: %s", self.path)
            return
        if version < 2:  # 2: why the files went
            with self.tx() as db:
                db.execute("ALTER TABLE events ADD COLUMN deleted_by TEXT")
                db.execute("ALTER TABLE files ADD COLUMN deleted_by TEXT")
                db.execute("PRAGMA user_version=2")
            log.info("database updated to version 2: %s", self.path)
        if version < 3:  # 3: settings changed on the web page
            with self.tx() as db:
                db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                           "changed_at TEXT NOT NULL, changed_by TEXT)")
                db.execute("PRAGMA user_version=3")
            log.info("database updated to version 3: %s", self.path)

    @contextmanager
    def tx(self):
        """A transaction: everything inside is saved together, or not at all."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def rows(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- events and files
    def sync(self, scanned: list, folders: tuple = (), why: Optional[Callable] = None) -> tuple:
        """Make the database match the disk. `scanned` is what scan_disk() found (in `folders`, or all).
        New events and files are added, changed ones updated, missing ones marked deleted, with
        why(folder, stem, started_at) as the reason. Returns (events added, events marked deleted)."""
        now = self.now()
        added = gone = 0
        reason = why or (lambda folder, stem, started: "gone from disk")
        with self.tx() as db:
            seen = set()
            for e in scanned:
                seen.add((e["folder"], e["stem"]))
                row = db.execute("SELECT id, deleted_at FROM events WHERE folder = ? AND stem = ?",
                                 (e["folder"], e["stem"])).fetchone()
                if row is None:
                    cur = db.execute(
                        "INSERT INTO events (folder, stem, label, confidence, area, seconds, started_at, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (e["folder"], e["stem"], e["label"], e["confidence"], e.get("area"), e["seconds"],
                         f"{e['date']} {e['time']}", now))
                    event_id = cur.lastrowid
                    added += 1
                else:
                    event_id = row["id"]
                    db.execute("UPDATE events SET label = ?, confidence = ?, area = COALESCE(?, area), seconds = ?, "
                               "deleted_at = NULL, deleted_by = NULL WHERE id = ?",
                               (e["label"], e["confidence"], e.get("area"), e["seconds"], event_id))
                names = []
                for f in e["files"]:
                    names.append(f["name"])
                    db.execute("INSERT INTO files (event_id, name, kind, bytes, created_at) VALUES (?, ?, ?, ?, ?) "
                               "ON CONFLICT (event_id, name) DO UPDATE SET bytes = excluded.bytes, deleted_at = NULL, deleted_by = NULL",
                               (event_id, f["name"], f["kind"], f["bytes"], now))
                marks = ",".join("?" * len(names))
                if db.execute(f"SELECT 1 FROM files WHERE event_id = ? AND deleted_at IS NULL AND name NOT IN ({marks})",
                              (event_id, *names)).fetchone():
                    db.execute(f"UPDATE files SET deleted_at = ?, deleted_by = ? WHERE event_id = ? AND deleted_at IS NULL "
                               f"AND name NOT IN ({marks})",
                               (now, reason(e["folder"], e["stem"], f"{e['date']} {e['time']}"), event_id, *names))
            where = f"AND folder IN ({','.join('?' * len(folders))})" if folders else ""
            for row in db.execute(f"SELECT id, folder, stem, started_at FROM events WHERE deleted_at IS NULL {where}",
                                  tuple(folders)).fetchall():
                if (row["folder"], row["stem"]) not in seen:
                    why_gone = reason(row["folder"], row["stem"], row["started_at"])
                    db.execute("UPDATE events SET deleted_at = ?, deleted_by = ? WHERE id = ?", (now, why_gone, row["id"]))
                    db.execute("UPDATE files SET deleted_at = ?, deleted_by = ? WHERE event_id = ? AND deleted_at IS NULL",
                               (now, why_gone, row["id"]))
                    gone += 1
        return added, gone

    def catalog(self) -> list:
        """The events whose files are still there, newest first, with their files."""
        events = self.rows("SELECT * FROM events WHERE deleted_at IS NULL ORDER BY started_at DESC, id DESC")
        files: dict = {}
        for f in self.rows("SELECT event_id, name, kind, bytes FROM files WHERE deleted_at IS NULL"):
            files.setdefault(f["event_id"], []).append(f)
        gone: dict = {}
        for f in self.rows("SELECT f.event_id, f.name, f.kind, f.bytes, f.deleted_at, f.deleted_by FROM files f "
                           "JOIN events e ON e.id = f.event_id WHERE e.deleted_at IS NULL AND f.deleted_at IS NOT NULL"):
            gone.setdefault(f["event_id"], []).append(f)
        out = []
        order = {"mp4": 0, "jpg": 1, "gif": 2}
        for e in events:
            fs = sorted(files.get(e["id"], []), key=lambda f: order.get(f["kind"], 9))
            if not fs:
                continue
            out.append({**e, "files": fs, "gone": gone.get(e["id"], [])})
        return out

    def deleted(self, limit: int = 300) -> tuple:
        """The log of events whose files are all gone, newest deletion first: (events, how many in all)."""
        total = self.rows("SELECT COUNT(*) AS n, COALESCE(SUM(b), 0) AS bytes FROM (SELECT SUM(f.bytes) AS b FROM events e "
                          "LEFT JOIN files f ON f.event_id = e.id WHERE e.deleted_at IS NOT NULL GROUP BY e.id)")[0]
        events = self.rows("SELECT * FROM events WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC, started_at DESC "
                           "LIMIT ?", (limit,))
        files: dict = {}
        if events:
            ids = [e["id"] for e in events]
            for f in self.rows(f"SELECT event_id, name, kind, bytes, deleted_at, deleted_by FROM files "
                               f"WHERE event_id IN ({','.join('?' * len(ids))})", tuple(ids)):
                files.setdefault(f["event_id"], []).append(f)
        order = {"mp4": 0, "jpg": 1, "gif": 2}
        return ([{**e, "gone": sorted(files.get(e["id"], []), key=lambda f: order.get(f["kind"], 9))} for e in events],
                total)

    def prune_history(self, days: int) -> int:
        """Forget deleted events (and audit lines) older than `days` days; drop expired sessions.
        days 0 keeps the history forever. Returns how many events were forgotten."""
        now = self.now()
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            if not days:
                return 0
            cutoff = f"{datetime.now() - timedelta(days=days):%Y-%m-%d %H:%M:%S}"
            n = db.execute("DELETE FROM events WHERE deleted_at IS NOT NULL AND deleted_at < ?", (cutoff,)).rowcount
            db.execute("DELETE FROM audit WHERE at < ?", (cutoff,))
        return n

    def history(self) -> dict:
        """All events ever seen, also those whose files were deleted: the database's memory."""
        rows = self.rows("SELECT folder, label, COUNT(*) AS n, MIN(started_at) AS first FROM events GROUP BY folder, label")
        first = min((r["first"] for r in rows), default=None)
        count = lambda pred: sum(r["n"] for r in rows if pred(r))  # noqa: E731
        return {"since": first[:10] if first else None,
                "people": count(lambda r: r["label"] == "person"),
                "visits": count(lambda r: r["folder"] == "visits"),
                "rejected": count(lambda r: r["folder"] == "rejected"),
                "events": count(lambda r: True),
                "deleted": self.rows("SELECT COUNT(*) AS n FROM events WHERE deleted_at IS NOT NULL")[0]["n"]}

    GROUP = ("CASE WHEN e.folder = 'visits' THEN 'birds' WHEN e.folder = 'rejected' THEN 'rejected' "
             "WHEN e.label = 'person' THEN 'people' ELSE 'other' END")
    GROUPS = ("people", "birds", "other", "rejected")

    def event_stats(self, days: int = 30) -> dict:
        """Every event ever seen with the pictures, GIFs and videos it made, also the deleted ones."""
        groups = {g: {"key": g, "events": 0, "kept": 0, "seconds": 0, "videos": 0, "confidence": None,
                      "first": None, "last": None,
                      "files": {k: {"made": 0, "kept": 0, "bytes": 0, "kept_bytes": 0} for k in ("jpg", "gif", "mp4")}}
                  for g in self.GROUPS}
        for r in self.rows(f"SELECT {self.GROUP} AS g, COUNT(*) AS n, SUM(e.deleted_at IS NULL) AS kept, "
                           "SUM(COALESCE(e.seconds, 0)) AS secs, SUM(e.seconds IS NOT NULL) AS videos, "
                           "AVG(e.confidence) AS conf, MIN(e.started_at) AS first, MAX(e.started_at) AS last "
                           "FROM events e GROUP BY g"):
            groups[r["g"]].update(events=r["n"], kept=r["kept"], seconds=r["secs"], videos=r["videos"],
                                  confidence=round(r["conf"], 2) if r["conf"] is not None else None,
                                  first=r["first"], last=r["last"])
        for r in self.rows(f"SELECT {self.GROUP} AS g, f.kind, COUNT(*) AS made, SUM(f.deleted_at IS NULL) AS kept, "
                           "SUM(f.bytes) AS bytes, SUM(CASE WHEN f.deleted_at IS NULL THEN f.bytes ELSE 0 END) AS kept_bytes "
                           "FROM files f JOIN events e ON e.id = f.event_id GROUP BY g, f.kind"):
            if r["kind"] in groups[r["g"]]["files"]:
                groups[r["g"]]["files"][r["kind"]] = {k: r[k] for k in ("made", "kept", "bytes", "kept_bytes")}
        today = datetime.now().date()
        per_day = {(today - timedelta(days=i)).isoformat(): dict.fromkeys(self.GROUPS, 0) for i in range(days)}
        for r in self.rows(f"SELECT substr(e.started_at, 1, 10) AS d, {self.GROUP} AS g, COUNT(*) AS n FROM events e "
                           "WHERE e.started_at >= ? GROUP BY d, g", (min(per_day),)):
            if r["d"] in per_day:
                per_day[r["d"]][r["g"]] = r["n"]
        per_hour = [dict.fromkeys(self.GROUPS, 0) for _ in range(24)]
        for r in self.rows(f"SELECT CAST(substr(e.started_at, 12, 2) AS INTEGER) AS h, {self.GROUP} AS g, COUNT(*) AS n "
                           "FROM events e GROUP BY h, g"):
            if 0 <= r["h"] < 24:
                per_hour[r["h"]][r["g"]] = r["n"]
        return {"groups": [groups[g] for g in self.GROUPS],
                "days": [{"date": d, **per_day[d]} for d in sorted(per_day)],
                "hours": [{"hour": h, **c} for h, c in enumerate(per_hour)]}

    # ---- users and sessions
    def add_user(self, name: str, password: str, role: str = "admin") -> None:
        if not USER_NAME.match(name):
            raise ConfigError("a user name is 1-32 letters, digits, dots, dashes or underscores")
        if role not in ("admin", "viewer"):
            raise ConfigError("role must be admin or viewer")
        try:
            with self.tx() as db:
                db.execute("INSERT INTO users (name, password, role, created_at) VALUES (?, ?, ?, ?)",
                           (name, hash_password(password), role, self.now()))
        except sqlite3.IntegrityError:
            raise ConfigError(f"user {name} already exists (homesec passwd {name} changes the password)") from None

    def set_password(self, name: str, password: str) -> bool:
        with self.tx() as db:
            cur = db.execute("UPDATE users SET password = ? WHERE name = ?", (hash_password(password), name))
            if cur.rowcount:  # a new password logs out every session of that user
                db.execute("DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE name = ?)", (name,))
            return bool(cur.rowcount)

    def delete_user(self, name: str) -> bool:
        with self.tx() as db:
            return bool(db.execute("DELETE FROM users WHERE name = ?", (name,)).rowcount)

    def users(self) -> list:
        return self.rows("SELECT id, name, role, created_at, last_login FROM users ORDER BY name")

    def check_password(self, name: str, password: str) -> Optional[dict]:
        rows = self.rows("SELECT * FROM users WHERE name = ?", (name,))
        if not rows:
            hash_password(password)  # same work as for a real user: the answer time does not tell who exists
            return None
        return rows[0] if verify_password(password, rows[0]["password"]) else None

    def new_session(self, user_id: int, hours: int, ip: str = "", agent: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = datetime.now()
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (f"{now:%Y-%m-%d %H:%M:%S}",))
            db.execute("INSERT INTO sessions (token, user_id, created_at, expires_at, last_seen, ip, agent) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (token_hash(token), user_id, f"{now:%Y-%m-%d %H:%M:%S}",
                        f"{now + timedelta(hours=hours):%Y-%m-%d %H:%M:%S}", f"{now:%Y-%m-%d %H:%M:%S}",
                        ip or None, (agent or "")[:200] or None))
            db.execute("UPDATE users SET last_login = ? WHERE id = ?", (f"{now:%Y-%m-%d %H:%M:%S}", user_id))
        return token

    def session_user(self, token: str) -> Optional[dict]:
        """The user of a session cookie, or None when it is unknown or expired."""
        if not token or len(token) > 100:
            return None
        rows = self.rows("SELECT u.id, u.name, u.role, s.expires_at, s.last_seen FROM sessions s "
                         "JOIN users u ON u.id = s.user_id WHERE s.token = ?", (token_hash(token),))
        if not rows or rows[0]["expires_at"] < self.now():
            return None
        if rows[0]["last_seen"][:16] != self.now()[:16]:  # at most one write a minute per session
            with self.tx() as db:
                db.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (self.now(), token_hash(token)))
        return rows[0]

    def end_session(self, token: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE token = ?", (token_hash(token),))

    # ---- backup
    def backup(self, folder: Path, keep: int, today: Optional[datetime] = None) -> Optional[Path]:
        """Copy the database to folder/homesec-YYYY-MM-DD.db (a consistent copy, also while it is in use,
        readable by the service user only) and keep the newest `keep` copies. Returns the copy."""
        if keep < 1:
            return None
        today = today or datetime.now()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"homesec-{today:%Y-%m-%d}.db"
        tmp = target.with_suffix(".db.tmp")
        tmp.unlink(missing_ok=True)
        copy = sqlite3.connect(str(tmp))
        try:
            with self._lock:
                self._db.backup(copy)
        finally:
            copy.close()
        os.chmod(tmp, 0o600)
        tmp.replace(target)
        for old in sorted(folder.glob("homesec-????-??-??.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return target

    # ---- settings
    def load_setting(self, key: str):
        rows = self.rows("SELECT value FROM settings WHERE key = ?", (key,))
        try:
            return json.loads(rows[0]["value"]) if rows else None
        except ValueError:
            return None

    def save_setting(self, key: str, value, by: str = "") -> None:
        with self.tx() as db:
            db.execute("INSERT INTO settings (key, value, changed_at, changed_by) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value = excluded.value, changed_at = excluded.changed_at, "
                       "changed_by = excluded.changed_by", (key, json.dumps(value), self.now(), by or None))

    def admins(self) -> int:
        return self.rows("SELECT COUNT(*) AS n FROM users WHERE role = 'admin'")[0]["n"]

    # ---- audit
    def audit(self, action: str, user: str = "", ip: str = "", detail: str = "") -> None:
        try:
            with self.tx() as db:
                db.execute("INSERT INTO audit (at, user, ip, action, detail) VALUES (?, ?, ?, ?, ?)",
                           (self.now(), user or None, ip or None, action, detail or None))
        except sqlite3.Error as exc:  # the audit log must never break what it records
            log.warning("could not write the audit log: %s", exc)


# ------------------------------------------------------------------------ web console


class Control:
    """Pause switch shared by the web page and the detection loop. Kept in a file, so it survives restarts."""

    def __init__(self, state_file: Path):
        self._file = state_file
        self.paused = state_file.exists()

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        try:
            if paused:
                self._file.touch()
            else:
                self._file.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not save the pause state: %s", exc)


EVENT_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}\.jpg$")
MEDIA_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}\.(jpg|gif|mp4)$")
VISIT_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}\.mp4$")
VISIT_MEDIA = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}\.(mp4|jpg)$")
STEM = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
STEM_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{6})\.(jpg|gif|mp4|json)$")
FOLDERS = ("alerts", "visits", "rejected")  # alerts live in IMAGE_DIR itself
FOLDER_URL = {"alerts": "/pictures/", "visits": "/videos/", "rejected": "/rejected/"}
EVENT_FORMAT = "%Y-%m-%d_%H%M%S"


def _event_time(name: str) -> Optional[datetime]:
    try:
        return datetime.strptime(name[:-4], EVENT_FORMAT)
    except ValueError:
        return None


def event_names(image_dir: Path) -> list:
    """Names of the saved motion pictures (2026-11-01_044012.jpg), newest first."""
    try:
        names = [p.name for p in image_dir.iterdir() if EVENT_NAME.match(p.name)]
    except OSError:
        return []
    return sorted((n for n in names if _event_time(n)), reverse=True)


def describe_event(name: str) -> dict:
    stamp = _event_time(name)
    return {"name": name, "url": f"/pictures/{name}", "date": f"{stamp:%Y-%m-%d}",
            "time": f"{stamp:%H:%M:%S}", "ts": int(stamp.timestamp())}


class FrameHub:
    """Latest camera picture for the live view: the detection loop publishes, stream handlers wait."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame = b""
        self._seq = 0
        self._viewers = 0
        self.closed = False

    @property
    def viewers(self) -> int:
        return self._viewers

    def add_viewer(self) -> int:
        """Returns the current frame number, so a new viewer starts with a fresh picture."""
        with self._cond:
            self._viewers += 1
            return self._seq

    def remove_viewer(self) -> None:
        with self._cond:
            self._viewers = max(0, self._viewers - 1)

    def publish(self, jpeg: bytes) -> None:
        with self._cond:
            self._frame = jpeg
            self._seq += 1
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def wait(self, last_seq: int, timeout: float) -> Optional[tuple]:
        """Block until there is a frame newer than last_seq. Returns (seq, jpeg) or None on timeout/close."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq != last_seq or self.closed, timeout)
            if self.closed or self._seq == last_seq:
                return None
            return self._seq, self._frame


class SystemMonitor:
    """Processor, memory and temperature of the Pi, sampled every few seconds in the background,
    with the last ten minutes kept for the sparklines on the Stats tab. Reads /proc and /sys only."""

    def __init__(self, every: float = 5.0, keep: int = 120, proc: str = "/proc", sys_dir: str = "/sys"):
        self.every = every
        self._proc = Path(proc)
        self._sys = Path(sys_dir)
        self._lock = threading.Lock()
        self._history: deque = deque(maxlen=keep)
        self._last: Optional[dict] = None
        self._cpu_prev: Optional[tuple] = None
        self._self_prev: Optional[tuple] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "SystemMonitor":
        if self._thread is None:
            self.sample()
            self._thread = threading.Thread(target=self._run, name="sysmon", daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        while True:
            time.sleep(self.every)
            try:
                self.sample()
            except Exception as exc:  # never let the monitor take the service down
                log.debug("system monitor: %s", exc)

    def _read(self, *parts: str, base: Optional[Path] = None) -> str:
        try:
            return (base or self._proc).joinpath(*parts).read_text()
        except OSError:
            return ""

    def sample(self) -> dict:
        now = time.time()
        out: dict = {"t": int(now), "cpu": None, "ram": None, "temp": None}
        # processor: busy share of all cores since the last sample
        line = self._read("stat").split("\n", 1)[0].split()
        if line[:1] == ["cpu"]:
            ticks = [int(x) for x in line[1:]]
            idle = ticks[3] + (ticks[4] if len(ticks) > 4 else 0)
            total = sum(ticks[:8])
            if self._cpu_prev:
                dt, di = total - self._cpu_prev[0], idle - self._cpu_prev[1]
                if dt > 0:
                    out["cpu"] = round(100 * (dt - di) / dt, 1)
            self._cpu_prev = (total, idle)
        # homeSec itself: its share of the whole machine, and its memory
        fields = self._read("self", "stat").rsplit(")", 1)[-1].split()
        if len(fields) > 13:
            used = int(fields[11]) + int(fields[12])  # utime + stime, in clock ticks
            if self._self_prev and now > self._self_prev[1]:
                hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
                share = (used - self._self_prev[0]) / hz / (now - self._self_prev[1]) / (os.cpu_count() or 1)
                out["homesec_cpu"] = round(100 * share, 1)
            self._self_prev = (used, now)
        rss = re.search(r"VmRSS:\s+(\d+) kB", self._read("self", "status"))
        if rss:
            out["homesec_ram"] = int(rss.group(1)) * 1024
        # memory: what is not available to new programs counts as used (cache does not)
        mem = dict(re.findall(r"^(\w+):\s+(\d+) kB", self._read("meminfo"), re.M))
        if "MemTotal" in mem and "MemAvailable" in mem:
            total, avail = int(mem["MemTotal"]) * 1024, int(mem["MemAvailable"]) * 1024
            out.update(ram_total=total, ram_used=total - avail, ram=round(100 * (total - avail) / total, 1))
        temp = self._read("class", "thermal", "thermal_zone0", "temp", base=self._sys).strip()
        if temp.lstrip("-").isdigit():
            out["temp"] = round(int(temp) / 1000, 1)
        try:
            out["load"] = [round(x, 2) for x in os.getloadavg()]
        except (OSError, AttributeError):
            pass
        out["cores"] = os.cpu_count()
        with self._lock:
            self._last = out
            if out["cpu"] is not None or out["ram"] is not None:
                self._history.append({"t": out["t"], "cpu": out["cpu"], "ram": out["ram"]})
        return out

    def snapshot(self) -> dict:
        """The latest reading plus the history, for /api/system and the Stats tab."""
        if self._thread is None and self._last is None:
            self.sample()
        with self._lock:
            return {**(self._last or {}), "every": self.every, "history": list(self._history)}


class App:
    """What the web console can see and change."""

    def __init__(self, cfg: Config, control: Control, backend: str = "", names_ttl: float = 2.0,
                 objects: tuple = (), store: Optional[Store] = None, settings: Optional[Settings] = None):
        self.cfg = cfg
        self.store = store or Store(cfg.db_file)
        self.settings = settings or Settings(cfg, self.store)
        self.can_record = False                       # the record button works (set by the detection loop)
        self.record_request: Optional[Callable] = None  # seconds -> None, or why not
        self.manual: dict = {"state": "idle", "remaining": 0.0}
        self.model_note = "object check is off"       # for the validation panel
        self.frame_checker: Optional[Callable] = None  # runs the detectors on the camera picture now
        self.snapshot: Optional[Callable] = None       # a camera picture as JPEG bytes, for the ignore-area editor
        self._jobs: deque = deque()                   # work for the detection thread, which owns the camera
        self._job_lock = threading.Lock()
        self._busy = threading.Lock()
        self._failures: dict = {}        # ip or user name -> times of failed logins (lockout)
        self._dir_marks: dict = {}       # folder -> mtime of the folder at the last sync
        self._sync_lock = threading.Lock()
        self._reasons: dict = {}        # (folder, stem) -> why its files are being deleted
        self._pruned_at = float("-inf")
        self.system = SystemMonitor()
        self._catalog: Optional[list] = None
        self.control = control
        self.backend = backend
        self.objects = objects  # what the object check looks for; empty when it is off
        self.record: tuple = ()  # what is recorded as a visit; empty when visits are off
        self.visiting = ""       # label of the visit being recorded right now
        self.hub = FrameHub()
        self.started = time.time()
        self.score = 0.0  # latest motion score, written by the detection loop
        self.beat = time.monotonic()  # the detection loop sets this every round; the watchdog reads it
        self._backup_look = float("-inf")
        self._names: list = []
        self._names_at = float("-inf")
        self._names_ttl = names_ttl

    def names(self) -> list:
        """Picture names, cached briefly so several open pages do not rescan the folder all the time."""
        now = time.monotonic()
        if now - self._names_at >= self._names_ttl:
            self._names, self._names_at = event_names(self.cfg.image_dir), now
        return self._names

    def status(self) -> dict:
        cfg = self.cfg
        today = f"{datetime.now():%Y-%m-%d}"
        alerts = [e for e in self.catalog() if e["folder"] == "alerts"]
        last = alerts[0] if alerts else None
        return {
            "detection": "paused" if self.control.paused else "on",
            "score": round(self.score, 2),
            "threshold": self.settings.min_area(),
            "record": {"available": self.can_record, "seconds": cfg.record_seconds, **self.manual},
            "check": {"enabled": bool(self.objects), "objects": list(self.objects)},
            "visits": {"enabled": bool(self.record), "objects": list(self.record), "recording": self.visiting,
                       "today": self._visits_today(), "last": self._last_visit()},
            "events_today": sum(e["date"] == today for e in alerts),
            "last_motion": ({"name": f"{last['stem']}.jpg", "url": f"/pictures/{last['stem']}.jpg", "date": last["date"],
                             "time": last["time"], "ts": last["ts"]} if last else None),
            "camera": self.backend,
            "resolution": f"{cfg.resolution[0]}x{cfg.resolution[1]}",
            "fps": cfg.fps,
            "viewers": self.hub.viewers,
            "uptime": int(time.time() - self.started),
            "disk": self.disk(),
            "now": int(time.time()),
            "host": socket.gethostname(),
            "slack": {"enabled": bool(cfg.slack_webhook), "channel": cfg.slack_channel},
            "mail": self.settings.mail_on,
        }

    # ---- the settings page (admin only)
    def run_job(self, job: Callable, timeout: float = 25.0):
        """Run `job` on the detection thread (it owns the camera) and wait for the answer."""
        done = threading.Event()
        box: dict = {}
        with self._job_lock:
            self._jobs.append((job, box, done))
        if not done.wait(timeout):
            raise TimeoutError("the camera did not answer in time")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def run_jobs(self) -> None:
        """Called by the detection loop, every round."""
        while True:
            with self._job_lock:
                if not self._jobs:
                    return
                job, box, done = self._jobs.popleft()
            try:
                box["result"] = job()
            except Exception as exc:  # handed to the web thread
                box["error"] = exc
            done.set()

    def health(self) -> list:
        """What the validation panel shows without doing anything: is everything this needs in place?"""
        cfg = self.cfg
        disk = self.disk()
        free = disk["free"] / 1e9 if disk else None
        return [
            {"name": "Camera", "ok": bool(self.backend), "detail": self.backend or "no camera"},
            {"name": "Object model", "ok": bool(self.objects) or bool(self.record) or self.frame_checker is not None,
             "detail": self.model_note},
            {"name": "Video recording", "ok": self.can_record,
             "detail": "the record button and visit videos work" if self.can_record
             else "no video encoder (python3-av) or RECORD_BUTTON=no"},
            {"name": "Mail", "ok": bool(cfg.smtp_host and cfg.mail_to),
             "detail": f"{cfg.smtp_host} to {', '.join(cfg.mail_to)}"},
            {"name": "Slack", "ok": bool(cfg.slack_webhook),
             "detail": (cfg.slack_channel or "webhook set") if cfg.slack_webhook else "not set up (SLACK_WEBHOOK_URL)"},
            *([{"name": "Home Assistant", "ok": True, "detail": "events go to the webhook"}] if cfg.ha_webhook else []),
            {"name": "Watchdog", "ok": cfg.watchdog,
             "detail": (f"stall {cfg.stall_seconds:g} s, disk {cfg.disk_low_gb:g} GB, backups {cfg.backup_keep}"
                        if cfg.watchdog else "off (WATCHDOG=no)")},
            {"name": "Login", "ok": cfg.login, "detail": f"{len(self.store.users())} users" if cfg.login else "LOGIN=no: everyone is an admin"},
            {"name": "Disk", "ok": free is None or free > cfg.disk_low_gb, "detail": f"{free:.1f} GB free" if free is not None else "unknown"},
        ]

    def nightly_backup(self, now: Optional[datetime] = None) -> Optional[Path]:
        """After 03:00, once a day: copy the database (BACKUP_KEEP copies are kept). Cheap to call every round."""
        cfg = self.cfg
        if cfg.backup_keep < 1:
            return None
        mono = time.monotonic()
        if mono - self._backup_look < 60:
            return None
        self._backup_look = mono
        now = now or datetime.now()
        if now.hour < 3 or (cfg.backup_dir / f"homesec-{now:%Y-%m-%d}.db").exists():
            return None
        try:
            target = self.store.backup(cfg.backup_dir, cfg.backup_keep, now)
        except (OSError, sqlite3.Error) as exc:
            log.warning("database backup failed: %s", exc)
            return None
        log.info("database copied to %s (keeping %d)", target, cfg.backup_keep)
        return target

    def settings_page(self, me: str) -> dict:
        s = self.settings
        return {
            "me": me,
            "detection": "paused" if self.control.paused else "on",
            "detectors": s.public(),
            "sensitivity": list(SENSITIVITY),
            "check": {"available": self.frame_checker is not None, "note": self.model_note},
            "mask": [[round(v * 100, 2) for v in r] for r in self.settings.mask()],
            "mail": self.settings.mail_on,
            "channels": {"mail": True, "slack": bool(self.cfg.slack_webhook), "ha": bool(self.cfg.ha_webhook)},
            "users": [{"name": u["name"], "role": u["role"], "created": u["created_at"], "last_login": u["last_login"]}
                      for u in self.store.users()],
            "health": self.health(),
        }

    def change_user(self, action: str, form: dict, me: str) -> dict:
        """add / remove / password. Raises ValueError with a message for the page."""
        name = form.get("name", [""])[0].strip()
        password = form.get("password", [""])[0]
        store = self.store
        if action == "add":
            role = form.get("role", ["viewer"])[0]
            if role not in ("admin", "viewer"):
                raise ValueError("the role is admin or viewer")
            if not 8 <= len(password) <= 200:
                raise ValueError("use a password of 8 to 200 characters")
            try:
                store.add_user(name, password, role)
            except ConfigError as exc:
                raise ValueError(str(exc)) from None
            return {"added": name}
        users = {u["name"].lower(): u for u in store.users()}
        user = users.get(name.lower())
        if user is None:
            raise ValueError(f"there is no user {name}")
        if action == "remove":
            if user["name"].lower() == me.lower():
                raise ValueError("you cannot remove the login you are using")
            if user["role"] == "admin" and store.admins() <= 1:
                raise ValueError("this is the last admin")
            store.delete_user(user["name"])
            return {"removed": user["name"]}
        if action == "password":
            if not 8 <= len(password) <= 200:
                raise ValueError("use a password of 8 to 200 characters")
            store.set_password(user["name"], password)
            return {"changed": user["name"], "relogin": user["name"].lower() == me.lower()}
        raise ValueError("unknown action")

    def validate(self, what: str) -> dict:
        """The tests of the validation panel. One at a time: they send mail, use the camera, take seconds."""
        if not self._busy.acquire(blocking=False):
            raise ValueError("another test is still running")
        try:
            began = time.monotonic()
            if what == "mail":
                send_message(self.cfg, build_message(self.cfg, subject="homeSec test mail",
                                                     body=f"If you read this, homeSec on {socket.gethostname()} can send mail."))
                detail = f"test mail sent to {', '.join(self.cfg.mail_to)}"
            elif what == "slack":
                if not self.cfg.slack_webhook:
                    raise ValueError("SLACK_WEBHOOK_URL is not set")
                post_slack(self.cfg, f":white_check_mark: homeSec test message from `{socket.gethostname()}`")
                detail = "test message posted to Slack"
            elif what == "homeassistant":
                if not self.cfg.ha_webhook:
                    raise ValueError("HA_WEBHOOK_URL is not set")
                post_ha(self.cfg, ha_payload(self.cfg, "test", "homeSec test event"))
                detail = "test event sent to Home Assistant"
            elif what == "detectors":
                if self.frame_checker is None:
                    raise ValueError(f"the object check is not available: {self.model_note}")
                result = self.run_job(self.frame_checker)
                result["took"] = round(time.monotonic() - began, 1)
                return result
            else:
                raise ValueError("unknown test")
            return {"ok": True, "detail": detail, "took": round(time.monotonic() - began, 1)}
        except OSError as exc:  # mail and Slack errors
            return {"ok": False, "detail": str(exc) or exc.__class__.__name__, "took": round(time.monotonic() - began, 1)}
        finally:
            self._busy.release()

    DISK_TTL = 30.0  # seconds; counting the files every status poll would be wasteful

    def disk(self) -> dict:
        """Space on the disk with the pictures and videos, and how much of it is homeSec's own files."""
        now = time.monotonic()
        if now - getattr(self, "_disk_at", float("-inf")) < self.DISK_TTL:
            return self._disk
        try:
            usage = shutil.disk_usage(self.cfg.image_dir)
        except OSError:
            self._disk, self._disk_at = None, now
            return None
        ours = 0
        kinds = {kind: {"count": 0, "bytes": 0, "folders": {}} for kind in ("jpg", "gif", "mp4")}
        folders = [self.cfg.image_dir]
        while folders:
            folder = folders.pop()
            where = "alerts" if folder == self.cfg.image_dir else os.path.basename(folder)  # visits, rejected
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                folders.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                size = entry.stat(follow_symlinks=False).st_size
                                ours += size
                                kind = kinds.get(entry.name.rsplit(".", 1)[-1].lower())
                                if kind is not None:
                                    kind["count"] += 1
                                    kind["bytes"] += size
                                    kind["folders"][where] = kind["folders"].get(where, 0) + 1
                        except OSError:
                            pass
            except OSError:
                pass
        free_pct = 100.0 * usage.free / usage.total if usage.total else 0.0
        level = "low" if usage.free < 1e9 or free_pct < 5 else "warn" if usage.free < 3e9 or free_pct < 10 else "ok"
        if level != "ok" and getattr(self, "_disk_level", "ok") != level:
            log.warning("disk space %s: %.1f GB free of %.1f GB (homeSec files: %.1f GB); delete old pictures and "
                        "videos in the console, or lower KEEP_DAYS / VISIT_KEEP_DAYS", "very low" if level == "low"
                        else "getting low", usage.free / 1e9, usage.total / 1e9, ours / 1e9)
        self._disk_level = level
        self._disk = {"total": usage.total, "free": usage.free, "homesec": ours, "level": level, "files": kinds}
        self._disk_at = now
        return self._disk

    def forget_disk(self) -> None:
        """Count again on the next status (after a delete)."""
        self._disk_at = float("-inf")

    @property
    def visit_dir(self) -> Path:
        return self.cfg.image_dir / "visits"

    def visits(self, limit: int = 60) -> list:
        """The visit videos for the timeline, newest first."""
        visits = []
        for e in self.catalog():
            if e["folder"] != "visits":
                continue
            kinds = {f["kind"]: f for f in e["files"]}
            if "mp4" not in kinds:
                continue
            visit = {"name": kinds["mp4"]["name"], "url": kinds["mp4"]["url"], "date": e["date"], "time": e["time"],
                     "ts": e["ts"], "label": "" if e["label"] == "visit" else e["label"], "seconds": e["seconds"],
                     "confidence": e["confidence"], "mb": round(kinds["mp4"]["bytes"] / 1e6, 1)}
            if "jpg" in kinds:
                visit["thumb"] = kinds["jpg"]["url"]
            visits.append(visit)
            if len(visits) >= limit:
                break
        return visits

    def delete_visit(self, name: str, by: str = "") -> bool:
        if not VISIT_NAME.match(name):
            return False
        path = self.visit_dir / name
        if not path.is_file():
            return False
        self._deleting("visits", path.stem, deleted_by(by))
        path.unlink()
        for suffix in (".jpg", ".json"):
            path.with_suffix(suffix).unlink(missing_ok=True)
        self.forget_disk()
        self.ensure_synced(force=True)
        return True

    def delete_event(self, name: str, by: str = "") -> bool:
        """Delete a saved picture and its clip. False when there is no such picture."""
        if not EVENT_NAME.match(name):
            return False
        path = self.cfg.image_dir / name
        if not path.is_file():
            return False
        self._deleting("alerts", path.stem, deleted_by(by))
        path.unlink()
        path.with_suffix(".gif").unlink(missing_ok=True)
        path.with_suffix(".mp4").unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        self.forget_disk()
        self.ensure_synced(force=True)
        return True

    def _visits_today(self) -> int:
        today = f"{datetime.now():%Y-%m-%d}"
        return sum(e["folder"] == "visits" and e["date"] == today for e in self.catalog())

    def _last_visit(self) -> str:
        return next((f"{e['stem']}.mp4" for e in self.catalog() if e["folder"] == "visits"), "")

    # ---- the Files and Stats tabs
    def folder_path(self, folder: str) -> Path:
        return self.cfg.image_dir if folder == "alerts" else self.cfg.image_dir / folder

    def keep_days(self, folder: str) -> int:
        return self.cfg.visit_keep_days if folder == "visits" else self.cfg.keep_days

    # ---- login
    LOCK_AFTER = 5          # failed logins ...
    LOCK_WINDOW = 15 * 60   # ... within this many seconds lock the ip address and the user name this long

    def locked_for(self, *keys: str) -> int:
        """Seconds until a login from this ip / for this name may be tried again (0 = now)."""
        now = time.monotonic()
        wait = 0
        for key in keys:
            recent = [t for t in self._failures.get(key, []) if now - t < self.LOCK_WINDOW]
            self._failures[key] = recent
            if len(recent) >= self.LOCK_AFTER:
                wait = max(wait, int(self.LOCK_WINDOW - (now - recent[-self.LOCK_AFTER])) + 1)
        return wait

    def login_failed(self, *keys: str) -> None:
        now = time.monotonic()
        for key in keys:
            self._failures.setdefault(key, []).append(now)

    def login_ok(self, *keys: str) -> None:
        for key in keys:
            self._failures.pop(key, None)

    def ensure_synced(self, force: bool = False) -> None:
        """Bring the database up to date with the folders that changed since the last look. A folder's
        mtime changes whenever a file in it is created, renamed or deleted (homeSec writes its notes by
        renaming too), so this catches new alerts, finished videos, GIFs, prune and deletes."""
        with self._sync_lock:
            changed = []
            for folder in FOLDERS:
                try:
                    mark = self.folder_path(folder).stat().st_mtime_ns
                except OSError:
                    mark = None
                if force or self._dir_marks.get(folder, -1) != mark:
                    changed.append((folder, mark))
            if not changed:
                return
            folders = tuple(f for f, _ in changed)
            added, gone = self.store.sync(self.scan_disk(folders), folders, self._why_gone)
            if added or gone:
                log.debug("database synced: %d new, %d gone (%s)", added, gone, ", ".join(folders))
            for folder, mark in changed:
                self._dir_marks[folder] = mark
            self._catalog = None
            if time.monotonic() - self._pruned_at > 86400:
                self._pruned_at = time.monotonic()
                forgotten = self.store.prune_history(self.cfg.history_days)
                if forgotten:
                    log.info("forgot %d deleted events older than %d days (HISTORY_DAYS)", forgotten,
                             self.cfg.history_days)

    def _why_gone(self, folder: str, stem: str, started: str) -> str:
        """Why the files of an event went: a delete from the web page, the automatic clean-up, or unknown."""
        why = self._reasons.pop((folder, stem), None)
        if why:
            return why
        try:
            age = datetime.now() - datetime.strptime(started, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            age = timedelta(0)
        days = self.keep_days(folder)
        return f"older than {days} days, removed automatically" if age > timedelta(days=days) - timedelta(hours=1) \
            else "gone from disk"

    def _deleting(self, folder: str, stem: str, why: str) -> None:
        """Note why, before the files of an event are deleted, for the database's log."""
        self._reasons[(folder, stem)] = why

    def catalog(self) -> list:
        """Every saved event, with its files, from the database: what the timeline, Files and Stats show."""
        self.ensure_synced()
        if self._catalog is None:
            events = []
            for e in self.store.catalog():
                stamp = datetime.strptime(e["started_at"], "%Y-%m-%d %H:%M:%S")
                folder = e["folder"]
                events.append({
                    "id": f"{folder}/{e['stem']}", "folder": folder, "stem": e["stem"],
                    "date": f"{stamp:%Y-%m-%d}", "time": f"{stamp:%H:%M:%S}", "ts": int(stamp.timestamp()),
                    "label": e["label"], "confidence": e["confidence"], "seconds": e["seconds"],
                    "keep_until": f"{stamp + timedelta(days=self.keep_days(folder)):%Y-%m-%d}",
                    "bytes": sum(f["bytes"] for f in e["files"]),
                    "files": [{"name": f["name"], "kind": f["kind"], "bytes": f["bytes"],
                               "url": FOLDER_URL[folder] + f["name"]} for f in e["files"]],
                    "gone": [{k: f[k] for k in ("name", "kind", "bytes", "deleted_at", "deleted_by")} for f in e["gone"]],
                })
            self._catalog = events
        return self._catalog

    def scan_disk(self, folders: tuple = FOLDERS) -> list:
        """Every saved event in the folders on disk, with its files and notes, for the database.
        One event = the files sharing a name (2026-11-11_014202 .jpg .gif .mp4 .json)."""
        events = []
        for folder in folders:
            groups: dict = {}
            try:
                entries = list(os.scandir(self.folder_path(folder)))
            except OSError:
                continue
            for entry in entries:
                match = STEM_FILE.match(entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                groups.setdefault(match.group(1), []).append((entry.name, match.group(2), size))
            for stem, files in groups.items():
                stamp = _event_time(stem + ".jpg")
                if stamp is None:
                    continue
                notes = {}
                media = [f for f in files if f[1] != "json"]
                if not media:
                    continue
                if any(f[1] == "json" for f in files):
                    try:
                        notes = json.loads((self.folder_path(folder) / f"{stem}.json").read_text())
                    except (OSError, ValueError):
                        notes = {}
                order = {"mp4": 0, "jpg": 1, "gif": 2}
                media.sort(key=lambda f: order[f[1]])
                label = str(notes.get("label", "")) or {"visits": "visit", "rejected": "nothing"}.get(folder, "motion")
                events.append({
                    "id": f"{folder}/{stem}", "folder": folder, "stem": stem,
                    "date": f"{stamp:%Y-%m-%d}", "time": f"{stamp:%H:%M:%S}", "ts": int(stamp.timestamp()),
                    "label": label, "confidence": notes.get("confidence"), "seconds": notes.get("seconds"),
                    "area": notes.get("area"),
                    "bytes": sum(f[2] for f in files),
                    "files": [{"name": n, "kind": k, "bytes": b, "url": FOLDER_URL[folder] + n} for n, k, b in media],
                })
        events.sort(key=lambda e: e["ts"], reverse=True)
        return events

    def files(self) -> dict:
        events = self.catalog()
        folders = {f: {"events": 0, "bytes": 0} for f in FOLDERS}
        for e in events:
            folders[e["folder"]]["events"] += 1
            folders[e["folder"]]["bytes"] += e["bytes"]
        log_events, total = self.store.deleted()
        deleted = []
        for e in log_events:
            stamp = datetime.strptime(e["started_at"], "%Y-%m-%d %H:%M:%S")
            forget = (datetime.strptime(e["deleted_at"], "%Y-%m-%d %H:%M:%S") + timedelta(days=self.cfg.history_days)
                      if self.cfg.history_days else None)
            deleted.append({
                "id": f"deleted/{e['folder']}/{e['stem']}", "folder": e["folder"], "stem": e["stem"],
                "date": f"{stamp:%Y-%m-%d}", "time": f"{stamp:%H:%M:%S}", "ts": int(stamp.timestamp()),
                "label": e["label"], "confidence": e["confidence"], "seconds": e["seconds"],
                "deleted_at": e["deleted_at"], "deleted_by": e["deleted_by"] or "gone from disk",
                "log_until": f"{forget:%Y-%m-%d}" if forget else "",
                "bytes": sum(f["bytes"] for f in e["gone"]),
                "gone": [{k: f[k] for k in ("name", "kind", "bytes", "deleted_at", "deleted_by")} for f in e["gone"]],
            })
        folders["deleted"] = {"events": total["n"], "bytes": total["bytes"]}
        return {"folders": folders, "events": events, "deleted": deleted, "history_days": self.cfg.history_days,
                "path": str(self.cfg.image_dir)}

    def delete_files(self, folder: str, stem: str, by: str = "", why: str = "") -> int:
        """Delete every file of one event in a folder. Returns how many files went."""
        if folder not in FOLDERS or not STEM.match(stem):
            return 0
        self._deleting(folder, stem, why or deleted_by(by))
        removed = 0
        for suffix in ("jpg", "gif", "mp4", "json"):
            path = self.folder_path(folder) / f"{stem}.{suffix}"
            if path.is_file():
                path.unlink()
                removed += 1
        self.forget_disk()
        self.ensure_synced(force=True)
        return removed

    def stats(self, days: int = 14) -> dict:
        """Space per day and per kind, what the clean-up actions would remove, and the biggest files."""
        events = self.catalog()
        today = datetime.now().date()
        per_day = {(today - timedelta(days=i)).isoformat(): {"jpg": 0, "gif": 0, "mp4": 0} for i in range(days)}
        for e in events:
            if e["date"] in per_day:
                for f in e["files"]:
                    per_day[e["date"]][f["kind"]] += f["bytes"]
        cutoff = (today - timedelta(days=2)).isoformat()
        rejected = [e for e in events if e["folder"] == "rejected"]
        old_gifs = [f for e in events if e["folder"] == "alerts" and e["date"] < cutoff
                    for f in e["files"] if f["kind"] == "gif"]
        videos = sorted(((f, e) for e in events for f in e["files"] if f["kind"] == "mp4"),
                        key=lambda fe: fe[0]["bytes"], reverse=True)
        week = [per_day[d] for d in sorted(per_day)[-7:]]
        per_week_day = sum(sum(d.values()) for d in week) / 7
        disk = self.disk()
        return {
            "disk": disk,
            "days": [{"date": d, **per_day[d]} for d in sorted(per_day)],
            "days_left": round(disk["free"] / per_week_day, 1) if disk and per_week_day > 0 else None,
            "keep": {"alerts": self.cfg.keep_days, "visits": self.cfg.visit_keep_days, "rejected": self.cfg.keep_days},
            "cleanup": {
                "rejected": {"count": len(rejected), "bytes": sum(e["bytes"] for e in rejected)},
                "old_gifs": {"count": len(old_gifs), "bytes": sum(f["bytes"] for f in old_gifs), "before": cutoff},
            },
            "biggest": [{"id": e["id"], "name": f["name"], "bytes": f["bytes"], "date": e["date"], "time": e["time"],
                         "label": e["label"], "url": f["url"]} for f, e in videos[:8]],
            "totals": {"events": len(events), "people": sum(e["label"] == "person" for e in events),
                       "visits": sum(e["folder"] == "visits" for e in events)},
            "history": self.store.history(),
            "events": self.store.event_stats(),
            "history_days": self.cfg.history_days,
            "system": self.system.snapshot(),
        }

    def cleanup(self, action: str, before: str = "", by: str = "") -> dict:
        """The Stats tab's clean-up buttons. Returns how many files and bytes went."""
        events = self.catalog()
        gone = {"files": 0, "bytes": 0}
        what = {"rejected": "rejected pictures", "old_gifs": "GIFs older than 2 days",
                "before": f"everything before {before}"}.get(action, action)
        why = f"clean-up ({what}){f' by {by}' if by else ''}"

        def drop(folder: str, name: str, size: int) -> None:
            self._deleting(folder, name.rsplit(".", 1)[0], why)
            try:
                (self.folder_path(folder) / name).unlink()
                gone["files"] += 1
                gone["bytes"] += size
            except FileNotFoundError:
                pass

        if action == "rejected":
            for e in events:
                if e["folder"] == "rejected":
                    for f in e["files"]:
                        drop("rejected", f["name"], f["bytes"])
        elif action == "old_gifs":
            cutoff = (datetime.now().date() - timedelta(days=2)).isoformat()
            for e in events:
                if e["folder"] == "alerts" and e["date"] < cutoff:
                    for f in e["files"]:
                        if f["kind"] == "gif":
                            drop("alerts", f["name"], f["bytes"])
        elif action == "before":
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", before):
                raise ValueError("before must look like 2026-11-04")
            for e in events:
                if e["date"] < before:
                    gone["files"] += self.delete_files(e["folder"], e["stem"], why=why)
                    gone["bytes"] += e["bytes"]
        else:
            raise ValueError(f"unknown clean-up {action!r}")
        self.forget_disk()
        self.ensure_synced(force=True)
        return gone

    def events(self, limit: int = 60) -> list:
        """The alerts for the timeline, newest first."""
        events = []
        for e in self.catalog():
            if e["folder"] != "alerts":
                continue
            kinds = {f["kind"]: f for f in e["files"]}
            if "jpg" not in kinds:
                continue
            event = {"name": kinds["jpg"]["name"], "url": kinds["jpg"]["url"], "date": e["date"], "time": e["time"],
                     "ts": e["ts"], "label": "" if e["label"] == "motion" else e["label"],
                     "confidence": e["confidence"], "seconds": e["seconds"]}
            if "gif" in kinds:
                event["clip"] = kinds["gif"]["url"]
            if "mp4" in kinds:
                event["video"] = kinds["mp4"]["url"]
            events.append(event)
            if len(events) >= limit:
                break
        return events


def host_allowed(host_header: str, extra: tuple = ()) -> bool:
    """Accept IP addresses and local names only. A web page on another site that tricks the browser into
    reaching this Pi under its own name (DNS rebinding) is refused, so it cannot read the camera."""
    name = host_header.strip().lower()
    if name.startswith("["):  # [::1]:8080
        name = name[1:].split("]")[0]
    elif name.count(":") == 1:  # name:8080
        name = name.split(":")[0]
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name in ("localhost", socket.gethostname().lower()) or name.endswith(".local") \
        or "." not in name or name in extra


def make_handler(app: App):
    cfg = app.cfg
    security = {
        "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
                                   "script-src 'self'; "
                                   "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",  # no-referrer makes Chrome send "Origin: null" on form posts
    }

    login_page = cfg.static_dir / "login.html"
    public = {"/login", "/style.css", "/favicon.svg", "/login.css"}

    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # seconds: a stalled or half-open connection must not hold a thread for ever
        user: Optional[dict] = None

        @property
        def secure(self) -> bool:
            return isinstance(self.connection, ssl.SSLSocket)

        def _ip(self) -> str:
            return self.client_address[0]

        def _audit(self, action: str, detail: str = "", user: str = "") -> None:
            app.store.audit(action, user or (self.user or {}).get("name", ""), self._ip(), detail)

        def _redirect(self, where: str, cookie: str = "") -> None:
            self.send_response(303)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            for key, value in security.items():
                self.send_header(key, value)
            self.end_headers()

        def _https_only(self) -> bool:
            """With https on, a plain http request gets a redirect (GET) or is refused."""
            if not getattr(self.server, "tls", None) or self.secure:
                return True
            if self.command == "GET":
                self.send_response(301)
                self.send_header("Location", f"https://{self.headers.get('Host', '')}{self.path}")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send(403, b"use https")
            return False

        def _cookie(self, name: str) -> str:
            for part in self.headers.get("Cookie", "").split(";"):
                key, _, value = part.strip().partition("=")
                if key == name:
                    return value
            return ""

        def _session_cookie(self, token: str, max_age: Optional[int]) -> str:
            parts = [f"homesec={token}", "Path=/", "HttpOnly", "SameSite=Strict"]
            if self.secure:
                parts.append("Secure")
            if max_age is not None:
                parts.append(f"Max-Age={max_age}")
            return "; ".join(parts)

        def _signed_in(self) -> bool:
            """Sets self.user. Without LOGIN everyone is an admin."""
            if not cfg.login:
                self.user = {"name": "", "role": "admin"}
                return True
            self.user = app.store.session_user(self._cookie("homesec"))
            return self.user is not None

        def _login_page(self, message: str = "") -> None:
            try:
                page = login_page.read_text(encoding="utf-8")
            except OSError:
                return self._send(500, b"login page not found")
            if not app.store.users():
                message = message or ("There are no logins yet. On the Pi, create one with: "
                                      "sudo -u homesec homesec adduser YOURNAME")
            note = f'<p class="login-msg" role="alert">{html_escape(message)}</p>' if message else ""
            nxt = parse_qs(urlparse(self.path).query).get("next", ["/"])[0]
            page = page.replace("<!--message-->", note).replace("__NEXT__", html_escape(safe_next(nxt)))
            self._send(200, page.encode(), "text/html; charset=utf-8")

        def _need_login(self, path: str) -> None:
            if path in ("/", "/index.html"):
                return self._redirect("/login")
            if path.startswith(("/pictures/", "/videos/", "/rejected/")):
                return self._redirect(f"/login?next={path}")
            self._send(401, b"please log in", extra={"WWW-Authenticate": 'FormBased realm="homeSec"'})

        def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8",
                  cache: str = "no-store", extra: Optional[dict] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            for key, value in security.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def _host_ok(self) -> bool:
            if host_allowed(self.headers.get("Host", ""), cfg.web_allowed_hosts):
                return True
            self._send(403, b"host name not allowed; add it to WEB_ALLOWED_HOSTS in the settings file")
            return False

        def do_GET(self):
            if not self._host_ok() or not self._https_only():
                return
            url = urlparse(self.path)
            path = url.path
            if path in public:
                if path == "/login":
                    if self._signed_in() and cfg.login:
                        return self._redirect("/")
                    return self._login_page({"wrong": "Wrong name or password.", "locked": "Too many tries. Wait a few minutes.",
                                             "out": "You are logged out."}.get(parse_qs(url.query).get("e", [""])[0], ""))
                return self._static(path.lstrip("/"))
            if not self._signed_in():
                return self._need_login(path)
            if path == "/api/status":
                status = app.status()
                status["user"] = {"name": self.user["name"], "role": self.user["role"], "login": cfg.login}
                return self._json(status)
            if path == "/api/events":
                return self._json({"events": app.events()})
            if path == "/stream.mjpg":
                return self._stream()
            if path == "/api/visits":
                return self._json({"visits": app.visits()})
            if path == "/api/files":
                return self._json(app.files())
            if path == "/api/stats":
                return self._json(app.stats())
            if path == "/api/system":
                return self._json(app.system.snapshot())
            if path in ("/api/settings", "/check.jpg", "/snapshot.jpg"):  # the settings page: admins only
                if self.user["role"] != "admin":
                    return self._send(403, b"this login can only watch")
                if path == "/snapshot.jpg":
                    if app.snapshot is None:
                        return self._send(503, b"no camera picture available")
                    try:
                        return self._send(200, app.run_job(app.snapshot), "image/jpeg")
                    except (TimeoutError, CameraError, OSError) as exc:
                        log.warning("snapshot for the ignore-area editor failed: %s", exc)
                        return self._send(503, b"the camera did not give a picture")
                if path == "/check.jpg":
                    return self._file(cfg.image_dir / ".check.jpg", "homesec_check.jpg", False)
                return self._json(app.settings_page(self.user["name"]))
            if path.startswith("/rejected/"):
                name = path[len("/rejected/"):]
                if not EVENT_NAME.match(name):
                    return self._send(404, b"not found")
                return self._file(cfg.image_dir / "rejected" / name, f"homesec_rejected_{name}",
                                  "download" in parse_qs(url.query))
            if path.startswith("/videos/"):
                return self._video(path[len("/videos/"):], "download" in parse_qs(url.query))
            if path.startswith("/pictures/"):
                return self._picture(path[len("/pictures/"):], "download" in parse_qs(url.query))
            self._static("index.html" if path in ("/", "/index.html") else path.lstrip("/"))

        def _static(self, name: str) -> None:
            if not STATIC_NAME.match(name):
                return self._send(404, b"not found")
            try:
                data = (cfg.static_dir / name).read_bytes()
            except OSError:
                if name == "index.html":
                    return self._send(500, f"web console files not found in {cfg.static_dir}".encode())
                return self._send(404, b"not found")
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, data, ctype, "no-cache")

        def _picture(self, name: str, download: bool = False) -> None:
            if not MEDIA_NAME.match(name):  # no slashes, one dot: nothing outside the picture folder
                return self._send(404, b"not found")
            self._file(cfg.image_dir / name, f"homesec_{name}", download)

        def _video(self, name: str, download: bool) -> None:
            """Visit videos and their pictures."""
            if not VISIT_MEDIA.match(name):
                return self._send(404, b"not found")
            self._file(app.visit_dir / name, f"homesec_visit_{name}", download)

        def _file(self, path: Path, download_name: str, download: bool) -> None:
            """A picture or video. Supports byte ranges: browsers (Safari above all) need them to play
            and seek in a video."""
            name = path.name
            types = {".mp4": "video/mp4", ".gif": "image/gif"}
            try:
                size = path.stat().st_size
                handle = path.open("rb")
            except OSError:
                return self._send(404, b"not found")
            with handle:
                start, end = 0, size - 1
                ranged = re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range", "").strip())
                if ranged and (ranged.group(1) or ranged.group(2)):
                    if ranged.group(1):
                        start = int(ranged.group(1))
                        end = min(int(ranged.group(2)), size - 1) if ranged.group(2) else size - 1
                    else:  # the last N bytes
                        start = max(0, size - int(ranged.group(2)))
                    if start > end or start >= size:
                        return self._send(416, b"range not satisfiable", extra={"Content-Range": f"bytes */{size}"})
                self.send_response(206 if ranged and (ranged.group(1) or ranged.group(2)) else 200)
                self.send_header("Content-Type", types.get(path.suffix, "image/jpeg"))
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                if ranged and (ranged.group(1) or ranged.group(2)):
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if download:
                    self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
                self.send_header("Cache-Control", "private, max-age=3600")
                for key, value in security.items():
                    self.send_header(key, value)
                self.end_headers()
                handle.seek(start)
                left = end - start + 1
                try:
                    while left > 0:
                        chunk = handle.read(min(65536, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except OSError:  # the viewer stopped watching
                    pass

        def _client_gone(self) -> bool:
            """True when the viewer closed the connection. Needed because with no new pictures there is
            nothing to write, and only a failing write would show it."""
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        def _stream(self) -> None:
            hub = app.hub
            if hub.viewers >= MAX_VIEWERS:
                return self._send(503, b"too many viewers")
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            for key, value in security.items():
                self.send_header(key, value)
            self.end_headers()
            seq = hub.add_viewer()
            try:
                while not hub.closed:
                    item = hub.wait(seq, timeout=5)
                    if item is None:
                        if self._client_gone():
                            break
                        continue
                    seq, frame = item
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame))
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
            except OSError:  # the viewer closed the page
                pass
            finally:
                hub.remove_viewer()

        def _same_site(self) -> bool:
            site = self.headers.get("Sec-Fetch-Site")
            if site:
                return site in ("same-origin", "none")
            origin = self.headers.get("Origin")
            return not origin or (origin != "null" and urlparse(origin).netloc == self.headers.get("Host"))

        def do_POST(self):
            if not self._host_ok() or not self._https_only():
                return
            if not self._same_site():  # a page on another site must not log in, delete or flip the switch
                return self._send(403, b"forbidden")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            path = urlparse(self.path).path
            if path == "/api/login":
                return self._login(length)
            known = ("/api/detection", "/api/events/delete", "/api/visits/delete", "/api/files/delete",
                     "/api/cleanup", "/api/logout", "/api/record", "/api/settings", "/api/mask", "/api/mail")
            settings_route = path.startswith(("/api/users/", "/api/validate/"))
            if path not in known and not settings_route:
                return self._send(404, b"not found")
            if not 0 <= length <= (600 if settings_route or path in ("/api/record", "/api/settings", "/api/mask") else 100):
                return self._send(400, b"bad request")
            body = self.rfile.read(length)
            # passwords are text: UTF-8, not ASCII
            form = parse_qs(body.decode("utf-8" if path.startswith("/api/users/") else "ascii", "replace"))
            if not self._signed_in():
                return self._send(401, b"please log in")
            if path == "/api/logout":
                token = self._cookie("homesec")
                if token:
                    app.store.end_session(token)
                self._audit("logout")
                return self._redirect("/login?e=out", self._session_cookie("", 0))
            if self.user["role"] != "admin":
                return self._send(403, b"this login can only watch")
            if path == "/api/record":
                return self._record(form)
            if path == "/api/settings":
                return self._setting(form)
            if path == "/api/mask":
                return self._mask(form)
            if path == "/api/mail":
                state = {"on": True, "off": False}.get(form.get("state", [""])[0])
                if state is None:
                    return self._send(400, b"bad request")
                app.settings.set_mail(state, self.user["name"])
                log.info("alert mails switched %s from the web page (%s, %s)", "on" if state else "off",
                         self.user["name"], self._ip())
                self._audit("setting", f"mail {'on' if state else 'off'}")
                return self._json(app.settings_page(self.user["name"]))
            if path.startswith("/api/users/"):
                return self._users(path[len("/api/users/"):], form)
            if path.startswith("/api/validate/"):
                return self._validate(path[len("/api/validate/"):])
            if path == "/api/files/delete":
                folder, stem = form.get("folder", [""])[0], form.get("stem", [""])[0]
                if folder not in FOLDERS or not STEM.match(stem):
                    return self._send(400, b"bad request")
                try:
                    removed = app.delete_files(folder, stem, self.user["name"])
                except OSError as exc:
                    log.error("could not delete %s/%s: %s", folder, stem, exc)
                    return self._send(500, b"could not delete")
                if not removed:
                    return self._send(404, b"not found")
                log.info("%s/%s deleted from the web page (%d files, %s)", folder, stem, removed, self.client_address[0])
                self._audit("delete", f"{folder}/{stem}")
                return self._json({"deleted": f"{folder}/{stem}", "files": removed})
            if path == "/api/cleanup":
                action, before = form.get("action", [""])[0], form.get("before", [""])[0]
                try:
                    gone = app.cleanup(action, before, self.user["name"])
                except ValueError:
                    return self._send(400, b"bad request")
                except OSError as exc:
                    log.error("clean-up %s failed: %s", action, exc)
                    return self._send(500, b"clean-up failed")
                log.info("clean-up %s%s from the web page: %d files, %.1f MB (%s)", action,
                         f" {before}" if before else "", gone["files"], gone["bytes"] / 1e6, self.client_address[0])
                self._audit("cleanup", f"{action} {before}".strip() + f": {gone['files']} files")
                return self._json(gone)
            if path == "/api/visits/delete":
                name = form.get("name", [""])[0]
                if not VISIT_NAME.match(name):
                    return self._send(400, b"bad request")
                try:
                    if not app.delete_visit(name, self.user["name"]):
                        return self._send(404, b"not found")
                except OSError as exc:
                    log.error("could not delete %s: %s", name, exc)
                    return self._send(500, b"could not delete the video")
                log.info("visit video %s deleted from the web page (%s)", name, self.client_address[0])
                self._audit("delete", f"visits/{name}")
                return self._json({"deleted": name, "visits": app.visits()})
            if path == "/api/events/delete":
                name = form.get("name", [""])[0]
                if not EVENT_NAME.match(name):
                    return self._send(400, b"bad request")
                try:
                    if not app.delete_event(name, self.user["name"]):
                        return self._send(404, b"not found")
                except OSError as exc:
                    log.error("could not delete %s: %s", name, exc)
                    return self._send(500, b"could not delete the picture")
                log.info("picture %s deleted from the web page (%s)", name, self.client_address[0])
                self._audit("delete", f"alerts/{name}")
                return self._json({"deleted": name, "events": app.events()})
            state = form.get("state", [""])[0]
            if state not in ("on", "off"):
                return self._send(400, b"bad request")
            app.control.set_paused(state == "off")
            log.info("detection switched %s from the web page (%s)", state, self.client_address[0])
            self._audit("detection", state)
            status = app.status()
            status["user"] = {"name": self.user["name"], "role": self.user["role"], "login": cfg.login}
            self._json(status)

        def _status_json(self) -> dict:
            status = app.status()
            status["user"] = {"name": self.user["name"], "role": self.user["role"], "login": cfg.login}
            return status

        def _record(self, form: dict) -> None:
            """The "Motion detected" button: film for 15..180 s, in steps of 15."""
            try:
                seconds = int(form.get("seconds", [""])[0])
            except ValueError:
                return self._send(400, b"bad request")
            if seconds % 15 or not 15 <= seconds <= 180:
                return self._send(400, b"bad request")
            if not app.can_record or app.record_request is None:
                return self._json({"error": "this camera cannot record video (see Settings > Validation)"}, 503)
            problem = app.record_request(seconds)
            if problem:
                return self._json({"error": problem}, 409)
            log.info("record button pressed by %s: %d s (%s)", self.user["name"] or "everyone", seconds, self._ip())
            self._audit("record", f"{seconds} s")
            app.manual = {"state": "starting", "remaining": float(seconds)}  # until the loop has started it
            self._json(self._status_json())

        def _setting(self, form: dict) -> None:
            name = form.get("detector", [""])[0]
            on = {"on": True, "off": False}.get(form.get("on", [""])[0])
            sens = form.get("sens", [""])[0] or None
            notify = {c: {"on": True, "off": False}.get(form.get(c, [""])[0]) for c in ("mail", "slack")}
            if name not in DETECTORS or (on is None and sens is None and all(v is None for v in notify.values())):
                return self._send(400, b"bad request")
            if app.control.paused:  # locked on the server too: the page only mirrors this
                log.warning("setting change refused, detection is off (%s, %s)", self.user["name"], self._ip())
                self._audit("setting_refused", f"{name}: detection is off")
                return self._json({"error": "Detection is off. Switch it on before changing the detectors."}, 409)
            try:
                app.settings.set(name, on, sens, self.user["name"], notify=notify)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            told = [f"{c} {'on' if v else 'off'}" for c, v in notify.items() if v is not None]
            detail = f"{name} " + " ".join(x for x in (("on" if on else "off") if on is not None else "",
                                                       f"sensitivity {sens}" if sens else "", *told) if x)
            log.info("setting changed from the web page: %s (%s, %s)", detail, self.user["name"], self._ip())
            self._audit("setting", detail)
            self._json(app.settings_page(self.user["name"]))

        def _mask(self, form: dict) -> None:
            if app.control.paused:  # locked with the other detection settings
                self._audit("setting_refused", "ignore areas: detection is off")
                return self._json({"error": "Detection is off. Switch it on before changing the ignore areas."}, 409)
            try:
                rects = parse_areas(form.get("areas", [""])[0], "areas")
                app.settings.set_mask(rects, self.user["name"])
            except (ConfigError, ValueError) as exc:
                return self._json({"error": str(exc)}, 400)
            log.info("ignore areas changed from the web page: %d (%s, %s)", len(rects), self.user["name"], self._ip())
            self._audit("setting", f"ignore areas: {len(rects)}")
            self._json(app.settings_page(self.user["name"]))

        def _users(self, action: str, form: dict) -> None:
            try:
                result = app.change_user(action, form, self.user["name"])
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            log.info("users: %s %s by %s (%s)", action, result.get("added") or result.get("removed") or result.get("changed"),
                     self.user["name"], self._ip())
            self._audit(f"user_{action}", str(result.get("added") or result.get("removed") or result.get("changed")))
            page = app.settings_page(self.user["name"])
            page["result"] = result
            self._json(page)

        def _validate(self, what: str) -> None:
            try:
                result = app.validate(what)
            except ValueError as exc:
                return self._json({"ok": False, "detail": str(exc)}, 400)
            except TimeoutError as exc:
                return self._json({"ok": False, "detail": str(exc)}, 504)
            self._audit("validate", what)
            self._json(result)

        def _login(self, length: int) -> None:
            if not 0 <= length <= 600:
                return self._send(400, b"bad request")
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            name = form.get("name", [""])[0].strip()[:64]
            password = form.get("password", [""])[0][:200]
            nxt = safe_next(form.get("next", ["/"])[0])
            keys = (f"ip:{self._ip()}", f"user:{name.lower()}")
            if app.locked_for(*keys):
                self._audit("login_locked", user=name)
                return self._redirect("/login?e=locked")
            user = app.store.check_password(name, password) if name and password else None
            if user is None:
                app.login_failed(*keys)
                self._audit("login_failed", user=name)
                log.warning("failed login for %r from %s", name, self._ip())
                return self._redirect("/login?e=wrong")
            app.login_ok(*keys)
            remember = form.get("remember", [""])[0] == "on"
            hours = cfg.session_hours if remember else 12
            token = app.store.new_session(user["id"], hours, self._ip(), self.headers.get("User-Agent", ""))
            self.user = user
            self._audit("login")
            log.info("%s logged in from %s", user["name"], self._ip())
            self._redirect(nxt, self._session_cookie(token, hours * 3600 if remember else None))

        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

    return Handler


def deleted_by(user: str) -> str:
    return f"deleted by {user}" if user else "deleted from the web page"


def html_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def safe_next(target: str) -> str:
    """Where to go after the login: only a path on this site, never another site."""
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"


def tls_context(cfg: Config) -> Optional[ssl.SSLContext]:
    """The certificate for https, or None for plain http (TLS=off, or auto without a certificate)."""
    if cfg.tls == "off" or (cfg.tls == "auto" and not cfg.tls_cert.is_file()):
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(str(cfg.tls_cert), str(cfg.tls_key))
    except (OSError, ssl.SSLError) as exc:
        raise ConfigError(f"cannot load the https certificate {cfg.tls_cert} / {cfg.tls_key}: {exc}; "
                          "run ./deploy.sh, which makes one, or set TLS=off") from None
    return context


class WebServer(ThreadingHTTPServer):
    """https and plain http on the same port: a connection that starts with a TLS handshake is encrypted,
    any other gets a redirect to https. So old http:// links and bookmarks keep working."""

    daemon_threads = True

    def __init__(self, address, handler, tls: Optional[ssl.SSLContext] = None):
        super().__init__(address, handler)
        self.tls = tls

    def finish_request(self, request, client_address):
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(10)
        try:
            first = request.recv(1, socket.MSG_PEEK)
        except OSError:
            return
        if first == b"\x16":  # a TLS handshake
            try:
                request = self.tls.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError) as exc:  # e.g. a browser that does not trust the certificate yet
                log.debug("https handshake with %s failed: %s", client_address[0], exc)
                return
            try:
                self.RequestHandlerClass(request, client_address, self)
            finally:
                try:
                    request.close()
                except OSError:
                    pass
            return
        self.RequestHandlerClass(request, client_address, self)


def start_web(app: App):
    cfg = app.cfg
    if cfg.web_port == 0:
        return None
    tls = tls_context(cfg)
    try:
        server = WebServer((cfg.web_host, cfg.web_port), make_handler(app), tls)
    except OSError as exc:  # detection must keep working without the page
        log.error("web page not started on %s:%d: %s", cfg.web_host, cfg.web_port, exc)
        return None
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    app.system.start()  # CPU and memory for the Stats tab, also while nobody looks: the sparklines need it
    shown = f"{socket.gethostname()}.local" if cfg.web_host in ("", "0.0.0.0") else cfg.web_host
    log.info("web console on %s://%s:%d/ (%s)", "https" if tls else "http", shown, cfg.web_port,
             "login required" if cfg.login else "NO login: keep it on a trusted network")
    if cfg.login and not app.store.users():
        log.warning("there are no logins yet: create one with: sudo -u homesec homesec adduser YOURNAME")
    return server


# --------------------------------------------------------------------------- commands


def make_frame_checker(cfg: Config, camera, check: ObjectCheck, app: App, watcher: Watcher) -> Callable:
    """The settings page's "check now": look at the camera picture with every detector and report how sure
    each one is. Runs on the detection thread, which owns the camera."""
    cv2 = check._cv2
    names = ("person", "bird", "dog", "cat")

    def run() -> dict:
        path = cfg.image_dir / ".check.jpg"
        camera.capture(path)
        image = cv2.imread(str(path))
        if image is None:
            raise OSError("cannot read the camera picture")
        found = []
        for name, score, box in check.scan(image, names):
            bar = app.settings.bar(name)
            seen = score >= bar
            found.append({"name": name, "score": round(score, 3), "bar": bar, "on": app.settings.enabled(name),
                          "action": app.settings.action(name), "seen": seen})
            if seen and box is not None:  # draw what it found
                h, w = image.shape[:2]
                a, b = (int(box[0] * w), int(box[1] * h)), (int(box[2] * w), int(box[3] * h))
                cv2.rectangle(image, a, b, (191, 212, 45), max(2, w // 400))
                cv2.putText(image, f"{name} {score:.0%}", (a[0], max(20, a[1] - 8)), cv2.FONT_HERSHEY_SIMPLEX,
                            max(0.6, w / 1600), (191, 212, 45), max(2, w // 700))
        scale = 960 / image.shape[1]
        if scale < 1:
            image = cv2.resize(image, (960, int(image.shape[0] * scale)))
        cv2.imwrite(str(path), image, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return {"ok": True, "at": f"{datetime.now():%H:%M:%S}", "picture": f"/check.jpg?t={int(time.time())}",
                "motion": {"score": round(watcher.last_score, 1), "bar": app.settings.min_area(),
                           "on": app.settings.enabled("motion") or check is None},
                "objects": found}

    return run


class Watchdog:
    """Watches the service from its own thread and says so when something is wrong, once, and again when it
    is fine: the detection loop stopped moving (a stuck camera), or the disk is nearly full. It also says
    when homeSec starts, and whether the last stop was clean (a crash or a power cut is not).

    notify(text) sends the message (Slack, or mail); event(kind, label, **extra) tells Home Assistant.
    Both are optional and a failure to deliver is only logged."""

    DISK_REPEAT = 6 * 3600  # while the disk stays low, remind every six hours

    def __init__(self, cfg: Config, notify: Callable, beat: Callable, free_gb: Callable,
                 event: Optional[Callable] = None, clock: Callable = time.monotonic):
        self.cfg = cfg
        self._notify, self._beat, self._free = notify, beat, free_gb
        self._event = event
        self._clock = clock
        self.stalled = False
        self.low = False
        self._low_told = float("-inf")
        self._host = socket.gethostname()

    def say(self, text: str, kind: str, **extra) -> None:
        try:
            self._notify(text)
        except Exception as exc:  # the watchdog itself must never fall over
            log.warning("watchdog could not send its message (%s): %s", kind, exc)
        if self._event is not None:
            try:
                self._event("watchdog", kind, **extra)
            except Exception as exc:
                log.warning("watchdog could not tell Home Assistant (%s): %s", kind, exc)

    def started(self, clean: bool) -> None:
        if clean:
            self.say(f":information_source: *homeSec* started on `{self._host}`.", "started")
        else:
            self.say(f":warning: *homeSec* started again on `{self._host}`: it was not stopped cleanly "
                     f"(a crash, a power cut or a reboot).", "restarted")

    def check(self) -> list:
        """One look. Returns the kinds of messages sent (for the tests)."""
        sent = []
        now = self._clock()
        age = now - self._beat()
        if age > self.cfg.stall_seconds and not self.stalled:
            self.stalled = True
            log.error("watchdog: the detection loop has not moved for %.0f s", age)
            self.say(f":warning: *homeSec* on `{self._host}`: the camera loop has not moved for {age:.0f} s. "
                     f"The camera may be stuck. Restart with `sudo systemctl restart homesec`.", "stalled",
                     seconds=round(age))
            sent.append("stalled")
        elif age <= self.cfg.stall_seconds and self.stalled:
            self.stalled = False
            log.info("watchdog: the detection loop moves again")
            self.say(f":white_check_mark: *homeSec* on `{self._host}`: the camera loop moves again.", "recovered")
            sent.append("recovered")
        free = self._free()
        if free is not None and free < self.cfg.disk_low_gb:
            if not self.low or now - self._low_told >= self.DISK_REPEAT:
                self.low, self._low_told = True, now
                log.warning("watchdog: only %.1f GB free", free)
                self.say(f":floppy_disk: *homeSec* on `{self._host}`: only {free:.1f} GB free on the disk with the "
                         f"pictures (alert below {self.cfg.disk_low_gb:g} GB). Old pictures go after {self.cfg.keep_days} "
                         f"days and videos after {self.cfg.visit_keep_days}; free some space or lower those.",
                         "disk_low", free_gb=round(free, 1))
                sent.append("disk_low")
        elif free is not None and self.low:
            self.low = False
            self.say(f":white_check_mark: *homeSec* on `{self._host}`: disk space is back to {free:.1f} GB free.",
                     "disk_ok", free_gb=round(free, 1))
            sent.append("disk_ok")
        return sent

    def run(self, stop: threading.Event, every: float = 10.0) -> None:
        while not stop.wait(every):
            try:
                self.check()
            except Exception as exc:
                log.warning("watchdog: %s", exc)


def cmd_backup(cfg: Config) -> int:
    store = Store(cfg.db_file)
    try:
        target = store.backup(cfg.backup_dir, max(cfg.backup_keep, 1))
    finally:
        store.close()
    print(f"database copied to {target}")
    return 0


def cmd_run(cfg: Config) -> int:
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    cfg.image_dir.mkdir(parents=True, exist_ok=True)
    prune(cfg.image_dir, cfg.keep_days)
    mailer = Mailer(cfg)
    mailer.start()
    slack = SlackNotifier(cfg) if cfg.slack_webhook else None
    if slack:
        slack.start()
    ha = HomeAssistantNotifier(cfg) if cfg.ha_webhook else None
    if ha:
        ha.start()
    marker = cfg.image_dir / ".running"  # there while homeSec runs: still there at the next start = not stopped cleanly
    clean_start = not marker.exists()
    try:
        marker.write_text(str(os.getpid()))
    except OSError as exc:
        log.warning("cannot write %s: %s", marker, exc)
    control = Control(cfg.image_dir / ".paused")
    if control.paused:
        log.info("starting with detection paused (use the web page to resume)")
    check = open_object_check(cfg)
    camera = open_camera(cfg)
    app = App(cfg, control, getattr(camera, "label", getattr(camera, "NAME", "")),
              objects=check.objects if check else ())
    server = None
    watcher = None
    try:
        camera.start()
        server = start_web(app)
        watcher = Watcher(cfg, camera, mailer, control=control, slack=slack, check=check, settings=app.settings, ha=ha)
        app.can_record = cfg.manual_record and watcher.video is not None
        app.record_request = watcher.request_record
        app.snapshot = camera.jpeg
        if check is not None:
            app.frame_checker = make_frame_checker(cfg, camera, check, app, watcher)
            app.model_note = f"{cfg.object_model.name} loaded"
        elif cfg.object_check == "off":
            app.model_note = "OBJECT_CHECK=off"
        else:
            app.model_note = "not available (see the log: OpenCV or the model file is missing)"
        if watcher.alert_videos:
            log.info("alert videos on: from %.0f s before an alert until %.0f s after the movement stopped "
                     "(at most %.0f s)", cfg.video_before, cfg.video_after, cfg.video_max)
        if watcher.visits:
            log.info("recording visits of %s (%.0f s before to %.0f s after, %.0f fps)", ", ".join(check.extra),
                     cfg.video_before, cfg.video_after, cfg.video_fps)
        if app.can_record:
            log.info("record button on: 15 to 180 s videos from the console")
        log.info("watching for movement (%.1f fps, min. area %.1f%%, cooldown %ds), mailing to %s%s",
                 cfg.fps, cfg.min_area, cfg.cooldown, ", ".join(cfg.mail_to), " and posting to Slack" if slack else "")
        if ha:
            log.info("telling Home Assistant about alerts, visits and recordings")
        if cfg.watchdog:
            def free_gb():
                try:
                    return shutil.disk_usage(cfg.image_dir).free / 1e9
                except OSError:
                    return None
            dog = Watchdog(cfg, make_notifier(cfg), lambda: app.beat, free_gb,
                           event=(lambda kind, label, **extra: ha.submit(ha_payload(cfg, kind, label, **extra))) if ha else None)
            threading.Thread(target=dog.run, args=(stop,), name="watchdog", daemon=True).start()
            threading.Thread(target=dog.started, args=(clean_start,), name="started", daemon=True).start()
            log.info("watchdog on: a message when the camera loop stalls (%.0f s) or less than %g GB is free",
                     cfg.stall_seconds, cfg.disk_low_gb)
        interval = 1.0 / cfg.fps
        view_failed = False
        live = camera.attach_live(app.hub) if hasattr(camera, "attach_live") else None
        live_fell_back = False
        watched = False
        if live is not None:
            log.info("live view: %d px wide, up to %.0f fps (recordings stay %dx%d)", cfg.live_width, cfg.live_fps,
                     *cfg.resolution)
        while not stop.is_set():
            began = time.monotonic()
            watcher.step()
            app.beat = time.monotonic()
            app.nightly_backup()
            app.score = watcher.last_score
            app.visiting = watcher.visit.label if watcher.visit else ""
            app.objects = check.objects if check else ()
            app.record = check.extra if watcher.visits and check else ()
            app.manual = watcher.manual_state()
            app.run_jobs()
            if live is not None and app.hub.viewers and not watched:
                live.last_sent = time.monotonic()  # someone started watching: give the feed 3 s
            watched = app.hub.viewers > 0
            fallback = live is not None and watched and live.stalled(time.monotonic())
            if fallback and not live_fell_back:
                log.warning("the live feed sends no pictures; using full-size captures for the live view")
            live_fell_back = bool(fallback) or (live_fell_back and app.hub.viewers > 0)
            # pictures for the live view are only made while someone is watching
            if app.hub.viewers and (live is None or fallback):
                try:
                    app.hub.publish(camera.jpeg())
                    view_failed = False
                except Exception as exc:  # the live view must never stop the alarm
                    if not view_failed:
                        log.warning("live view picture failed: %s", exc)
                        view_failed = True
            stop.wait(max(0.0, interval - (time.monotonic() - began)))
        log.info("stopping")
    finally:
        app.hub.close()
        if server is not None:
            server.shutdown()
            server.server_close()
        camera.close()
        if watcher is not None:
            watcher.flush()
        mailer.close()
        if slack:
            slack.close()
        if ha:
            ha.close()
        app.store.close()
        marker.unlink(missing_ok=True)  # a clean stop
    return 0


def cmd_slacktest(cfg: Config) -> int:
    if not cfg.slack_webhook:
        raise ConfigError("SLACK_WEBHOOK_URL is not set")
    try:
        post_slack(cfg, f":white_check_mark: homeSec test message from `{socket.gethostname()}`")
    except OSError as exc:
        log.error("posting to Slack failed: %s", exc)
        return 1
    log.info("test message posted to Slack%s", f" ({cfg.slack_channel})" if cfg.slack_channel else "")
    return 0


def cmd_snapshot(cfg: Config) -> int:
    cfg.image_dir.mkdir(parents=True, exist_ok=True)
    camera = open_camera(cfg)
    try:
        camera.start()
        settle_until = time.monotonic() + 2  # let auto exposure and white balance settle
        while time.monotonic() < settle_until:
            camera.read_gray()
        path = cfg.image_dir / f"{datetime.now():%Y-%m-%d_%H%M%S}.jpg"
        camera.capture(path)
    finally:
        camera.close()
    log.info("saved %s, sending it to %s", path, ", ".join(cfg.mail_to))
    try:
        send_message(cfg, build_message(cfg, path))
    except OSError as exc:
        log.error("sending the mail failed: %s", exc)
        return 1
    log.info("mail sent")
    return 0


def cmd_check(cfg: Config, image: Optional[str]) -> int:
    if not image:
        raise ConfigError("give a picture: homesec check /var/lib/homesec/2026-11-08_031502.jpg")
    check = ObjectCheck(cfg.object_model, cfg.objects, cfg.object_confidence)
    began = time.monotonic()
    found = check.find_in_file(Path(image))
    took = time.monotonic() - began
    if found is None:
        print(f"no {' or '.join(check.objects)} found (confidence {cfg.object_confidence:.0%} needed, {took:.2f} s)")
        return 1
    box = ", ".join(f"{v:.0%}" for v in found.box)
    print(f"{found.label}, {found.confidence:.0%} sure, at {box} (left, top, right, bottom; {took:.2f} s)")
    return 0


def ask_password(name: str) -> str:
    """Twice on a terminal; from standard input otherwise (one line), for scripts."""
    if not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass(f"Password for {name}: ")
        if password != getpass.getpass("Again: "):
            raise ConfigError("the two passwords are not the same")
    if len(password) < 8:
        raise ConfigError("use a password of at least 8 characters")
    return password


def cmd_users(cfg: Config, command: str, name: Optional[str], role: str) -> int:
    store = Store(cfg.db_file)
    try:
        if command == "users":
            users = store.users()
            if not users:
                print("no logins yet: homesec adduser NAME")
            for u in users:
                print(f"{u['name']:<20} {u['role']:<7} created {u['created_at']}   last login {u['last_login'] or 'never'}")
            return 0
        if not name:
            raise ConfigError(f"give a user name: homesec {command} NAME")
        if command == "adduser":
            store.add_user(name, ask_password(name), role)
            store.audit("adduser", name, "", role)
            print(f"login {name} added ({role})")
        elif command == "passwd":
            if not store.set_password(name, ask_password(name)):
                raise ConfigError(f"there is no user {name}")
            store.audit("passwd", name)
            print(f"password of {name} changed; its sessions are logged out")
        elif command == "deluser":
            if not store.delete_user(name):
                raise ConfigError(f"there is no user {name}")
            store.audit("deluser", name)
            print(f"login {name} removed")
        return 0
    finally:
        store.close()


def cmd_mailtest(cfg: Config) -> int:
    msg = build_message(cfg, subject="homeSec test mail",
                        body=f"If you read this, homeSec on {socket.gethostname()} can send mail.")
    try:
        send_message(cfg, msg)
    except OSError as exc:
        log.error("sending the mail failed: %s", exc)
        return 1
    log.info("test mail sent to %s", ", ".join(cfg.mail_to))
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="homesec", description="Mail a picture when the camera sees movement.")
    parser.add_argument("command", nargs="?", default="run",
                        choices=("run", "snapshot", "mailtest", "slacktest", "check", "adduser", "passwd", "deluser",
                                 "users", "backup"),
                        help="run (default): watch, mail and post to Slack; snapshot: mail one picture now; "
                             "mailtest / slacktest: send a test mail / Slack message; "
                             "check IMAGE: run the person check on a picture; "
                             "backup: copy the database to BACKUP_DIR now")
    parser.add_argument("image", nargs="?", help="picture for the check command; user name for adduser/passwd/deluser")
    parser.add_argument("--role", choices=("admin", "viewer"), default="admin",
                        help="for adduser: admin (everything) or viewer (watch only)")
    parser.add_argument("--env", metavar="FILE", help=f"settings file (default: first of $HOMESEC_ENV, ./.env, {DEFAULT_ENV_FILE})")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug messages")
    args = parser.parse_args(argv)

    fmt = "%(levelname)s %(message)s" if os.environ.get("JOURNAL_STREAM") else "%(asctime)s %(levelname)s %(message)s"
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format=fmt, stream=sys.stderr)

    try:
        cfg = Config.load(args.env)
        if not args.verbose:
            logging.getLogger().setLevel(cfg.log_level.upper())
        if args.command == "check":
            return cmd_check(cfg, args.image)
        if args.command in ("adduser", "passwd", "deluser", "users"):
            return cmd_users(cfg, args.command, args.image, args.role)
        return {"run": cmd_run, "snapshot": cmd_snapshot, "mailtest": cmd_mailtest,
                "slacktest": cmd_slacktest, "backup": cmd_backup}[args.command](cfg)
    except ConfigError as exc:
        log.error("settings: %s", exc)
        return EX_CONFIG
    except (CameraError, OSError) as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
