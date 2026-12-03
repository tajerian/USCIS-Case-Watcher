"""
Turns USCIS case data into readable change lists and email reports (HTML + plain text).
"""

import html
import json
from datetime import datetime

from uscis_codes import FIELDS, describe_event, describe_notice

MYUSCIS_URL = "https://my.uscis.gov/account/applicant"
TONES = {   # bar colour, soft background, text colour
    "attention": ("#d43a3b", "#fdeeee", "#a32b2c"),
    "good":      ("#16a34a", "#eaf7ee", "#11733a"),
    "info":      ("#2f6fbe", "#eef4fb", "#1f4f8a"),
}
IGNORED_FIELDS = {"updatedAt", "updatedAtTimestamp", "events", "notices", "documents",
                  "evidenceRequests", "concurrentCases", "addendums", "elisBeneficiaryAddendum"}


# ------------------------------------------------------------------ time
def _dt(iso):
    if not iso:
        return None
    try:
        if len(iso) == 10:                                   # plain date
            return datetime.strptime(iso, "%Y-%m-%d")
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def fmt_time(iso, with_time=True):
    d = _dt(iso)
    if not d:
        return iso or ""
    s = f"{d:%b} {d.day}, {d.year}"
    if with_time and len(iso) > 10:
        h = d.hour % 12 or 12
        s += f" · {h}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"
    return s


# --------------------------------------------------------------- changes
def _event_key(e):
    return e.get("eventId") or f"{e.get('eventCode')}|{e.get('createdAtTimestamp')}"


def _notice_key(n):
    return n.get("letterId") or f"{n.get('actionType')}|{n.get('generationDate')}"


def _short(v):
    if isinstance(v, dict):
        parts = [f"{k}: {x}" for k, x in v.items() if isinstance(x, (str, int, float, bool)) and x not in ("", None)]
        return ", ".join(parts[:4]) or "details in your account"
    return str(v)


def case_changes(old, new):
    """List of plain-English change items between two snapshots of one case."""
    items = []
    # new / removed events, grouped by code
    old_ev = {_event_key(e) for e in old.get("events") or []}
    new_events = [e for e in new.get("events") or [] if _event_key(e) not in old_ev]
    groups = {}
    for e in sorted(new_events, key=lambda e: e.get("createdAtTimestamp") or ""):
        groups.setdefault(e.get("eventCode"), []).append(e)
    for code, evs in groups.items():
        d = describe_event(code)
        times = [e.get("createdAtTimestamp") for e in evs]
        items.append(dict(kind="event", code=d["code"], tone=d["tone"], source=d["source"],
                          title=(f"{len(evs)} × " if len(evs) > 1 else "") + d["title"],
                          when=times[-1], times=times, explain=d["explain"], stage=d["stage"]))
    new_ev = {_event_key(e) for e in new.get("events") or []}
    gone = [e for e in old.get("events") or [] if _event_key(e) not in new_ev]
    if gone:
        items.append(dict(kind="removed", tone="info", title=f"{len(gone)} earlier event(s) no longer listed",
                          explain="USCIS removed or replaced entries in the case history.", when=None))
    # new notices
    old_no = {_notice_key(n) for n in old.get("notices") or []}
    for n in new.get("notices") or []:
        if _notice_key(n) in old_no:
            continue
        d = describe_notice(n.get("actionType"))
        extra = f"Appointment: {fmt_time(n['appointmentDateTime'])}. " if n.get("appointmentDateTime") else ""
        items.append(dict(kind="notice", tone=d["tone"], title=f"New notice: {d['title']}",
                          when=n.get("generationDate"), explain=extra + d["explain"], stage=d["stage"]))
    # evidence requests / documents / related cases
    for key, label, tone, explain in (
        ("evidenceRequests", "Evidence request", "attention",
         "USCIS is asking for evidence. Open your myUSCIS account for the request and its deadline."),
        ("documents", "New document in your account", "info", "A document was added to your case."),
        ("concurrentCases", "Related case added", "info", "A related (concurrent) case was linked."),
    ):
        old_set = {json.dumps(x, sort_keys=True) for x in old.get(key) or []}
        for x in new.get(key) or []:
            if json.dumps(x, sort_keys=True) not in old_set:
                items.append(dict(kind=key, tone=tone, title=label, when=None,
                                  explain=f"{explain} ({_short(x)})"))
    # yes/no fields and anything else
    for k in sorted(set(old) | set(new)):
        if k in IGNORED_FIELDS or old.get(k) == new.get(k):
            continue
        ov, nv = old.get(k), new.get(k)
        if k in FIELDS and isinstance(nv, bool):
            label, explain, tone = FIELDS[k]
            if k in ("actionRequired", "closed", "cmsFailure") and not nv:
                tone, explain = "good" if k == "actionRequired" else "info", ""
            items.append(dict(kind="field", tone=tone, when=None,
                              title=f"{label}: {'yes' if nv else 'no'} (was {'yes' if ov else 'no'})",
                              explain=explain))
        elif isinstance(nv, (dict, list)) or isinstance(ov, (dict, list)):
            items.append(dict(kind="field", tone="info", when=None, title=f"Details changed: {k}",
                              explain="Open your myUSCIS account to see this part of the case."))
        else:
            items.append(dict(kind="field", tone="info", when=None, title=f"{k}: {ov} → {nv}", explain=""))
    # nothing visible changed but the record was touched
    if not items and old.get("updatedAtTimestamp") != new.get("updatedAtTimestamp"):
        items.append(dict(kind="silent", tone="info", when=new.get("updatedAtTimestamp"),
                          title="Silent update – the case record was touched",
                          explain="USCIS updated the record's timestamp without adding an event or notice. "
                                  "This happens often and on its own doesn't mean anything specific."))
    return items


