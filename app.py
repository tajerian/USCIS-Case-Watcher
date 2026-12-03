#!/usr/bin/env python3
"""
USCIS Watcher – local control panel.

Starts a small web server on this computer only (127.0.0.1) and opens it in
your browser. Run it with "Open USCIS Watcher.bat" or:  python app.py
"""

import csv
import hashlib
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import dotenv_values

from uscis_codes import describe_event, describe_notice

APP_DIR = Path(__file__).resolve().parent
ENV_FILE = APP_DIR / ".env"
WATCHER = APP_DIR / "uscis_watch.py"
PAGE = APP_DIR / "app.html"
PORT = int(os.environ.get("USCIS_APP_PORT", "8787"))
# Each folder is an independent watcher: its own scheduled task, registry entry and port.
FOLDER_ID = hashlib.sha1(os.path.normcase(os.path.realpath(str(APP_DIR))).encode()).hexdigest()[:6]
_SAFE_DIR = re.sub(r"[^A-Za-z0-9 _.()-]", "", APP_DIR.name).strip()[:40] or "watcher"
TASK_NAME = f"USCIS watcher - {_SAFE_DIR} {FOLDER_ID}"
LEGACY_TASK = "USCIS watcher"          # name used by earlier versions (one task for everything)
SCHTASKS = os.environ.get("USCIS_SCHTASKS", "schtasks")   # overridable for testing
IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0               # CREATE_NO_WINDOW

# Fields shown in the Settings tab (anything else already in .env is kept as is).
FIELDS = ["WATCHER_NAME", "USCIS_EMAIL", "USCIS_PASSWORD", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD",
          "ALERT_TO", "RECEIPT_NUMBERS", "HEADLESS", "CODE_TIMEOUT_SECONDS",
          "CHECK_INTERVAL_MINUTES", "SCHEDULE_MODE", "CHECKPOINTS"]
DEFAULTS = {"HEADLESS": "true", "CODE_TIMEOUT_SECONDS": "240", "CHECK_INTERVAL_MINUTES": "60",
            "SCHEDULE_MODE": "interval", "CHECKPOINTS": "06:00-16:00/60; rest/180"}
MAX_CHECKPOINTS = 48          # Windows allows 48 triggers per task


# ------------------------------------------------------------------ helpers
def data_dir():
    d = read_env().get("DATA_DIR") or "data"
    p = Path(d)
    return p if p.is_absolute() else APP_DIR / p


def read_env():
    if not ENV_FILE.exists():
        return {}
    vals = dotenv_values(ENV_FILE, encoding="utf-8-sig", interpolate=False)
    vals = {k: (v or "") for k, v in vals.items()}
    if not vals.get("RECEIPT_NUMBERS") and vals.get("RECEIPT_NUMBER"):
        vals["RECEIPT_NUMBERS"] = vals["RECEIPT_NUMBER"]
    vals.pop("RECEIPT_NUMBER", None)
    return vals


def quote(v):
    if "'" not in v and "\n" not in v:
        return f"'{v}'"
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def write_env(vals):
    lines = ["# USCIS watcher settings – edited by the app. Keep this file private."]
    for k in FIELDS + [k for k in vals if k not in FIELDS]:
        if k in vals:
            lines.append(f"{k}={quote(str(vals[k]))}")
    tmp = ENV_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, ENV_FILE)


def receipts(vals=None):
    vals = vals or read_env()
    return [r.upper() for r in re.split(r"[,\s]+", vals.get("RECEIPT_NUMBERS", "")) if r]


def load_json(path):
    raw = path.read_bytes()
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return json.loads(raw.decode("cp1252"))


def tail(path, n=200):
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 200_000))
        text = f.read().decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-n:])


def console_python():
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        return str(exe.with_name("python.exe"))
    return str(exe)


def windowless_python():
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w) if w.exists() else str(exe)


# ------------------------------------------------------- background (task)
def run_cmd(args):
    r = subprocess.run(args, capture_output=True, creationflags=NO_WINDOW)
    enc = "mbcs" if IS_WINDOWS else "utf-8"
    return r.returncode, (r.stdout + r.stderr).decode(enc, errors="replace").strip()


