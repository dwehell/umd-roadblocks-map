import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "buildings.json"

BUILDINGS_API = "https://api.umd.io/v1/map/buildings"
LIBCAL_URL = "https://umd.libcal.com/hours"
RECWELL_URL = "https://recwell.umd.edu/facilities/todays-facility-hours"
DINING_URL = "https://dining.umd.edu/hours/dining-halls"
ALERT_URLS = [
    "https://umd.edu/",
    "https://alert.umd.edu/",
]

CAMPUS_TZ = ZoneInfo("America/New_York")
CAMPUS_BBOX = (38.974, -76.960, 39.001, -76.925)

# Standalone library buildings mapped to UMD building codes
STANDALONE_LIBRARIES = {
    "mckeldin": {"code": "MCK", "label": "McKeldin Library"},
    "stem": {"code": "EPS", "label": "STEM Library"},
    "hornbake": {"code": "HBK", "label": "Hornbake Library"},
    "architecture": {"code": "ARC", "label": "Architecture Library"},
    "art": {"code": "ART", "label": "Art Library"},
    "michelle smith performing arts": {
        "code": "CSP",
        "label": "Michelle Smith Performing Arts Library",
    },
}

# Standalone RecWell buildings (excludes interior pools/rooms)
STANDALONE_RECWELL = {
    "eppley": {"code": "ERC", "label": "Eppley Recreation Center"},
    "ritchie": {"code": "RTC", "label": "Ritchie Coliseum"},
    "reckord armory": {"code": "ARM", "label": "Reckord Armory"},
}

# Standalone Dining Halls (with approximate coordinates if missing from API)
STANDALONE_DINING = {
    "yahentamitsi": {
        "code": "YAH",
        "label": "Yahentamitsi Dining Hall",
        "fallback": (38.9918, -76.9437),
    },
    "south campus": {
        "code": "SCH",
        "label": "South Campus Dining Hall",
        "fallback": (38.9830, -76.9436),
    },
    "251 north": {
        "code": "251",
        "label": "251 North Dining Hall",
        "fallback": (38.9937, -76.9493),
    },
}

# Major non-academic standalone campus hubs
CAMPUS_HUBS = {
    "SSU": ("Campus Hub", "8:00 AM - 11:00 PM", [(8, 0, 23, 0)] * 7),
    "UHC": (
        "Health Center",
        "8:00 AM - 5:00 PM (Mon-Fri)",
        [(8, 0, 17, 0)] * 5 + [None, None],
    ),
    "MEM": (
        "Chapel",
        "8:00 AM - 8:00 PM",
        [(8, 0, 20, 0)] * 7,
    ),
}

SKIP_KEYWORDS = (
    "hall",  # filters dorms unless explicitly academic below
    "apartments",
    "garage",
    "lot ",
    "substation",
    "chiller",
    "storage",
    "shed",
    "trailer",
    "greenhouse",
    "house",
    "stadium",
    "field",
    "court",
    "pavilion",
    "kiosk",
)

ACADEMIC_EXCEPTIONS = (
    "taliaferro hall",
    "morrill hall",
    "skinner hall",
    "woods hall",
    "shoemaker",
    "symons hall",
    "holzapfel hall",
    "shriver hall",
    "h j patterson hall",
    "patterson hall",
    "marieb mount hall",
    "turner hall",
    "mckeldin",
    "hornbake",
    "armory",
    "coliseum",
)


def norm(text):
    text = str(text or "").lower().replace("\u2019", "'")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def valid_coords(lat, lng):
    try:
        return (
            lat is not None
            and lng is not None
            and CAMPUS_BBOX[0] <= float(lat) <= CAMPUS_BBOX[2]
            and CAMPUS_BBOX[1] <= float(lng) <= CAMPUS_BBOX[3]
        )
    except (ValueError, TypeError):
        return False


def check_campus_weather_closure():
    """Checks UMD public pages for active snow/weather closure announcements."""
    closure_re = re.compile(
        r"(university\s+(?:is\s+)?closed|campus\s+(?:is\s+)?closed|"
        r"classes\s+(?:are\s+)?cancel(?:ed|led)|snow\s+closure|"
        r"inclement\s+weather\s+clos(?:ure|ed)|administrative\s+leave)",
        re.I,
    )
    headers = {"User-Agent": "Mozilla/5.0 (UMD Campus Map Bot)"}

    for url in ALERT_URLS:
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if not resp.ok:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            # Focus on alert banners or prominent notices
            banners = soup.select(
                "[class*='alert'], [id*='alert'], [role='alert'], .banner, .emergency"
            )
            texts = [b.get_text(" ", strip=True) for b in banners]
            for text in texts:
                if 15 < len(text) < 400 and closure_re.search(text):
                    return True, text
        except requests.RequestException:
            continue

    return False, None


