"""Append validated Drive carousels. Never publish or move existing entries."""
import json
from datetime import date, datetime, timedelta
from functools import lru_cache

from . import drive, music, publish
from .queue import QUEUE, TZ

START = date(2026, 12, 17)
HOURS = {1: 15, 2: 17, 3: 19}


def reserve(items, state, day, slot, now):
    key = f"{day}#{slot}"
    if key in state or any((x["date"], x["slot"]) == (str(day), slot) for x in items):
        return
    occupied = {x["at"] for x in items}
    for k in state:
        if k.endswith(f"#{slot}") and not any(f"{x['date']}#{x['slot']}" == k for x in items):
            occupied.add(f"{k.split('#')[0]} {HOURS[slot]}:00")
    for offset in range(31):
        target = max(now.date(), day) + timedelta(days=offset)
        at = f"{target} {HOURS[slot]}:00"
        if at not in occupied and datetime.fromisoformat(at).replace(tzinfo=TZ) > now + timedelta(minutes=30):
            return dict(date=str(day), slot=slot, at=at)
    raise RuntimeError("No free time for " + key)


def validate(day, slot):
    assets, caption, files = publish.fetch_post(day, slot)
    if not caption.strip() or len(files) != len(assets.images):
        raise ValueError("Incomplete post")
    print(day, slot, assets.title, len(files), "validated", flush=True)


def main():
    now = datetime.now(TZ)
    items = json.loads(QUEUE.read_text())
    state = json.loads(publish.STATE_FILE.read_text())
    children = lru_cache(None)(drive.Drive().list_children)
    root = children(drive.root_folder_id())
    added = errors = 0
    for delta in range(-14, 15):
        day = now.date() + timedelta(days=delta)
        if day < START:
            continue
        _, folders, _ = drive.day_posts(children, root, day)
        for slot in HOURS:
            entry = reserve(items, state, day, slot, now)
            if not entry:
                continue
            try:
                folder = drive.find_post_folder(folders, slot)
                if not folder or any(x.get("folder_id") == folder.id for x in items):
                    continue
                files = children(folder.id)
                if not files or any(not f.modified or datetime.fromisoformat(f.modified.replace("Z","+00:00")) > now - timedelta(minutes=30) for f in files):
                    continue
                assets = drive.pick_assets(folder, files, publish.CONFIG["max_carousel_items"], False)
                nums = [drive.leading_number(f.name) for f in assets.images]
                if nums[0] not in (0, 1) or len(nums) != len(set(nums)) or any("extra ones dropped" in w for w in assets.warnings):
                    raise ValueError("Check slide numbering or count")
                validate(day, slot)
                entry.update(folder_id=folder.id, folder_name=folder.name)
                items.append(entry)
                added += 1
                print("Queued", entry, flush=True)
            except Exception as exc:
                print("::warning::Review", day, slot, type(exc).__name__)
                errors += 1
    if added:
        items.sort(key=lambda i: i["at"])
        QUEUE.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n")
    print("New:", added, "Review:", errors)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
