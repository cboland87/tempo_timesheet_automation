import os
import csv
import time
import requests
from datetime import datetime, timedelta
import urllib3

# ----------------------------
# Corporate SSL interception (Zscaler/etc.)
# ----------------------------
VERIFY_SSL = os.getenv("VERIFY_SSL", "false").lower() in ("1", "true", "yes")
if not VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ----------------------------
# Required environment variables
# ----------------------------
TEMPO_TOKEN = os.getenv("TEMPO_TOKEN")          # Tempo API token (Bearer)
JIRA_EMAIL = os.getenv("JIRA_EMAIL")            # Your Atlassian/Jira email
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN")    # Jira API token
ACCOUNT_ID = os.getenv("JIRA_ACCOUNT_ID", "712020:9d69f5e6-0147-41d2-bded-a7edf8dce31c")

# ----------------------------
# Endpoints
# ----------------------------
TEMPO_BASE = "https://api.tempo.io/4/worklogs"
JIRA_ISSUE_API = "https://sagicorjira.atlassian.net/rest/api/3/issue"

TEMPO_HEADERS = {
    "Authorization": f"Bearer {TEMPO_TOKEN}",
    "Content-Type": "application/json"
}

# ----------------------------
# Optional: Work Attribute for Account (ONLY if your Tempo setup requires it)
# If you don't know this, leave it blank and we won't send attributes.
# Example (if your system uses an attribute key like "_Account_"):
#   TEMPO_ACCOUNT_ATTRIBUTE_KEY=_Account_
#   TEMPO_ACCOUNT_ATTRIBUTE_VALUE=SLIC
# ----------------------------
ACCOUNT_ATTR_KEY = os.getenv("TEMPO_ACCOUNT_ATTRIBUTE_KEY", "").strip()
# We will use the CSV column "account_value" as the attribute value if key is provided.

# ----------------------------
# Helpers
# ----------------------------
WEEKDAY_TO_OFFSET = {
    "Mon": 0, "Monday": 0,
    "Tue": 1, "Tuesday": 1,
    "Wed": 2, "Wednesday": 2,
    "Thu": 3, "Thursday": 3,
    "Fri": 4, "Friday": 4,
}

def monday_of_week(d: datetime) -> datetime:
    return d - timedelta(days=d.weekday())

def parse_hhmm(hhmm: str) -> str:
    # Tempo expects HH:MM:SS
    hhmm = hhmm.strip()
    if len(hhmm) == 5:
        return f"{hhmm}:00"
    if len(hhmm) == 8:
        return hhmm
    raise ValueError(f"Bad time format: {hhmm} (expected HH:MM or HH:MM:SS)")

def jira_issue_id(issue_key: str, cache: dict) -> int:
    issue_key = issue_key.strip()
    if issue_key in cache:
        return cache[issue_key]

    url = f"{JIRA_ISSUE_API}/{issue_key}?fields=id"
    r = requests.get(url, auth=(JIRA_EMAIL, JIRA_API_TOKEN), verify=VERIFY_SSL)
    r.raise_for_status()
    issue_id = int(r.json()["id"])
    cache[issue_key] = issue_id
    return issue_id

def fetch_existing_worklogs(date_from: str, date_to: str) -> set:
    """
    Pull existing worklogs for worker in date range so we can avoid duplicates.
    Uses Tempo Cloud v4 worklogs bulk endpoint with from/to/worker filters.
    (Docs describe /4/worklogs usage and date filtering.) 
    """
    existing = set()
    offset = 0
    limit = 1000

    while True:
        params = {
            "from": date_from,
            "to": date_to,
            "worker": ACCOUNT_ID,
            "offset": offset,
            "limit": limit,
        }
        r = requests.get(TEMPO_BASE, headers=TEMPO_HEADERS, params=params, verify=VERIFY_SSL)
        r.raise_for_status()
        payload = r.json()
        results = payload.get("results", [])

        for log in results:
            # match on fields we create
            issue_id = None
            if isinstance(log.get("issue"), dict) and log["issue"].get("id") is not None:
                issue_id = int(log["issue"]["id"])

            start_date = log.get("startDate")
            start_time = log.get("startTime")
            secs = int(log.get("timeSpentSeconds", 0))
            desc = (log.get("description") or "").strip()

            existing.add((issue_id, start_date, start_time, secs, desc))

        # pagination: if fewer than limit returned, we're done
        if len(results) < limit:
            break

        offset += limit

    return existing

