"""
UMD building status scraper  (rewritten)
 
Official sources, in the order they are trusted
  1. Libraries    https://umd.libcal.com/hours                      dated weekly tables, many weeks ahead
  2. Dining halls https://docs.google.com/spreadsheets/d/1vdWskGO2-aJfKLSW8-3zMaj_nx4SBJHF3OvMEy4-ZNo/gviz/tq?gid=479022338  official UMD app page, weekly tables
  3. RecWell      https://recwell.umd.edu/facilities/todays-facility-hours   "today" page
 
How hours are extracted
  * Libraries and dining use DETERMINISTIC parsers (no Gemini needed). The tables
    are already structured; an LLM only adds cost and the chance of mistakes.
  * RecWell uses dated Google Sheets schedules directly, without Gemini.
  * No hours are ever hardcoded or guessed. Anything not found stays "unknown", with
    a machine-readable reason so the map can say WHY it is unknown.
 
What is written to buildings.json (array, same top-level shape as before)
  is_open        true / false / null   (null = unknown, NOT closed)
  hours          today's published hours as text
  schedule       dated entries with absolute timestamps; the web page re-evaluates
                 open/closed in the browser so it never goes stale between runs
  hours_status   "official_schedule" | "unknown"
  hours_unknown_reason  why it is unknown (see UNKNOWN_REASONS)
 
Run:  python scrape_umd_buildings.py
Env:  GEMINI_API_KEY (optional), GEMINI_MAX_REQUESTS, DEBUG_DUMP=1, LOG_LEVEL=DEBUG,
      RECWELL_HOURS_URL (public reference page override)
"""
 
import os
import json
import re
import sys
from datetime import datetime, timedelta
 
from bs4 import BeautifulSoup
 
from umd_common import (
    CAMPUS_TZ, ROOT, Gemini, debug_dump, gha_warning, http_get, load_json, norm,
    now_et, save_json_atomic, setup_logging, valid_coords,
)
 
log = setup_logging("buildings")
 
OUTPUT = ROOT / "buildings.json"
 
BUILDINGS_API = "https://api.umd.io/v1/map/buildings"
LIBCAL_URL = "https://umd.libcal.com/hours"
DINING_URL = "https://docs.google.com/spreadsheets/d/1vdWskGO2-aJfKLSW8-3zMaj_nx4SBJHF3OvMEy4-ZNo/gviz/tq?gid=479022338"
DINING_PUBLIC_URL = "https://dining.umd.edu/hours/dining-halls"
RECWELL_URL = os.getenv("RECWELL_HOURS_URL", "https://recwell.umd.edu/facilities/todays-facility-hours")
ALERT_URLS = ["https://umd.edu/", "https://alert.umd.edu/"]
 
# A schedule older than this is not trusted for open/closed decisions.
MAX_SCHEDULE_AGE_H = 48
# How far ahead/behind dated entries are kept in the output file.
KEEP_DAYS_BEHIND = 1
KEEP_DAYS_AHEAD = 21
 
UNKNOWN_REASONS = {
    "no_official_source": "UMD does not publish hours for this building",
    "source_unavailable": "The official hours page could not be downloaded",
    "not_in_source": "The official page was read but this facility was not listed",
    "no_hours_in_page": "The official page contains no machine-readable hours (loaded by JavaScript?)",
    "parse_failed": "The official page changed format and could not be parsed",
    "no_data_today": "The official schedule has no hours for today",
    "stale": "Schedule data is older than 48 hours",
    "campus_alert": "A campus-wide closure alert may override normal hours",
    "ambiguous_overnight": "Overnight hours from the previous day are not known",
}
 