def change_lines(items):
    """Short one-line strings (stored in the history log and shown in the app's timeline)."""
    out = []
    for it in items:
        code = f" ({it['code']})" if it.get("code") else ""
        out.append(it["title"] + code)
    return out


# --------------------------------------------------------------- history
def history(data, limit=8):
    rows = []
    for e in data.get("events") or []:
        d = describe_event(e.get("eventCode"))
        rows.append((e.get("createdAtTimestamp") or "", d["title"], d["code"], d["tone"]))
    for n in data.get("notices") or []:
        d = describe_notice(n.get("actionType"))
        title = d["title"] + (f" – appointment {fmt_time(n['appointmentDateTime'])}"
                              if n.get("appointmentDateTime") else "")
        rows.append((n.get("generationDate") or "", title, "notice", d["tone"]))
    rows.sort(key=lambda r: r[0], reverse=True)
    return rows[:limit], max(0, len(rows) - limit)


# --------------------------------------------------------------- subject
def subject_for(kind, cases):
    if kind == "test":
        forms = ", ".join(c["data"].get("formType") or c["data"].get("receiptNumber") for c in cases)
        return f"USCIS watcher test – latest status ({forms})" if cases else "USCIS watcher test"
    if kind == "start":
        forms = ", ".join(c["data"].get("formType") or "?" for c in cases)
        return f"Now watching: {forms}"
    allitems = [(c, it) for c in cases for it in c.get("items") or []]
    forms = ", ".join(dict.fromkeys(c["data"].get("formType") or "?" for c in cases))
    for tone, prefix in (("attention", "Action may be needed"), ("good", "Good news")):
        hits = [(c, it) for c, it in allitems if it["tone"] == tone and it["kind"] != "field"] or \
               [(c, it) for c, it in allitems if it["tone"] == tone]
        if hits:
            c, it = hits[0]
            return f"{prefix} – {c['data'].get('formType')}: {it['title']}"
    if allitems:
        import re as _re
        bases = list(dict.fromkeys(_re.sub(r"^\d+ × ", "", it["title"]) for _, it in allitems))
        more = len(bases) - 1
        return f"USCIS update – {forms}: {bases[0]}" + (f" (+{more} more)" if more else "")
    return f"USCIS update – {forms}"


# ------------------------------------------------------------------ html
def _e(s):
    return html.escape(str(s or ""))


def _chip(text, fg, bg):
    return (f'<span style="display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;'
            f'font-weight:600;color:{fg};background:{bg};white-space:nowrap">{_e(text)}</span>')


def _status_chip(data):
    if data.get("closed"):
        return _chip("Closed", "#444", "#ececec")
    if data.get("actionRequired"):
        return _chip("⚠ Action required", TONES["attention"][2], TONES["attention"][1])
    return _chip("✓ No action needed", TONES["good"][2], TONES["good"][1])


