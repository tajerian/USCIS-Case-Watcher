#!/usr/bin/env python3
"""
USCIS case watcher.

Logs in to myUSCIS with your email + password, reads the one-time
verification code that USCIS emails you (Gmail, via IMAP + app password),
calls the case API, and emails you whenever anything in the case changes.

Usage:
    python uscis_watch.py              # loop forever (default every 60 min)
    python uscis_watch.py --once       # single check, then exit
    python uscis_watch.py --test-email # send a test alert and exit
"""

import argparse
import email
import imaplib
import json
import logging
import os
import random
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from html import unescape
from pathlib import Path

from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPT_DIR / ".env"
# Explicit path (no auto-search), file values win, and tolerate a Notepad BOM.
load_dotenv(ENV_FILE, override=True, encoding="utf-8-sig", interpolate=False)

# ----------------------------------------------------------------- settings
USCIS_EMAIL = os.environ.get("USCIS_EMAIL", "")
USCIS_PASSWORD = os.environ.get("USCIS_PASSWORD", "")
GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
ALERT_TO = os.environ.get("ALERT_TO") or GMAIL_ADDRESS
WATCHER_NAME = os.environ.get("WATCHER_NAME", "").strip()   # e.g. whose cases these are
# One or more receipt numbers, separated by commas or spaces.
RECEIPTS = [r.upper() for r in re.split(r"[,\s]+", os.environ.get("RECEIPT_NUMBERS")
                                         or os.environ.get("RECEIPT_NUMBER") or "") if r]
INTERVAL_MIN = float(os.environ.get("CHECK_INTERVAL_MINUTES", "60"))
HEADLESS = os.environ.get("HEADLESS", "true").lower() != "false"
DATA_DIR = Path(os.environ.get("DATA_DIR") or "data")
if not DATA_DIR.is_absolute():
    DATA_DIR = SCRIPT_DIR / DATA_DIR
CODE_TIMEOUT_S = int(os.environ.get("CODE_TIMEOUT_SECONDS", "240"))

SIGN_IN_URL = "https://myaccount.uscis.gov/sign-in"
DASHBOARD_URL = "https://my.uscis.gov/account/applicant"
CASE_API = "https://my.uscis.gov/account/case-service/api/cases/{}"

STATE_FILE = DATA_DIR / "browser_state.json"   # cookies, so we don't log in every time
HISTORY_DIR = DATA_DIR / "history"             # every distinct version, timestamped


def last_file(receipt):
    return DATA_DIR / f"{receipt}_last.json"       # last seen data for that case
DEBUG_DIR = DATA_DIR / "debug"                 # screenshots when login fails

log = logging.getLogger("uscis")


# ===================================================================== Gmail
def imap_connect():
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
    m.select("INBOX")
    return m


def imap_uidnext():
    """UID the *next* incoming email will get. Anything >= this is new."""
    m = imap_connect()
    try:
        typ, data = m.status("INBOX", "(UIDNEXT)")
        return int(re.search(rb"UIDNEXT (\d+)", data[0]).group(1))
    finally:
        m.logout()


def email_text(msg):
    """Plain text of an email (falls back to stripped HTML)."""
    plain, html = [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain if ctype == "text/plain" else html if ctype == "text/html" else []).append(text)
    raw = "\n".join(html)
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    stripped = unescape(re.sub(r"<[^>]+>", " ", raw))
    return "\n".join(plain) + "\n" + stripped


def extract_code(text):
    """Find the verification code in the email body."""
    m = re.search(r"code[^0-9]{0,120}?\b(\d{6,10})\b", text, re.I | re.S)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d{8})\b", text) or re.search(r"\b(\d{6})\b", text)
    return m.group(1) if m else None


def wait_for_uscis_code(since_uid, timeout=CODE_TIMEOUT_S):
    """Poll Gmail until a USCIS email with UID >= since_uid arrives; return its code."""
    deadline = time.time() + timeout
    next_note = time.time() + 30
    while time.time() < deadline:
        if time.time() >= next_note:
            log.info("  still waiting for the USCIS email (%.0f s left)…", deadline - time.time())
            next_note += 30
        m = imap_connect()
        try:
            typ, data = m.uid("search", None, f"UID {since_uid}:*")
            uids = sorted((int(u) for u in data[0].split() if int(u) >= since_uid), reverse=True)
            for uid in uids:
                typ, msg_data = m.uid("fetch", str(uid), "(RFC822)")
                msg = email.message_from_bytes(msg_data[0][1])
                sender = (msg.get("From") or "").lower()
                if "uscis" not in sender:
                    continue
                code = extract_code(email_text(msg))
                if code:
                    log.info("Got verification code from email UID %s", uid)
                    return code
        finally:
            m.logout()
        time.sleep(5)
    raise RuntimeError("Timed out waiting for the USCIS verification email")