def query_task(name):
    code, out = run_cmd([SCHTASKS, "/Query", "/TN", name, "/V", "/FO", "CSV"])
    if code != 0:
        return None
    rows = [r for r in csv.reader(io.StringIO(out)) if r]
    row = rows[1] if len(rows) > 1 else []
    get = lambda i: row[i] if len(row) > i else ""
    # Column positions are fixed even when Windows is not in English.
    return {"supported": True, "installed": True, "next_run": get(2), "status": get(3),
            "last_run": get(5), "last_result": get(6), "command": get(8), "task_name": name}


def legacy_task_here():
    """The single task made by earlier versions, if it runs THIS folder's watcher."""
    t = query_task(LEGACY_TASK)
    if t and os.path.normcase(str(WATCHER)) in os.path.normcase(t["command"]):
        return t
    return None


def remove_legacy_task_here():
    if legacy_task_here():
        run_cmd([SCHTASKS, "/End", "/TN", LEGACY_TASK])
        run_cmd([SCHTASKS, "/Delete", "/F", "/TN", LEGACY_TASK])


def task_status():
    if not IS_WINDOWS and SCHTASKS == "schtasks":
        return {"supported": False, "installed": False, "task_name": TASK_NAME}
    st = query_task(TASK_NAME)
    if st:
        st["old_style"] = "--once" not in st["command"]
        return st
    st = legacy_task_here()
    if st:
        st["old_style"] = True            # made by an earlier version – "Apply schedule" replaces it
        return st
    return {"supported": True, "installed": False, "task_name": TASK_NAME}


# ------------------------------------------------------ checkpoint schedule
def _hm(h, m):
    h, m = int(h), int(m)
    if not (0 <= m < 60 and (0 <= h < 24 or (h == 24 and m == 0))):
        raise ValueError(f"{h:02d}:{m:02d} is not a valid time.")
    return h * 60 + m


def parse_checkpoints(spec):
    """'06:00-16:00/60; rest/180'  ->  ([(360, 960, 60)], 180)"""
    windows, rest = [], 0
    for part in re.split(r"[;\n]+", spec or ""):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"rest\s*/\s*(\d+)", part, re.I)
        if m:
            rest = int(m.group(1))
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*/\s*(\d+)", part)
        if not m:
            raise ValueError(f"Can't read '{part}'. Use e.g. 06:00-16:00/60; rest/180")
        s_, e_, every = _hm(m[1], m[2]), _hm(m[3], m[4]), int(m[5])
        if e_ <= s_:
            raise ValueError(f"In '{part}' the end must be after the start (windows can't cross midnight – split them).")
        windows.append((s_, e_, every))
    for s_, e_, every in windows:
        if not 5 <= every <= 1440:
            raise ValueError("'Every' must be between 5 and 1440 minutes.")
    if rest and not 5 <= rest <= 1440:
        raise ValueError("'Rest of the day' must be 0 (no checks) or 5–1440 minutes.")
    windows.sort()
    for a, b in zip(windows, windows[1:]):
        if b[0] < a[1]:
            raise ValueError("Time windows overlap – adjust them so they don't.")
    return windows, rest


def checkpoint_times(windows, rest):
    """Minutes after midnight at which to check, sorted."""
    times = set()
    for s_, e_, every in windows:
        t = s_
        while t <= e_:
            times.add(t % 1440)
            t += every
    if rest:
        if not windows:
            times.update(range(0, 1440, rest))
        else:
            for i, (s_, e_, _) in enumerate(windows):
                nxt = windows[(i + 1) % len(windows)][0]
                if nxt <= e_:
                    nxt += 1440          # gap wraps past midnight
                t = e_ + rest
                while t < nxt:
                    times.add(t % 1440)
                    t += rest
    out = sorted(times)
    if not out:
        raise ValueError("This schedule has no check times.")
    if len(out) > MAX_CHECKPOINTS:
        raise ValueError(f"That's {len(out)} checks a day – Windows allows at most {MAX_CHECKPOINTS} "
                         f"check times per task. Use longer intervals.")
    return out