def _item_html(it):
    bar, soft, ink = TONES.get(it["tone"], TONES["info"])
    meta = []
    if it.get("code"):
        src = {"official": "official code", "community": "not official – community-reported",
               "unknown": "unrecognised code"}.get(it.get("source"), "")
        meta.append(f'<span style="font-family:Consolas,Menlo,monospace;font-weight:600;color:{ink}">'
                    f'{_e(it["code"])}</span>' + (f" · {_e(src)}" if src else ""))
    if it.get("when"):
        meta.append(_e(fmt_time(it["when"])))
    return f"""
      <tr><td style="padding:0 0 10px 0">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:separate">
          <tr>
            <td width="4" style="background:{bar};border-radius:4px 0 0 4px">&nbsp;</td>
            <td style="background:{soft};padding:10px 14px;border-radius:0 6px 6px 0">
              <div style="font-size:15px;font-weight:600;color:#1a1a1a">{_e(it['title'])}</div>
              {f'<div style="font-size:12.5px;color:#555;margin-top:2px">{" · ".join(meta)}</div>' if meta else ''}
              {f'<div style="font-size:13.5px;color:#333;margin-top:6px;line-height:1.45">{_e(it["explain"])}</div>' if it.get('explain') else ''}
            </td>
          </tr>
        </table>
      </td></tr>"""


def _case_html(c):
    data = c["data"]
    items = c.get("items") or []
    rows, more = history(data)
    hist = "".join(
        f"""<tr>
          <td width="150" style="padding:6px 10px 6px 0;color:#666;white-space:nowrap;vertical-align:top;font-size:13px;width:150px">{_e(fmt_time(t))}</td>
          <td style="padding:6px 10px 6px 0;font-size:13px;color:#1a1a1a">
            <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{TONES.get(tone, TONES['info'])[0]};margin-right:6px"></span>{_e(title)}</td>
          <td style="padding:6px 0;font-family:Consolas,Menlo,monospace;font-size:12px;color:#888;text-align:right;white-space:nowrap">{_e('' if code == 'notice' else code)}</td>
        </tr>""" for t, title, code, tone in rows)
    whats_new = ""
    if items:
        whats_new = ('<div style="font-size:12px;font-weight:700;letter-spacing:.06em;color:#888;'
                     'text-transform:uppercase;margin:18px 0 8px">What\'s new</div>'
                     '<table role="presentation" width="100%" cellspacing="0" cellpadding="0">'
                     + "".join(_item_html(it) for it in items) + "</table>")
    return f"""
  <tr><td style="padding:0 0 16px 0">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0"
           style="background:#ffffff;border:1px solid #e3e5e8;border-radius:12px">
      <tr><td style="padding:20px 22px">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
          <td style="vertical-align:top">
            <div style="font-size:24px;font-weight:700;color:#1a1a1a;letter-spacing:-.02em">{_e(data.get('formType'))}
              <span style="font-family:Consolas,Menlo,monospace;font-size:13px;font-weight:400;color:#777;letter-spacing:0">&nbsp;{_e(data.get('receiptNumber'))}</span></div>
            <div style="font-size:13px;color:#666;margin-top:2px">{_e(data.get('formName'))}</div>
          </td>
          <td style="vertical-align:top;text-align:right">{_status_chip(data)}</td>
        </tr></table>
        {whats_new}
        <div style="font-size:12px;font-weight:700;letter-spacing:.06em;color:#888;text-transform:uppercase;margin:18px 0 4px">Case history</div>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-top:1px solid #eee">{hist or '<tr><td style="padding:8px 0;color:#888;font-size:13px">Nothing yet.</td></tr>'}</table>
        {f'<div style="font-size:12px;color:#888;margin-top:4px">+ {more} older entries</div>' if more else ''}
        <div style="font-size:12.5px;color:#777;margin-top:12px">Filed {_e(fmt_time(data.get('submissionDate'), False))} · Last updated by USCIS {_e(fmt_time(data.get('updatedAtTimestamp')))}</div>
      </td></tr>
    </table>
  </td></tr>"""


