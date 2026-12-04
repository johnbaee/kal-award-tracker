"""
Korean Air award seat tracker.

Drives the public Award Seat Availability page in a real (visible) Edge window,
reads the JSON the page itself receives, and alerts when a watched
date / route / flight / cabin goes from closed -> open.

Usage:
  python tracker.py add ICN JFK 2027-02-01..2027-02-15 --cabin prestige first --flight KE081 KE085
  python tracker.py list
  python tracker.py remove 2
  python tracker.py check            # one scan now (this is what the scheduler runs)
  python tracker.py check --dry-run  # scan + print, no alerts, no state change
  python tracker.py test-alert       # fire a test notification on every channel
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import smtplib
import subprocess
import sys
import traceback
import urllib.request
from collections import defaultdict
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"
LOG = HERE / "tracker.log"
REPORT = HERE / "report.html"

URL = "https://www.koreanair.com/booking/book-and-manage/award-seat-availability"
API = "/api/hmp/bonusSeatView/bonusSeatView"

# bookingClass -> (cabin key, label). frontBookingClass is the matching fare class.
CABINS = {
    "X": ("economy", "Economy bonus"),
    "O": ("prestige", "Prestige (business) bonus"),
    "Z": ("upgrade", "Prestige seat upgrade"),
    "A": ("first", "First bonus"),
}
CABIN_KEYS = sorted({v[0] for v in CABINS.values()})

DEFAULT_CONFIG = {
    "watches": [],
    "alerts": {
        "windows_toast": True,
        "ntfy_topic": "",           # e.g. "kal-awards-<random>" -> install the ntfy app & subscribe
        "email": {
            "enabled": False,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "from": "",
            "to": "",
            "password_env": "KAL_TRACKER_SMTP_PASSWORD"  # Gmail app password goes in this env var
        },
        "notify_on_close": False    # also alert when a previously-open seat disappears
    },
    "browser": {
        "channel": "msedge",
        "offscreen": True,          # park the window off-screen so it doesn't pop up each hour
        "pause_between_searches_sec": 4
    }
}


# ---------------------------------------------------------------- utilities
def log(msg: str) -> None:
    line = f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(json.dumps(default))


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config() -> dict:
    cfg = load_json(CONFIG, DEFAULT_CONFIG)
    # fill in any keys added in newer versions
    for k, v in DEFAULT_CONFIG.items():
        if isinstance(v, dict):
            cfg.setdefault(k, {})
            for k2, v2 in v.items():
                cfg[k].setdefault(k2, v2)
        else:
            cfg.setdefault(k, v)
    return cfg


def parse_dates(spec: str) -> list[str]:
    """'2027-02-01..2027-02-15' or '2027-02-03,2027-02-07' -> ['20270201', ...]"""
    out: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if ".." in part:
            a, b = (dt.date.fromisoformat(x) for x in part.split(".."))
            if b < a:
                a, b = b, a
            d = a
            while d <= b:
                out.append(d.strftime("%Y%m%d"))
                d += dt.timedelta(days=1)
        elif part:
            out.append(dt.date.fromisoformat(part).strftime("%Y%m%d"))
    return sorted(set(out))


def fmt_date(yyyymmdd: str) -> str:
    d = dt.datetime.strptime(yyyymmdd, "%Y%m%d").date()
    return d.strftime("%a %b %d, %Y")


# ---------------------------------------------------------------- scraping
class KoreanAirSession:
    """One browser window reused for every search in a run."""

    MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    def __init__(self, browser_cfg: dict):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        args = ["--window-position=-32000,-32000"] if browser_cfg.get("offscreen", True) else []
        # Headless is refused by the site, so this runs a normal browser window
        # (on the GitHub runner that window lives on a virtual display via xvfb-run).
        channel = os.environ.get("KAL_BROWSER_CHANNEL", browser_cfg.get("channel", "msedge")) or None
        self._browser = self._pw.chromium.launch(channel=channel, headless=False, args=args)
        self.page = self._browser.new_page()
        self.pause_ms = int(browser_cfg.get("pause_between_searches_sec", 4) * 1000)
        self.as_of = ""

    def close(self):
        try:
            self._browser.close()
        finally:
            self._pw.stop()

    def _load_form(self):
        pg = self.page
        pg.goto(URL, wait_until="domcontentloaded", timeout=60000)
        pg.get_by_text("One way", exact=True).first.wait_for(timeout=45000)
        try:
            pg.get_by_text("Accept essential only").click(timeout=3000)
        except Exception:
            pass
        try:
            self.as_of = pg.get_by_text("Seat availability is as of").first.inner_text(timeout=3000).strip()
        except Exception:
            pass
        pg.get_by_text("One way", exact=True).first.click()

    def _pick_airport(self, button_text: str, code: str):
        pg = self.page
        pg.locator("button.ui-fromto__button", has_text=button_text).first.click()
        box = pg.get_by_placeholder("City, airport")
        box.wait_for(timeout=15000)
        box.click()
        box.press_sequentially(code, delay=100)
        opt = pg.locator("li[role=option]", has_text=code).first
        opt.wait_for(timeout=15000)
        opt.click()
        pg.wait_for_timeout(600)

    def _pick_month(self, year: int, month: int):
        pg = self.page
        pg.locator("kds-dateinput_1").first.click()
        group = pg.locator("div[role=group]", has=pg.locator(".ux-datepickers-chip__title", has_text=str(year)))
        btn = group.locator("button.ux-datepickers-chip__cell", has_text=self.MONTHS[month - 1]).first
        btn.wait_for(timeout=15000)
        if btn.is_disabled():
            raise RuntimeError(f"{year}-{month:02d} is not searchable (outside the ~360-day window)")
        btn.click()
        pg.get_by_role("button", name="Select", exact=True).last.click()
        pg.wait_for_timeout(500)

    def search_month(self, origin: str, dest: str, year: int, month: int) -> dict:
        self._load_form()
        self._pick_airport("Departing from", origin)
        self._pick_airport("Arriving at", dest)
        self._pick_month(year, month)
        with self.page.expect_response(lambda r: API in r.url and r.request.method == "POST",
                                       timeout=45000) as resp_info:
            self.page.locator("kds-button[data-click-name=Search]").first.click()
        resp = resp_info.value
        if resp.status != 200:
            raise RuntimeError(f"search returned HTTP {resp.status}")
        data = resp.json()
        self.page.wait_for_timeout(self.pause_ms)
        return data


# ---------------------------------------------------------------- core logic
def matching_open_seats(watch: dict, data: dict) -> dict[str, dict]:
    """Return {key: info} for every open seat that satisfies the watch."""
    wanted_dates = set(watch["dates"])
    wanted_cabins = set(watch.get("cabins") or CABIN_KEYS)
    wanted_flights = {f.upper().replace(" ", "") for f in (watch.get("flights") or [])}
    hits = {}
    for day in data.get("flightList") or []:
        date = day.get("departureDate")
        if date not in wanted_dates:
            continue
        for f in day.get("flightDetailList") or []:
            cabin_key, cabin_label = CABINS.get(f.get("bookingClass"), ("other", f.get("bookingClass")))
            if cabin_key not in wanted_cabins:
                continue
            if wanted_flights and f.get("flightNumber", "").upper() not in wanted_flights:
                continue
            if not f.get("availableSeat"):
                continue
            key = f"{watch['from']}-{watch['to']}|{date}|{f.get('flightNumber')}|{cabin_key}"
            hits[key] = {
                "route": f"{watch['from']}→{watch['to']}",
                "date": date,
                "flight": f.get("flightNumber"),
                "time": f.get("departureTime"),
                "cabin": cabin_label,
            }
    return hits


def run_check(dry_run: bool = False) -> int:
    cfg = load_config()
    watches = [w for w in cfg["watches"] if w.get("active", True)]
    if not watches:
        log("No active watches. Add one with: python tracker.py add ICN JFK 2027-02-01..2027-02-10")
        return 0

    # Each (origin, dest, year, month) is fetched once and shared by all watches that need it.
    needed: dict[tuple, list[dict]] = defaultdict(list)
    today = dt.date.today().strftime("%Y%m%d")
    for w in watches:
        future = [d for d in w["dates"] if d >= today]
        for ym in sorted({d[:6] for d in future}):
            needed[(w["from"], w["to"], int(ym[:4]), int(ym[4:]))].append(w)

    state = load_json(STATE, {"open": {}, "last_run": None, "errors": []})
    prev_open: dict = state.get("open", {})
    now_open: dict = {}
    checked_routes: set[str] = set()
    errors: list[str] = []
    results_by_query: dict[str, dict] = {}

    sess = KoreanAirSession(cfg["browser"])
    try:
        for (o, d, y, m), ws in needed.items():
            label = f"{o}-{d} {y}-{m:02d}"
            try:
                data = sess.search_month(o, d, y, m)
                n_days = len(data.get("flightList") or [])
                log(f"Searched {label}: {n_days} days returned")
                results_by_query[label] = data
                checked_routes.add(f"{o}-{d}|{y}{m:02d}")
                for w in ws:
                    now_open.update(matching_open_seats(w, data))
            except Exception as e:
                errors.append(f"{label}: {e}")
                log(f"ERROR {label}: {e}")
    finally:
        sess.close()

    # Only compare keys from queries that actually succeeded, so a failed search
    # doesn't look like every seat closed and then "re-opened" next hour.
    def covered(key: str) -> bool:
        route, date, *_ = key.split("|")
        return f"{route}|{date[:6]}" in checked_routes

    newly_open = {k: v for k, v in now_open.items() if k not in prev_open}
    newly_closed = {k: v for k, v in prev_open.items() if covered(k) and k not in now_open}

    log(f"Open matches: {len(now_open)} | newly open: {len(newly_open)} | newly closed: {len(newly_closed)}"
        + (f" | errors: {len(errors)}" if errors else ""))
    for v in newly_open.values():
        log(f"  OPEN  {v['route']} {fmt_date(v['date'])} {v['flight']} {v['time']} {v['cabin']}")

    if not dry_run:
        if newly_open:
            send_alerts(cfg["alerts"], "Korean Air award seats OPEN", describe(newly_open), sess.as_of)
        if newly_closed and cfg["alerts"].get("notify_on_close"):
            send_alerts(cfg["alerts"], "Korean Air award seats gone", describe(newly_closed), sess.as_of)
        if errors and len(errors) == len(needed):
            # Every search failed: tell the user once per day so a silently broken tracker gets noticed.
            last = state.get("last_failure_alert", "")
            if last[:10] != dt.date.today().isoformat():
                send_alerts(cfg["alerts"], "KAL tracker: all searches failing", "\n".join(errors[:5]), "")
                state["last_failure_alert"] = dt.datetime.now().isoformat()

        kept = {k: v for k, v in prev_open.items() if not covered(k)}  # untouched by this run
        kept.update(now_open)
        state["open"] = kept
        state["last_run"] = dt.datetime.now().isoformat(timespec="seconds")
        state["site_as_of"] = sess.as_of
        state["errors"] = errors
        save_json(STATE, state)
        write_report(cfg, state)
    return 1 if errors and len(errors) == len(needed) else 0


def describe(seats: dict) -> str:
    rows = sorted(seats.values(), key=lambda v: (v["date"], v["route"], v["time"] or ""))
    return "\n".join(f"{v['route']} {fmt_date(v['date'])} {v['flight']} {v['time']} — {v['cabin']}" for v in rows)


# ---------------------------------------------------------------- alerts
def send_alerts(acfg: dict, title: str, body: str, as_of: str) -> None:
    full = body + (f"\n\n({as_of})" if as_of else "") + "\nBook: https://www.koreanair.com/booking/search?bookingType=A"
    if acfg.get("windows_toast", True) and sys.platform == "win32":
        try:
            toast(title, body[:250])
        except Exception as e:
            log(f"toast failed: {e}")
    topic = (os.environ.get("KAL_NTFY_TOPIC") or acfg.get("ntfy_topic") or "").strip()
    if topic:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{topic}", data=full.encode("utf-8"),
                headers={"Title": title, "Priority": "high", "Tags": "airplane",
                         "Click": "https://www.koreanair.com/booking/search?bookingType=A"})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            log(f"ntfy failed: {e}")
    em = acfg.get("email") or {}
    if em.get("enabled") or os.environ.get("KAL_EMAIL_TO"):
        em = dict(em, to=os.environ.get("KAL_EMAIL_TO") or em.get("to"),
                  **({"from": os.environ["KAL_EMAIL_FROM"]} if os.environ.get("KAL_EMAIL_FROM") else {}))
        try:
            pw = os.environ.get(em.get("password_env", "KAL_TRACKER_SMTP_PASSWORD"), "")
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = title, em["from"], em["to"]
            msg.set_content(full)
            with smtplib.SMTP(em["smtp_host"], int(em["smtp_port"]), timeout=30) as s:
                s.starttls()
                s.login(em["from"], pw)
                s.send_message(msg)
        except Exception as e:
            log(f"email failed: {e}")


def toast(title: str, body: str) -> None:
    ps = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast scenario="reminder"><visual><binding template="ToastGeneric"><text/><text/></binding></visual><actions><action content="Dismiss" arguments="dismiss" activationType="system"/></actions></toast>')
$t = $x.GetElementsByTagName('text')
$t.Item(0).AppendChild($x.CreateTextNode($env:KAL_T)) > $null
$t.Item(1).AppendChild($x.CreateTextNode($env:KAL_B)) > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""
    env = dict(os.environ, KAL_T=title, KAL_B=body)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                   env=env, check=True, capture_output=True, timeout=30,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# ---------------------------------------------------------------- report
def write_report(cfg: dict, state: dict) -> None:
    import html
    rows = sorted(state.get("open", {}).values(), key=lambda v: (v["date"], v["route"], v["time"] or ""))
    w_rows = "".join(
        f"<tr><td>{i}</td><td>{html.escape(w.get('name',''))}</td><td>{w['from']}→{w['to']}</td>"
        f"<td>{html.escape(w.get('dates_spec',''))}</td><td>{', '.join(w.get('cabins') or ['any'])}</td>"
        f"<td>{', '.join(w.get('flights') or ['any'])}</td></tr>"
        for i, w in enumerate(cfg["watches"], 1))
    s_rows = "".join(
        f"<tr><td>{html.escape(v['route'])}</td><td>{fmt_date(v['date'])}</td><td>{v['flight']}</td>"
        f"<td>{v['time']}</td><td>{html.escape(v['cabin'])}</td></tr>" for v in rows) \
        or "<tr><td colspan=5 class=muted>Nothing open for your watches right now.</td></tr>"
    errs = "".join(f"<li>{html.escape(e)}</li>" for e in state.get("errors", []))
    REPORT.write_text(f"""<!doctype html><meta charset=utf-8><title>KAL award tracker</title>