def send_alert(subject, body):
    if WATCHER_NAME:
        subject = f"[{WATCHER_NAME}] {subject}"
        body = f"Watcher: {WATCHER_NAME}\n\n{body}"
    msg = EmailMessage()
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ALERT_TO
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        s.send_message(msg)
    log.info("Alert sent to %s: %s", ALERT_TO, subject)


# ===================================================================== USCIS
def first_visible(page, selectors, timeout_ms):
    """Return the first locator among `selectors` that becomes visible, else None."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if loc.is_visible():
                    return loc
            except Exception:
                pass
        time.sleep(0.5)
    return None


EMAIL_SEL = ['input[type="email"]', 'input[name="email"]', 'input[id*="email" i]']
PASS_SEL = ['input[type="password"]']
SUBMIT_SEL = ['button[type="submit"]', 'input[type="submit"]',
              'button:has-text("Sign In")', 'button:has-text("Submit")']
CODE_SEL = ['input[autocomplete="one-time-code"]', 'input[name*="code" i]',
            'input[id*="code" i]', 'input[aria-label*="code" i]']


def click_submit(page):
    btn = first_visible(page, SUBMIT_SEL, 5000)
    if not btn:
        raise RuntimeError("Could not find the submit button")
    btn.click()


def is_logged_in_url(url):
    return url.startswith("https://my.uscis.gov/account")


def snap(page, name):
    """Save a screenshot + HTML of the current page into data/debug/."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    base = DEBUG_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{name}"
    try:
        page.screenshot(path=f"{base}.png", full_page=True)
        Path(f"{base}.html").write_text(page.content(), encoding="utf-8")
        log.info("  saved %s.png", base.name)
    except Exception as e:
        log.info("  could not save snapshot: %s", e)


ERROR_SEL = ['[role="alert"]', '.usa-alert--error', '.usa-error-message',
             '[class*="error" i]:not(input):not(form)']


def page_error_text(page):
    """Visible error message on the page, if any (wrong password, locked, etc.)."""
    for sel in ERROR_SEL:
        try:
            for el in page.locator(sel).all()[:5]:
                if el.is_visible():
                    t = " ".join(el.inner_text().split())
                    # Ignore required-field asterisks and other non-messages.
                    if re.search(r"[A-Za-z]{3,}.*[A-Za-z]{3,}", t):
                        return t[:300]
        except Exception:
            pass
    return None


def submit_from(page, field):
    """Submit the form that `field` is in by pressing Enter (avoids clicking the wrong button)."""
    url_before = page.url
    field.press("Enter")
    time.sleep(2)
    if page.url == url_before and field.is_visible():
        # Enter did nothing visible – fall back to the form's own submit button.
        btn = field.locator("xpath=ancestor::form[1]").locator(
            'button[type="submit"], input[type="submit"], button:not([type])').first
        if btn.count() and btn.is_visible():
            log.info("  Enter had no effect, clicking the form's submit button")
            btn.click()


def settle(page, timeout_ms=15000):
    """Wait until the page has finished loading its scripts (they can clear typed text)."""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass
    time.sleep(1.5)


def fill_checked(field, value, what):
    """Type into a field and make sure the text is still there afterwards."""
    for attempt in range(1, 4):
        field.click()
        field.fill(value)
        time.sleep(0.7)
        if field.input_value() == value:
            return
        log.info("  %s box was cleared by the page, retyping (attempt %d)", what, attempt)
        time.sleep(1.5)
    raise RuntimeError(f"Could not keep text in the {what} box")


