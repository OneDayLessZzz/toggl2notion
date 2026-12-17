import os
import time

import pendulum
import requests
from dotenv import load_dotenv
from notion_client.errors import HTTPResponseError
from requests.auth import HTTPBasicAuth

import utils
from config import TAG_ICON_URL, time_properties_type_dict
from notion_helper import NotionHelper
from utils import get_icon, split_emoji_from_string

TZ = "Asia/Shanghai"
API = "https://api.track.toggl.com/api/v9"
ENTRY_LIMIT = 1000


def toggl_get(session, path, **params):
    response = session.get(f"{API}/{path}", params=params, timeout=(10, 60))
    response.raise_for_status()
    return response.json()


def fetch_window(session, start, end):
    entries = toggl_get(
        session, "me/time_entries",
        start_date=start.to_iso8601_string(), end_date=end.to_iso8601_string(),
    )
    if not isinstance(entries, list):
        raise ValueError("Unexpected Toggl response")
    if len(entries) < ENTRY_LIMIT:
        return entries
    # The API can silently truncate the oldest entries. Split before writing.
    seconds = end.int_timestamp - start.int_timestamp
    if seconds <= 1:
        raise ValueError("Too many entries for one second")
    middle = start.add(seconds=seconds // 2)
    return fetch_window(session, start, middle) + fetch_window(session, middle, end)


def fetch_entries(session, start, end):
    entries = {}
    while start < end:
        until = min(start.add(days=14), end)
        for entry in fetch_window(session, start, until):
            # Adjacent windows can return the same boundary entry.
            if entry.get("stop") and entry.get("project_id") and not entry.get("server_deleted_at"):
                entries[entry["id"]] = entry
        start = until
    return sorted(entries.values(), key=lambda row: pendulum.parse(row["start"]))


def sync_start(notion, now):
    first = now.subtract(days=90)
    result = notion.query(
        database_id=notion.time_database_id,
        filter={"and": [
            {"property": "Id", "number": {"is_not_empty": True}},
            {"property": "时间", "date": {"is_not_empty": True}},
        ]},
        sorts=[{"property": "时间", "direction": "descending"}],
        page_size=1,
    )
    if not result["results"]:
        return first
    latest = result["results"][0]["properties"]["时间"]["date"]["start"]
    # Revisit the last two days for overlapping and recently stopped timers.
    last = pendulum.parse(latest, tz=TZ).in_timezone(TZ)
    return max(first, min(last, now).subtract(days=2).start_of("day"))


def existing_ids(notion, entries):
    # Query by stable Toggl ID, even when the user edited the date in Notion.
    seen = set()
    for offset in range(0, len(entries), 40):
        conditions = [
            {"property": "Id", "number": {"equals": entry["id"]}}
            for entry in entries[offset:offset + 40]
        ]
        cursor = None
        while True:
            response = notion.query(
                database_id=notion.time_database_id,
                filter={"or": conditions}, start_cursor=cursor, page_size=100,
            )
            for row in response["results"]:
                seen.add(row["properties"]["Id"]["number"])
            if not response["has_more"]:
                break
            cursor = response["next_cursor"]
            if not cursor:
                raise ValueError("Missing Notion cursor")
    return seen


def get_entity(session, index, task, kind, entity_id):
    if entity_id not in index:
        wid = task["workspace_id"]
        index[entity_id] = toggl_get(session, f"workspaces/{wid}/{kind}/{entity_id}")
    return index[entity_id]


def write_entry(notion, session, task, projects, clients):
    project = get_entity(session, projects, task, "projects", task["project_id"])
    emoji, name = split_emoji_from_string(project["name"])
    icon = {"type": "emoji", "emoji": emoji}
    start = pendulum.parse(task["start"])
    stop = pendulum.parse(task["stop"]).in_timezone(TZ)
    item = {
        "Id": task["id"], "标题": name, "备注": task.get("description"),
        "时间": (start.int_timestamp, stop.int_timestamp),
    }
    if task.get("tags"):
        item["标签"] = [
            notion.get_relation_id(tag, notion.tag_database_id, get_icon(TAG_ICON_URL))
            for tag in task["tags"]
        ]
    project_properties = {"金币": {"number": 1}}
    client_id = project.get("client_id") or project.get("cid")
    if client_id:
        client = get_entity(session, clients, task, "clients", client_id)
        client_emoji, client_name = split_emoji_from_string(client["name"])
        item["Client"] = [notion.get_relation_id(
            client_name, notion.client_database_id,
            {"type": "emoji", "emoji": client_emoji},
        )]
        project_properties["Client"] = utils.get_relation(item["Client"])
    item["Project"] = [notion.get_relation_id(
        name, notion.project_database_id, icon, properties=project_properties,
    )]
    properties = utils.get_properties(item, time_properties_type_dict)
    notion.get_date_relation(properties, stop)
    parent = {"database_id": notion.time_database_id, "type": "database_id"}
    notion.create_page(parent=parent, properties=properties, icon=icon)


def insert_to_notion(notion, session, now, dry_run=False):
    if not notion.time_database_id:
        raise ValueError("Time database not found")
    entries = fetch_entries(session, sync_start(notion, now), now)
    seen = existing_ids(notion, entries)
    pending = [task for task in entries if task["id"] not in seen]
    print(f"Eligible: {len(entries)}, existing: {len(entries) - len(pending)}, pending: {len(pending)}")
    if dry_run or not pending:
        return 0

    projects = {p["id"]: p for p in toggl_get(session, "me/projects", include_archived="true")}
    clients = {}
    if any(p.get("client_id") or p.get("cid") for p in projects.values()):
        clients = {c["id"]: c for c in toggl_get(session, "me/clients")}
    for i, task in enumerate(pending, 1):
        write_entry(notion, session, task, projects, clients)
        if i % 100 == 0:
            print(f"Created: {i}/{len(pending)}")
        time.sleep(0.35)
    print(f"Created: {len(pending)}")
    # Query by ID again. Allow time for Notion to index the last writes,
    # without sending a second create request if a record is slow to appear.
    missing = pending
    for delay in (1, 5, 15):
        time.sleep(delay)
        confirmed = existing_ids(notion, missing)
        missing = [entry for entry in missing if entry["id"] not in confirmed]
        if not missing:
            print(f"Verified in Notion: {len(pending)}")
            return len(pending)
    print(f"Unconfirmed: {len(missing)}")
    raise RuntimeError("Notion read-back incomplete")


def main():
    load_dotenv()
    with requests.Session() as session:
        session.auth = HTTPBasicAuth(os.environ["EMAIL"].strip(), os.environ["PASSWORD"].strip())
        insert_to_notion(NotionHelper(), session, pendulum.now(TZ), os.getenv("DRY_RUN") == "1")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # This repository has public Actions logs. Never dump response bodies or notes.
        status = getattr(getattr(error, "response", None), "status_code", None)
        service = "Toggl" if isinstance(error, requests.RequestException) else "Sync"
        if isinstance(error, HTTPResponseError):
            service, status = "Notion", error.status
        raise SystemExit(f"{service} failed: {type(error).__name__}, HTTP {status or 'n/a'}") from None