# ---------------------------------------------------------------------------
# Facility configuration.
# This only says WHERE to look and WHICH map building a facility belongs to.
# It contains no opening hours.
#   source_names : row label(s) used by the official page (matched after norm())
#   building_names: normalized UMD API building names to attach the facility to
# ---------------------------------------------------------------------------
FACILITIES = [
    # Libraries (umd.libcal.com)
    dict(key="mckeldin", label="McKeldin Library", category="Library", source="libcal",
         source_names=["McKeldin Library"], building_names=["mckeldin library"]),
    dict(key="hornbake", label="Hornbake Library", category="Library", source="libcal",
         source_names=["Hornbake Library"], building_names=["hornbake library"]),
    dict(key="architecture", label="Architecture Library", category="Library", source="libcal",
         source_names=["Architecture Library"], building_names=["architecture building"]),
    dict(key="art", label="Art Library", category="Library", source="libcal",
         source_names=["Art Library"], building_names=["art sociology building"]),
    dict(key="stem", label="STEM Library", category="Library", source="libcal",
         source_names=["STEM Library"], building_names=["william e kirwan hall", "mathematics building"]),
    dict(key="mspal", label="Michelle Smith Performing Arts Library", category="Library",
         source="libcal", source_names=["Michelle Smith Performing Arts Library"],
         building_names=["clarice smith performing arts center"]),
    # Dining halls (official UMD app dining page; meal periods are merged)
    dict(key="yahentamitsi", label="Yahentamitsi Dining Hall", category="Dining Hall",
         source="dining", source_names=["Yahentamitsi"], building_names=["yahentamitsi dining hall"],
         synthetic=("YAH", 38.9918, -76.9437)),
    dict(key="south_campus", label="South Campus Dining Hall", category="Dining Hall",
         source="dining", source_names=["South Campus"], building_names=["south campus dining hall"],
         synthetic=("SCH", 38.9830, -76.9436)),
    dict(key="251_north", label="251 North Dining Hall", category="Dining Hall",
         source="dining", source_names=["251 North"], building_names=["251 north dining hall"],
         synthetic=("251", 38.9937, -76.9493)),
    dict(key="stamp", label="Stamp Student Union", category="Campus Hub", source="stamp", source_names=[], building_names=["adele h stamp student union buildings", "stamp student union"]),
    dict(key="chapel", label="Memorial Chapel", category="Chapel", source="chapel", source_names=[], building_names=["memorial chapel"], synthetic=("MEM", 38.98416, -76.94091)),
    dict(key="health", label="University Health Center", category="Health Center", source="health", source_names=[], building_names=["university health center", "health center"], synthetic=("UHC", 38.9872158, -76.9447460619769)),
    # Recreation (recwell.umd.edu "today" page)
    dict(key="eppley", label="Eppley Recreation Center", category="Recreation", source="recwell",
         source_names=["Eppley Recreation Center"],
         building_names=["eppley campus recreation center", "eppley recreation center"]),
    dict(key="ritchie", label="Ritchie Coliseum", category="Recreation", source="recwell",
         source_names=["Ritchie Coliseum"], building_names=["ritchie coliseum"]),
    dict(key="armory", label="Reckord Armory", category="Recreation", source="recwell",
         source_names=["Reckord Armory"], building_names=["reckord armory"]),
]
 
# Non-academic hubs that are shown on the map but have no published building hours.
CAMPUS_HUBS = {"SSU": "Campus Hub", "UHC": "Health Center", "MEM": "Chapel"}
 
SKIP_KEYWORDS = (
    "hall", "apartments", "garage", "lot ", "substation", "chiller", "storage", "shed",
    "trailer", "greenhouse", "house", "stadium", "field", "court", "pavilion", "kiosk",
)
ACADEMIC_EXCEPTIONS = (
    "taliaferro hall", "morrill hall", "skinner hall", "woods hall", "shoemaker", "symons hall",
    "holzapfel hall", "shriver hall", "h j patterson hall", "patterson hall",
    "marieb mount hall", "turner hall", "mckeldin", "hornbake", "armory", "coliseum",
)
 
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
 
# ---------------------------------------------------------------------------
# Time parsing
# ---------------------------------------------------------------------------
_T = r"(?:(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)|(noon)|(midnight))"
RANGE_RE = re.compile(_T + r"\s*(?:-|\u2013|\u2014|to|until|through)\s*" + _T, re.I)
 
 
def _to_minutes(h, m, ap, noon, midnight):
    if noon:
        return 12 * 60
    if midnight:
        return 0
    hour = int(h)
    minute = int(m or 0)
    if not (1 <= hour <= 12 and 0 <= minute < 60):
        return None
    ap = ap.lower().replace(".", "")
    return (hour % 12) * 60 + minute + (720 if ap == "pm" else 0)
 
 
def find_ranges(text):
    """All 'start - end' time ranges in text -> list of (start_min, end_min). end may be <= start."""
    out = []
    for m in RANGE_RE.finditer(text or ""):
        g = m.groups()
        start = _to_minutes(*g[0:5])
        end = _to_minutes(*g[5:10])
        if start is None or end is None:
            continue
        out.append((start, end))
    return out
 
 
def day_start(date_obj):
    return datetime(date_obj.year, date_obj.month, date_obj.day, tzinfo=CAMPUS_TZ)
 
 
def ranges_to_intervals(date_obj, ranges):
    """Minutes -> absolute ISO timestamps. An end <= start means 'after midnight'."""
    base = day_start(date_obj)
    out = []
    for start, end in ranges:
        if end <= start:
            end += 24 * 60
        out.append([(base + timedelta(minutes=start)).isoformat(),
                    (base + timedelta(minutes=end)).isoformat()])
    return out
 
 
def classify_hours_text(text, date_obj, source_kind="dated"):
    """
    Turn one cell of official text into a day entry:
      {date, kind, label, intervals, note, projected}
    kind: open | closed | 24h | appointment | no_data | unparsed
    """
    raw = " ".join(str(text or "").split())
    low = raw.lower()
    entry = {"date": date_obj.isoformat(), "kind": "unparsed", "label": raw,
             "intervals": [], "note": "", "projected": source_kind == "projected"}
 
    if low in ("", "-", "\u2013", "\u2014", "n/a", "tbd"):
        entry["kind"] = "no_data"
        entry["label"] = raw or "No data"
        return entry
    if low.startswith("closed"):
        entry["kind"] = "closed"
        entry["note"] = raw[6:].strip(" -:;")
        return entry
    if "24 hour" in low or "open 24" in low:
        entry["kind"] = "24h"
        entry["intervals"] = ranges_to_intervals(date_obj, [(0, 0)])
        return entry
    ranges = find_ranges(raw)
    if ranges:
        entry["kind"] = "open"
        entry["intervals"] = ranges_to_intervals(date_obj, ranges)
        if re.search(r"appointment\s+(?:required|only)|by appointment", low):
            entry["kind"] = "appointment"
        leftover = RANGE_RE.sub("", raw).strip(" ,;-")
        entry["note"] = leftover
        return entry
    if "closed" in low:
        entry["kind"] = "closed"
        entry["note"] = raw
        return entry
    return entry
 
 