def login(page):
    log.info("Logging in to myUSCIS…")
    safe_goto(page, SIGN_IN_URL)
    settle(page)
    log.info("  opened %s", page.url)

    email_box = first_visible(page, EMAIL_SEL, 20000)
    if not email_box:
        snap(page, "no_email_field")
        raise RuntimeError("Sign-in page: email field not found")
    fill_checked(email_box, USCIS_EMAIL, "email")
    log.info("  email entered")

    # Some versions show email + password together, others one at a time.
    pw = first_visible(page, PASS_SEL, 2000)
    if not pw:
        log.info("  no password field yet, submitting email first")
        submit_from(page, email_box)
        pw = first_visible(page, PASS_SEL, 15000)
    if not pw:
        snap(page, "no_password_field")
        raise RuntimeError(f"Password field not found. Page says: {page_error_text(page)}")
    fill_checked(pw, USCIS_PASSWORD, "password")
    log.info("  password entered")

    since_uid = imap_uidnext()           # note inbox position *before* USCIS sends the code
    # Final check right before submitting – never submit an empty form.
    if email_box.input_value() != USCIS_EMAIL:
        fill_checked(email_box, USCIS_EMAIL, "email")
    if pw.input_value() != USCIS_PASSWORD:
        fill_checked(pw, USCIS_PASSWORD, "password")
    log.info("  submitting sign-in form")
    submit_from(page, pw)

    # Wait for one of: logged in / code page / error message.
    deadline = time.time() + 45
    code_box = None
    snapped = False
    while time.time() < deadline:
        if is_logged_in_url(page.url):
            log.info("  logged in without a code (browser remembered)")
            break
        pw_still_there = False
        try:
            pw_still_there = page.locator('input[type="password"]').first.is_visible()
        except Exception:
            pass
        if not pw_still_there:
            code_box = first_visible(page, CODE_SEL, 1000)
            if code_box:
                break
        err = page_error_text(page)
        if err:
            snap(page, "sign_in_error")
            raise RuntimeError(f"USCIS sign-in error: {err}")
        if not snapped and time.time() > deadline - 35:
            snap(page, "after_sign_in")   # 10 s after submitting, whatever is on screen
            snapped = True
        time.sleep(1)
    else:
        snap(page, "stuck_after_sign_in")
        raise RuntimeError(f"After submitting, neither the code page nor the account appeared "
                           f"(still at {page.url}). See the screenshots in {DEBUG_DIR}")

    if code_box:
        log.info("  verification code page shown at %s", page.url)
        # The account may default to an authenticator app; ask for the code by email instead.
        send_email_btn = None
        for loc in (page.get_by_role("button", name=re.compile(r"send code to email", re.I)),
                    page.get_by_role("link", name=re.compile(r"send code to email", re.I)),
                    page.locator('text=/send code to email/i')):
            try:
                if loc.first.is_visible():
                    send_email_btn = loc.first
                    break
            except Exception:
                pass
        if send_email_btn:
            since_uid = imap_uidnext()
            log.info("  clicking 'Send Code to Email'")
            send_email_btn.click()
            settle(page, 10000)
            err = page_error_text(page)
            if err and "code" not in err.lower():
                snap(page, "send_email_error")
                raise RuntimeError(f"USCIS error after 'Send Code to Email': {err}")
            code_box = first_visible(page, CODE_SEL, 15000)
            if not code_box:
                snap(page, "no_code_box_after_send")
                raise RuntimeError("Code box not found after clicking 'Send Code to Email'")
        else:
            log.info("  no 'Send Code to Email' option shown – assuming the code is emailed already")

        log.info("  waiting for the USCIS email…")
        code = wait_for_uscis_code(since_uid)
        fill_checked(code_box, code, "code")
        log.info("  code entered")
        # Tick "Remember this browser" so future logins can skip the code.
        try:
            rb = page.get_by_label(re.compile(r"remember this browser", re.I)).first
            if rb.count() and not rb.is_checked():
                # The real checkbox is hidden off-screen; click its visible label instead.
                try:
                    page.locator("label").filter(
                        has_text=re.compile(r"remember this browser", re.I)).first.click(timeout=3000)
                except Exception:
                    pass
                if not rb.is_checked():
                    rb.evaluate("el => el.click()")
            log.info("  'Remember this browser' ticked: %s", rb.is_checked())
        except Exception as e:
            log.info("  could not tick 'Remember this browser': %s", e)
        submit_from(page, code_box)

    # Let USCIS redirect to the account page by itself (it usually does within seconds).
    try:
        page.wait_for_url(lambda u: is_logged_in_url(u), timeout=30000)
    except Exception:
        pass
    settle(page)
    if not is_logged_in_url(page.url):
        safe_goto(page, DASHBOARD_URL)
    if not is_logged_in_url(page.url):
        snap(page, "not_logged_in")
        raise RuntimeError(f"Login did not reach the account page (ended at {page.url}). "
                           f"Page says: {page_error_text(page)}")
    log.info("Logged in.")