def task_xml(times):
    from datetime import date
    from xml.sax.saxutils import escape
    today = date.today().isoformat()
    trig = "".join(
        f"""
    <CalendarTrigger>
      <StartBoundary>{today}T{t // 60:02d}:{t % 60:02d}:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>""" for t in times)
    user = ""
    if os.environ.get("USERNAME"):
        u = os.environ["USERNAME"]
        if os.environ.get("USERDOMAIN"):
            u = os.environ["USERDOMAIN"] + "\\" + u
        user = f"<UserId>{escape(u)}</UserId>"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>USCIS Watcher – checks the cases set up in {escape(str(APP_DIR))}</Description>
  </RegistrationInfo>
  <Triggers>{trig}
  </Triggers>
  <Principals>
    <Principal id="Author">
      {user}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(windowless_python())}</Command>
      <Arguments>"{escape(str(WATCHER))}" --once</Arguments>
      <WorkingDirectory>{escape(str(APP_DIR))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def task_enable_checkpoints(times):
    run_cmd([SCHTASKS, "/End", "/TN", TASK_NAME])
    xml_path = data_dir() / "scheduled_task.xml"
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    xml_path.write_text(task_xml(times), encoding="utf-16")      # Task Scheduler wants UTF-16
    code, out = run_cmd([SCHTASKS, "/Create", "/F", "/TN", TASK_NAME, "/XML", str(xml_path)])
    if code != 0:
        raise RuntimeError(f"Windows refused to create the scheduled task: {out}")
    remove_legacy_task_here()
    run_cmd([SCHTASKS, "/Run", "/TN", TASK_NAME])


def fmt_time(t):
    h, m = divmod(t, 60)
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def schedule_info(vals=None):
    vals = vals or read_env()
    mode = vals.get("SCHEDULE_MODE") or DEFAULTS["SCHEDULE_MODE"]
    spec = vals.get("CHECKPOINTS") or DEFAULTS["CHECKPOINTS"]
    info = {"mode": mode, "checkpoints": spec,
            "interval": vals.get("CHECK_INTERVAL_MINUTES") or DEFAULTS["CHECK_INTERVAL_MINUTES"]}
    try:
        w, r = parse_checkpoints(spec)
        t = checkpoint_times(w, r)
        info.update(times=t, labels=[fmt_time(x) for x in t],
                    windows=[{"start": a, "end": b, "every": e} for a, b, e in w], rest=r)
    except ValueError as e:
        info["error"] = str(e)
    return info


def task_enable(interval):
    run_cmd([SCHTASKS, "/End", "/TN", TASK_NAME])          # stop an old looping version
    tr = f'"{windowless_python()}" "{WATCHER}" --once'
    code, out = run_cmd([SCHTASKS, "/Create", "/F", "/TN", TASK_NAME, "/SC", "MINUTE",
                         "/MO", str(interval), "/TR", tr])
    if code != 0:
        raise RuntimeError(f"Windows refused to create the scheduled task: {out}")
    remove_legacy_task_here()
    run_cmd([SCHTASKS, "/Run", "/TN", TASK_NAME])          # first check right away


def task_disable():
    remove_legacy_task_here()
    run_cmd([SCHTASKS, "/End", "/TN", TASK_NAME])
    code, out = run_cmd([SCHTASKS, "/Delete", "/F", "/TN", TASK_NAME])
    if code != 0 and task_status().get("installed"):
        raise RuntimeError(f"Could not remove the scheduled task: {out}")


# --------------------------------------------------- manual run (Check now)
JOB = {"running": False, "kind": None, "output": "", "code": None, "started": None}
JOB_LOCK = threading.Lock()


def start_job(kind):
    flag = {"check": "--once", "test-email": "--test-email"}[kind]
    with JOB_LOCK:
        if JOB["running"]:
            raise RuntimeError("Something is already running – wait for it to finish.")
        JOB.update(running=True, kind=kind, output="", code=None, started=time.time())
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen([console_python(), str(WATCHER), flag], cwd=APP_DIR, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW)

    def reader():
        for line in iter(proc.stdout.readline, b""):
            JOB["output"] += line.decode("utf-8", errors="replace")
        proc.wait()
        JOB.update(running=False, code=proc.returncode)

    threading.Thread(target=reader, daemon=True).start()


# ------------------------------------------------------------ data for UI
def overview():
    d = data_dir()
    vals = read_env()
    cases = []
    for r in receipts(vals):
        f = d / f"{r}_last.json"
        if not f.exists():
            cases.append({"receiptNumber": r, "missing": True})
            continue
        data = load_json(f)
        notices = sorted(data.get("notices") or [], key=lambda n: n.get("generationDate", ""))
        events = sorted(data.get("events") or [], key=lambda e: e.get("createdAtTimestamp", ""))
        cases.append({
            "receiptNumber": r, "formType": data.get("formType"), "formName": data.get("formName"),
            "submissionDate": data.get("submissionDate"), "updatedAtTimestamp": data.get("updatedAtTimestamp"),
            "closed": data.get("closed"), "actionRequired": data.get("actionRequired"),
            "latestNotice": notices[-1] if notices else None,
            "latestEvent": dict(events[-1], meaning=describe_event(events[-1].get("eventCode"))["title"],
                                explain=describe_event(events[-1].get("eventCode"))["explain"]) if events else None,
            "counts": {k: len(data.get(k) or []) for k in
                       ("notices", "events", "evidenceRequests", "documents")},
        })
    st = {}
    if (d / "status.json").exists():
        st = load_json(d / "status.json")
    return {"cases": cases, "status": st, "background": task_status(),
            "name": vals.get("WATCHER_NAME") or APP_DIR.name, "folder": str(APP_DIR),
            "interval": vals.get("CHECK_INTERVAL_MINUTES") or DEFAULTS["CHECK_INTERVAL_MINUTES"],
            "schedule": schedule_info(vals),
            "configured": bool(vals.get("USCIS_EMAIL") and vals.get("GMAIL_APP_PASSWORD") and receipts(vals))}


def timeline():
    d = data_dir()
    items = []
    forms = {}
    for r in receipts():
        f = d / f"{r}_last.json"
        if not f.exists():
            continue
        data = load_json(f)
        forms[r] = data.get("formType") or r
        for e in data.get("events") or []:
            ev = describe_event(e.get("eventCode"))
            src = {"official": "official code", "community": "not official – community-reported"}.get(ev["source"], "")
            items.append({"receipt": r, "kind": "event", "time": e.get("createdAtTimestamp") or e.get("eventTimestamp"),
                          "title": ev["title"], "code": ev["code"], "codeSource": src, "tone": ev["tone"],
                          "detail": ev["explain"]})
        for n in data.get("notices") or []:
            nd = describe_notice(n.get("actionType"))
            items.append({"receipt": r, "kind": "notice", "time": n.get("generationDate"),
                          "title": n.get("actionType") or "Notice", "tone": nd["tone"],
                          "appointment": n.get("appointmentDateTime"),
                          "detail": nd["explain"]})
    cl = d / "changes.jsonl"
    if cl.exists():
        for line in cl.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                c = json.loads(line)
            except ValueError:
                continue
            if c.get("receipt") not in forms:
                continue
            if c.get("type") == "start":
                title, det = "Watcher started", "first snapshot saved"
            else:
                ch = [x.split("\n")[0] for x in c.get("changes") or []]
                title = ch[0] if len(ch) == 1 else f"{len(ch)} changes detected"
                det = "" if len(ch) == 1 else "; ".join(ch)[:400]
            items.append({"receipt": c["receipt"], "kind": "change", "time": c.get("time"),
                          "title": title, "detail": det})
    items = [i for i in items if i["time"]]
    items.sort(key=lambda i: i["time"])
    return {"cases": [{"receipt": r, "form": f} for r, f in forms.items()], "items": items}


# ------------------------------------------------------------------ server
TOKEN = ""


class Handler(BaseHTTPRequestHandler):
    server_version = "USCISWatcher"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        if not self._host_ok():
            self._send(403, {"error": "bad host"})
            return False
        if not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            self._send(403, {"error": "Open the app with the launcher (the link has a key)."})
            return False
        return True

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if path == "/":
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            return self._send(200, PAGE.read_text(encoding="utf-8"), "text/html")
        if not self._authorized():
            return
        try:
            if path == "/api/ping":
                return self._send(200, {"ok": True, "app_dir": str(APP_DIR), "port": PORT,
                                        "name": read_env().get("WATCHER_NAME", "")})
            if path == "/api/settings":
                vals = read_env()
                out = {k: vals.get(k, DEFAULTS.get(k, "")) for k in FIELDS}
                return self._send(200, {"values": out, "env_file": str(ENV_FILE)})
            if path == "/api/overview":
                return self._send(200, overview())
            if path == "/api/timeline":
                return self._send(200, timeline())
            if path == "/api/job":
                j = dict(JOB)
                j["output"] = j["output"][-20000:]
                return self._send(200, j)
            if path == "/api/log":
                return self._send(200, {"log": tail(data_dir() / "watcher.log", 300)})
            self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def do_POST(self):
        if not self._authorized():
            return
        path = self.path.split("?")[0]
        try:
            body = self._body()
            if path == "/api/settings":
                return self._send(200, save_settings(body.get("values") or {}))
            if path == "/api/run":
                start_job(body.get("kind", "check"))
                return self._send(200, {"ok": True})
            if path == "/api/background":
                return self._send(200, set_background(bool(body.get("enabled")), body.get("interval"),
                                                      body.get("mode"), body.get("checkpoints")))
            if path == "/api/schedule-preview":
                w, r = parse_checkpoints(body.get("checkpoints", ""))
                t = checkpoint_times(w, r)
                return self._send(200, {"times": t, "labels": [fmt_time(x) for x in t],
                                        "windows": [{"start": a, "end": b, "every": e} for a, b, e in w],
                                        "rest": r})
            if path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(400, {"error": str(e)})


def check_interval(v):
    try:
        n = int(str(v).strip())
    except ValueError:
        raise ValueError("Interval must be a whole number of minutes.")
    if not 5 <= n <= 1439:
        raise ValueError("Interval must be between 5 and 1439 minutes (just under a day).")
    return n


def save_settings(new):
    vals = read_env()
    errors = []
    for k in FIELDS:
        if k in new:
            vals[k] = str(new[k]).strip()
    for k in ("USCIS_EMAIL", "USCIS_PASSWORD", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECEIPT_NUMBERS"):
        if not vals.get(k):
            errors.append(f"{k} is empty.")
    if len(vals.get("WATCHER_NAME", "")) > 40:
        errors.append("Name should be 40 characters or fewer.")
    for k in ("USCIS_EMAIL", "GMAIL_ADDRESS", "ALERT_TO"):
        if vals.get(k) and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", vals[k]):
            errors.append(f"{k} doesn't look like an email address.")
    bad = [r for r in receipts(vals) if not re.fullmatch(r"[A-Z]{3}\d{10}", r)]
    if bad:
        errors.append("Receipt numbers should be 3 letters + 10 digits: " + ", ".join(bad))
    pw = vals.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if pw and len(pw) != 16:
        errors.append(f"Gmail app password should be 16 letters (yours has {len(pw)}).")
    try:
        vals["CHECK_INTERVAL_MINUTES"] = str(check_interval(vals.get("CHECK_INTERVAL_MINUTES") or 60))
    except ValueError as e:
        errors.append(str(e))
    try:
        int(vals.get("CODE_TIMEOUT_SECONDS") or 240)
    except ValueError:
        errors.append("Code timeout must be a whole number of seconds.")
    vals["HEADLESS"] = "true" if str(vals.get("HEADLESS", "true")).lower() in ("true", "1", "yes", "on") else "false"
    vals["RECEIPT_NUMBERS"] = ", ".join(receipts(vals))
    if errors:
        raise ValueError(" ".join(errors))
    write_env(vals)
    return {"ok": True}


def set_background(enabled, interval=None, mode=None, checkpoints=None):
    vals = read_env()
    if interval is not None:
        vals["CHECK_INTERVAL_MINUTES"] = str(check_interval(interval))
    if mode is not None:
        if mode not in ("interval", "checkpoints"):
            raise ValueError("Unknown schedule type.")
        vals["SCHEDULE_MODE"] = mode
    if checkpoints is not None:
        w, r = parse_checkpoints(checkpoints)
        checkpoint_times(w, r)                      # validates the count too
        vals["CHECKPOINTS"] = "; ".join([f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}/{e}"
                                         for a, b, e in w] + ([f"rest/{r}"] if r else []))
    write_env(vals)
    if not IS_WINDOWS and SCHTASKS == "schtasks":
        raise RuntimeError("Background runs use Windows Task Scheduler – only available on Windows.")
    if enabled:
        info = schedule_info(vals)
        if info["mode"] == "checkpoints":
            if "error" in info:
                raise ValueError(info["error"])
            task_enable_checkpoints(info["times"])
        else:
            task_enable(int(vals.get("CHECK_INTERVAL_MINUTES") or 60))
    else:
        task_disable()
    return {"ok": True, "background": task_status()}


# ------------------------------------------------------------- launcher
# Each running app leaves its port + key here (one file per folder), so the launcher
# can reopen the right one. Copies from different folders run side by side.
STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "USCISWatcher"
RUN_FILE = STATE_DIR / f"app_{FOLDER_ID}.json"
OLD_RUN_FILE = STATE_DIR / "running_app.json"        # used by the previous version


def same_dir(a, b):
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


def ping(port, token):
    """Ask a running app who it is. Returns its JSON or None."""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping", headers={"X-Token": token})
        with urllib.request.urlopen(req, timeout=2) as r:
            return json.loads(r.read() or b"{}") if r.status == 200 else None
    except Exception:
        return None


def ask_to_quit(port, token):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}", method="POST",
                                     headers={"X-Token": token, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass
    for _ in range(30):                      # wait up to ~3 s for the port to free up
        if ping(port, token) is None:
            return
        time.sleep(0.1)


def this_folders_apps():
    """(port, token) of apps that may be running for THIS folder (current or older versions)."""
    found = []
    for f in (RUN_FILE, OLD_RUN_FILE):
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
            if same_dir(info.get("app_dir", ""), APP_DIR):
                found.append((int(info["port"]), info["token"]))
        except Exception:
            pass
    legacy = data_dir() / "app_token"          # written by the first version of this app
    if legacy.exists():
        found.append((BASE_PORT, legacy.read_text().strip()))
    return found


def fatal(msg):
    """Show an error even when started without a console (pythonw)."""
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "USCIS Watcher", 0x10)
        except Exception:
            pass
    sys.exit(msg)