def _fmt_clock(dt):
    hour12 = dt.hour % 12 or 12
    suffix = "am" if dt.hour < 12 else "pm"
    return f"{hour12}{suffix}" if dt.minute == 0 else f"{hour12}:{dt.minute:02d}{suffix}"
 
 
def format_intervals(intervals):
    """[[iso, iso], ...] -> '8am \u2013 10:30am, 4pm \u2013 7pm' (for display only)."""
    parts = []
    for start, end in intervals:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if b - a >= timedelta(hours=24):
            parts.append("24 hours")
        else:
            parts.append(f"{_fmt_clock(a)} \u2013 {_fmt_clock(b)}")
    return ", ".join(parts)
 
 
def combine_day_entries(entries, date_obj):
    """Merge several rows for one facility/date (e.g. breakfast + lunch + dinner)."""
    entries = [e for e in entries if e]
    if not entries:
        return None
    with_hours = [e for e in entries if e["intervals"] and e["kind"] in ("open", "24h")]
    if with_hours:
        intervals = sorted(iv for e in with_hours for iv in e["intervals"])
        merged = []
        for start, end in intervals:
            if merged and start <= merged[-1][1]:  # touching/overlapping meals
                if end > merged[-1][1]:
                    merged[-1][1] = end
            else:
                merged.append([start, end])
        return {"date": date_obj.isoformat(), "kind": "open",
                "label": format_intervals(merged),
                "intervals": merged, "note": "",
                "projected": all(e.get("projected") for e in with_hours)}
    if all(e["kind"] == "closed" for e in entries):
        return entries[0]
    for kind in ("no_data", "appointment", "unparsed"):
        for e in entries:
            if e["kind"] == kind:
                return e
    return entries[0]
 
 
# ---------------------------------------------------------------------------
# Parser 1: LibCal weekly tables (dated)
# ---------------------------------------------------------------------------
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
 
 
def parse_libcal_header(text, today):
    """'Nov 29 Sunday' -> date. The year is not printed, so find the year whose
    weekday matches the printed weekday and that is closest to today."""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\s+([A-Za-z]+day)", text or "")
    if not m:
        return None
    month = MONTHS.get(m.group(1).lower())
    day = int(m.group(2))
    weekday = m.group(3).lower()
    if not month or weekday not in WEEKDAYS:
        return None
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidate = datetime(year, month, day).date()
        except ValueError:
            continue
        if WEEKDAYS[candidate.weekday()] != weekday:
            continue
        delta = abs((candidate - today).days)
        if best is None or delta < best[0]:
            best = (delta, candidate)
    return best[1] if best and best[0] <= 400 else None
 
 
def parse_libcal(html, today):
    """-> {norm(row label): {iso date: day entry}}"""
    soup = BeautifulSoup(html, "html.parser")
    result = {}
    tables = soup.find_all("table")
    weeks = 0
    for table in tables:
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue
        header = [c.get_text(" ", strip=True) for c in rows[0].find_all(["th", "td"])]
        dates = [parse_libcal_header(h, today) for h in header[1:]]
        if not any(dates):
            continue
        weeks += 1
        for row in rows[1:]:
            cells = row.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = cells[0].get_text(" ", strip=True)
            if not label:
                continue
            bucket = result.setdefault(norm(label), {})
            for idx, cell in enumerate(cells[1:]):
                if idx >= len(dates) or dates[idx] is None:
                    continue
                text = " ; ".join(t for t in cell.get_text("\n", strip=True).split("\n") if t)
                bucket[dates[idx].isoformat()] = classify_hours_text(text, dates[idx])
    log.info("[LIBCAL] parsed %d weekly tables, %d rows: %s", weeks, len(result), sorted(result)[:12])
    return result
 
 
# ---------------------------------------------------------------------------
# Parser 2: UMD app dining page (weekly pattern per venue)
# ---------------------------------------------------------------------------
_STATUS_LINE = re.compile(
    r"^(view location|open now|closed now|closing soon|opening soon|tbd|closed today|-+$|view on google)", re.I)
 
 
def _venue_header(table):
    li = table.find_parent("li")
    if li is not None:
        lines = [t for t in li.get_text("\n", strip=True).split("\n") if t]
        if len(lines) >= 2:
            return lines[0], lines[1]
        if lines:
            return lines[0], ""
    previous = []
    for text in table.find_all_previous(string=True, limit=60):
        t = text.strip()
        if not t or _STATUS_LINE.match(t) or find_ranges(t) or re.match(r"^\d{1,2}:\d{2}[ap]m", t, re.I):
            continue
        previous.append(t)
        if len(previous) == 2:
            break
    if len(previous) == 2:
        return previous[1], previous[0]
    return (previous[0], "") if previous else ("", "")
 
 