def safe_goto(page, url):
    """page.goto that tolerates the site redirecting at the same moment."""
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded")
            return
        except Exception as e:
            if "interrupted by another navigation" not in str(e) or attempt == 2:
                raise
            log.info("  page was already navigating, waiting for it to finish")
            settle(page, 10000)
            if page.url.split("?")[0].rstrip("/") == url.rstrip("/"):
                return


FETCH_JS = """
async (url) => {
  const r = await fetch(url, {credentials: 'include', headers: {Accept: 'application/json'}});
  return {status: r.status, type: r.headers.get('content-type') || '', body: await r.text()};
}
"""


class CaseNotFound(Exception):
    pass


def fetch_case(page, receipt):
    """Call the case API from inside the logged-in page.
    Returns the `data` dict, or None if the session has expired."""
    if not page.url.startswith("https://my.uscis.gov"):
        safe_goto(page, DASHBOARD_URL)
        if not is_logged_in_url(page.url):
            return None
    res = page.evaluate(FETCH_JS, CASE_API.format(receipt))
    if res["status"] == 404:
        raise CaseNotFound(f"{receipt}: USCIS says this case was not found in your account "
                           f"(check the receipt number in .env)")
    if res["status"] != 200 or "json" not in res["type"]:
        log.info("Case API returned %s (%s) – session probably expired", res["status"], res["type"])
        return None
    return json.loads(res["body"]).get("data")


def fetch_all(page):
    """{receipt: data} for every case, or None if the session has expired."""
    out = {}
    for r in RECEIPTS:
        data = fetch_case(page, r)
        if data is None:
            return None
        out[r] = data
    return out


# ===================================================================== diff
def diff(old, new, path=""):
    out = []
    if isinstance(old, dict) and isinstance(new, dict):
        for k in sorted(set(old) | set(new)):
            p = f"{path}.{k}" if path else k
            if k not in old:
                out.append(f"+ {p}: {json.dumps(new[k], ensure_ascii=False)}")
            elif k not in new:
                out.append(f"- {p}: {json.dumps(old[k], ensure_ascii=False)}")
            else:
                out += diff(old[k], new[k], p)
    elif isinstance(old, list) and isinstance(new, list):
        if old != new:
            for item in new:
                if item not in old:
                    out.append(f"+ {path}[]: {json.dumps(item, ensure_ascii=False, indent=2)}")
            for item in old:
                if item not in new:
                    out.append(f"- {path}[]: {json.dumps(item, ensure_ascii=False, indent=2)}")
    elif old != new:
        out.append(f"~ {path}: {json.dumps(old, ensure_ascii=False)} -> {json.dumps(new, ensure_ascii=False)}")
    return out


def summary(data):
    lines = [
        f"Receipt:    {data.get('receiptNumber')}",
        f"Form:       {data.get('formType')} – {data.get('formName')}",
        f"Updated:    {local_time(data.get('updatedAtTimestamp'))}",
        f"Closed:     {'yes' if data.get('closed') else 'no'}   Action required: {'YES' if data.get('actionRequired') else 'no'}",
    ]
    notices = sorted(data.get("notices") or [], key=lambda n: n.get("generationDate", ""), reverse=True)
    if notices:
        lines.append("\nNotices (newest first):")
        for n in notices:
            appt = f"  – appointment {local_time(n['appointmentDateTime'])}" if n.get("appointmentDateTime") else ""
            lines.append(f"  {local_time(n.get('generationDate'))}  {n.get('actionType')}{appt}")
    events = sorted(data.get("events") or [], key=lambda e: e.get("createdAtTimestamp", ""), reverse=True)
    if events:
        lines.append("\nEvents (newest first):")
        for e in events:
            lines.append(f"  {local_time(e.get('createdAtTimestamp'))}  code {e.get('eventCode')}  (event date {e.get('eventDateTime')})")
    for key in ("evidenceRequests", "documents", "concurrentCases", "addendums"):
        if data.get(key):
            lines.append(f"\n{key}: {len(data[key])} item(s)")
    return "\n".join(lines)