BASE_PORT = PORT


def main():
    global TOKEN, PORT
    # 1. Is this folder's app already running?  (Other folders' copies are left alone.)
    for port, tok in this_folders_apps():
        info = ping(port, tok)
        if info is None:
            continue
        if info.get("app_dir") and same_dir(info["app_dir"], APP_DIR):
            webbrowser.open(f"http://127.0.0.1:{port}/#key={tok}")    # already running – just open it
            return
        ask_to_quit(port, tok)          # the first version (no folder info) – replace it

    # 2. Start the server on the first free port.
    server = None
    for port in range(BASE_PORT, BASE_PORT + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        fatal(f"Couldn't start: ports {BASE_PORT}–{BASE_PORT + 19} are all in use.\n\n"
              "Restart your computer, or close other copies of USCIS Watcher, and try again.")
    PORT = server.server_address[1]
    TOKEN = secrets.token_urlsafe(24)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    RUN_FILE.write_text(json.dumps({"port": PORT, "token": TOKEN, "app_dir": str(APP_DIR),
                                    "pid": os.getpid()}), encoding="utf-8")
    for old in (data_dir() / "app_token", OLD_RUN_FILE):      # old-style key files
        try:
            if old == OLD_RUN_FILE and not same_dir(json.loads(old.read_text())["app_dir"], APP_DIR):
                continue
            old.unlink()
        except Exception:
            pass
    url = f"http://127.0.0.1:{PORT}/#key={TOKEN}"
    print(f"USCIS Watcher app running at http://127.0.0.1:{PORT}  (use the Quit button to stop)")
    if not os.environ.get("USCIS_APP_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        try:
            if json.loads(RUN_FILE.read_text(encoding="utf-8")).get("token") == TOKEN:
                RUN_FILE.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