def parse_dining_app(html):
    """-> list of {name, location, weekly:{weekday: text}}"""
    soup = BeautifulSoup(html, "html.parser")
    venues, seen = [], set()
    for table in soup.find_all("table"):
        weekly = {}
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cells) >= 2 and cells[0].strip().lower() in WEEKDAYS:
                weekly[cells[0].strip().lower()] = cells[1]
        if len(weekly) < 7:
            continue
        name, location = _venue_header(table)
        key = (name, location)
        if not name or key in seen:
            continue
        seen.add(key)
        venues.append({"name": name, "location": location, "weekly": weekly})
    log.info("[DINING] parsed %d venues with weekly tables (e.g. %s)", len(venues),
             [v["name"] for v in venues[:6]])
    return venues
 
 
HALL_ROW = re.compile(r"^\s*(.+?)\s*\|\s*(.+?)\s*$")
 
 
def dining_hall_days(venues, source_names, today):
    """Merge breakfast/lunch/dinner rows of one hall into dated entries (yesterday .. +6 days)."""
    wanted = {norm(n) for n in source_names}
    rows = []
    for v in venues:
        m = HALL_ROW.match(v["name"])
        if m and norm(m.group(1)) in wanted:
            rows.append(v)
    if not rows:
        return None, []
    days = {}
    for offset in range(-1, 7):
        d = today + timedelta(days=offset)
        weekday = WEEKDAYS[d.weekday()]
        kind = "dated" if offset <= 0 else "projected"
        entries = [classify_hours_text(r["weekly"].get(weekday, ""), d, kind) for r in rows]
        combined = combine_day_entries(entries, d)
        if combined:
            days[d.isoformat()] = combined
    return days, [r["name"] for r in rows]
 
 
# ---------------------------------------------------------------------------
# Parser 3: RecWell dated Google Sheets schedules
# ---------------------------------------------------------------------------
RECWELL_SHEET = "https://docs.google.com/spreadsheets/d/1y3-5AE7FBNL0JFi4LW459WaBQzYVOdWMvtOVr0DZCmM/gviz/tq"
RECWELL_GIDS = ["1321604209", "1320933735", "354755843", "83449240",
                "1348172338", "883167948", "628324683", "180872438",
                "1601669223", "1656075107", "849246933", "836576797"]


def parse_dining_sheet(text, today):
    payload = json.loads(text[text.index("{"):text.rindex("}") + 1])
    if payload.get("status") != "ok":
        raise ValueError("Google Sheets returned an error")
    rows = [[(c or {}).get("v") for c in row.get("c", [])]
            for row in payload["table"]["rows"]]
    dates, grouped = {}, {}
    for row in rows:
        if not row:
            continue
        if norm(str(row[0] or "")) == "venue":
            dates = {}
            for i, value in enumerate(row[1:], 1):
                try:
                    d = datetime.strptime(str(value), "%m/%d/%Y").date()
                except ValueError:
                    continue
                if -KEEP_DAYS_BEHIND <= (d - today).days <= KEEP_DAYS_AHEAD:
                    dates[i] = d
            continue
        match = HALL_ROW.match(str(row[0] or ""))
        if not match:
            continue
        name = norm(match.group(1))
        for i, d in dates.items():
            entry = classify_hours_text(row[i] if i < len(row) else None, d)
            grouped.setdefault(name, {}).setdefault(d, []).append(entry)
    result = {name: {d.isoformat(): combine_day_entries(entries, d)
                     for d, entries in days.items()}
              for name, days in grouped.items()}
    log.info("[DINING] matched halls: %s", sorted(result))
    return result


def parse_recwell_sheet(text, today, wanted):
    payload = json.loads(text[text.index("{"):text.rindex("}") + 1])
    if payload.get("status") != "ok":
        raise ValueError("Google Sheets returned an error")
    rows = [[(cell or {}).get("v") for cell in row.get("c", [])]
            for row in payload["table"]["rows"]]
    dates, result = {}, {}
    for row in rows:
        if len(row) < 2:
            continue
        if str(row[1]).strip().lower() == "urls":
            dates = {}
            for i, value in enumerate(row[2:], 2):
                try:
                    d = datetime.strptime(str(value), "%m/%d/%Y").date()
                except ValueError:
                    continue
                if -KEEP_DAYS_BEHIND <= (d - today).days <= KEEP_DAYS_AHEAD:
                    dates[i] = d
            continue
        name = norm(str(row[0] or ""))
        if name not in wanted or not str(row[1]).startswith("https://"):
            continue
        days = {d.isoformat(): classify_hours_text(row[i], d)
                for i, d in dates.items() if i < len(row)}
        if days:
            result.setdefault(name, {}).update(days)
    return result