# ===================================================================== main
def check_once(browser):
    ctx_kwargs = {"storage_state": str(STATE_FILE)} if STATE_FILE.exists() else {}
    context = browser.new_context(**ctx_kwargs)
    page = context.new_page()
    try:
        safe_goto(page, DASHBOARD_URL)
        cases = fetch_all(page) if is_logged_in_url(page.url) else None
        if cases is None:
            login(page)
            cases = fetch_all(page)
        if cases is None:
            raise RuntimeError("Logged in but the case API still did not return data")
        context.storage_state(path=str(STATE_FILE))
        os.chmod(STATE_FILE, 0o600)
    except Exception:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        shot = DEBUG_DIR / f"fail_{datetime.now():%Y%m%d_%H%M%S}.png"
        try:
            page.screenshot(path=str(shot), full_page=True)
            log.error("Saved screenshot of the failure: %s (url: %s)", shot, page.url)
        except Exception:
            pass
        raise
    finally:
        context.close()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    sep = "\n\n" + "=" * 50 + "\n\n"
    new_cases, changed = [], []          # (receipt, form, text)
    timeline = []                        # entries for data/changes.jsonl (the app's timeline)

    for r, data in cases.items():
        form = data.get("formType") or "?"
        dump = json.dumps(data, indent=2, ensure_ascii=False)
        lf = last_file(r)
        if not lf.exists():
            new_cases.append((r, form, f"{r} ({form}) – now watching. Current status:\n\n" + summary(data)))
            timeline.append({"receipt": r, "form": form, "type": "start", "changes": []})
            (HISTORY_DIR / f"{r}_{stamp}.json").write_text(dump, encoding="utf-8")
            continue
        raw = lf.read_bytes()
        try:
            old = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:          # saved by the older version with Windows encoding
            old = json.loads(raw.decode("cp1252"))
        changes = diff(old, data)
        if not changes:
            log.info("%s (%s): no change.", r, form)
            continue
        log.info("%s (%s): CHANGE DETECTED:\n%s", r, form, "\n".join(changes))
        timeline.append({"receipt": r, "form": form, "type": "change", "changes": changes})
        changed.append((r, form, f"{r} ({form}) – what changed:\n\n" + "\n".join(changes) +
                        "\n\nCurrent status:\n\n" + summary(data)))
        (HISTORY_DIR / f"{r}_{stamp}.json").write_text(dump, encoding="utf-8")

    if changed:
        others = [f"{r} ({f})" for r, f, _ in changed]
        send_alert("USCIS case changed: " + ", ".join(others),
                   sep.join(t for _, _, t in changed + new_cases) +
                   "\n\nhttps://my.uscis.gov/account/applicant")
    elif new_cases:
        send_alert("USCIS watcher now watching: " + ", ".join(f"{r} ({f})" for r, f, _ in new_cases),
                   sep.join(t for _, _, t in new_cases))

    # Save only after the email went out, so a failed email means we alert again next time.
    for r, data in cases.items():
        last_file(r).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(DATA_DIR / "changes.jsonl", "a", encoding="utf-8") as f:
        for e in timeline:
            f.write(json.dumps({"time": now, **e}, ensure_ascii=False) + "\n")

    if changed:
        return "Changed: " + ", ".join(f"{r} ({f})" for r, f, _ in changed)
    if new_cases:
        return "Started watching: " + ", ".join(f"{r} ({f})" for r, f, _ in new_cases)
    return "No change"


# ============================================================ status & lock
STATUS_FILE = DATA_DIR / "status.json"
LOCK_FILE = DATA_DIR / "run.lock"