def read_template(csv_path: str) -> list:
    rows = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required = {"weekday", "start_time", "duration_minutes", "issue_key", "description", "account_value"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV missing columns: {missing}")

        for row in reader:
            # skip blank lines
            if not (row.get("weekday") and row.get("issue_key") and row.get("start_time")):
                continue
            rows.append(row)
    return rows

def build_payload(issue_id: int, start_date: str, start_time: str, secs: int, desc: str, account_value: str) -> dict:
    payload = {
        "authorAccountId": ACCOUNT_ID,
        "issueId": issue_id,
        "startDate": start_date,
        "startTime": start_time,
        "timeSpentSeconds": secs,
        "description": desc,
    }

    # Optional attributes for Account (only if key configured)
    if ACCOUNT_ATTR_KEY:
        payload["attributes"] = {
            ACCOUNT_ATTR_KEY: {
                "key": ACCOUNT_ATTR_KEY,
                "value": account_value
            }
        }

    return payload

def create_worklog(payload: dict) -> requests.Response:
    return requests.post(TEMPO_BASE, headers=TEMPO_HEADERS, json=payload, verify=VERIFY_SSL)

# ----------------------------
# Main runner
# ----------------------------
def run(csv_path: str, week_offset: int = 0, dry_run: bool = True):
    if not TEMPO_TOKEN:
        raise RuntimeError("Missing TEMPO_TOKEN env var.")
    if not JIRA_EMAIL or not JIRA_API_TOKEN:
        raise RuntimeError("Missing JIRA_EMAIL and/or JIRA_API_TOKEN env vars.")

    today = datetime.now()
    target_monday = monday_of_week(today) + timedelta(days=7 * week_offset)
    target_friday = target_monday + timedelta(days=4)

    date_from = target_monday.strftime("%Y-%m-%d")
    date_to = target_friday.strftime("%Y-%m-%d")

    template = read_template(csv_path)

    # Cache issueKey -> issueId
    issue_cache = {}

    # Existing worklogs to prevent duplicates
    existing = fetch_existing_worklogs(date_from, date_to)

    # Build desired worklogs
    planned = []
    for row in template:
        weekday = row["weekday"].strip()
        if weekday not in WEEKDAY_TO_OFFSET:
            raise ValueError(f"Bad weekday in CSV: {weekday}")

        start_time = parse_hhmm(row["start_time"])
        duration_min = int(row["duration_minutes"])
        secs = duration_min * 60
        issue_key = row["issue_key"].strip()
        desc = (row.get("description") or "").strip()
        account_value = (row.get("account_value") or "").strip()

        day_offset = WEEKDAY_TO_OFFSET[weekday]
        start_date = (target_monday + timedelta(days=day_offset)).strftime("%Y-%m-%d")

        issue_id = jira_issue_id(issue_key, issue_cache)

        key = (issue_id, start_date, start_time, secs, desc)
        planned.append((key, issue_key, issue_id, start_date, start_time, secs, desc, account_value))

    # Print summary
    print("\n=== Tempo Week Fill ===")
    print(f"Target week: {date_from} -> {date_to} (week_offset={week_offset})")
    print(f"Dry-run: {dry_run}")
    print(f"Template rows: {len(planned)}")
    print(f"Account attribute enabled: {bool(ACCOUNT_ATTR_KEY)}")
    print("")

    created = 0
    skipped = 0
    failed = 0

    for key, issue_key, issue_id, start_date, start_time, secs, desc, account_value in planned:
        if key in existing:
            print(f"⏭️  Skip (exists): {issue_key} {start_date} {start_time} {secs//60}m")
            skipped += 1
            continue

        payload = build_payload(issue_id, start_date, start_time, secs, desc, account_value)

        if dry_run:
            print(f"🧪 Would create: {issue_key} ({issue_id}) {start_date} {start_time} {secs//60}m")
            created += 1
            continue

        r = create_worklog(payload)

        if r.status_code in (200, 201):
            print(f"✅ Created: {issue_key} {start_date} {start_time} {secs//60}m")
            created += 1
            # add to existing so re-run in same session won't duplicate
            existing.add(key)
        else:
            print(f"❌ Failed: {issue_key} {start_date} {start_time} ({r.status_code}) {r.text}")
            failed += 1

        time.sleep(0.1)  # be nice to the API

    print("\n=== Done ===")
    print(f"Created: {created} | Skipped: {skipped} | Failed: {failed}\n")

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Fill Tempo week from a CSV template.")
    parser.add_argument("--csv", default="tempo_template.csv", help="Path to template CSV")
    parser.add_argument("--week-offset", type=int, default=0, help="0=current week, 1=next week, -1=previous week")
    parser.add_argument("--apply", action="store_true", help="Actually create worklogs (default is dry-run)")
    args = parser.parse_args()

    run(csv_path=args.csv, week_offset=args.week_offset, dry_run=(not args.apply))