<style>body{{font:14px/1.45 system-ui,sans-serif;max-width:900px;margin:32px auto;padding:0 16px;color:#1a1a1a}}
table{{border-collapse:collapse;width:100%;margin:8px 0 24px}}td,th{{border-bottom:1px solid #ddd;padding:6px 8px;text-align:left}}
th{{font-weight:600;color:#555}}.muted{{color:#777}}h1{{font-size:20px}}h2{{font-size:16px;margin-top:28px}}</style>
<h1>Korean Air award tracker</h1>
<p class=muted>Last scan {state.get('last_run')} · {html.escape(state.get('site_as_of',''))}</p>
<h2>Open seats matching your watches</h2>
<table><tr><th>Route</th><th>Date</th><th>Flight</th><th>Dep</th><th>Cabin</th></tr>{s_rows}</table>
<h2>Watches</h2>
<table><tr><th>#</th><th>Name</th><th>Route</th><th>Dates</th><th>Cabins</th><th>Flights</th></tr>{w_rows}</table>
{f'<h2>Errors last run</h2><ul>{errs}</ul>' if errs else ''}
""", encoding="utf-8")


# ---------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(description="Korean Air award seat tracker")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="add a watch")
    a.add_argument("origin")
    a.add_argument("dest")
    a.add_argument("dates", help="YYYY-MM-DD, a range YYYY-MM-DD..YYYY-MM-DD, or a comma list of either")
    a.add_argument("--cabin", nargs="+", choices=CABIN_KEYS,
                   help="cabins to watch (default: all). economy, prestige, first, upgrade")
    a.add_argument("--flight", nargs="+", help="only these flight numbers, e.g. KE081 KE085")
    a.add_argument("--name", default="")

    sub.add_parser("list", help="list watches")
    r = sub.add_parser("remove", help="remove a watch by number")
    r.add_argument("index", type=int)
    t = sub.add_parser("toggle", help="pause/resume a watch by number")
    t.add_argument("index", type=int)
    c = sub.add_parser("check", help="scan now")
    c.add_argument("--dry-run", action="store_true")
    sub.add_parser("test-alert", help="send a test alert")

    args = ap.parse_args()
    cfg = load_config()

    if args.cmd == "add":
        dates = parse_dates(args.dates)
        w = {
            "name": args.name or f"{args.origin.upper()}-{args.dest.upper()} {args.dates}",
            "from": args.origin.upper(), "to": args.dest.upper(),
            "dates_spec": args.dates, "dates": dates,
            "cabins": args.cabin or [], "flights": [f.upper() for f in (args.flight or [])],
            "active": True,
        }
        cfg["watches"].append(w)
        save_json(CONFIG, cfg)
        print(f"Added watch #{len(cfg['watches'])}: {w['name']} ({len(dates)} dates)")
    elif args.cmd == "list":
        if not cfg["watches"]:
            print("No watches yet.")
        for i, w in enumerate(cfg["watches"], 1):
            flag = "" if w.get("active", True) else "  [paused]"
            print(f"{i}. {w['from']}->{w['to']}  {w['dates_spec']}  cabins={','.join(w['cabins']) or 'any'}"
                  f"  flights={','.join(w['flights']) or 'any'}{flag}")
    elif args.cmd == "remove":
        w = cfg["watches"].pop(args.index - 1)
        save_json(CONFIG, cfg)
        print(f"Removed: {w['name']}")
    elif args.cmd == "toggle":
        w = cfg["watches"][args.index - 1]
        w["active"] = not w.get("active", True)
        save_json(CONFIG, cfg)
        print(f"{w['name']}: {'active' if w['active'] else 'paused'}")
    elif args.cmd == "check":
        try:
            return run_check(dry_run=args.dry_run)
        except Exception:
            log("FATAL " + traceback.format_exc())
            return 2
    elif args.cmd == "test-alert":
        send_alerts(cfg["alerts"], "KAL tracker test", "ICN→JFK Mon Feb 08, 2027 KE081 10:00 — Prestige (business) bonus", "")
        print("Sent.")
    return 0


if __name__ == "__main__":
    if not CONFIG.exists():
        save_json(CONFIG, DEFAULT_CONFIG)
    sys.exit(main())
