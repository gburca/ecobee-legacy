#!/usr/bin/env python3
"""
ecobee EB-STAT-02 local server + Home Assistant MQTT bridge (ecobee-legacy).

Takes the place of the retired ts.ecobee.com for an original ecobee Smart
thermostat. Sits behind tlsgw (SSLv3 offload, :8089 -> 127.0.0.1:8090).
Protocol details: docs/PROTOCOL.md.

How changes reach the thermostat (all verified on a real device):
  * The device POSTs /status (empty) every ~60 s. Replying to it with
    X-Ecobee-Type: thermostat + a full <thermostat> config makes the device
    apply that config (revision = device revision + 1). No reconnect needed.
  * At the start of every TLS session the device does POST /version then
    GET /thermostat. Replying to GET /thermostat with a minimal <thermostat>
    makes the device upload its full config (POST /thermostat). Used to
    refresh our copy. A refresh is forced by asking tlsgw to drop the session
    (write "__DROP__" to its inject port).
  * Edits are applied to our copy of the config, which stays current because
    the device uploads its config on its own after every on-screen change; an
    upload that arrives while edits are pending re-bases them.
  * Config XML is edited as text (calendarEvent blocks swapped using templates
    the device itself produced and accepted), never re-serialised, so
    everything else stays byte-identical.
"""
import datetime
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import zlib
import xml.etree.ElementTree as ET

import paho.mqtt.client as mqtt

import schedule as sched

BASE = os.path.dirname(os.path.abspath(__file__))
LISTEN = ("127.0.0.1", int(os.environ.get("LISTEN_PORT", "8090")))
INJECT = ("127.0.0.1", int(os.environ.get("INJECT_PORT", "8099")))
MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER")
MQTT_PASS = os.environ.get("MQTT_PASS")
STATE_DIR = os.environ.get("STATE_DIR", os.path.join(BASE, "state"))
# Optional per-request dump of the device's traffic (about 1,400 files a day); empty = off.
LOG_DIR = os.environ.get("REQUEST_LOG_DIR", "")
TEMPLATES = os.path.join(BASE, "templates")
# Keep the thermostat's clock right: ecobee's server used to maintain its UTC offset.
CLOCK_SYNC = os.environ.get("CLOCK_SYNC", "1") != "0"
REFRESH_EVERY = int(os.environ.get("REFRESH_EVERY_S", "21600"))  # safety re-read (device also uploads on its own after changes)
DISC = "homeassistant"
os.makedirs(STATE_DIR, exist_ok=True)
if LOG_DIR:
    os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("bridge")

ERROR_500 = (b"<error>\n  <xmlVersion>1</xmlVersion>\n  <number>500</number>\n"
             b"  <text>Internal Server Error</text>\n</error>")
MINIMAL_FMT = ("<thermostat>\n  <xmlVersion>1</xmlVersion>\n"
               "  <thermostatIdentifier>{id}</thermostatIdentifier>\n</thermostat>\n")

HOLD_DURATIONS = {"2 hours": 2, "4 hours": 4, "8 hours": 8, "Indefinite": None}
DEVICE_MODES = ["heat", "cool", "off"]
HUMIDITY_MIN, HUMIDITY_MAX = 15, 50               # % RH target range offered in HA
VAC_SLOTS = 24                                    # vacation rows offered in HA
VAC_STEP_MIN = 15                                 # vacation start/end granularity
COMFORT_SLOTS = 6                                 # comfort settings offered for editing
SCHED_SLOTS = 24                                  # schedule rows offered in HA
HEAT_RANGE, COOL_RANGE = (45, 79), (65, 92)       # °F setpoints offered in HA
COMFORT_MIN_GAP = 20                              # tenths of °F between heat and cool
LOCAL_TZ = os.environ.get("TZ", "UTC")           # must be the thermostat's time zone
F10 = lambda v: round(int(v) / 10.0, 1)           # device temps are tenths of degF


# ---------------------------------------------------------------- config XML text ops
EVENT_RE = re.compile(r"[ \t]*<calendarEvent>.*?</calendarEvent>\n?", re.S)


def field(block, tag):
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", block)
    return m.group(1) if m else None


def set_field(block, tag, value):
    new, n = re.subn(rf"<{tag}>[^<]*</{tag}>", f"<{tag}>{value}</{tag}>", block, count=1)
    if n != 1:
        raise ValueError(f"field {tag} not found")
    return new


def events(cfg):
    """List of (span, block_text, info dict) for program/calendarEvents."""
    out = []
    for m in EVENT_RE.finditer(cfg):
        b = m.group(0)
        out.append((m.span(), b, {k: field(b, k) for k in (
            "name", "owner", "type", "isActive", "idtInitiated", "heatHoldTemp",
            "coolHoldTemp", "isHeatOff", "isCoolOff", "startDate", "startTime",
            "endDate", "endTime")}))
    return out


def remove_events(cfg, pred):
    for (s, e), _b, info in sorted(events(cfg), key=lambda t: -t[0][0]):
        if pred(info):
            cfg = cfg[:s] + cfg[e:]
    return cfg


def insert_event(cfg, block):
    m = re.search(r"\n([ \t]*)</calendarEvents>", cfg)
    if not m:
        raise ValueError("no </calendarEvents> in config")
    indent = m.group(1) + "  "
    block = block.strip("\n")
    block = indent + block.lstrip() if not block.startswith(indent) else block
    return cfg[:m.start()] + "\n" + block + cfg[m.start():]


def event_block(template, **fields):
    b = open(os.path.join(TEMPLATES, template)).read()
    for k, v in fields.items():
        b = set_field(b, k, v)
    return b


def bump_revision(cfg):
    rev = int(field(cfg, "revision"))
    return set_field(cfg, "revision", str(rev + 1))


def ev_dt(date, tm):
    return datetime.datetime.strptime(f"{date} {tm}", "%Y-%m-%d %H:%M:%S")


def now_local():
    return datetime.datetime.now().replace(microsecond=0)


