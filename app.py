"""
Local web app for the Korean Air award tracker.

  python app.py            -> starts http://127.0.0.1:8742 and opens it in your browser
  pythonw app.py           -> same, without a console window (used by the desktop shortcut)

Only listens on 127.0.0.1, so nothing outside this PC can reach it.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tracker as T

PORT = 8742
HERE = Path(__file__).resolve().parent
PAGE = HERE / "app.html"
AIRPORT = re.compile(r"^[A-Z]{3}$")

scan = {"running": False, "started": None, "finished": None, "output": "", "code": None}
lock = threading.Lock()


def state_payload() -> dict:
    cfg = T.load_config()
    st = T.load_json(T.STATE, {"open": {}})
    open_seats = st.get("open", {})
    watches = []
    for i, w in enumerate(cfg["watches"]):
        wanted = set(w.get("cabins") or T.CABIN_KEYS)
        flights = set(w.get("flights") or [])
        dates = set(w["dates"])
        hits = []
        for key, v in open_seats.items():
            route, date, flight, cabin = key.split("|")
            if route == f"{w['from']}-{w['to']}" and date in dates and cabin in wanted \
                    and (not flights or flight in flights):
                hits.append(v | {"date_label": T.fmt_date(date)})
        hits.sort(key=lambda v: (v["date"], v["time"] or ""))
        watches.append(w | {"index": i, "open": hits,
                            "first": T.fmt_date(w["dates"][0]) if w["dates"] else "",
                            "last": T.fmt_date(w["dates"][-1]) if w["dates"] else ""})
    log_tail = T.LOG.read_text(encoding="utf-8").splitlines()[-40:] if T.LOG.exists() else []
    return {
        "watches": watches,
        "alerts": cfg["alerts"],
        "cabins": {k: lbl for k, lbl in [(v[0], v[1]) for v in T.CABINS.values()]},
        "last_run": st.get("last_run"),
        "site_as_of": st.get("site_as_of", ""),
        "errors": st.get("errors", []),
        "scan": scan,
        "log": log_tail,
        "schedule": schedule_info(),
    }


def schedule_info() -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-ScheduledTaskInfo -TaskName 'KAL Award Tracker').NextRunTime.ToString('ddd MMM d, h:mm tt')"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip()
    except Exception:
        return ""


def validate_watch(body: dict) -> dict:
    o, d = body.get("from", "").strip().upper(), body.get("to", "").strip().upper()
    if not AIRPORT.match(o) or not AIRPORT.match(d):
        raise ValueError("Airports must be 3-letter codes, e.g. ICN, IAD.")
    if o == d:
        raise ValueError("Origin and destination must differ.")
    spec = body.get("dates_spec", "").strip()
    try:
        dates = T.parse_dates(spec)
    except Exception:
        raise ValueError("Dates must look like 2027-02-01..2027-02-15 or 2027-02-03,2027-02-07.")
    if not dates:
        raise ValueError("Pick at least one date.")
    if len(dates) > 370:
        raise ValueError("That date range is too long (max about a year).")
    cabins = [c for c in body.get("cabins", []) if c in T.CABIN_KEYS]
    flights = [f.strip().upper().replace(" ", "") for f in re.split(r"[,\s]+", body.get("flights", "")) if f.strip()]
    for f in flights:
        if not re.match(r"^[A-Z0-9]{2}\d{1,4}$", f):
            raise ValueError(f"'{f}' doesn't look like a flight number (e.g. KE093).")
    name = body.get("name", "").strip() or f"{o}-{d} {spec}"
    return {"name": name[:80], "from": o, "to": d, "dates_spec": spec, "dates": dates,
            "cabins": cabins, "flights": flights, "active": bool(body.get("active", True))}


def run_scan():
    with lock:
        if scan["running"]:
            return
        scan.update(running=True, started=dt.datetime.now().isoformat(timespec="seconds"),
                    finished=None, output="", code=None)
    try:
        exe = Path(sys.executable)
        py = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe
        p = subprocess.run([str(py), str(HERE / "tracker.py"), "check"], cwd=HERE,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=1200, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        scan.update(output=(p.stdout + p.stderr)[-4000:], code=p.returncode)
    except Exception as e:
        scan.update(output=str(e), code=-1)
    finally:
        scan.update(running=False, finished=dt.datetime.now().isoformat(timespec="seconds"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _same_origin(self) -> bool:
        # Block other websites from posting to this local server.
        origin = self.headers.get("Origin")
        return origin in (None, f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/state":
            return self._send(200, state_payload())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._same_origin():
            return self._send(403, {"error": "forbidden"})
        try:
            body = self._body()
            cfg = T.load_config()
            m = re.match(r"^/api/watches/(\d+)(/toggle)?$", self.path)
            if self.path == "/api/watches":
                cfg["watches"].append(validate_watch(body))
            elif m and m.group(2):
                w = cfg["watches"][int(m.group(1))]
                w["active"] = not w.get("active", True)
            elif m:
                old = cfg["watches"][int(m.group(1))]
                cfg["watches"][int(m.group(1))] = validate_watch(body | {"active": old.get("active", True)})
            elif self.path == "/api/settings":
                a = cfg["alerts"]
                topic = body.get("ntfy_topic", a.get("ntfy_topic", "")).strip()
                if topic and not re.match(r"^[A-Za-z0-9_-]{1,64}$", topic):
                    raise ValueError("ntfy topic may only use letters, digits, - and _.")
                a["ntfy_topic"] = topic
                a["windows_toast"] = bool(body.get("windows_toast", a.get("windows_toast", True)))
                a["notify_on_close"] = bool(body.get("notify_on_close", a.get("notify_on_close", False)))
            elif self.path == "/api/scan":
                threading.Thread(target=run_scan, daemon=True).start()
                return self._send(202, {"ok": True})
            elif self.path == "/api/test-alert":
                T.send_alerts(cfg["alerts"], "KAL tracker test",
                              "This is a test alert from your Korean Air award tracker.", "")
                return self._send(200, {"ok": True})
            else:
                return self._send(404, {"error": "not found"})
            T.save_json(T.CONFIG, cfg)
            self._send(200, state_payload())
        except (ValueError, IndexError) as e:
            self._send(400, {"error": str(e)})

    def do_DELETE(self):
        if not self._same_origin():
            return self._send(403, {"error": "forbidden"})
        m = re.match(r"^/api/watches/(\d+)$", self.path)
        if not m:
            return self._send(404, {"error": "not found"})
        cfg = T.load_config()
        try:
            cfg["watches"].pop(int(m.group(1)))
        except IndexError:
            return self._send(400, {"error": "no such watch"})
        T.save_json(T.CONFIG, cfg)
        self._send(200, state_payload())


def is_our_app(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(url + "api/state", timeout=3) as r:
            return "watches" in json.loads(r.read())
    except Exception:
        return False


def main():
    url = f"http://127.0.0.1:{PORT}/"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        if is_our_app(url):
            # Already running (e.g. shortcut clicked twice): just open the page.
            webbrowser.open(url)
            return
        raise SystemExit(f"Port {PORT} is used by another program. Change PORT in app.py.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print(f"KAL award tracker app: {url}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
