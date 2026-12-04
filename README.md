# Korean Air award seat tracker

Scans https://www.koreanair.com/booking/book-and-manage/award-seat-availability every hour
(Windows Task Scheduler task **"KAL Award Tracker"**) and alerts you when a watched
route / date / flight / cabin goes from closed to open.

## Watches
```
python tracker.py add ICN JFK 2027-05-01..2027-05-20 --cabin prestige first
python tracker.py add JFK ICN 2027-06-02,2027-06-05 --cabin prestige --flight KE082 KE086
python tracker.py list
python tracker.py toggle 2      # pause/resume
python tracker.py remove 2
python tracker.py check --dry-run   # scan now, print only
python tracker.py test-alert
```
Cabins: `economy` (X), `prestige` (O, business), `first` (A), `upgrade` (Z, Prestige seat upgrade).
One way per watch. For a round trip, add one watch for each direction.

## Alerts (config.json → alerts)
- `windows_toast`: on by default.
- `ntfy_topic`: set to a hard-to-guess name, install the ntfy app on your phone and subscribe to the same topic. You get phone push alerts.
- `email`: Gmail SMTP with an app password stored in the env var `KAL_TRACKER_SMTP_PASSWORD`.
- `notify_on_close`: also alert when a seat disappears.

## Notes
- Korean Air refreshes this page's data **once a day** (~01:30 KST). Hourly scans catch it within the hour.
  For real-time inventory, confirm in "Book with Miles" before transferring points.
- The site refuses headless browsers, so each scan opens a normal Edge window parked off-screen.
  The task only runs while you are logged in.
- Files: `tracker.log` (history), `state.json` (what's currently open), `report.html` (summary page).
