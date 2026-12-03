# USCIS Case Watcher

Get an email the moment anything changes on your USCIS case – a new notice, an
appointment, an event code, a request for evidence – without logging in to myUSCIS
over and over.

The watcher signs in to your **myUSCIS** account, handles the emailed
verification code by itself (it reads it from your Gmail), checks your cases on a
schedule you choose, and emails you exactly what changed. A small app in your
browser lets you set everything up, see your cases, and follow a timeline.

![Overview](docs/overview.png)

> **Not affiliated with USCIS.** This is an unofficial personal tool. It only reads
> your own cases using your own account, the same way you would in a browser.
> Use it at your own risk and keep checks reasonably infrequent.

## Features

- **Several cases at once** – e.g. I-485 + I-765 – one sign-in checks them all
- **Automatic sign-in** including the "Send Code to Email" verification step
  (ticks *Remember this browser*, so most checks don't need a code at all)
- **Readable email reports** – what changed in plain English (e.g. *FTA0 → Database checks received*),
  highlighted when you may need to act, plus each case's history
- **Every USCIS event code explained** – 487 official code names plus the commonly seen unofficial ones
- **Timeline** of USCIS events, notices and every change the watcher caught
- **Flexible schedule** – every N minutes, or *check points*: e.g. hourly
  6 AM–4 PM and every 3 hours the rest of the day
- **Runs in the background** with Windows Task Scheduler – keeps going after you
  close the app and after a restart; checks missed while the PC slept run when it wakes
- **Several people** – one folder per person, each with its own account, schedule and alerts,
  all running at the same time
- **Everything stays on your computer** – no server, no third-party service

| Timeline | Check points |
|---|---|
| ![Timeline](docs/timeline.png) | ![Background schedule](docs/background.png) |

## What you need

- **Windows 10 or 11** for the app and background checks
  (the watcher script itself also runs on macOS/Linux – see [Command line](#command-line))
- **Python 3.10 or newer** – from [python.org](https://www.python.org/downloads/);
  tick *"Add python.exe to PATH"* during setup
- A **myUSCIS** account (myaccount.uscis.gov) with your receipt numbers
- A **Gmail** account that receives the USCIS verification emails, with
  [2-Step Verification](https://myaccount.google.com/signinoptions/two-step-verification) on and an
  [App password](https://myaccount.google.com/apppasswords) (16 letters).
  The app password lets the watcher read the code email and send you alerts –
  it is *not* your normal Gmail password.

## Install

1. **Download** this repository: green **Code** button → **Download ZIP**, and unzip
   it to a folder you'll keep, e.g. `C:\USCIS Watcher`.
2. **Open PowerShell in that folder** (in File Explorer: click the address bar,
   type `powershell`, press Enter) and run:

   ```powershell
   pip install -r requirements.txt
   python -m playwright install chromium
   ```

3. **Double-click `Open USCIS Watcher.bat`.** The app opens in your browser.

## Set up (in the app)

1. **Settings** – enter your myUSCIS email and password, your Gmail address and
   app password, and your receipt numbers (comma-separated). Click **Save settings**.
2. **Overview** – click **Send test email** to check that alerts reach you, then
   **Check now**. The first check signs in, gets the code from Gmail, and emails
   you the current status of each case.
3. **Background** – choose **Every N minutes** or **Check points by time of day**,
   turn on **Background checks**, and click **Apply schedule**.

That's it. You'll get an email whenever something changes. If checks start
failing (e.g. you changed your password), you'll get an email after 3 failures
in a row.

![Settings](docs/settings-dark.png)

## Tracking several people's cases

Make one copy of the folder per person – e.g. `USCIS Watcher\Jane` and
`USCIS Watcher\Sam` – and set each one up separately in its own app
(**Open USCIS Watcher.bat** inside that folder). Each copy is completely independent:

- its own settings, myUSCIS login, Gmail, receipt numbers and case history
- its own address (`127.0.0.1:8787`, `:8788`, …) so several apps can be open at once
- its own Windows scheduled task (`USCIS watcher - <folder name> <id>`), so turning
  background checks on or off in one copy never affects another
- set **Settings → Name for this watcher** – the name appears in the app's header,
  the browser tab, and on every email subject, e.g. `[Sam] USCIS case changed: …`

Use a different Gmail account for each person if possible, so verification codes
can never get mixed up when two copies sign in at the same moment.

## What the codes mean

myUSCIS records each step of a case as a short event code (`IAF`, `FTA0`, …). The watcher
translates them using two sources, and always says which one a meaning comes from:

- **Official** – USCIS's own short names for 487 case actions, from the USCIS status code list
  published in the federal [NIEM](https://www.niem.gov/) data standard (screening domain).
  For example `IAF` = *Receipt letter emailed*, `FTA0` = *Database checks received*,
  `FNB` = *Fingerprints taken*, `IK` = *Request for additional evidence sent*, `LDA` = *Card produced*.
- **Community-reported** – codes people see that are in **no** official list, such as `IMAG`
  (reported with biometrics scheduling), `FTA1` (meaning disputed) and `H008` (usually seen with
  approvals, but not always). These are labelled *not official* everywhere.

No code is a decision – the case status and USCIS notices are the official record. The full
list lives in `uscis_codes.py`; corrections and additions are welcome.

| Common code | Meaning | Source |
|---|---|---|
| `IAF` | Case received – receipt emailed | official |
| `IMAG` | Biometrics appointment scheduled | community |
| `FNB` | Fingerprints taken | official |
| `FTA0` | Database (background) checks received – often 2–3× right after biometrics | official |
| `FTA1` | Further review – meaning unconfirmed | community |
| `FJ` | Interview scheduled | official |
| `IK` / `FBB` | Request for evidence sent / ordered | official |
| `HA` | Your response was received | official |
| `DA` / `IEE` | Approved – notice ordered / approval letter emailed | official |
| `H008` | Internal update usually seen with approval – unconfirmed | community |
| `LDA` / `LEA` | Card produced / card mailed | official |

## How it works

| File | What it does |
|---|---|
| `uscis_codes.py`, `uscis_report.py` | The code dictionary and the email report builder. |
| `uscis_watch.py` | The watcher. Signs in with a real (hidden) Chromium browser via Playwright, reads the verification code from Gmail over IMAP, calls the same case API the myUSCIS website uses, compares with the last saved copy, and emails changes over Gmail SMTP. |
| `app.py`, `app.html` | The control panel: a tiny web server on `127.0.0.1` (your PC only) plus the page. It edits `.env`, runs checks, and creates/removes the Windows scheduled task. |
| `Open USCIS Watcher.bat` | Starts the app (or just opens it if it's already running). |
| `.env` | Your settings and passwords – created by the app. **Never share or commit it.** |
| `data/` | Last status of each case, change history, saved sign-in, log, and screenshots from failed checks. Also private. |

**Privacy & security**

- Your passwords are stored in plain text in `.env` on your computer, like any
  saved settings file. Keep the folder private.
- The app only listens on `127.0.0.1` and requires a random key that is part of
  the link the launcher opens, so other websites in your browser can't read it.
- `.env` and `data/` are listed in `.gitignore`, so they won't be committed if
  you fork or clone this repository.

## Command line

The watcher works without the app too (any OS):

```bash
python uscis_watch.py --test-email   # send a test email with the latest saved status
python uscis_watch.py --once         # check once and exit
python uscis_watch.py                # keep running, check every CHECK_INTERVAL_MINUTES
```

Settings come from `.env` – copy `.env.example` to `.env` and fill it in.
On a Linux server, run the looping mode with `systemd`, `tmux` or similar.

## Troubleshooting

| Problem | What to do |
|---|---|
| A check fails at sign-in | Look at the newest picture in `data/debug/` to see the page it stopped on. Tick *Show the browser window during checks* in **Settings → Advanced** and click **Check now** to watch it. |
| "Timed out waiting for the USCIS verification email" | Make sure USCIS emails aren't going to **Spam** (the watcher reads the Inbox). In Gmail, create a filter for `uscis.dhs.gov` → *Never send it to Spam*. |
| Gmail login errors (`535`, `Username and Password not accepted`) | Create a new App password and paste it in **Settings**. App passwords stop working if 2-Step Verification is turned off. |
| The background switch shows an error | The message comes from Windows Task Scheduler. Make sure you're signed in to Windows as a normal user and try again. |
| Text too small/large | In `app.html`, change `--ui-zoom: 1.5;` near the top (1 = normal size). |

USCIS sometimes changes its sign-in pages. If sign-in breaks, the field
selectors near the top of the "USCIS" section in `uscis_watch.py` are the
place to adjust.

## License

[MIT](LICENSE)