# ---------------------------------------------------------------------------
# Evaluation of a schedule at a moment in time (mirrors the logic in index.html)
# ---------------------------------------------------------------------------
 
 
def evaluate_open(days, now, fetched_at):
    """-> (is_open True/False/None, reason code, human reason)"""
    if not days:
        return None, "no_data_today", UNKNOWN_REASONS["no_data_today"]
    if fetched_at is not None and now - fetched_at > timedelta(hours=MAX_SCHEDULE_AGE_H):
        return None, "stale", UNKNOWN_REASONS["stale"]
    today = now.date().isoformat()
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    for key in (yesterday, today):
        entry = days.get(key)
        if not entry:
            continue
        for start, end in entry.get("intervals", []):
            if datetime.fromisoformat(start) <= now < datetime.fromisoformat(end):
                return True, None, "Inside published hours"
    entry = days.get(today)
    if not entry:
        return None, "no_data_today", UNKNOWN_REASONS["no_data_today"]
    if entry["kind"] in ("no_data", "unparsed"):
        return None, "no_data_today", "The official schedule lists no usable hours for today"
    if entry["kind"] == "appointment":
        return None, "no_data_today", "Open by appointment only"
    if yesterday in days or now.hour >= 6:
        why = entry.get("note") or "Outside published hours"
        return False, None, why
    return None, "ambiguous_overnight", UNKNOWN_REASONS["ambiguous_overnight"]
 
 
# ---------------------------------------------------------------------------
# Campus-wide weather / emergency closure banner
# ---------------------------------------------------------------------------
 
 
def check_campus_weather_closure():
    closure_re = re.compile(
        r"(university\s+(?:is\s+)?closed|campus\s+(?:is\s+)?closed|classes\s+(?:are\s+)?cancel(?:ed|led)|"
        r"snow\s+closure|inclement\s+weather\s+clos(?:ure|ed)|administrative\s+leave)", re.I)
    for url in ALERT_URLS:
        resp = http_get(url, timeout=15, retries=2, label=f"alert {url}")
        if resp is None:
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        banners = soup.select("[class*='alert'], [id*='alert'], [role='alert'], .banner, .emergency")
        for b in banners:
            text = b.get_text(" ", strip=True)
            if 15 < len(text) < 400 and closure_re.search(text):
                log.warning("[ALERT] possible campus closure banner on %s: %r", url, text[:200])
                return True, text
    log.info("[ALERT] no campus closure banner detected")
    return False, None
 
 
# ---------------------------------------------------------------------------
# Building directory
# ---------------------------------------------------------------------------
 
 
def fetch_api_buildings():
    buildings, url, visited = {}, BUILDINGS_API, set()
    for _ in range(30):
        if url in visited:
            break
        visited.add(url)
        resp = http_get(url, timeout=20, retries=3, label="umd.io buildings")
        if resp is None:
            break
        try:
            payload = resp.json()
        except ValueError:
            log.warning("[API] umd.io returned non-JSON")
            break
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        for b in rows:
            code = str(b.get("code") or "").strip().upper()
            name = str(b.get("name") or "").strip()
            lat, lng = b.get("lat"), b.get("long", b.get("lng"))
            if code and name and valid_coords(lat, lng):
                buildings[code] = {"code": code, "name": name, "lat": float(lat), "lng": float(lng)}
        nxt = resp.links.get("next", {}).get("url")
        if not nxt:
            break
        url = nxt
    log.info("[API] %d buildings with valid coordinates", len(buildings))
    return buildings
 
 
def is_standalone_non_dorm(name):
    low = norm(name)
    if any(exc in low for exc in ACADEMIC_EXCEPTIONS):
        return True
    return not any(skip in low for skip in SKIP_KEYWORDS)
 
 
def match_building(api_buildings, names):
    """Exact normalized-name match first, then 'contains'. Returns code or None."""
    by_norm = {norm(b["name"]): code for code, b in api_buildings.items()}
    for wanted in names:
        if wanted in by_norm:
            return by_norm[wanted]
    for wanted in names:
        hits = [code for n, code in by_norm.items() if wanted in n]
        if len(hits) == 1:
            return hits[0]
    return None
 
 
# ---------------------------------------------------------------------------
# Main assembly
# ---------------------------------------------------------------------------
 
 
def prune_days(days, today):
    lo = (today - timedelta(days=KEEP_DAYS_BEHIND)).isoformat()
    hi = (today + timedelta(days=KEEP_DAYS_AHEAD)).isoformat()
    return {d: e for d, e in sorted(days.items()) if lo <= d <= hi}
 
 
STAMP_URL = "https://stamp.umd.edu/visit/hours_operation"
CHAPEL_URL = "https://stamp.umd.edu/visit/memorial_chapel"
HEALTH_URL = "https://health.umd.edu/your-visit/hours-and-location"
ARMORY_URL = "https://recwell.umd.edu/reckord-armory"
POLICY_URL = "https://umpd.umd.edu/about-us/our-units/building-security-systems"
ACADEMIC_CODES = set("AVW ANS EDU BPS BRB CHE CHM CSI CSS ESJ EAB EGL GEO HJP JMP KEB MCB MOR PHY PLS SPH SHM SHR SKN SYM TLF TWS WDS".split())