def render(kind, cases, watcher_name="", status_line="", other_cases=()):
    """kind: 'change' | 'start' | 'test'. cases: [{'data': {...}, 'items': [...]}]. Returns (subject, text, html)."""
    subject = subject_for(kind, cases)
    n = len(cases)
    headline = {
        "change": f"New activity on {('your ' + cases[0]['data'].get('formType', 'case')) if n == 1 else f'{n} of your cases'}",
        "start": "Now watching your case" + ("s" if n != 1 else ""),
        "test": "Alert emails work ✓",
    }[kind]
    lead = {
        "change": "Here's what changed since the last check.",
        "start": "You'll get an email like this whenever anything changes. Current status:",
        "test": "This is a test. Below is the latest saved status of your cases.",
    }[kind]
    body_cases = "".join(_case_html(c) for c in cases)
    if kind == "test" and not cases:
        body_cases = ('<tr><td style="padding:16px;background:#fff;border:1px solid #e3e5e8;border-radius:12px;'
                      'color:#555;font-size:14px">No case status saved yet – run a check first (Check now in the app).'
                      '</td></tr>')
    others = ""
    if other_cases:
        others = (f'<tr><td style="padding:0 0 16px 0;font-size:13px;color:#666">No change: '
                  f'{_e(", ".join(other_cases))}</td></tr>')
    who = f" · {_e(watcher_name)}" if watcher_name else ""
    html_doc = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(subject)}</title></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f3f4f6">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px">
  <tr><td style="padding:0 2px 14px 2px">
    <div style="font-size:12.5px;font-weight:600;color:#2f6fbe;letter-spacing:.02em">USCIS WATCHER{who}</div>
    <div style="font-size:22px;font-weight:700;margin-top:4px;letter-spacing:-.01em">{_e(headline)}</div>
    <div style="font-size:14px;color:#555;margin-top:4px">{_e(lead)}</div>
    {f'<div style="font-size:12.5px;color:#777;margin-top:6px">{_e(status_line)}</div>' if status_line else ''}
  </td></tr>
  {body_cases}
  {others}
  <tr><td align="center" style="padding:4px 0 18px 0">
    <a href="{MYUSCIS_URL}" style="display:inline-block;background:#1f5fa8;color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;padding:10px 22px;border-radius:8px">Open myUSCIS</a>
  </td></tr>
  <tr><td style="font-size:11.5px;color:#888;line-height:1.5;padding:0 4px">
    Code meanings: “official code” = USCIS's own name for the action (USCIS status code list published in the
    NIEM data standard); “community-reported” = not in any official list, meaning based on what applicants report.
    No code is a decision – your case status and USCIS notices are the official record.
    Sent by your own USCIS Watcher.
  </td></tr>
</table>
</td></tr></table>
</body></html>"""
    return subject, render_text(kind, cases, headline, lead, status_line, other_cases), html_doc


def render_text(kind, cases, headline, lead, status_line="", other_cases=()):
    out = [headline, lead]
    if status_line:
        out.append(status_line)
    if kind == "test" and not cases:
        out.append("\nNo case status saved yet – run a check first.")
    for c in cases:
        data = c["data"]
        status = "CLOSED" if data.get("closed") else ("ACTION REQUIRED" if data.get("actionRequired") else "No action needed")
        out += ["", "=" * 60, f"{data.get('formType')}  {data.get('receiptNumber')}  –  {status}",
                data.get("formName") or "", "=" * 60]
        if c.get("items"):
            out.append("\nWHAT'S NEW")
            for it in c["items"]:
                mark = {"attention": "!", "good": "+"}.get(it["tone"], "•")
                code = f" [{it['code']}{', not official' if it.get('source') == 'community' else ''}]" if it.get("code") else ""
                when = f" – {fmt_time(it['when'])}" if it.get("when") else ""
                out.append(f" {mark} {it['title']}{code}{when}")
                if it.get("explain"):
                    out.append(f"     {it['explain']}")
        rows, more = history(data)
        out.append("\nCASE HISTORY")
        for t, title, code, _ in rows:
            out.append(f"  {fmt_time(t):<26} {title}" + (f"  ({code})" if code != "notice" else ""))
        if more:
            out.append(f"  + {more} older entries")
        out.append(f"\nFiled {fmt_time(data.get('submissionDate'), False)} · Last updated by USCIS "
                   f"{fmt_time(data.get('updatedAtTimestamp'))}")
    if other_cases:
        out.append("\nNo change: " + ", ".join(other_cases))
    out += ["", MYUSCIS_URL, "",
            "Codes: 'official' = USCIS's own name for the action; 'not official' = meaning based on what "
            "applicants report. No code is a decision – your case status and notices are the record."]
    return "\n".join(out)
