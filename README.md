# homeSec

homeSec is a small Raspberry Pi service: a camera watches a room, and when something moves homeSec mails you a picture.

It is one Python file (`homesec.py`) with no extra software: the camera is read with [picamera2](https://github.com/raspberrypi/picamera2), movement is detected with numpy, a small AI model checks with OpenCV that it is a person, and mail is sent with Python's `smtplib`. Earlier versions needed `motion`, `fswebcam`, `mutt`, `msmtp` and `inotify-tools`; those are gone.

Target: Raspberry Pi 4B with Raspberry Pi OS (Debian based, 64-bit recommended) and a Raspberry Pi camera on the ribbon cable (for example the HQ camera). USB webcams work too (`--usb`, see below).

```
camera --> homesec.service --> movement? --> person in the picture? --> saves jpg --> e-mail / Slack
```

How detection works, in two steps:

1. **Movement.** The camera delivers a small grey picture (320x240, 5 per second), cut into small blocks. Each block is compared with a background picture that slowly follows the scene, but only its *pattern* is compared, not its brightness. A police car's blue light on the wall, a lamp going on, clouds or the camera adjusting its exposure make the wall brighter or darker without changing its pattern, so they are ignored. A person in front of the wall changes the pattern. Touching changed blocks form a region; when the largest region covers at least `MIN_AREA` % of the picture for `FRAMES` frames in a row, that is movement. Camera noise at night is measured and ignored, and parts of the picture can be masked (`MASK`).
2. **Person check.** Then a small AI model ([YOLOX-tiny](https://github.com/Megvii-BaseDetection/YOLOX), Apache-2.0, runs on the Pi itself) looks at the full picture, and at a close-up of the movement when it is small. Only if it sees a person (or what you set in `OBJECTS`) is an alert sent. On a Pi 4 a check takes roughly half a second, and it only runs when something moves.

**Every alert is filmed.** The mail (about 2 seconds after the alert) has the picture and a short animated GIF of the seconds around the alert (`CLIP_*` settings), plus a link to the full video. That video is recorded in full resolution: the camera keeps the last 3 seconds of video in memory (encoded in hardware), so it starts *before* the alert, and it keeps recording until the movement has stopped (plus `VIDEO_AFTER`, 7 seconds; at most `VIDEO_MAX`, 1 minute). Watch it in the web console: events with a video have a ▶ and play it when opened. `ALERT_VIDEO=no` switches the videos off. After an alert, nothing is sent for `COOLDOWN` seconds (5 minutes by default).

**Visits.** Some visitors are welcome: when the check sees a **bird** (`RECORD_OBJECTS`), homeSec records a video instead of alerting, from 3 seconds *before* it was seen (the camera keeps the last seconds of video in memory, encoded in hardware) until 7 seconds after it was last seen, at most a minute. No mail, no Slack. The videos are in the web console under **Visits** (play, download, delete) and in `/var/lib/homesec/visits`, and are kept for 30 days (`VISIT_KEEP_DAYS`). Birds are small and fast, so for them the check zooms in tightly on the movement and accepts a lower confidence (`VISIT_CONFIDENCE`, 30%), but only where the movement is; now and then a leaf may still be taken for a bird, which only costs a short video. To also keep the cat: `RECORD_OBJECTS="bird,cat"`. Visits need `python3-av`, which `deploy.sh` installs.

## Install

```
git clone https://github.com/spuzzelsnest/homeSec.git
cd homeSec
./deploy.sh            # --no-check: without the person check
```

`deploy.sh` installs `python3-picamera2`, `python3-numpy`, `python3-pil` and `python3-opencv` with apt, downloads the person-check model (about 20 MB, checksum verified) to `/usr/local/share/homesec/models`, creates a `homesec` service user (member of `video`), installs the program as `/usr/local/bin/homesec`, creates `/etc/homesec/homesec.env` and installs and enables `homesec.service`. Run it again after updating the repo; your settings are left alone.

At the end `deploy.sh` tests everything itself and starts the service: it takes a camera picture and mails it, runs the person check on it, posts a Slack test message (if set up), restarts `homesec` and prints a short result table plus the last log lines. That is one test mail per run. On the first run it offers to open the settings file, because the mail settings must be filled in once. `./deploy.sh --no-test` skips the tests and does not start the service. The steps below are the same tests by hand, for troubleshooting. If `motion` is installed it is disabled, because it would keep the camera busy.

## Settings

```
sudoedit /etc/homesec/homesec.env
```

At least `MAIL_TO`, `SMTP_HOST`, `SMTP_USER` and `SMTP_PASSWORD`. All settings are explained in [`homesec.env.example`](homesec.env.example). After editing: `sudo systemctl restart homesec`.

**Gmail:** the old "Less secure apps" option no longer exists. Turn on 2-step verification and create an [app password](https://myaccount.google.com/apppasswords), then use `smtp.gmail.com`, your address as `SMTP_USER` and the app password as `SMTP_PASSWORD`. Any other SMTP provider works the same way. Google changes these rules from time to time, so check their current documentation.

Connections are encrypted (`starttls` on port 587, or `ssl` on 465) and the server certificate is checked.

## Test, step by step

1. Camera seen? `rpicam-hello --list-cameras` must list it. If it says "No cameras available", power off, reseat the ribbon cable (contacts towards the HDMI ports on a Pi 4B) and check `camera_auto_detect=1` in `/boot/firmware/config.txt`.
2. Mail works? `sudo -u homesec homesec mailtest` sends a test mail, no camera needed.
3. Camera + mail work? `sudo -u homesec homesec snapshot` takes a picture and mails it. Stop the service first (`sudo systemctl stop homesec`); only one program can use the camera.
4. Person check works? `sudo -u homesec homesec check /var/lib/homesec/<picture>.jpg` on the snapshot from step 3 (with you in it) must say `person, ..% sure`.
5. Start it: `sudo systemctl start homesec`, watch the log with `journalctl -u homesec -f` and walk in front of the camera.

## Commands

| Command | What it does |
|---|---|
| `homesec run` | Watch and mail (this is what the service runs) |
| `homesec snapshot` | Take one picture now and mail it |
| `homesec mailtest` | Send a test mail |
| `homesec slacktest` | Post a test message to Slack |
| `homesec check IMAGE` | Run the person check on a picture and show what it finds |
| `homesec backup` | Copy the database to `BACKUP_DIR` now (this also happens every night) |

Options: `--env FILE` uses another settings file, `-v` shows debug messages (including ignored movement and light changes, useful for tuning). Exit code 78 means a setting is wrong; the service then stops instead of retrying.

## Slack

Set `SLACK_WEBHOOK_URL` (an [incoming webhook](https://api.slack.com/messaging/webhooks) of your Slack app) and optionally `SLACK_CHANNEL="#sec-cams"` in the settings file, then run `sudo -u homesec homesec slacktest`. Every motion alert then also posts a message with links to the picture and the console. Webhooks cannot upload files, so the picture itself is a link (it opens on your home network only). Webhooks of Slack apps post to the channel chosen when the webhook was created and may ignore `SLACK_CHANNEL`: create the webhook for `#sec-cams`. A Slack failure never stops the mail.

## Web console

While the service runs, open `http://<name-or-ip-of-the-Pi>:8080/` (for example `http://pycam.local:8080/`). On a computer every tab fits one screen, without scroll bars. The console has four tabs (Settings is for admins):

- **Live** (the main screen): the live camera view (MJPEG, up to 4 viewers) with a red **REC** badge while a visit is being filmed; on the right the motion level with its graph and the activity (people and bird visits today, last alert, uptime, disk space); at the bottom a timeline with the past events: oldest on the left, newest on the right (it opens at *now*), a divider for every day, and more space between events that are further apart in time (long gaps are labelled, e.g. "6 h"). Switch between **People**, **Birds** and **All**; the arrows, a swipe or the mouse wheel scroll it, **Now** jumps back to the newest. Click a card to play the video; download and delete (two clicks) are on the card.
- **Files**: a file manager. Left the folders on the Pi (`alerts`, `visits`, `rejected`) with their sizes; in the middle the events in that folder (search by date, time, person or bird; sort newest, oldest or biggest first), each with its files (MP4, JPG, GIF); right a preview of the chosen event with its details (how sure, video length, until when it is kept), a download for every file, **Play video** and **Delete event** (two clicks; deletes all its files).
- **Stats**: free disk space and how long it lasts at this week's pace, pictures, GIFs and videos per kind, a chart of the space used per day over the last 14 days, clean-up buttons (rejected pictures, GIFs older than 2 days, everything before a date; each needs a second click) and the biggest videos (a click opens one in Files).

- **Settings** (admins only; not shown to a *viewer* login):
  - *Detection*: the master on/off switch, a **Send emails** switch (off: no alert is mailed, for any detector; Slack, Home Assistant and the console go on, the test mail button still works, and the Live tab says *Mail off*; it can be changed while detection is off), and a switch for each detector: **Normal motion** (movement that nothing was recognised in: an alert "Motion detected"), **People** (an alert with picture, GIF and video), **Birds**, **Dogs** and **Cats** (a recorded visit, no alert; list one in `OBJECTS` and it alerts instead). Every detector has a **Low / Normal / High** sensitivity: *High* reacts sooner and gives more false alarms, and a **Tell Mail / Slack** choice: who hears about it. By default an alert goes to both; switch one off, or both to keep the alert in the console only (the picture, GIF and video are still saved). Switch *Mail* or *Slack* on for a bird, dog or cat and it becomes an alert too; switch them off again and it is a quiet recorded visit. Home Assistant (below) gets every event whatever you choose here. The switches take effect at once and are kept in the database, so they win over the env file until you change them again (the env file gives the starting values: `OBJECT_CHECK`, `OBJECTS`, `RECORD_OBJECTS`, `MIN_AREA`, `OBJECT_CONFIDENCE`, `VISIT_CONFIDENCE`). Without the object model (OpenCV or `yolox_tiny.onnx` missing) the object switches are greyed out and every movement is an alert.
  - *Ignore areas*: draw rectangles on a camera picture (drag with the mouse or a finger) where movement does not count: a tree in the wind, a road, a window with a flickering light. **Save** applies them at once (the background starts over), **New picture** takes a fresh one, **Remove** and **Clear all** undo. They are kept in the database and replace `MASK` from the env file (which gives the starting areas). At most 16.
  - *Users*: add a user (admin or viewer), change a password (the user is logged out everywhere) and remove a user (two clicks). You cannot remove yourself or the last admin. Passwords need 8 characters.
  - *Validation*: what is in place (camera, model, video, mail, Slack, login, disk), **Check now** (takes one picture and runs the object model on it, so the camera and the model really answer, then re-reads every check and says in one line whether all are ok), and test buttons for mail, Slack and (when set up) Home Assistant.

Everything under *Detection* and *Ignore areas* is locked (blurred) while detection is switched off, and the server refuses changes to it as well, so it cannot be changed by editing the page. Every change and every refused attempt is in the audit log.

**Record button:** at the top of the right-hand column on Live (admins only) the red **Motion detected** button films the camera for the time set with the slider below it: 0 to 3 minutes in steps of 15 seconds (30 s at first; `RECORD_SECONDS` changes the starting value, and the browser remembers your choice). It blinks red while it films. The video is saved in `visits/` with the label *manual* and shows up in the timeline. It works while detection is paused, includes `VIDEO_BEFORE` seconds from before the press, and if an alert or visit is being filmed at that moment that video is simply kept running for at least that long. `RECORD_BUTTON=no` removes it.

The live picture is only sent while the Live tab is open. One button in the header pauses or resumes detection; while paused the camera is not watched and no alerts are sent, and the choice survives a restart. On a phone the tabs stack and scroll normally.

The live view has its own feed, apart from detection: the camera hands over a small copy of each frame (`LIVE_WIDTH`, 960 px; up to `LIVE_FPS`, 12 a second), which is turned into a JPEG in its own thread. Frames are skipped rather than queued, so the picture stays current, and detection runs at the same speed whether or not someone watches. The saved pictures and the videos keep the full `RESOLUTION`. On a slow network, lower `LIVE_WIDTH` (640) or `LIVE_QUALITY` (60).

The console is behind a login and served over https (see Security). `WEB_HOST="127.0.0.1"` limits it to the Pi itself (for example through an SSH tunnel), `WEB_PORT=0` switches it off. Requests from other websites and unknown host names are refused (`WEB_ALLOWED_HOSTS` adds names).

## Home Assistant

Set `HA_WEBHOOK_URL` and homeSec posts JSON to it: `event` is `alert` (with `label` person / motion / ..., `confidence`, `area`, `picture` and `picture_url`), `visit` (a bird, dog or cat), `recording` (the record button), `detection` (`paused` / `resumed`), `watchdog` (`started`, `restarted`, `stalled`, `recovered`, `disk_low`, `disk_ok`) or `test`. Every message also has `host` and `time`. In Home Assistant create an automation with the trigger *Webhook* (no external access needed: tick *local only*), for example:

```yaml
alias: Camera sees a person
trigger:
  - platform: webhook
    webhook_id: your-webhook-id
    local_only: true
condition:
  - condition: template
    value_template: "{{ trigger.json.event == 'alert' and trigger.json.label == 'person' }}"
action:
  - service: light.turn_on
    target: { entity_id: light.hallway }
  - service: notify.mobile_app_phone
    data:
      message: "{{ trigger.json.label }} on {{ trigger.json.host }} ({{ (trigger.json.confidence * 100) | round }}%)"
```

It only sends; Home Assistant cannot switch detection from there (that would need a login for it). A failed delivery is retried twice and then logged; it never holds up detection.

## Watchdog and backups

The **watchdog** runs in its own thread and sends a message, to Slack or by mail when Slack is not set up, when homeSec starts (saying so when the last stop was not clean: a crash or power cut), when the detection loop has not moved for `STALL_SECONDS` (a stuck camera; it says again when it moves), and when less than `DISK_LOW_GB` is free (again every six hours, and when it is fine). `WATCHDOG=no` switches it off. It does not restart anything by itself.

Every night after 03:00 the database is copied to `BACKUP_DIR` (default: `backups/` next to the database) as `homesec-YYYY-MM-DD.db`; `BACKUP_KEEP` copies are kept (7). The copies are consistent while homeSec runs and readable by the service user only, because they hold the password hashes. To restore, stop the service and put a copy in place of `homesec.db`. The pictures and videos are not part of it.

## Security: login, https, database

**Login.** The web console needs a login. Make one on the Pi (`deploy.sh` asks for the first one):

```
sudo -u homesec homesec adduser jan              # asks for the password twice
sudo -u homesec homesec adduser guest --role viewer   # can watch, not delete or pause detection
sudo -u homesec homesec passwd jan               # new password; logs out all of jan's sessions
sudo -u homesec homesec deluser guest
sudo -u homesec homesec users
```

Passwords are stored as scrypt hashes, never as text. A login sets a session cookie (HttpOnly, SameSite=Strict, Secure over https); the session itself is stored hashed. "Keep me signed in" lasts 30 days (`SESSION_HOURS`), otherwise 12 hours. After 5 wrong tries within 15 minutes, the name and the address are locked for 15 minutes. Logins, failed logins, logouts, deletes, clean-ups and pausing are written to an audit log in the database (who, when, from where). `LOGIN=no` switches the login off: only on a network you fully trust.

**https.** `deploy.sh` makes a self-signed certificate in `/etc/homesec/tls` (for `<hostname>`, `<hostname>.local` and the Pi's addresses, valid 825 days), and the console is served over https on the same port: `https://pycam.local:8080/`. Plain `http://` links get a redirect. A self-signed certificate is fine for a home/dev setup: the browser warns the first time ("not private"); check the address and accept it once per browser. To get rid of the warning, use a certificate your devices trust (for example made with `mkcert`, whose root you install on each device) and point `TLS_CERT` / `TLS_KEY` at it. A new certificate: delete `/etc/homesec/tls` and run `deploy.sh`.

**Database.** `/var/lib/homesec/homesec.db` (SQLite) indexes every event and its files, and holds the logins, sessions and audit log. The pictures and videos stay files; the database follows the folders by itself (new alerts, finished videos, deletes, clean-up) and keeps the history of events whose files are long deleted: when they went, and why (`deleted by jan`, `clean-up (GIFs older than 2 days) by jan`, `older than 7 days, removed automatically`, or `gone from disk` when something else removed them). The Stats tab counts them, and Files → *deleted (log)* lists them. The log is kept for `HISTORY_DAYS` (365 days; 0 = forever), much longer than the files themselves; the audit log too. Existing pictures and videos are imported the first time. Make a backup with `sudo -u homesec sqlite3 /var/lib/homesec/homesec.db ".backup /tmp/homesec.db"` (needs `sqlite3`).

Never forward the console's port on your router: for access from outside, use a VPN (for example Tailscale or WireGuard).

## Tuning

Every alert says what triggered it, for example `Person detected (person 87% sure, movement over 4.2% of the picture)`. The log (`journalctl -u homesec -f`) also lists movements that were *not* alerted because no person was seen. To look at those pictures, set `KEEP_REJECTED=yes`; they are kept in `/var/lib/homesec/rejected` (and deleted after `KEEP_DAYS`).

- **Still false alarms with a person in them that is not there**: raise `OBJECT_CONFIDENCE` (try 0.6–0.7).
- **People are missed**: check one of their pictures with `homesec check`. Lower `OBJECT_CONFIDENCE` (try 0.35), or `MIN_AREA` (try 0.5) when they are far away. In the dark the model sees much less: a lamp or an IR light helps.
- **Something always moves** (a tree, a TV, a window to the street): mask it with `MASK`.
- **Pets**: they are not people, so they are not alerted. Want them? `OBJECTS="person,cat,dog"`.
- **Too many mails**: raise `COOLDOWN`.
- `THRESHOLD` from older versions is no longer used; the log warns when it is still set.

## USB webcam

Run `./deploy.sh` (it installs `python3-opencv`) and set `CAMERA="opencv"`, optionally `VIDEO_DEVICE="/dev/video0"`, in the settings file. With `CAMERA="auto"` a USB webcam is used when no Pi camera is found. The Pi camera path is the one developed for this project; the USB path is basic.

## Updating from the older version (motion + fswebcam + msmtp)

Run `./deploy.sh`. It stops the old service, disables `motion`, gives the service user ownership of `/var/lib/homesec` and keeps your `/etc/homesec/homesec.env`. That file needs the new mail settings (`SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`; `EMAIL` still works as `MAIL_TO`). Afterwards you can remove the old software, the installer prints the commands.

## Troubleshooting

- **`settings: ...` and the service does not start**: fix `/etc/homesec/homesec.env`, then `sudo systemctl restart homesec`.
- **"not enough contiguous memory (CMA)" / `Cannot allocate memory`**: see "Out of camera memory" below.
- **"cannot open the camera ... busy"**: another program uses it. `sudo systemctl stop homesec` before `snapshot`, and make sure `motion` is disabled (`systemctl is-enabled motion`).
- **No mail**: `journalctl -u homesec -e`. Failed mails are retried twice; the picture stays in `/var/lib/homesec`.
- **Permission denied reading settings**: run commands as the service user: `sudo -u homesec homesec ...`.
- **A different `IMAGE_DIR`**: also add it to `ReadWritePaths=` in the service file (`sudo systemctl edit homesec`), then `sudo systemctl daemon-reload && sudo systemctl restart homesec`.

## Out of camera memory

The camera needs its picture buffers in one contiguous block of memory, the CMA pool, which is separate from normal RAM and has a fixed size. Each buffer holds a full picture, so large pictures and many buffers can exhaust it. The error looks like `OSError: [Errno 12] Cannot allocate memory` or "not enough contiguous memory (CMA)".

1. See how much CMA you have: `grep -i cma /proc/meminfo` (`CmaTotal` is the pool, `CmaFree` what is left while nothing uses the camera). Also check that no other camera program runs (`ps aux | grep -i -E 'cam|python'`), for example an older camera service.
2. Use smaller pictures: set `RESOLUTION="1280x720"` in `/etc/homesec/homesec.env`. The memory use is roughly width x height x 3 bytes x `BUFFER_COUNT`, so 1920x1080 with 3 buffers needs about 19 MB and 1280x720 about 8 MB, plus what the camera system keeps for itself.
3. Use fewer buffers: `BUFFER_COUNT=2` (default 3, picamera2 itself defaults to 6).
4. Give the camera more CMA: it is set with a parameter of the display overlay in `/boot/firmware/config.txt`, for example `dtoverlay=vc4-kms-v3d,cma-256`. The values your system supports are listed by `dtoverlay -h vc4-kms-v3d` (look for `cma-...`). Reboot afterwards. If your `config.txt` has no `vc4-kms-v3d` line, check the Raspberry Pi documentation for your OS version before changing it.

## Development

```
python3 -m unittest discover -s tests -v
```

The tests use a fake camera, a fake `picamera2` module and a mocked mail server, so they run on any computer with Python, numpy, Pillow and OpenCV (`pip install numpy pillow opencv-python-headless`). They do not replace a test with the real camera. GitHub runs them on every push (`.github/workflows/tests.yml`, Python 3.10 and 3.12).