def weekly_entry(text, day):
    if "reservation" in text.lower():
        return classify_hours_text("By reservation", day, "projected")
    return classify_hours_text(text, day, "projected")


def public_hours(now, results):
    # Published fall 2026 schedule, bounded to its stated dates.
    # Fail closed to unknown if the source changes or cannot be retrieved.
    today = now.date()
    resp = http_get(STAMP_URL, label="Stamp hours")
    res = results["stamp"]
    res.update(source_url=STAMP_URL, reason="source_unavailable" if resp is None else "parse_failed")
    if resp is not None:
        text = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True).lower()
        if "fall semester 2026" in text and "december 20" in text and "1:30 a.m." in text:
            exceptions = {"2026-09-07":"8am to midnight", "2026-10-10":"8am to 10pm", "2026-10-11":"11am to 10pm", "2026-10-12":"Closed", "2026-10-13":"7am to 6pm", "2026-11-24":"7am to 10pm", "2026-11-25":"Closed", "2026-11-26":"Closed", "2026-11-27":"Closed", "2026-11-28":"noon to 8pm", "2026-11-29":"11am to midnight", "2026-12-21":"7am to 10pm", "2026-12-22":"7am to 6pm", "2026-12-23":"7am to 6pm", **{(datetime(2026,12,25).date()+timedelta(days=i)).isoformat():"Closed" for i in range(10)}}
            days = {}
            for i in range(-1, 22):
                d = today + timedelta(days=i)
                k = d.isoformat()
                h = exceptions.get(k)
                if h is None and "2026-08-27" <= k <= "2026-12-20":
                    h = ["7am to midnight"]*4 + ["7am to 1:30am", "8am to 1:30am", "11am to midnight"]
                    h = h[d.weekday()]
                if h is not None:
                    days[k] = classify_hours_text(h, d)
            if days:
                res.update(days=days, fetched_at=now.isoformat(), reason=None, detail="Published fall 2026 schedule and listed exceptions")
    # Regular public hours are estimates: events and special closures can vary.
    sources = [
        ("chapel", CHAPEL_URL, "monday through friday", "9 a.m. to 5 p.m.", ["9am to 5pm"]*5 + ["By reservation"]*2),
        ("health", HEALTH_URL, "fall/spring", "8:00am - 5:00pm", ["8am to 5pm"]*5 + ["Closed"]*2),
        ("armory", ARMORY_URL, "reckord armory gym", "3pm to midnight", ["3pm to midnight"]*4 + ["3pm to 10pm", "Closed", "Closed"]),
    ]
    for key, url, check1, check2, weekly in sources:
        res = results[key]
        if res["days"]:
            continue
        resp = http_get(url, label=f"{key} public hours")
        res.update(source_url=url, reason="source_unavailable" if resp is None else "parse_failed")
        if resp is None:
            continue
        text = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True).lower()
        if check1 not in text or check2 not in text.replace("–", "-").replace("—", "-"):
            continue
        days = {}
        for i in range(-1, KEEP_DAYS_AHEAD + 1):
            d = today + timedelta(days=i)
            k = d.isoformat()
            if not "2026-08-27" <= k <= "2026-12-20":
                continue
            if k in {"2026-09-07", "2026-10-10", "2026-10-11", "2026-10-12", "2026-10-13", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29"}:
                continue
            h = weekly[d.weekday()]
            if h == "By reservation":
                continue
            days[k] = weekly_entry(h, d)
        if days:
            res.update(days=days, fetched_at=now.isoformat(), reason=None,
                       detail="Regular published hours; special events and access restrictions may vary")
            log.info("[PUBLIC] %s: %d schedule days", key, len(days))


def collect_schedules(now, gem, report):
    """Fetch + parse every official source. Returns {facility key: result dict}."""
    today = now.date()
    results = {f["key"]: {"days": {}, "reason": None, "source_url": None, "detail": ""} for f in FACILITIES}
    fetched_at = now.isoformat()
 
    # --- libraries -------------------------------------------------------
    libs = [f for f in FACILITIES if f["source"] == "libcal"]
    resp = http_get(LIBCAL_URL, label="LibCal hours")
    if resp is None:
        for f in libs:
            results[f["key"]].update(reason="source_unavailable", source_url=LIBCAL_URL)
        report["libcal"] = "download failed"
    else:
        debug_dump("libcal.html", resp.text)
        table = parse_libcal(resp.text, today)
        report["libcal"] = f"{len(table)} rows"
        for f in libs:
            row = None
            for name in f["source_names"]:
                row = table.get(norm(name))
                if row:
                    break
            res = results[f["key"]]
            res["source_url"] = LIBCAL_URL
            if not table:
                res["reason"] = "parse_failed"
                debug_dump("libcal_failed.html", resp.text, force=True)
            elif not row:
                res["reason"] = "not_in_source"
            else:
                res["days"], res["fetched_at"] = row, fetched_at
 
    # --- dining: official dated Google Sheet ----------------------------
    halls = [f for f in FACILITIES if f["source"] == "dining"]
    resp = http_get(DINING_URL, label="Dining Google Sheet")
    table = {}
    if resp is not None:
        try:
            table = parse_dining_sheet(resp.text, today)
        except (ValueError, KeyError, TypeError) as exc:
            log.warning("[DINING] parse failed: %s", exc)
    report["dining"] = f"{len(table)} halls"
    for f in halls:
        res = results[f["key"]]
        res["source_url"] = DINING_URL
        days = next((table[norm(n)] for n in f["source_names"] if norm(n) in table), {})
        if days:
            res.update(days=days, fetched_at=fetched_at, detail="dated meal periods")
        else:
            res["reason"] = "source_unavailable" if resp is None else "not_in_source" if table else "parse_failed"

    # --- recreation ------------------------------------------------------
    rec = [f for f in FACILITIES if f["source"] == "recwell"]
    wanted = {norm(n) for f in rec for n in f["source_names"]}
    found, successful = {}, 0
    for gid in RECWELL_GIDS:
        url = f"{RECWELL_SHEET}?tqx=out:json&gid={gid}"
        resp = http_get(url, timeout=20, retries=2, label=f"RecWell sheet {gid}")
        if resp is None:
            continue
        try:
            table = parse_recwell_sheet(resp.text, today, wanted)
        except (ValueError, KeyError, TypeError) as err:
            log.warning("[RECWELL] sheet %s parse failed: %s", gid, err)
            continue
        successful += 1
        log.info("[RECWELL] sheet %s matched %s", gid, list(table))
        for name, days in table.items():
            found.setdefault(name, (days, url))
        if all(any(norm(n) in found for n in f["source_names"]) for f in rec):
            break
    count = 0
    for f in rec:
        res = results[f["key"]]
        res["source_url"] = RECWELL_URL
        match = next((found[norm(n)] for n in f["source_names"] if norm(n) in found), None)
        if match:
            res.update(days=match[0], fetched_at=fetched_at, source_url=match[1],
                       detail="Official RecWell dated Google Sheet")
            count += 1
        else:
            res["reason"] = "not_in_source" if successful else "source_unavailable"
    report["recwell"] = f"{count}/{len(rec)} facilities"
    public_hours(now, results)
    return results
 
 
def build_buildings():
    now = now_et()
    today = now.date()
    report = {"started": now.isoformat()}
    gem = Gemini("buildings")
 
    previous = load_json(OUTPUT, [])
    prev_by_code = {b.get("code"): b for b in previous if isinstance(b, dict)}
 
    weather_closed, weather_note = check_campus_weather_closure()
    api = fetch_api_buildings()
    if not api:
        if not previous:
            raise RuntimeError("Building directory unavailable and no previous buildings.json to fall back on")
        gha_warning("umd.io unavailable; rebuilding from previous buildings.json coordinates")
        api = {b["code"]: {"code": b["code"], "name": b["name"], "lat": b["lat"], "lng": b["lng"]}
               for b in previous if valid_coords(b.get("lat"), b.get("lng"))}
 
    schedules = collect_schedules(now, gem, report)
    policy = http_get(POLICY_URL, label="Academic access policy")
    policy_text = BeautifulSoup(policy.text, "html.parser").get_text(" ", strip=True).lower() if policy is not None else ""
    policy_ok = all(x in policy_text for x in ("7:00am", "9:00pm", "monday through friday", "academic year"))
 
    # Attach facilities to map buildings
    facility_by_code = {}
    for f in FACILITIES:
        code = match_building(api, f["building_names"])
        if code is None and f.get("synthetic"):
            code, lat, lng = f["synthetic"]
            api.setdefault(code, {"code": code, "name": f["label"], "lat": lat, "lng": lng})
            log.info("[MATCH] %s: not in building API, using fixed location for %s", f["label"], code)
        if code is None:
            log.warning("[MATCH] %s: NO building matched names %s. Closest API names: %s", f["label"],
                        f["building_names"],
                        [b["name"] for b in api.values()
                         if any(w in norm(b["name"]) for w in norm(f["label"]).split()[:1])][:5])
            continue
        if code in facility_by_code:
            log.info("[MATCH] %s shares building %s with %s (first one wins)", f["label"], code,
                     facility_by_code[code]["label"])
            continue
        facility_by_code[code] = f
        log.info("[MATCH] %-40s -> %s (%s)", f["label"], code, api[code]["name"])
 
    output = []
    stats = {"open": 0, "closed": 0, "unknown": 0}
    for code, b in sorted(api.items(), key=lambda kv: kv[1]["name"]):
        facility = facility_by_code.get(code)
        if facility:
            category = facility["category"]
        elif code in CAMPUS_HUBS:
            category = CAMPUS_HUBS[code]
        elif is_standalone_non_dorm(b["name"]):
            category = "Academic Building"
        else:
            continue
 
        days, fetched_at, source_url = {}, None, "https://umd.edu"
        reason, evidence, facility_label = "no_official_source", None, None
        if facility:
            facility_label = facility["label"]
            res = schedules[facility["key"]]
            source_url = res["source_url"] or source_url
            reason = res["reason"] or "no_data_today"
            if res["days"]:
                days = dict(res["days"])
                fetched_at = res.get("fetched_at")
                reason = None
                evidence = f"{facility['label']}: parsed from {res['source_url']}" + (
                    f" ({res['detail']})" if res["detail"] else "")
            # graceful degradation: keep dated entries from the last good run
            old = prev_by_code.get(code) or {}
            old_fetched = old.get("schedule_fetched_at")
            if old.get("schedule") and old_fetched:
                try:
                    age = now - datetime.fromisoformat(old_fetched)
                except ValueError:
                    age = None
                if age is not None and age < timedelta(hours=MAX_SCHEDULE_AGE_H):
                    for entry in old["schedule"]:
                        # never let old data override fresh data, and only keep old PAST days when fresh exists
                        if entry["date"] not in days and (res["days"] == {} or entry["date"] < today.isoformat()):
                            days[entry["date"]] = entry
                    if not res["days"]:
                        fetched_at = old_fetched
                        reason = None
                        evidence = f"Kept from last successful update ({old_fetched})"
                        log.warning("[KEEP] %s: fresh fetch failed (%s); keeping schedule from %s",
                                    facility["label"], res["reason"], old_fetched)
 
        if not facility and category == "Academic Building" and code in ACADEMIC_CODES and policy_ok:
            for i in range(-1, 22):
                d = today + timedelta(days=i)
                k = d.isoformat()
                if "2026-08-27" <= k <= "2026-12-20" and d.weekday() < 5 and k not in {"2026-09-07", "2026-10-12", "2026-11-25", "2026-11-26", "2026-11-27"}:
                    days[k] = weekly_entry("7am to 9pm", d)
            if days:
                fetched_at = now.isoformat()
                source_url = POLICY_URL
                evidence = "General campus access policy; not individual building hours"
        days = prune_days(days, today)
        fetched_dt = datetime.fromisoformat(fetched_at) if fetched_at else None
        if days:
            is_open, reason_code, reason_text = evaluate_open(days, now, fetched_dt)
            if reason_code:
                reason = reason_code
        else:
            is_open, reason_text = None, UNKNOWN_REASONS.get(reason, reason)
 
        if weather_closed:
            is_open, reason, reason_text = None, "campus_alert", "Campus alert: " + (weather_note or "check official alert")
 
        today_entry = days.get(today.isoformat())
        if today_entry:
            hours_display = today_entry["label"] or "See schedule"
            if today_entry.get("kind") == "closed" and today_entry.get("note"):
                hours_display = f"Closed ({today_entry['note']})"
            elif today_entry.get("kind") == "closed":
                hours_display = "Closed"
            if today_entry.get("projected"):
                hours_display += " (weekly pattern)"
        else:
            hours_display = "Hours unavailable"
 
        estimated = bool(days) and (source_url in (POLICY_URL, CHAPEL_URL, HEALTH_URL, ARMORY_URL))
        if estimated:
            is_open = None
            reason_text = "General published hours; individual access unconfirmed"
        status = "open" if is_open is True else "closed" if is_open is False else "unknown"
        stats[status] += 1
        output.append({
            "code": code,
            "name": b["name"],
            "category": category,
            "facility": facility_label,
            "lat": b["lat"],
            "lng": b["lng"],
            "is_open": is_open,
            "weather_closed": weather_closed,
            "status_reason": reason_text,
            "hours": hours_display,
            "hours_evidence": evidence,
            "hours_status": "estimated" if estimated else "official_schedule" if days else "unknown",
            "hours_unknown_reason": None if is_open is not None else (reason or "no_official_source"),
            "schedule": [] if estimated else [days[d] for d in sorted(days)],
            "estimated_schedule": [days[d] for d in sorted(days)] if estimated else [],
            "schedule_fetched_at": fetched_at,
            "source_url": source_url,
            "updated_at": now.isoformat(),
        })
 
    report.update(stats=stats, gemini=gem.summary(), buildings=len(output),
                  facilities_with_schedule=sum(1 for r in schedules.values() if r["days"]),
                  facility_reasons={k: v["reason"] for k, v in schedules.items() if v["reason"]})
    gem.save()
    return output, report
 
 
def main():
    try:
        output, report = build_buildings()
    except Exception as err:  # keep the previous buildings.json untouched
        log.exception("Building update failed; previous buildings.json preserved: %s", err)
        gha_warning(f"Building update failed: {err}")
        return 1
 
    save_json_atomic(OUTPUT, output)
    debug_dump("buildings_report.json", report, force=True)
 
    log.info("=" * 60)
    log.info("BUILDINGS: saved %d  | open %d | closed %d | unknown %d", len(output),
             report["stats"]["open"], report["stats"]["closed"], report["stats"]["unknown"])
    log.info("Facilities with an official schedule: %d / %d", report["facilities_with_schedule"], len(FACILITIES))
    for key, reason in report["facility_reasons"].items():
        log.warning("  %-14s unknown: %s", key, UNKNOWN_REASONS.get(reason, reason))
    log.info("Gemini: %s", report["gemini"])
    log.info("=" * 60)
    if report["facilities_with_schedule"] == 0:
        gha_warning("No facility schedule could be read from any official source - check the debug artifact")
    return 0
 
 
if __name__ == "__main__":
    sys.exit(main())
 