# ---------------------------------------------------------------- shared state
class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.tstat_id = None
        self.config = None              # latest config as the device has it (text)
        self.config_time = 0.0
        self.push_ops = []              # edits not yet delivered to the device
        self.push_cfg = None            # config + push_ops, waiting for the next /status
        self.push_since = 0.0
        self.refresh_requested = False
        self.refresh_time = 0.0
        self.awaiting_upload = False
        self.live = {}                  # from stateChange
        self.interval = {}              # from intervalStatus (newest reading)
        self.last_seen = 0.0
        self.versions = {}
        self.hold_duration = "2 hours"
        self.vac_form = {"start": "", "end": "", "heat": 55.0, "cool": 85.0}
        self.notice = ""                # result of the last vacation command, shown in HA
        self.sched_day = "Monday"       # day(s) the schedule pickers show and edit
        self.sched_notice = ""          # result of the last schedule command
        self.load()

    def load(self):
        try:
            s = json.load(open(os.path.join(STATE_DIR, "bridge.json")))
            self.tstat_id = s.get("tstat_id")
            self.hold_duration = s.get("hold_duration", self.hold_duration)
            self.vac_form.update(s.get("vac_form", {}))
            self.sched_day = s.get("sched_day", self.sched_day)
            self.versions = s.get("versions", {})
            self.push_ops = s.get("push_ops", [])     # undelivered edits survive a restart
            if self.push_ops:
                self.push_since = time.time()
        except Exception:
            pass
        try:
            r = json.load(open(os.path.join(STATE_DIR, "readings.json")))
            self.live, self.interval = r.get("live", {}), r.get("interval", {})
        except Exception:
            pass
        p = os.path.join(STATE_DIR, "config.xml")
        if os.path.exists(p):
            self.config = open(p).read()
            self.config_time = os.path.getmtime(p)
            self.tstat_id = self.tstat_id or field(self.config, "identifier")

    def save(self):
        tmp = os.path.join(STATE_DIR, "bridge.json.tmp")
        json.dump({"tstat_id": self.tstat_id, "hold_duration": self.hold_duration,
                   "vac_form": self.vac_form, "sched_day": self.sched_day,
                   "versions": self.versions,
                   "push_ops": self.push_ops}, open(tmp, "w"))
        os.replace(tmp, os.path.join(STATE_DIR, "bridge.json"))

    def save_readings(self):
        """Keep the latest readings across restarts; otherwise HA has no temperature or
        setpoint until the thermostat next reports (up to 15 min)."""
        tmp = os.path.join(STATE_DIR, "readings.json.tmp")
        json.dump({"live": self.live, "interval": self.interval}, open(tmp, "w"))
        os.replace(tmp, os.path.join(STATE_DIR, "readings.json"))

    def store_config(self, text):
        self.config = text
        self.config_time = time.time()
        tmp = os.path.join(STATE_DIR, "config.xml.tmp")
        open(tmp, "w").write(text)
        os.replace(tmp, os.path.join(STATE_DIR, "config.xml"))


ST = State()


def drop_session():
    """Ask tlsgw to close the device's TLS session -> device reconnects and we
    get a fresh config upload via GET /thermostat."""
    try:
        with socket.create_connection(INJECT, timeout=3) as s:
            s.sendall(b"__DROP__")
        log.info("requested TLS session drop (refresh)")
    except OSError as e:
        log.warning("could not reach tlsgw inject port: %s", e)


def request_refresh():
    with ST.lock:
        if time.time() - ST.refresh_time < 240:
            return          # reconnect + upload takes 1-3 min; never interrupt it
        ST.refresh_requested = True
        ST.refresh_time = time.time()
    drop_session()


def rebuild_push():
    """push_cfg = latest known device config + all undelivered ops (caller holds lock).
    The device uploads its config on its own after any change made on its screen,
    so ST.config is normally current and no reconnect is needed."""
    if not ST.config:
        ST.push_cfg = None
        return
    cfg, ok = ST.config, []
    for op in ST.push_ops:
        try:
            cfg = apply_op(cfg, op)
            ok.append(op)
        except Exception as e:
            log.error("op %s dropped: %s", op, e)
    ST.push_ops = ok
    if not ok:
        ST.push_cfg = None
        return
    ET.fromstring(cfg)                    # must still be well-formed
    ST.push_cfg = bump_revision(cfg)
    log.info("push rev %s ready with %d op(s)", field(ST.push_cfg, "revision"), len(ok))


def queue_op(op):
    """Queue an edit; it goes out with the device's next /status poll (<= ~60 s)."""
    with ST.lock:
        if ST.config:
            apply_op(ST.push_cfg or ST.config, op)   # validate now; raises if impossible
        ST.push_ops.append(op)
        if not ST.push_since:
            ST.push_since = time.time()
        log.info("queued op %s", op)
        rebuild_push()
        ST.save()
        need_refresh = not ST.config
    if need_refresh:
        request_refresh()
    if op["op"].startswith(("vacation", "schedule")):
        publish_discovery()       # vacation/schedule rows reflect the pending edit right away
    publish_state()


# ---------------------------------------------------------------- edit operations
def apply_op(cfg, op):
    kind = op["op"]
    if kind == "hold":
        heat, cool = op["heat"], op["cool"]
        start = now_local()
        hours = op.get("hours")
        end = start + datetime.timedelta(hours=hours) if hours else datetime.datetime(2035, 1, 1)
        cfg = remove_events(cfg, lambda i: i["name"] == "hold")
        cfg = insert_event(cfg, event_block(
            "hold.xml", isActive="true", idtInitiated="false", name="hold", owner="system",
            heatHoldTemp=heat, coolHoldTemp=cool, isHeatOff="false", isCoolOff="false",
            isOccupied=op.get("occupied", "true"),
            startDate=f"{start:%Y-%m-%d}", startTime=f"{start:%H:%M:%S}",
            endDate=f"{end:%Y-%m-%d}", endTime=f"{end:%H:%M:%S}"))
    elif kind == "resume":
        cfg = remove_events(cfg, lambda i: i["name"] == "hold")
    elif kind == "mode":
        cfg = set_field(cfg, "hvacMode", op["mode"])
    elif kind == "humidifier_mode":
        cfg = set_field(cfg, "humidifierMode", op["mode"])
    elif kind == "humidity":
        cfg = set_field(cfg, "humidity", str(op["value"]))
    elif kind == "comfort_temps":
        cfg = sched.set_comfort_temps(cfg, op["ref"], op["heat"], op["cool"])
    elif kind in ("schedule_time", "schedule_remove"):
        if op.get("ref") and op["ref"] not in {c["ref"] for c in sched.comfort_settings(cfg)}:
            raise ValueError(f"no comfort setting {op['ref']!r}")
        wk = sched.week(sched.parse_periods(cfg))
        if not wk:
            raise ValueError("no schedule in config")
        wk = sched.normalize(wk)
        if kind == "schedule_time":
            wk, _ = sched.set_time(wk, op["days"], op["ref"], op["minute"])
        else:
            wk = sched.remove(wk, op["minute"], op["days"])
        if not wk:
            raise ValueError("the schedule would be empty")
        cfg = sched.replace_periods(cfg, wk)
    elif kind == "utc_offset":
        cfg = set_field(cfg, "timeZoneOffsetMinutes", str(op["minutes"]))
    elif kind == "vacation_add":
        # The thermostat truncates event names to 12 characters.
        names = {i["name"] for _s, _b, i in events(cfg)}
        name, n = op["name"][:12], 2
        while name in names:
            name, n = f"{op['name'][:9]} {n}"[:12], n + 1
        cfg = insert_event(cfg, event_block(
            "vacation.xml", isActive="true", idtInitiated="false", name=name, owner="user",
            heatHoldTemp=op["heat"], coolHoldTemp=op["cool"],
            isHeatOff="false", isCoolOff="false",
            startDate=op["start"][:10], startTime=op["start"][11:] + ":00",
            endDate=op["end"][:10], endTime=op["end"][11:] + ":00"))
    elif kind == "vacation_delete":
        # match on the time window, not the name (names get truncated by the device)
        def match(i):
            return (i["owner"] == "user" and
                    f"{i['startDate']} {i['startTime'][:5]}" == op["start"] and
                    f"{i['endDate']} {i['endTime'][:5]}" == op["end"])
        before = cfg
        cfg = remove_events(cfg, match)
        if cfg == before:
            raise ValueError(f"no vacation {op['start']} -> {op['end']} in config")
    else:
        raise ValueError(f"unknown op {kind}")
    return cfg


def on_fresh_config(text):
    """Called with every full config the device uploads."""
    with ST.lock:
        ST.store_config(text)
        ST.tstat_id = ST.tstat_id or field(text, "identifier")
        ST.awaiting_upload = False
        if ST.push_ops:
            rebuild_push()                        # rebase undelivered edits on the new upload
    publish_discovery()   # vacation list may have changed
    publish_state()


