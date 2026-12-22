"""
Import Fast CAT results for event numbers the calendar scraper never saw.

The weekly pipeline only discovers events from the AKC Event Calendar.
Events that stay off that calendar (often 'Pending App Processing') still
have results pages. This script finds those by probing known club codes
and importing any results-page hits that are not already in FastCAT.
"""
import argparse
import re
import sys
from datetime import datetime

import requests
import urllib3

from scrape_and_import_fastcat import (
    SCHEMA,
    build_results_url,
    get_db_connection,
    get_or_insert_dog,
    insert_event,
    insert_result,
    scrape_event_results,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
DATE_RE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    r"([A-Z][a-z]+ \d{1,2}, \d{4})"
)
STARTERS_RE = re.compile(r"\((\d+)\s*Starters?\)", re.I)


def classify_results_page(event_number):
    """Return (kind, event_date_mmddyyyy, starters) for a results URL."""
    url = build_results_url(event_number)
    try:
        response = requests.get(url, headers=HEADERS, verify=False, timeout=25)
        response.raise_for_status()
    except Exception as exc:
        return "error", None, 0, str(exc)

    text = re.sub(r"\s+", " ", response.text)
    if "Held at" not in text or "Fast CAT" not in text:
        return "empty", None, 0, None
    if re.search(r"Event Status:\s*Cancelled", text, re.I):
        return "cancelled", None, 0, None

    date_match = DATE_RE.search(text)
    event_date = None
    if date_match:
        event_date = datetime.strptime(date_match.group(1), "%B %d, %Y").strftime("%m/%d/%Y")

    starters_match = STARTERS_RE.search(text)
    starters = int(starters_match.group(1)) if starters_match else 0
    if starters == 0 and "MPH" not in text:
        return "no_results", event_date, 0, None
    return "results", event_date, starters, None


def import_event_number(conn, event_number, event_date=None):
    """Scrape one results page and insert event/dogs/results. Returns result count."""
    if not event_date:
        kind, event_date, _starters, err = classify_results_page(event_number)
        if kind != "results":
            print(f"  {event_number}: skip ({kind}{': ' + err if err else ''})", flush=True)
            return 0

    scraped = scrape_event_results(build_results_url(event_number), event_number, event_date)
    if not scraped or not scraped.get("results"):
        print(f"  {event_number}: no parseable results", flush=True)
        return 0

    event_info = {
        "event_number": event_number,
        "event_name": scraped.get("event_name") or "",
        "event_location": scraped.get("event_location") or "",
        "event_address": scraped.get("event_address") or "",
        "city": scraped.get("city") or "",
        "state": scraped.get("state") or "",
        "location": "",
        "event_date": event_date,
        "total_starters": scraped.get("total_starters") or len(scraped["results"]),
    }
    event_id = insert_event(conn, event_info)
    if not event_id:
        return 0

    imported = 0
    for row in scraped["results"]:
        dog_id, _is_new = get_or_insert_dog(conn, row["dog_name"], row["breed"], row["owner"])
        if dog_id and insert_result(conn, event_id, dog_id, row["speed"], row["points"]):
            imported += 1
    print(
        f"  {event_number}: imported {imported}/{len(scraped['results'])} "
        f"{event_info['event_name']} {event_info['city']} {event_info['state']} {event_date}",
        flush=True,
    )
    return imported


def existing_event_numbers(conn):
    cursor = conn.cursor()
    cursor.execute(f"SELECT EventNumber FROM [{SCHEMA}].[Events]")
    return {str(row[0]).strip() for row in cursor.fetchall()}


def recent_club_codes(conn):
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT DISTINCT SUBSTRING(EventNumber, 5, 4)
        FROM [{SCHEMA}].[Events]
        WHERE Year IN (2024, 2025, 2026)
          AND LEN(EventNumber) >= 8
        """
    )
    return sorted({str(row[0]).strip() for row in cursor.fetchall() if row[0]})


def sequences_to_probe(conn, year, club, max_seq):
    """Missing sequence numbers for one year+club, including clubs with no rows."""
    cursor = conn.cursor()
    prefix = f"{year}{club}"
    cursor.execute(
        f"""
        SELECT EventNumber FROM [{SCHEMA}].[Events]
        WHERE EventNumber LIKE ?
        """,
        prefix + "%",
    )
    have = set()
    for (number,) in cursor.fetchall():
        number = str(number).strip()
        if len(number) >= 10 and number[8:].isdigit():
            have.add(int(number[8:]))
    upper = max(max_seq, max(have) + 4) if have else max_seq
    return [seq for seq in range(1, upper + 1) if seq not in have]


def discover_and_import(conn, years, max_seq):
    known = existing_event_numbers(conn)
    clubs = recent_club_codes(conn)
    candidates = []
    for year in years:
        for club in clubs:
            for seq in sequences_to_probe(conn, year, club, max_seq):
                event_number = f"{year}{club}{seq:02d}"
                if event_number not in known:
                    candidates.append(event_number)

    print(
        f"Probing {len(candidates)} event numbers "
        f"({len(clubs)} clubs, years {years}, max seq {max_seq})",
        flush=True,
    )
    imported_events = 0
    imported_results = 0
    hits = []
    for idx, event_number in enumerate(candidates, 1):
        if idx % 100 == 0 or idx == 1:
            print(f"[{idx}/{len(candidates)}] probing {event_number}...", flush=True)
        kind, event_date, starters, err = classify_results_page(event_number)
        if kind == "results":
            print(f"  HIT {event_number} {event_date} starters={starters}", flush=True)
            hits.append(event_number)
            imported_results += import_event_number(conn, event_number, event_date)
            imported_events += 1
        elif kind == "error" and err:
            print(f"  {event_number}: error {err}", flush=True)
    print(
        f"Discover done. New events with results: {imported_events}. "
        f"Rows inserted: {imported_results}. Hits: {hits}",
        flush=True,
    )
    return imported_events, imported_results


def main():
    parser = argparse.ArgumentParser(
        description="Import Fast CAT results that never appeared on the AKC calendar"
    )
    parser.add_argument(
        "--events",
        help="Comma-separated event numbers to import",
    )
    parser.add_argument(
        "--discover-years",
        help="Comma-separated years to probe from known club codes (e.g. 2025,2026)",
    )
    parser.add_argument(
        "--max-seq",
        type=int,
        default=24,
        help="Highest event sequence to probe for a club-year with no known events",
    )
    args = parser.parse_args()
    if not args.events and not args.discover_years:
        parser.error("Provide --events and/or --discover-years")

    conn = get_db_connection()
    try:
        if args.events:
            for event_number in [item.strip() for item in args.events.split(",") if item.strip()]:
                print(f"Importing {event_number}...", flush=True)
                import_event_number(conn, event_number)
        if args.discover_years:
            years = [int(item.strip()) for item in args.discover_years.split(",") if item.strip()]
            discover_and_import(conn, years, args.max_seq)
    finally:
        conn.close()
        print("Database connection closed.", flush=True)


if __name__ == "__main__":
    sys.exit(main() or 0)
