"""
EWR status card for my GitHub profile.

Every few hours a GitHub Action runs this script. It:
  1. reads the FAA's public airport status feed (nasstatus.faa.gov),
  2. pulls out anything reported for Newark (EWR),
  3. adds one row to data/ewr_history.csv,
  4. redraws ewr-card.svg with the current status and a 30-day grid.

Standard library only, so the Action needs no installs.
"""
import csv
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

FEED_URL = "https://nasstatus.faa.gov/api/airport-status-information"
AIRPORT = "EWR"
AIRPORT_NAME = "Newark (EWR)"
HISTORY_CSV = os.path.join("data", "ewr_history.csv")
CARD_SVG = "ewr-card.svg"
DAYS_SHOWN = 30
CHECKS_PER_DAY = 8          # the Action runs every 3 hours
EASTERN = ZoneInfo("America/New_York")

# Severity levels, from calm to worst. The number is stored in the history file.
LEVELS = {
    0: ("No delays", "#E8EEF5"),
    1: ("Minor delays", "#A9D4F7"),
    2: ("Delays", "#4DA8F0"),
    3: ("Ground delay program", "#1E4E9A"),
    4: ("Ground stop or closure", "#F5A623"),
}
NO_DATA = "#FFFFFF"


# --------------------------------------------------------------------------
# 1. Read the feed
# --------------------------------------------------------------------------
def fetch_feed() -> bytes:
    req = urllib.request.Request(FEED_URL, headers={"User-Agent": "ewr-status-card (GitHub profile)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def to_minutes(text: str) -> int | None:
    """'1 hour and 5 minutes' -> 65, '45 minutes' -> 45."""
    if not text:
        return None
    hours = re.search(r"(\d+)\s*hour", text)
    mins = re.search(r"(\d+)\s*min", text)
    if not hours and not mins:
        return None
    return (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)


def text_of(el, tag: str) -> str:
    child = el.find(tag)
    return (child.text or "").strip() if child is not None else ""


def parse_status(xml_bytes: bytes) -> dict:
    """Return the worst thing the FAA reports for EWR right now."""
    root = ET.fromstring(xml_bytes)
    status = {"level": 0, "headline": "No delays reported", "detail": "", "minutes": 0}

    def consider(level, headline, detail="", minutes=0):
        if level > status["level"] or (level == status["level"] and minutes > status["minutes"]):
            status.update(level=level, headline=headline, detail=detail, minutes=minutes)

    for delay_type in root.iter("Delay_type"):
        name = text_of(delay_type, "Name").lower()
        # every entry in every list carries an <ARPT> code
        for entry in delay_type.iter():
            if text_of(entry, "ARPT") != AIRPORT:
                continue
            reason = clean_reason(text_of(entry, "Reason"))

            if "closure" in name:
                runway = re.search(r"RWY\s+([0-9]{1,2}[LRC]?(?:/[0-9]{1,2}[LRC]?)?)", text_of(entry, "Reason"))
                reopen = text_of(entry, "Reopen").rstrip(".")
                if runway:  # the FAA lists runway closures here too; those aren't a full closure
                    consider(2, f"Runway {runway.group(1)} closed", f"reopens {reopen}" if reopen else "")
                else:
                    consider(4, "Airport closure", f"reopens {reopen}" if reopen else "")
            elif "ground stop" in name:
                until = text_of(entry, "End_Time")
                consider(4, "Ground stop", f"{reason} · until {until}" if until else reason)
            elif "ground delay" in name:
                avg = to_minutes(text_of(entry, "Avg")) or 0
                consider(3, f"Ground delay, avg {fmt_minutes(avg)}", reason, avg)
            else:
                # general arrival/departure delays, one block per direction
                for ad in entry.findall("Arrival_Departure"):
                    direction = ad.get("Type", "").capitalize() or "Flight"
                    low = to_minutes(text_of(ad, "Min")) or 0
                    high = to_minutes(text_of(ad, "Max")) or low
                    level = 1 if high <= 30 else 2
                    consider(level, f"{direction} delays, {low if high < 60 else fmt_minutes(low)} to {fmt_minutes(high)}",
                             reason, high)
    return status


def clean_reason(reason: str) -> str:
    """FAA reasons look like 'WX:Wind' or 'VOL:Multi-taxi'. Make them readable."""
    codes = {"WX": "weather", "VOL": "volume", "EQ": "equipment", "RWY": "runway", "TM": "traffic management"}
    m = re.match(r"^([A-Z]+)\s*:\s*(.*)$", reason)
    if m:
        kind = codes.get(m.group(1), m.group(1).lower())
        rest = m.group(2).replace("-", " ").strip().lower()
        return f"{kind}, {rest}" if rest else kind
    return reason.lower()


def fmt_minutes(m: int) -> str:
    if m < 60:
        return f"{m} min"
    h, r = divmod(m, 60)
    return f"{h} hr {r} min" if r else f"{h} hr"


# --------------------------------------------------------------------------
# 2. Keep a history
# --------------------------------------------------------------------------
def load_history() -> list[dict]:
    if not os.path.exists(HISTORY_CSV):
        return []
    with open(HISTORY_CSV, newline="") as f:
        return list(csv.DictReader(f))


def append_history(now_utc: datetime, status: dict) -> None:
    os.makedirs(os.path.dirname(HISTORY_CSV), exist_ok=True)
    new_file = not os.path.exists(HISTORY_CSV)
    with open(HISTORY_CSV, "a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["checked_at_utc", "level", "minutes", "headline", "reason"])
        w.writerow([now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), status["level"], status["minutes"],
                    status["headline"], status["detail"]])


# --------------------------------------------------------------------------
# 3. Draw the card
# --------------------------------------------------------------------------
def grid_levels(history: list[dict], now_et: datetime) -> list[list[int | None]]:
    """30 columns (days) x 8 rows (3-hour slots), worst level seen in each slot."""
    start = (now_et - timedelta(days=DAYS_SHOWN - 1)).date()
    grid = [[None] * CHECKS_PER_DAY for _ in range(DAYS_SHOWN)]
    for row in history:
        t = datetime.strptime(row["checked_at_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        t = t.astimezone(EASTERN)
        day = (t.date() - start).days
        if 0 <= day < DAYS_SHOWN:
            slot = t.hour // (24 // CHECKS_PER_DAY)
            lvl = int(row["level"])
            cur = grid[day][slot]
            grid[day][slot] = lvl if cur is None else max(cur, lvl)
    return grid


def draw_card(status: dict, history: list[dict], now_et: datetime) -> str:
    W, H = 800, 210
    font = "font-family=\"'Segoe UI', -apple-system, Helvetica, Arial, sans-serif\""
    accent = LEVELS[status["level"]][1] if status["level"] else "#4DA8F0"
    calm = status["level"] == 0

    checks = [r for r in history
              if datetime.strptime(r["checked_at_utc"], "%Y-%m-%dT%H:%M:%SZ")
              >= datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=DAYS_SHOWN)]
    delayed = sum(1 for r in checks if int(r["level"]) > 0)
    share = f"{round(100 * delayed / len(checks))}%" if checks else "n/a"

    detail = status["detail"][:1].upper() + status["detail"][1:] if status["detail"] else "Normal operations"
    updated = now_et.strftime("%b %-d, %-I:%M %p ET")

    if not checks:
        summary = "The 30-day history starts with the first scheduled check."
    else:
        n = len(checks)
        summary = (f'<tspan font-weight="700" fill="#0F2A4A">{share}</tspan> of {n} check{"s" if n != 1 else ""} '
                   f'in the last {DAYS_SHOWN} days found a delay')

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        f'role="img" aria-label="{escape(AIRPORT_NAME)} right now: {escape(status["headline"])}">',
        f'<rect x="0.5" y="0.5" width="{W-1}" height="{H-1}" rx="12" fill="#FFFFFF" stroke="#D6E4F2"/>',
        f'<rect x="0.5" y="0.5" width="8" height="{H-1}" rx="4" fill="{accent}"/>',
        # left side: current status
        f'<text x="32" y="42" {font} font-size="13" font-weight="600" fill="#5B7590" letter-spacing="1.5">{escape(AIRPORT_NAME.upper())} RIGHT NOW</text>',
        f'<text x="32" y="80" {font} font-size="22" font-weight="700" fill="#0F2A4A">{escape(status["headline"])}</text>',
        f'<text x="32" y="106" {font} font-size="14" fill="#2C4A6B">{escape(detail)}</text>',
        f'<text x="32" y="150" {font} font-size="13" fill="#2C4A6B">{summary}</text>',
        f'<text x="32" y="186" {font} font-size="11" fill="#7A90A6">Updated {escape(updated)} · Source: FAA NAS Status · Not an official FAA product</text>',
    ]

    # right side: 30-day grid, one column per day, one square per 3-hour check
    cell, gap = 8, 2
    gx, gy = W - 24 - DAYS_SHOWN * (cell + gap) + gap, 36
    parts.append(f'<text x="{gx}" y="26" {font} font-size="11" fill="#5B7590">Last {DAYS_SHOWN} days, every 3 hours</text>')
    for d, col in enumerate(grid_levels(history, now_et)):
        for s, lvl in enumerate(col):
            fill = NO_DATA if lvl is None else LEVELS[lvl][1]
            stroke = ' stroke="#E8EEF5"' if lvl is None else ""
            parts.append(f'<rect x="{gx + d*(cell+gap)}" y="{gy + s*(cell+gap)}" width="{cell}" height="{cell}" rx="2" fill="{fill}"{stroke}/>')

    # legend
    ly = gy + CHECKS_PER_DAY * (cell + gap) + 18
    lx = gx
    for lvl in (0, 1, 2, 3, 4):
        label, color = LEVELS[lvl]
        label = {0: "None", 1: "Minor", 3: "Ground delay", 4: "Stop/closure"}.get(lvl, label)
        parts.append(f'<rect x="{lx}" y="{ly-8}" width="9" height="9" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx+13}" y="{ly}" {font} font-size="10" fill="#5B7590">{label}</text>')
        lx += 13 + len(label) * 5.4 + 8
    parts.append("</svg>")
    return "\n".join(parts)


# --------------------------------------------------------------------------
def main() -> None:
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        status = parse_status(fetch_feed())
    except Exception as e:  # feed down: keep the old card instead of failing loudly
        print(f"Could not read the FAA feed ({e}); leaving the card as it is.")
        sys.exit(0)
    append_history(now_utc, status)
    svg = draw_card(status, load_history(), now_utc.astimezone(EASTERN))
    with open(CARD_SVG, "w", encoding="utf-8") as f:
        f.write(svg)
    print(f"{AIRPORT}: {status['headline']} ({status['detail'] or 'no reason given'})")


if __name__ == "__main__":
    main()