def local_time(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%b %d, %Y %I:%M %p")
    except Exception:
        return iso or "?"


def test_email_content():
    """Test email: proves sending works and includes the latest saved status, if any."""
    sep = "\n\n" + "=" * 50 + "\n\n"
    lines = ["If you can read this, alert emails work."]
    st = read_status()
    if st.get("last_check"):
        result = "OK" if st.get("ok") else "FAILED"
        lines.append(f"Last check: {local_time(st['last_check'])} – {result}: {st.get('message', '')}")
        if not st.get("ok") and st.get("last_success"):
            lines.append(f"Last successful check: {local_time(st['last_success'])}")
    parts, missing = [], []
    for r in RECEIPTS:
        lf = last_file(r)
        if not lf.exists():
            missing.append(r)
            continue
        raw = lf.read_bytes()
        try:
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            data = json.loads(raw.decode("cp1252"))
        parts.append(summary(data))
    if missing:
        lines.append("Not checked yet: " + ", ".join(missing))
    if not parts:
        lines.append("\nNo case status saved yet – run a check first (Check now in the app).")
        return "USCIS watcher test", "\n".join(lines)
    forms = ", ".join(p.splitlines()[1].split(":", 1)[1].split("–")[0].strip() for p in parts)
    body = "\n".join(lines) + "\n\nLatest saved status:" + sep + sep.join(parts) + \
        "\n\nhttps://my.uscis.gov/account/applicant"
    return f"USCIS watcher test – latest status ({forms})", body


def read_status():
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def record_result(ok, message):
    """Save the outcome of a check (shown in the app); returns failures in a row."""
    st = read_status()
    fails = 0 if ok else st.get("failures_in_a_row", 0) + 1
    st.update(last_check=datetime.now(timezone.utc).isoformat(timespec="seconds"),
              ok=ok, message=message, failures_in_a_row=fails)
    if ok:
        st["last_success"] = st["last_check"]
    STATUS_FILE.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
    return fails


def acquire_lock():
    """Stop two checks (scheduled + 'Check now') from running at the same time."""
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - LOCK_FILE.stat().st_mtime > 15 * 60:   # stale lock
                    LOCK_FILE.unlink()
                    continue
            except FileNotFoundError:
                continue
            return False
    return False


def release_lock():
    try:
        LOCK_FILE.unlink()
    except FileNotFoundError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="check one time and exit")
    ap.add_argument("--test-email", action="store_true", help="send a test alert and exit")
    args = ap.parse_args()

    settings = {"USCIS_EMAIL": USCIS_EMAIL, "USCIS_PASSWORD": USCIS_PASSWORD,
                "GMAIL_ADDRESS": GMAIL_ADDRESS, "GMAIL_APP_PASSWORD": GMAIL_APP_PASSWORD}
    missing = [k for k, v in settings.items() if not v]
    if not RECEIPTS:
        missing.append("RECEIPT_NUMBERS")
    if missing:
        sys.exit(f"Settings file: {ENV_FILE} (exists: {ENV_FILE.exists()})\n"
                 f"Empty or missing: {', '.join(missing)}")
    if len(GMAIL_APP_PASSWORD) != 16:
        print(f"Warning: Gmail app password is {len(GMAIL_APP_PASSWORD)} characters "
              f"(after removing spaces); Google's are 16.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=([logging.StreamHandler()] if sys.stderr else [])   # no console under pythonw
                 + [logging.FileHandler(DATA_DIR / "watcher.log", encoding="utf-8")],
    )

    if args.test_email:
        subject, body = test_email_content()
        send_alert(subject, body)
        return

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=HEADLESS)
        except Exception as e:
            record_result(False, f"Could not start the browser: {str(e).splitlines()[0][:300]}")
            raise
        while True:
            if not acquire_lock():
                log.info("Another check is already running – skipping this one.")
                if args.once:
                    break
                time.sleep(60)
                continue
            try:
                msg = check_once(browser)
                record_result(True, msg)
            except Exception as e:
                failures = record_result(False, str(e)[:500])
                log.exception("Check failed (%d in a row)", failures)
                if failures == 3:
                    try:
                        send_alert("USCIS watcher is failing",
                                   f"3 checks in a row failed. Last error:\n\n{e!r}\n\n"
                                   f"See {DATA_DIR / 'watcher.log'} and {DEBUG_DIR} on the server.")
                    except Exception:
                        log.exception("Could not send failure alert")
            finally:
                release_lock()
            if args.once:
                break
            wait = INTERVAL_MIN * 60 * random.uniform(0.9, 1.1)
            log.info("Next check in %.0f minutes", wait / 60)
            time.sleep(wait)
        browser.close()


if __name__ == "__main__":
    main()