# ---------------------------------------------------------------- HTTP side (device)
def ecobee_time(now):
    frac = f"{now.microsecond:06d}".rstrip("0") or "0"
    return f"{now:%H:%M:%S}.{frac}"


def build_response(req_headers, xtype, body):
    now = datetime.datetime.now(datetime.timezone.utc)
    hdrs = [
        "HTTP/1.0 200 OK",
        "Content-Type: text/xml",
        f"Content-Length: {len(body)}",
        f"X-Ecobee-Adler: {zlib.adler32(body) & 0xffffffff}",
        f"X-Ecobee-Date: {now:%Y-%m-%d}",
        f"X-Ecobee-Time: {ecobee_time(now)}",
        f"X-Ecobee-Id: {req_headers.get('x-ecobee-id', '')}",
        f"X-Ecobee-Auth: {req_headers.get('x-ecobee-auth', '')}",
        "User-Agent: idt",
        f"X-Ecobee-Type: {xtype}",
    ]
    return ("\r\n".join(hdrs) + "\r\n\r\n").encode("latin1") + body


def read_request(conn):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    headers = {}
    for ln in lines[1:]:
        if b":" in ln:
            k, v = ln.split(b":", 1)
            headers[k.decode("latin1").strip().lower()] = v.decode("latin1").strip()
    clen = int(headers.get("content-length", "0") or 0)
    while len(body) < clen:
        chunk = conn.recv(4096)
        if not chunk:
            break
        body += chunk
    return lines[0].decode("latin1"), headers, body


def handle_device(method, path, headers, body):
    """Return (x_ecobee_type, body) for one device request; update state."""
    endpoint = path.strip("/").split("/")[0]
    parts = path.strip("/").split("/")
    with ST.lock:
        ST.last_seen = time.time()
        if len(parts) > 1 and parts[1].isdigit() and not ST.tstat_id:
            ST.tstat_id = parts[1]
            ST.save()
        tid = ST.tstat_id or ""

    if endpoint == "status":
        with ST.lock:
            if ST.push_cfg:
                cfg, ST.push_cfg = ST.push_cfg, None
                ST.push_ops, ST.push_since = [], 0.0
                ST.save()
                log.info("pushing config rev %s on /status", field(cfg, "revision"))
                ST.store_config(cfg)          # device adopts it as-is
                threading.Thread(target=lambda: (publish_discovery(), publish_state()),
                                 daemon=True).start()
                return "thermostat", cfg.encode("latin1")
        threading.Thread(target=publish_state, daemon=True).start()
        return "error", ERROR_500

    if endpoint == "thermostat" and method == "GET":
        with ST.lock:
            ST.refresh_requested = False
            ST.awaiting_upload = True
            if ST.push_cfg:   # session started while a push was waiting: send it here
                cfg, ST.push_cfg = ST.push_cfg, None
                ST.push_ops, ST.push_since = [], 0.0
                ST.save()
                ST.store_config(cfg)
                log.info("pushing config rev %s on GET /thermostat", field(cfg, "revision"))
                return "thermostat", cfg.encode("latin1")
        # minimal reply -> device uploads its full config (POST /thermostat)
        return "thermostat", MINIMAL_FMT.format(id=tid).encode()

    if endpoint == "thermostat" and method == "POST" and body:
        on_fresh_config(body.decode("latin1"))
    elif endpoint == "stateChange" and body:
        r = ET.fromstring(body)
        with ST.lock:
            ST.live = {c.tag: c.text for c in r}
            ST.live["_t"] = time.time()
            ST.save_readings()
        threading.Thread(target=publish_state, daemon=True).start()
    elif endpoint == "intervalStatus" and body:
        r = ET.fromstring(body)
        z = r.find("zones/intervalStatusZone")
        last = lambda e, t: (e.findtext(t) or "").split(",")[-1] if e is not None else None
        with ST.lock:
            ST.interval = {
                "utc": f"{r.findtext('utcDate')} {r.findtext('utcTime')}",
                "temp": last(z, "actualAveTemperature"),
                "humidity": last(z, "actualHumidity"),
                "heat": last(z, "expectedHeatTemperature"),
                "cool": last(z, "expectedCoolTemperature"),
                "climate": last(z, "climateName"),
                "event": last(z, "calendarEventName"),
                "hvacMode": last(z, "hvacMode"),
                "auxHeat1": last(r, "auxHeat1"),
                "compCool1": last(r, "compCool1"),
                "fan": last(r, "fan"),
            }
            ST.save_readings()
        threading.Thread(target=publish_state, daemon=True).start()
    elif endpoint == "version" and body:
        try:
            r = ET.fromstring(body)
            with ST.lock:
                ST.versions = {k: r.findtext(k) for k in ("idtVersion", "bootVersion")}
                ST.save()
        except ET.ParseError:
            pass
    return "error", ERROR_500


def serve_device():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(LISTEN)
    s.listen(16)
    log.info("device backend on %s", LISTEN)
    while True:
        conn, _ = s.accept()
        threading.Thread(target=device_conn, args=(conn,), daemon=True).start()


def device_conn(conn):
    try:
        req = read_request(conn)
        if not req:
            return
        line, headers, body = req
        method, _, tail = line.partition(" ")
        path = tail.rsplit(" ", 1)[0]
        if body and headers.get("content-type", "").startswith("zlib"):
            try:
                body = zlib.decompress(body)
            except zlib.error:
                pass
        xtype, rbody = handle_device(method, path, headers, body)
        conn.sendall(build_response(headers, xtype, rbody))
        endpoint = path.strip("/").split("/")[0]
        if endpoint != "status" or xtype != "error":
            if LOG_DIR:
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S.%f")
                with open(os.path.join(LOG_DIR, f"{stamp}_{method}_{endpoint}.log"), "wb") as f:
                    f.write(f"=== {line} ===\n".encode())
                    f.write(b"--- request body (inflated) ---\n" + body)
                    f.write(f"\n--- reply type: {xtype} ---\n".encode() + rbody + b"\n")
            log.info("%s %s -> %s", method, path, xtype)
    except Exception:
        log.exception("device request failed")
    finally:
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        conn.close()


# ---------------------------------------------------------------- derived view
def active_hold(cfg, now):
    for _s, _b, i in events(cfg or ""):
        if i["name"] == "hold" and i["isActive"] == "true":
            try:
                if ev_dt(i["startDate"], i["startTime"]) <= now < ev_dt(i["endDate"], i["endTime"]):
                    return i
            except ValueError:
                pass
    return None


def vacations(cfg):
    out = []
    for _s, _b, i in events(cfg or ""):
        if i["owner"] == "user" and i["isActive"] == "true":
            out.append({
                "name": i["name"],
                "start": f"{i['startDate']} {i['startTime'][:5]}",
                "end": f"{i['endDate']} {i['endTime'][:5]}",
                "heat": F10(i["heatHoldTemp"]), "cool": F10(i["coolHoldTemp"]),
                "created_on": "thermostat" if i["idtInitiated"] == "true" else "server",
            })
    return sorted(out, key=lambda v: v["start"])