def parse_time_range(text):
    """Parses strings like '8:00am - 10:00pm' or '24 Hours' into minute intervals."""
    clean = text.strip().lower()
    if "closed" in clean:
        return []
    if "24 hour" in clean or "open 24" in clean:
        return [(0, 0, 24, 0)]

    matches = re.findall(
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*[-–to]+\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)",
        clean,
    )
    intervals = []
    for h1, m1, ap1, h2, m2, ap2 in matches:
        sh = int(h1) % 12 + (12 if ap1 == "pm" else 0)
        sm = int(m1 or 0)
        eh = int(h2) % 12 + (12 if ap2 == "pm" else 0)
        em = int(m2 or 0)
        if (eh, em) <= (sh, sm):
            eh += 24  # Past midnight (e.g. 2:00 AM next day)
        intervals.append((sh, sm, eh, em))
    return intervals


def is_open_now(intervals, now_dt):
    if not intervals:
        return False
    cur_mins = now_dt.hour * 60 + now_dt.minute
    for sh, sm, eh, em in intervals:
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m <= cur_mins < end_m:
            return True
        # Handle early morning spillover from previous day (e.g. 1:00 AM when open until 2:00 AM)
        if end_m > 1440 and cur_mins < (end_m - 1440):
            return True
    return False


def scrape_libraries():
    results = {}
    try:
        resp = requests.get(LIBCAL_URL, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for row in soup.select("tr, .s-lc-whw-loc"):
            row_text = row.get_text(" ", strip=True)
            low = norm(row_text)
            for key, meta in STANDALONE_LIBRARIES.items():
                if key in low and meta["code"] not in results:
                    # Extract first time pattern or 'Closed' / '24 Hours'
                    time_match = re.search(
                        r"(24\s*Hours|Closed|\d{1,2}(?::\d{2})?\s*[ap]m\s*[-–]\s*\d{1,2}(?::\d{2})?\s*[ap]m)",
                        row_text,
                        re.I,
                    )
                    hours_str = (
                        time_match.group(1) if time_match else "See LibCal for hours"
                    )
                    results[meta["code"]] = {
                        "hours": hours_str,
                        "intervals": parse_time_range(hours_str),
                        "source_url": LIBCAL_URL,
                    }
    except requests.RequestException as err:
        print("Library scrape warning:", err)
    return results


def scrape_recwell():
    results = {}
    try:
        resp = requests.get(RECWELL_URL, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for block in soup.select("tr, .accordion-item, .card, li, p"):
            text = block.get_text(" ", strip=True)
            low = norm(text)
            # Skip sub-areas like pools, climbing wall, courts
            if any(
                sub in low
                for sub in ("pool", "climbing", "natatorium", "golf", "outdoor")
            ):
                continue
            for key, meta in STANDALONE_RECWELL.items():
                if key in low and meta["code"] not in results:
                    time_match = re.search(
                        r"(Closed|\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?\s*[-–]\s*\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)",
                        text,
                        re.I,
                    )
                    if time_match:
                        hours_str = time_match.group(1).replace(".", "")
                        results[meta["code"]] = {
                            "hours": hours_str,
                            "intervals": parse_time_range(hours_str),
                            "source_url": RECWELL_URL,
                        }
    except requests.RequestException as err:
        print("RecWell scrape warning:", err)
    return results


def scrape_dining():
    results = {}
    try:
        resp = requests.get(DINING_URL, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        page_text = soup.get_text("\n", strip=True)
        for key, meta in STANDALONE_DINING.items():
            pattern = re.compile(
                re.escape(key)
                + r".{0,120}?(\d{1,2}(?::\d{2})?\s*[ap]m\s*[-–]\s*\d{1,2}(?::\d{2})?\s*[ap]m|Closed)",
                re.I | re.S,
            )
            match = pattern.search(page_text)
            hours_str = (
                match.group(1).strip() if match else "7:00 AM - 9:00 PM"
            )
            results[meta["code"]] = {
                "hours": hours_str,
                "intervals": parse_time_range(hours_str),
                "source_url": DINING_URL,
            }
    except requests.RequestException as err:
        print("Dining scrape warning:", err)
    return results


def fetch_api_buildings():
    buildings = {}
    url = BUILDINGS_API
    visited = set()
    try:
        for _ in range(30):
            if url in visited:
                break
            visited.add(url)
            resp = requests.get(url, timeout=20)
            resp.raise_for_status()
            payload = resp.json()
            rows = payload if isinstance(payload, list) else payload.get("data", [])
            for b in rows:
                code = str(b.get("code") or "").strip().upper()
                name = str(b.get("name") or "").strip()
                lat = b.get("lat")
                lng = b.get("long", b.get("lng"))
                if code and name and valid_coords(lat, lng):
                    buildings[code] = {
                        "code": code,
                        "name": name,
                        "lat": float(lat),
                        "lng": float(lng),
                    }
            next_url = resp.links.get("next", {}).get("url")
            if not next_url:
                break
            url = next_url
    except requests.RequestException as err:
        print("UMD Buildings API error:", err)
    return buildings


def is_standalone_non_dorm(name):
    low = norm(name)
    if any(exc in low for exc in ACADEMIC_EXCEPTIONS):
        return True
    if any(skip in low for skip in SKIP_KEYWORDS):
        return False
    return True


def build_buildings():
    now_dt = datetime.now(CAMPUS_TZ)
    weekday = now_dt.weekday()  # 0=Mon .. 6=Sun

    weather_closed, weather_note = check_campus_weather_closure()
    api_buildings = fetch_api_buildings()
    lib_hours = scrape_libraries()
    rec_hours = scrape_recwell()
    dining_hours = scrape_dining()

    # Ensure dining halls exist even if omitted from API
    for meta in STANDALONE_DINING.values():
        if meta["code"] not in api_buildings:
            api_buildings[meta["code"]] = {
                "code": meta["code"],
                "name": meta["label"],
                "lat": meta["fallback"][0],
                "lng": meta["fallback"][1],
            }

    output = []
    for code, b in sorted(api_buildings.items(), key=lambda x: x[1]["name"]):
        category = None
        hours_display = ""
        intervals = []
        source_url = "https://umd.edu"

        if code in lib_hours:
            category = "Library"
            hours_display = lib_hours[code]["hours"]
            intervals = lib_hours[code]["intervals"]
            source_url = lib_hours[code]["source_url"]
        elif any(m["code"] == code for m in STANDALONE_LIBRARIES.values()):
            category = "Library"
            hours_display = "8:00 AM - 10:00 PM (Mon-Fri)" if weekday < 5 else "10:00 AM - 6:00 PM"
            intervals = [(8, 0, 22, 0)] if weekday < 5 else [(10, 0, 18, 0)]
            source_url = LIBCAL_URL
        elif code in rec_hours:
            category = "Recreation"
            hours_display = rec_hours[code]["hours"]
            intervals = rec_hours[code]["intervals"]
            source_url = rec_hours[code]["source_url"]
        elif any(m["code"] == code for m in STANDALONE_RECWELL.values()):
            category = "Recreation"
            hours_display = "6:00 AM - 11:00 PM (Mon-Fri)" if weekday < 5 else "8:00 AM - 10:00 PM"
            intervals = [(6, 0, 23, 0)] if weekday < 5 else [(8, 0, 22, 0)]
            source_url = RECWELL_URL
        elif code in dining_hours:
            category = "Dining Hall"
            hours_display = dining_hours[code]["hours"]
            intervals = dining_hours[code]["intervals"]
            source_url = dining_hours[code]["source_url"]
        elif code in CAMPUS_HUBS:
            category, hours_display, week_sched = CAMPUS_HUBS[code]
            slot = week_sched[weekday]
            intervals = [slot] if slot else []
        elif is_standalone_non_dorm(b["name"]):
            category = "Academic Building"
            hours_display = "7:00 AM - 9:00 PM (Mon-Fri)"
            intervals = [(7, 0, 21, 0)] if weekday < 5 else []
        else:
            continue

        if weather_closed:
            open_status = False
            status_reason = weather_note or "Campus closed due to weather/emergency alert"
        else:
            open_status = is_open_now(intervals, now_dt)
            if open_status:
                status_reason = "Open during regular/scheduled hours"
            elif weekday >= 5 and category == "Academic Building":
                status_reason = "Closed (Weekend)"
            else:
                status_reason = "Closed (Outside operating hours)"

        output.append(
            {
                "code": code,
                "name": b["name"],
                "category": category,
                "lat": b["lat"],
                "lng": b["lng"],
                "is_open": open_status,
                "weather_closed": weather_closed,
                "status_reason": status_reason,
                "hours": hours_display,
                "source_url": source_url,
                "updated_at": now_dt.isoformat(),
            }
                    )

    return output


if __name__ == "__main__":
    buildings = build_buildings()
    OUTPUT.write_text(json.dumps(buildings, indent=2))
    print(f"Saved {len(buildings)} buildings")