def nice_dt(s, now=None):
    """'2026-12-23 17:30' -> 'Wed Dec 23, 5:30 PM' (year added when not this year)."""
    d = datetime.datetime.strptime(s, "%Y-%m-%d %H:%M")
    now = now or now_local()
    yr = f" {d.year}" if d.year != now.year else ""
    return f"{d:%a %b} {d.day}{yr}, {d.strftime('%I:%M %p').lstrip('0')}"


def vac_label(v):
    return (f"{nice_dt(v['start'])} → {nice_dt(v['end'])}  "
            f"({v['heat']:g}°–{v['cool']:g}°F)")


def vac_event_name(start, end):
    """Name shown on the thermostat, which keeps 12 characters: 'Feb 1-14', 'Dec 23-Jan 4'."""
    a = f"{start:%b} {start.day}"
    b = str(end.day) if (end.year, end.month) == (start.year, start.month) else f"{end:%b} {end.day}"
    name = f"{a}-{b}"
    return name if len(name) <= 12 else name.replace(" ", "")


def parse_local_dt(payload):
    """HA datetime entity sends ISO with an offset (usually UTC); legacy form is
    'YYYY-MM-DD HH:MM' local. Returns naive local time rounded to VAC_STEP_MIN."""
    d = datetime.datetime.fromisoformat(payload.strip().replace("Z", "+00:00"))
    if d.tzinfo:
        d = d.astimezone().replace(tzinfo=None)     # container TZ = thermostat TZ
    d = d.replace(second=0, microsecond=0)
    m = (d.minute + VAC_STEP_MIN // 2) // VAC_STEP_MIN * VAC_STEP_MIN
    return d.replace(minute=0) + datetime.timedelta(minutes=m)


def fmt_dt(d):
    return f"{d:%Y-%m-%d %H:%M}"


def vac_form_defaults():
    """Make sure the vacation form has sane start/end (caller holds lock)."""
    f, now = ST.vac_form, now_local()
    try:
        start = datetime.datetime.strptime(f["start"], "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        start = None
    try:
        end = datetime.datetime.strptime(f["end"], "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        end = None
    if start is None or start < now - datetime.timedelta(days=1):
        start = (now + datetime.timedelta(days=1)).replace(hour=8, minute=0)
        f["start"] = fmt_dt(start)
    if end is None or end <= start:
        f["end"] = fmt_dt((start + datetime.timedelta(days=7)).replace(hour=18, minute=0))


# The thermostat's day screen: one start time per comfort setting, or "Disabled".
SCHED_PROMPTS = {"home": "I come home at", "sleep": "I go to sleep at",
                 "wakeup": "I wake up at", "away": "I leave home at"}
DISABLED, VARIES = "Disabled", "Varies"
TIME_CHOICES = [DISABLED] + [sched.time_label(m) for m in range(0, sched.DAY_MIN, sched.STEP_MIN)]


def sched_prompt(c):
    return SCHED_PROMPTS.get(c["ref"], f"{c['name']} starts at")


def sched_times_view(cfg, comforts):
    """{climateRef: start time label, "Disabled", or "Varies" when the chosen days differ}."""
    wk = sched.normalize(sched.week(sched.parse_periods(cfg)))
    days = sched.DAY_CHOICES.get(ST.sched_day, [0])
    per_day = [sched.day_times(wk, d) for d in days]
    out = {}
    for c in comforts:
        ts = {t.get(c["ref"]) for t in per_day}
        t = ts.pop() if len(ts) == 1 else VARIES
        out[c["ref"]] = t if t == VARIES else DISABLED if t is None else sched.time_label(t)
    return out


def half_hour(payload):
    """'HH:MM[:SS]' -> minutes of the day, rounded to the schedule's 30-minute steps."""
    h, m = (int(x) for x in payload.strip().split(":")[:2])
    return (int(round((h * 60 + m) / sched.STEP_MIN)) * sched.STEP_MIN) % sched.DAY_MIN


def schedule_rows(cfg, comforts):
    names = {c["ref"]: c for c in comforts}
    rows = []
    for e in sched.entries(cfg):
        c = names.get(e["ref"])
        rows.append({**e, "comfort": (f"{c['name']} · {F10(c['heat']):g}°–{F10(c['cool']):g}°F"
                                      if c else e["ref"])})
    return rows


def view():
    with ST.lock:
        cfg, live, iv = ST.push_cfg or ST.config, dict(ST.live), dict(ST.interval)
        now = now_local()
        mode = field(cfg, "hvacMode") if cfg else None
        hold = active_hold(cfg, now)
        heat = F10(hold["heatHoldTemp"]) if hold else (F10(iv["heat"]) if iv.get("heat") else None)
        cool = F10(hold["coolHoldTemp"]) if hold else (F10(iv["cool"]) if iv.get("cool") else None)
        temp = F10(live["temperature"]) if live.get("temperature") else (
            F10(iv["temp"]) if iv.get("temp") else None)
        hum = live.get("humidity") or iv.get("humidity")
        if live:
            action = ("heating" if live.get("aux") == "1" else "cooling" if live.get("cool") == "1"
                      else "fan" if live.get("fan") == "1" else "idle")
        else:
            action = None
        if mode == "off":
            action = "off"
        vacs = vacations(cfg)
        cur_vac = next((v for v in vacs if v["start"] <= f"{now:%Y-%m-%d %H:%M}" < v["end"]), None)
        event = ("hold" if hold else "vacation" if cur_vac else
                 (iv.get("event") if iv.get("event") not in (None, "null") else "none"))
        target = heat if mode == "heat" else cool if mode == "cool" else None
        busy = bool(ST.push_ops or ST.push_cfg)
        # The device reports the *scheduled* comfort setting even during a hold.
        # Holds carry only temperatures, so a hold at exactly a comfort setting's
        # setpoints is shown as that comfort setting.
        comforts = sched.comfort_settings(cfg)
        if hold:
            preset = next((c["name"] for c in comforts
                           if (c["heat"], c["cool"]) == (int(hold["heatHoldTemp"]),
                                                         int(hold["coolHoldTemp"]))), "none")
        elif cur_vac:
            preset = "none"
        else:
            preset = iv.get("climate") if iv.get("climate") in {c["name"] for c in comforts} \
                else "none"
        climate = preset if preset != "none" else iv.get("climate")
        return {
            "mode": mode, "target": target, "heat_setpoint": heat, "cool_setpoint": cool,
            "temperature": temp, "humidity": int(hum) if hum else None, "action": action,
            "climate": climate, "preset": preset, "event": event,
            "hold_until": f"{hold['endDate']} {hold['endTime'][:5]}" if hold else None,
            "vacations": vacs, "connected": time.time() - ST.last_seen < 180,
            "last_seen": datetime.datetime.fromtimestamp(ST.last_seen, datetime.timezone.utc)
                          .isoformat() if ST.last_seen else None,
            "revision": field(cfg, "revision") if cfg else None,
            "utc_offset_minutes": int(field(cfg, "timeZoneOffsetMinutes"))
                                  if cfg and field(cfg, "timeZoneOffsetMinutes") else None,
            "sync": "sending to thermostat" if busy else (
                "reconnecting" if ST.refresh_requested else "idle"),
            "hold_duration": ST.hold_duration, "vac_form": dict(ST.vac_form),
            "vac_form_iso": {k: ST.vac_form[k].replace(" ", "T") + ":00"
                             for k in ("start", "end") if ST.vac_form.get(k)},
            "notice": ST.notice,
            "comforts": [{"ref": c["ref"], "name": c["name"], "heat": F10(c["heat"]),
                          "cool": F10(c["cool"])} for c in comforts],
            "schedule": schedule_rows(cfg, comforts),
            "sched_day": ST.sched_day, "sched_times": sched_times_view(cfg, comforts),
            "sched_notice": ST.sched_notice,
            "humidifier_mode": field(cfg, "humidifierMode") if cfg else None,
            "humidifier_state": ("OFF" if not cfg or field(cfg, "humidifierMode") == "off"
                                 else "ON"),
            "humidity_setpoint": int(field(cfg, "humidity")) if cfg and field(cfg, "humidity")
                                 else None,
            "humidifier_running": live.get("humidifier") == "1",
        }


# ---------------------------------------------------------------- MQTT side
MQ = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ecobee-bridge")


def base():
    return f"ecobee/{ST.tstat_id}"


def uid(obj):
    return f"ecobee_{ST.tstat_id}_{obj}"


def device_block():
    d = {"identifiers": [f"ecobee_{ST.tstat_id}"], "name": "Ecobee thermostat",
         "manufacturer": "ecobee", "model": "EB-STAT-02 (idtSmart)"}
    if ST.versions.get("idtVersion"):      # HA rejects the whole message if this is null
        d["sw_version"] = ST.versions["idtVersion"]
    return d


def default_entity_id(component, obj, cfg):
    """Predictable entity IDs (climate.ecobee_thermostat, sensor.ecobee_temperature, ...)
    so the shipped dashboard works whatever the device is called in HA."""
    slug = re.sub(r"[^a-z0-9]+", "_", (cfg.get("name") or obj).lower()).strip("_")
    return f"{component}.ecobee_{slug}"


def disc(component, obj, cfg):
    cfg = {"unique_id": uid(obj), "device": device_block(),
           "default_entity_id": default_entity_id(component, obj, cfg), **cfg}
    if "availability" not in cfg:
        cfg["availability_topic"] = f"{base()}/availability"
    MQ.publish(f"{DISC}/{component}/ecobee_{ST.tstat_id}/{obj}/config",
               json.dumps(cfg), qos=1, retain=True)


def undisc(component, obj):
    MQ.publish(f"{DISC}/{component}/ecobee_{ST.tstat_id}/{obj}/config", "", qos=1, retain=True)


def publish_discovery():
    if not ST.tstat_id or not MQ.is_connected():
        return
    b, st = base(), f"{base()}/state"
    MQ.publish(f"{b}/availability", "online", retain=True)
    v = view()
    with ST.lock:
        comforts = [c for c in sched.comfort_settings(ST.config) if c["name"].lower() != "none"]
    disc("climate", "thermostat", {
        "name": None, "default_entity_id": "climate.ecobee_thermostat",
        "modes": DEVICE_MODES, "mode_state_topic": st,
        "mode_state_template": "{{ value_json.mode }}", "mode_command_topic": f"{b}/mode/set",
        "temperature_state_topic": st, "temperature_state_template": "{{ value_json.target }}",
        "temperature_command_topic": f"{b}/target/set",
        "current_temperature_topic": st,
        "current_temperature_template": "{{ value_json.temperature }}",
        "current_humidity_topic": st, "current_humidity_template": "{{ value_json.humidity }}",
        "action_topic": st, "action_template": "{{ value_json.action }}",
        "temperature_unit": "F", "min_temp": 45, "max_temp": 92, "temp_step": 1,
        "precision": 0.1, "optimistic": False,
        # Comfort settings as presets ("none" is added by HA and means: resume schedule).
        **({"preset_modes": [c["name"] for c in comforts],
            "preset_mode_command_topic": f"{b}/preset/set",
            "preset_mode_state_topic": st,
            "preset_mode_value_template": "{{ value_json.preset }}"} if comforts else {}),
    })
    disc("humidifier", "humidifier", {
        "name": "Humidifier", "device_class": "humidifier",
        "state_topic": st, "state_value_template": "{{ value_json.humidifier_state }}",
        "command_topic": f"{b}/humidifier/set",
        "target_humidity_state_topic": st,
        "target_humidity_state_template": "{{ value_json.humidity_setpoint }}",
        "target_humidity_command_topic": f"{b}/humidity/set",
        "current_humidity_topic": st,
        "current_humidity_template": "{{ value_json.humidity }}",
        "action_topic": st,
        "action_template": "{{ 'off' if value_json.humidifier_state == 'OFF' else "
                           "('humidifying' if value_json.humidifier_running else 'idle') }}",
        "min_humidity": HUMIDITY_MIN, "max_humidity": HUMIDITY_MAX, "optimistic": False,
    })
    sensors = [
        ("temperature", "Temperature", "temperature", "°F", "{{ value_json.temperature }}"),
        ("humidity", "Humidity", "humidity", "%", "{{ value_json.humidity }}"),
        ("heat_setpoint", "Heat setpoint", "temperature", "°F", "{{ value_json.heat_setpoint }}"),
        ("cool_setpoint", "Cool setpoint", "temperature", "°F", "{{ value_json.cool_setpoint }}"),
        ("climate", "Comfort setting", None, None, "{{ value_json.climate }}"),
        ("event", "Active event", None, None, "{{ value_json.event }}"),
        ("hold_until", "Hold until", None, None, "{{ value_json.hold_until or 'none' }}"),
        ("sync", "Sync status", None, None, "{{ value_json.sync }}"),
    ]
    for obj, name, dc, unit, tpl in sensors:
        c = {"name": name, "state_topic": st, "value_template": tpl}
        if dc:
            c.update(device_class=dc, state_class="measurement")
        if unit:
            c["unit_of_measurement"] = unit
        disc("sensor", obj, c)
    disc("sensor", "vacations", {
        "name": "Scheduled vacations", "state_topic": st, "icon": "mdi:airplane",
        "value_template": "{{ value_json.vacations | count }}",
        "json_attributes_topic": st,
        "json_attributes_template": "{{ {'vacations': value_json.vacations} | tojson }}"})
    disc("sensor", "last_seen", {
        "name": "Last contact", "state_topic": st, "device_class": "timestamp",
        "value_template": "{{ value_json.last_seen }}", "entity_category": "diagnostic"})
    disc("sensor", "revision", {
        "name": "Config revision", "state_topic": st, "entity_category": "diagnostic",
        "value_template": "{{ value_json.revision }}"})
    disc("binary_sensor", "connected", {
        "name": "Connected", "state_topic": st, "device_class": "connectivity",
        "value_template": "{{ 'ON' if value_json.connected else 'OFF' }}",
        "entity_category": "diagnostic"})
    disc("select", "hold_duration", {
        "name": "Hold duration", "options": list(HOLD_DURATIONS), "state_topic": st,
        "entity_category": "config",
        "value_template": "{{ value_json.hold_duration }}",
        "command_topic": f"{b}/hold_duration/set", "icon": "mdi:timer-outline"})
    disc("button", "resume", {"name": "Resume schedule", "command_topic": f"{b}/resume",
                              "icon": "mdi:calendar-sync"})
    disc("button", "refresh", {"name": "Refresh from thermostat",
                               "command_topic": f"{b}/refresh", "entity_category": "diagnostic"})
    publish_program_discovery(b, st, v)
    # vacation scheduling form: start/end pickers, setpoints, "Schedule vacation"
    for gone in (("text", "vacation_start"), ("text", "vacation_end"),
                 ("select", "vacation_selected"), ("button", "vacation_delete"),
                 ("datetime", "vacation_start_dt"), ("datetime", "vacation_end_dt")):
        undisc(*gone)                       # entities from the first version of the bridge
    with ST.lock:
        vac_form_defaults()
    # separate date and time pickers: a combined date-time row is too wide for a dashboard column
    for key, name in (("start", "Vacation start"), ("end", "Vacation end")):
        disc("date", f"vacation_{key}_date", {
            "name": f"{name} date", "icon": "mdi:calendar", "entity_category": "config",
            "default_entity_id": f"date.ecobee_vacation_{key}_date",
            "state_topic": st, "value_template": f"{{{{ value_json.vac_form_iso.{key}[:10] }}}}",
            "command_topic": f"{b}/vacation/{key}_date/set"})
        disc("time", f"vacation_{key}_time", {
            "name": f"{name} time", "icon": "mdi:clock-outline", "entity_category": "config",
            "default_entity_id": f"time.ecobee_vacation_{key}_time",
            "state_topic": st, "value_template": f"{{{{ value_json.vac_form_iso.{key}[11:] }}}}",
            "command_topic": f"{b}/vacation/{key}_time/set"})
    for key, name, lo, hi in (("heat", "Vacation heat setpoint", 45, 79),
                              ("cool", "Vacation cool setpoint", 65, 92)):
        disc("number", f"vacation_{key}", {
            "name": name, "min": lo, "max": hi, "step": 1, "mode": "box", "entity_category": "config",
            "unit_of_measurement": "°F", "state_topic": st,
            "value_template": f"{{{{ value_json.vac_form.{key} }}}}",
            "command_topic": f"{b}/vacation/{key}/set"})
    disc("button", "vacation_add", {"name": "Schedule vacation", "entity_category": "config",
                                    "command_topic": f"{b}/vacation/add", "icon": "mdi:airplane-plus"})
    disc("sensor", "notice", {"name": "Last vacation change", "icon": "mdi:message-text-outline",
                              "entity_category": "diagnostic",
                              "default_entity_id": "sensor.ecobee_vacation_notice",
                              "state_topic": st, "value_template": "{{ value_json.notice[:250] }}"})
    # One "remove" button per scheduled vacation; unused slots are unavailable (hidden on
    # the dashboard). The name is the first line on the dashboard (the start); the "until"
    # attribute is the second line (end and setpoints).
    vacs = v["vacations"]
    attrs = {}
    for n in range(1, VAC_SLOTS + 1):
        x = vacs[n - 1] if n <= len(vacs) else None
        disc("button", f"vacation_slot_{n}", {
            "name": f"{nice_dt(x['start'])} →" if x else f"Vacation slot {n}",
            "default_entity_id": f"button.ecobee_vacation_slot_{n}",
            "entity_category": "config",     # dashboard plumbing: keep off auto-generated pages
            "icon": "mdi:airplane" if x else "mdi:airplane-off",
            "command_topic": f"{b}/vacation/remove",
            "payload_press": f"{x['start']}|{x['end']}" if x else "none",
            "json_attributes_topic": f"{b}/vacation/slot/{n}/attributes",
            "availability_mode": "all",
            "availability": [{"topic": f"{b}/availability"},
                             {"topic": f"{b}/vacation/slot/{n}/available"}]})
        MQ.publish(f"{b}/vacation/slot/{n}/available", "online" if x else "offline", retain=True)
        attrs[n] = ({"until": f"{nice_dt(x['end'])} · {x['heat']:g}°–{x['cool']:g}°F",
                     "start": x["start"], "end": x["end"], "label": vac_label(x)}
                    if x else {"until": "", "start": None, "end": None, "label": None})

    def send_attributes():
        # Sent after HA has applied any rename: the attribute change makes open
        # dashboards redraw the row, so they show the new name without a reload.
        for n, a in attrs.items():
            MQ.publish(f"{b}/vacation/slot/{n}/attributes", json.dumps(a), retain=True)
    threading.Timer(3.0, send_attributes).start()

def publish_program_discovery(b, st, v):
    """Comfort-setting setpoints, the schedule form, and one row per schedule entry."""
    comforts = v["comforts"]
    for n in range(1, COMFORT_SLOTS + 1):
        c = comforts[n - 1] if n <= len(comforts) else None
        MQ.publish(f"{b}/comfort/slot/{n}/available", "online" if c else "offline", retain=True)
        for key, (lo, hi) in (("heat", HEAT_RANGE), ("cool", COOL_RANGE)):
            disc("number", f"comfort_{n}_{key}", {
                "name": f"{c['name']} {key}" if c else f"Comfort setting {n} {key}",
                "default_entity_id": f"number.ecobee_comfort_{n}_{key}",
                "entity_category": "config", "min": lo, "max": hi, "step": 1, "mode": "box",
                "unit_of_measurement": "°F",
                "icon": "mdi:fire" if key == "heat" else "mdi:snowflake",
                "state_topic": st,
                "value_template": f"{{{{ value_json.comforts[{n - 1}].{key} "
                                  f"if value_json.comforts | count >= {n} else {lo} }}}}",
                "command_topic": f"{b}/comfort/{n}/{key}/set",
                "availability_mode": "all",
                "availability": [{"topic": f"{b}/availability"},
                                 {"topic": f"{b}/comfort/slot/{n}/available"}]})
    # The schedule, edited like the thermostat's day screen: pick the day(s), then a
    # start time (or "Disabled") for each comfort setting. Changes apply right away.
    for comp, obj in (("select", "schedule_days"), ("time", "schedule_start"),
                      ("time", "schedule_end"), ("select", "schedule_comfort"),
                      ("button", "schedule_add")):
        undisc(comp, obj)                  # the earlier From/Until form
    disc("select", "schedule_day", {
        "name": "Schedule day", "options": list(sched.DAY_CHOICES),
        "default_entity_id": "select.ecobee_schedule_day", "entity_category": "config",
        "icon": "mdi:calendar-week", "state_topic": st,
        "value_template": "{{ value_json.sched_day }}",
        "command_topic": f"{b}/schedule/day/set"})
    for c in comforts:
        ref = c["ref"]
        disc("select", f"schedule_time_{ref}", {
            "name": sched_prompt(c), "options": TIME_CHOICES + [VARIES],
            "default_entity_id": f"select.ecobee_schedule_{ref}", "entity_category": "config",
            "icon": "mdi:clock-outline", "state_topic": st,
            "value_template": f"{{{{ value_json.sched_times.{ref} | default('{DISABLED}') }}}}",
            "command_topic": f"{b}/schedule/time/{ref}/set"})
    disc("sensor", "schedule_notice", {
        "name": "Last schedule change", "icon": "mdi:message-text-outline",
        "entity_category": "diagnostic", "state_topic": st,
        "value_template": "{{ value_json.sched_notice[:250] }}"})
    rows = v["schedule"]
    attrs = {}
    for n in range(1, SCHED_SLOTS + 1):
        x = rows[n - 1] if n <= len(rows) else None
        disc("button", f"schedule_slot_{n}", {
            "name": x["label"] if x else f"Schedule slot {n}",
            "default_entity_id": f"button.ecobee_schedule_slot_{n}",
            "entity_category": "config",
            "icon": "mdi:calendar-clock" if x else "mdi:calendar-blank",
            "command_topic": f"{b}/schedule/remove",
            "payload_press": (f"{x['minute']}|{','.join(map(str, x['days']))}"
                              if x else "none"),
            "json_attributes_topic": f"{b}/schedule/slot/{n}/attributes",
            "availability_mode": "all",
            "availability": [{"topic": f"{b}/availability"},
                             {"topic": f"{b}/schedule/slot/{n}/available"}]})
        MQ.publish(f"{b}/schedule/slot/{n}/available", "online" if x else "offline",
                   retain=True)
        attrs[n] = {"comfort": x["comfort"] if x else "", "label": x["label"] if x else None}

    def send_attributes():
        # after any rename, so open dashboards redraw (see the vacation rows)
        for n, a in attrs.items():
            MQ.publish(f"{b}/schedule/slot/{n}/attributes", json.dumps(a), retain=True)
    threading.Timer(3.0, send_attributes).start()


def publish_state():
    if not ST.tstat_id or not MQ.is_connected():
        return
    MQ.publish(f"{base()}/state", json.dumps(view()), retain=True)


def on_connect(client, _ud, _flags, rc, _props=None):
    log.info("MQTT connected rc=%s", rc)
    client.subscribe("ecobee/+/+/set")
    client.subscribe("ecobee/+/+/+/set")
    client.subscribe("ecobee/+/+/+/+/set")
    client.subscribe("ecobee/+/schedule/remove")
    client.subscribe("ecobee/+/resume")
    client.subscribe("ecobee/+/refresh")
    client.subscribe("ecobee/+/vacation/add")
    client.subscribe("ecobee/+/vacation/remove")
    client.subscribe(f"{DISC}/status")
    if ST.tstat_id:
        client.publish(f"{base()}/availability", "online", retain=True)
    publish_discovery()
    publish_state()


def on_message(_client, _ud, msg):
    payload = msg.payload.decode(errors="replace").strip()
    topic = msg.topic
    if topic == f"{DISC}/status":
        if payload == "online":   # HA restarted: re-announce
            publish_discovery()
            publish_state()
        return
    if not ST.tstat_id or not topic.startswith(base() + "/"):
        return
    sub = topic[len(base()) + 1:]
    log.info("command %s = %r", sub, payload)
    try:
        v = view()
        if sub == "mode/set":
            if payload in DEVICE_MODES and payload != v["mode"]:
                queue_op({"op": "mode", "mode": payload})
        elif sub == "target/set":
            t = int(round(float(payload) * 10))
            mode = v["mode"]
            heat = int(round((v["heat_setpoint"] or 69) * 10))
            cool = int(round((v["cool_setpoint"] or 74) * 10))
            if mode == "cool":
                cool = t
            else:
                heat = t
            if cool - heat < 30:            # heatCoolMinDelta = 3.0 F
                if mode == "cool":
                    heat = cool - 30
                else:
                    cool = heat + 30
            queue_op({"op": "hold", "heat": heat, "cool": cool,
                      "hours": HOLD_DURATIONS.get(ST.hold_duration, 2)})
        elif sub == "humidifier/set":
            want = "manual" if payload.upper() == "ON" else "off" if payload.upper() == "OFF" else None
            if want and want != v["humidifier_mode"] and not (
                    want == "manual" and v["humidifier_mode"] not in ("off", None)):
                queue_op({"op": "humidifier_mode", "mode": want})
        elif sub == "humidity/set":
            val = int(round(float(payload)))
            if not HUMIDITY_MIN <= val <= HUMIDITY_MAX:
                raise ValueError(f"humidity {val} outside {HUMIDITY_MIN}-{HUMIDITY_MAX}")
            if val != v["humidity_setpoint"]:
                queue_op({"op": "humidity", "value": val})
        elif sub == "resume":
            queue_op({"op": "resume"})
        elif sub.startswith("comfort/") and sub.endswith(("/heat/set", "/cool/set")):
            n, key = int(sub.split("/")[1]), sub.split("/")[2]
            c = v["comforts"][n - 1]
            heat, cool = int(round(c["heat"] * 10)), int(round(c["cool"] * 10))
            val = int(round(float(payload))) * 10
            lo, hi = HEAT_RANGE if key == "heat" else COOL_RANGE
            if not lo * 10 <= val <= hi * 10:
                raise ValueError(f"{key} setpoint must be {lo}-{hi}°F")
            # Keep cool >= heat + 2°F: the thermostat's own Awake default is 72/74,
            # tighter than heatCoolMinDelta (3°F), which applies to auto mode.
            if key == "heat":
                heat, cool = val, max(cool, val + COMFORT_MIN_GAP)
            else:
                cool, heat = val, min(heat, val - COMFORT_MIN_GAP)
            if (heat, cool) != (int(round(c["heat"] * 10)), int(round(c["cool"] * 10))):
                queue_op({"op": "comfort_temps", "ref": c["ref"], "heat": heat, "cool": cool})
        elif sub == "schedule/day/set":
            if payload not in sched.DAY_CHOICES:
                raise ValueError(f"unknown day {payload!r}")
            with ST.lock:
                ST.sched_day = payload
                ST.save()
            publish_state()
        elif sub == "schedule/set" or (sub.startswith("schedule/time/") and sub.endswith("/set")):
            if sub == "schedule/set":           # scripts: {"days", "comfort", "time"}
                req = json.loads(payload)
                day_choice, comfort, when = req.get("days"), req.get("comfort"), req.get("time")
            else:
                day_choice, comfort, when = v["sched_day"], sub.split("/")[2], payload
            try:
                c = next((c for c in v["comforts"]
                          if comfort in (c["ref"], c["name"])), None)
                if not c:
                    raise ValueError(f"no comfort setting {comfort!r}")
                if day_choice not in sched.DAY_CHOICES:
                    raise ValueError(f"unknown days {day_choice!r}")
                days = list(sched.DAY_CHOICES[day_choice])
                if when == VARIES:
                    raise ValueError("pick a time or Disabled")
                if when in (None, "", DISABLED, "null"):
                    minute = None
                elif when in TIME_CHOICES:
                    minute = TIME_CHOICES.index(when) - 1
                    minute *= sched.STEP_MIN
                else:
                    minute = half_hour(when)
                op = {"op": "schedule_time", "days": days, "ref": c["ref"], "minute": minute}
                with ST.lock:
                    cur = ST.push_cfg or ST.config
                    wk = sched.normalize(sched.week(sched.parse_periods(cur)))
                    _, clashes = sched.set_time(wk, days, c["ref"], minute)
                    new = apply_op(cur, op)
                rows = sched.entries(new)
                if len(rows) > SCHED_SLOTS:
                    raise ValueError(f"the schedule would have more than {SCHED_SLOTS} entries")
                what = f"{sched.days_label(days)}: {c['name']} " + (
                    f"at {sched.time_label(minute)}" if minute is not None else "disabled")
                if sched.entries(cur) == rows:
                    notice = f"No change: {what}"
                else:
                    queue_op(op)
                    names = {x["ref"]: x["name"] for x in v["comforts"]}
                    lost = sorted({names.get(r, r) for _d, r in clashes})
                    notice = what + (f"; replaces {', '.join(lost)} at that time" if lost else "")
            except (ValueError, KeyError, TypeError) as e:
                notice = f"Not changed: {e}"
            log.info("schedule: %s", notice)
            with ST.lock:
                ST.sched_notice = notice
            publish_state()
        elif sub == "schedule/remove":
            minute, _, days = payload.partition("|")
            sel = next((x for x in v["schedule"] if str(x["minute"]) == minute and
                        ",".join(map(str, x["days"])) == days), None)
            if sel:
                queue_op({"op": "schedule_remove", "minute": sel["minute"],
                          "days": sel["days"]})
                notice = f"Removed {sel['label']} → {sel['comfort']}"
            else:
                notice = "Not removed: that entry is no longer in the schedule"
            log.info("schedule remove: %s", notice)
            with ST.lock:
                ST.sched_notice = notice
            publish_state()
        elif sub == "preset/set":
            if payload.lower() == "none":
                if v["event"] == "hold":
                    queue_op({"op": "resume"})
            else:
                with ST.lock:
                    c = next((c for c in sched.comfort_settings(ST.push_cfg or ST.config)
                              if c["name"] == payload), None)
                if not c:
                    raise ValueError(f"no comfort setting {payload!r}")
                queue_op({"op": "hold", "heat": c["heat"], "cool": c["cool"],
                          "occupied": c["occupied"],
                          "hours": HOLD_DURATIONS.get(ST.hold_duration, 2)})
        elif sub == "refresh":
            request_refresh()
        elif sub == "hold_duration/set" and payload in HOLD_DURATIONS:
            with ST.lock:
                ST.hold_duration = payload
                ST.save()
            publish_state()
        elif sub in ("vacation/start/set", "vacation/end/set",
                     "vacation/start_date/set", "vacation/end_date/set",
                     "vacation/start_time/set", "vacation/end_time/set"):
            key, _, part = sub.split("/")[1].partition("_")
            with ST.lock:
                cur = datetime.datetime.strptime(ST.vac_form[key], "%Y-%m-%d %H:%M")
            if part == "date":
                day = datetime.date.fromisoformat(payload.strip()[:10])
                d = parse_local_dt(f"{day} {cur:%H:%M}")
            elif part == "time":
                d = parse_local_dt(f"{cur:%Y-%m-%d} {payload.strip()[:5]}")
            else:
                d = parse_local_dt(payload)
            with ST.lock:
                f = ST.vac_form
                if key == "start":
                    # keep the trip length when the start moves past the end
                    try:
                        old = (datetime.datetime.strptime(f["end"], "%Y-%m-%d %H:%M") -
                               datetime.datetime.strptime(f["start"], "%Y-%m-%d %H:%M"))
                    except (ValueError, TypeError):
                        old = datetime.timedelta(days=7)
                    f["start"] = fmt_dt(d)
                    if f.get("end", "") <= f["start"]:
                        f["end"] = fmt_dt(d + (old if old.total_seconds() > 0
                                               else datetime.timedelta(days=7)))
                else:
                    f["end"] = fmt_dt(d)
                ST.save()
            publish_state()
        elif sub in ("vacation/heat/set", "vacation/cool/set"):
            with ST.lock:
                ST.vac_form[sub.split("/")[1]] = float(payload)
                ST.save()
            publish_state()
        elif sub == "vacation/add":
            f = dict(ST.vac_form)
            if payload.startswith("{"):          # scripts/automations may pass the whole vacation
                f.update(json.loads(payload))
                f["start"], f["end"] = (fmt_dt(parse_local_dt(f["start"])),
                                        fmt_dt(parse_local_dt(f["end"])))
            try:
                start = datetime.datetime.strptime(f["start"], "%Y-%m-%d %H:%M")
                end = datetime.datetime.strptime(f["end"], "%Y-%m-%d %H:%M")
                if end <= start:
                    raise ValueError("the end must be after the start")
                if end <= now_local():
                    raise ValueError("the end is in the past")
                heat, cool = int(round(float(f["heat"]) * 10)), int(round(float(f["cool"]) * 10))
                if not (450 <= heat <= 790 and 650 <= cool <= 920):
                    raise ValueError("setpoints must be heat 45-79°F, cool 65-92°F")
                if cool - heat < 30:
                    raise ValueError("cool setpoint must be at least 3°F above heat")
                if len(v["vacations"]) >= VAC_SLOTS:
                    raise ValueError(f"already {VAC_SLOTS} vacations scheduled")
                for x in v["vacations"]:
                    if f["start"] < x["end"] and x["start"] < f["end"]:
                        raise ValueError(f"overlaps {vac_label(x)}")
                    # (the thermostat would honour only one of two overlapping vacations)
                queue_op({"op": "vacation_add", "name": vac_event_name(start, end),
                          "start": f["start"], "end": f["end"], "heat": heat, "cool": cool})
                notice = f"Added {vac_label({**f, 'heat': heat / 10, 'cool': cool / 10})}"
            except (ValueError, KeyError) as e:
                notice = f"Not added: {e}"
            log.info("vacation add: %s", notice)
            with ST.lock:
                ST.notice = notice
            publish_state()
        elif sub == "vacation/remove":
            start, _, end = payload.partition("|")
            sel = next((x for x in v["vacations"] if x["start"] == start and x["end"] == end), None)
            if sel:
                queue_op({"op": "vacation_delete", "name": sel["name"],
                          "start": sel["start"], "end": sel["end"]})
                notice = f"Removed {vac_label(sel)}"
            else:
                notice = "Not removed: that vacation is no longer scheduled"
            with ST.lock:
                ST.notice = notice
            log.info("vacation remove: %s", notice)
            publish_state()
    except Exception as e:
        log.error("command %s=%r rejected: %s", sub, payload, e)


def utc_offset_minutes():
    """Current UTC offset of TZ (the bridge container's zone), DST included."""
    return int(datetime.datetime.now().astimezone().utcoffset().total_seconds() // 60)


def sync_clock():
    """The thermostat's local time is UTC + location/timeZoneOffsetMinutes; its own
    DST window is left empty, so the bridge sends the current offset, which also
    covers daylight-saving changes (applied within a minute of the switch)."""
    with ST.lock:
        cfg = ST.push_cfg or ST.config
        if not cfg or any(op["op"] == "utc_offset" for op in ST.push_ops):
            return
        try:
            have = int(field(cfg, "timeZoneOffsetMinutes"))
        except (TypeError, ValueError):
            return
    want = utc_offset_minutes()
    if have != want:
        log.info("thermostat clock offset %+d min, should be %+d min: correcting", have, want)
        queue_op({"op": "utc_offset", "minutes": want})


def periodic():
    while True:
        time.sleep(60)
        if CLOCK_SYNC:
            try:
                sync_clock()
            except Exception:
                log.exception("clock sync failed")
        publish_state()
        with ST.lock:
            stale = time.time() - ST.config_time > REFRESH_EVERY
            # no /status poll picked up the push in time: reconnect, GET /thermostat sends it
            stuck = bool(ST.push_ops) and time.time() - ST.push_since > 180
        if stale or stuck:
            request_refresh()


def main():
    with ST.lock:
        if ST.push_ops:
            log.info("resuming %d undelivered op(s) from before the restart", len(ST.push_ops))
            rebuild_push()
    if MQTT_USER:
        MQ.username_pw_set(MQTT_USER, MQTT_PASS)
    MQ.on_connect = on_connect
    MQ.on_message = on_message
    if ST.tstat_id:
        MQ.will_set(f"ecobee/{ST.tstat_id}/availability", "offline", retain=True)
    MQ.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    MQ.loop_start()
    threading.Thread(target=periodic, daemon=True).start()
    serve_device()


if __name__ == "__main__":
    main()
