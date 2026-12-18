"""Publish one day's post (date + slot) from Google Drive to Instagram as a carousel.

    python -m autopost.publish --cron "2 17 * * *"            # what the schedule runs
    python -m autopost.publish --date 2026-10-21 --slot 1      # a specific post
    python -m autopost.publish --date 2026-10-21 --slot 1 --dry-run --preview-dir out/

--dry-run does everything except upload and publish: it downloads the images,
converts them, cleans the caption, picks the song and writes a preview.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

from . import captions, drive, images, music, schedule
from .instagram import Instagram, InstagramError
from .notify import notify
from .cover_guard import borders

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())
STATE_FILE = ROOT / "state" / "published.json"


def post_key(day: date, slot: int) -> str:
    return f"{day.isoformat()}#{slot}"


# ---- media hosting: an orphan git branch served by raw.githubusercontent ----

def host_images(files: list[Path], subdir: str) -> list[str]:
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = CONFIG["media_branch"]
    work = Path(tempfile.mkdtemp(prefix="media-"))
    token = os.environ["GITHUB_TOKEN"]
    remote = f"https://x-access-token:{token}@github.com/{repo}.git"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)

    git("init", "-q")
    git("checkout", "-q", "--orphan", branch)
    git("config", "user.name", "autopost")
    git("config", "user.email", "autopost@users.noreply.github.com")
    (work / subdir).mkdir(parents=True)
    for f in files:
        shutil.copy(f, work / subdir / f.name)
    git("add", ".")
    git("commit", "-q", "-m", f"media for {subdir}")
    # Only the current post lives on this branch; older media is not needed
    # once Instagram has copied it.
    git("push", "-q", "--force", remote, f"{branch}:{branch}")

    urls = [f"https://raw.githubusercontent.com/{repo}/{branch}/{subdir}/{f.name}" for f in files]
    deadline = time.time() + 90
    for u in urls:
        while True:
            r = requests.head(u, timeout=20)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/jpeg"):
                break
            if time.time() > deadline:
                raise RuntimeError(f"hosted image not reachable: {u} ({r.status_code})")
            time.sleep(3)
    return urls


# ---- main -------------------------------------------------------------------

def resolve_target(args) -> tuple[date, int] | None:
    if args.date:
        if not args.slot:
            sys.exit("--date needs --slot")
        return date.fromisoformat(args.date), int(args.slot)
    if args.cron:
        when = schedule.intended_utc(args.cron, datetime.now(timezone.utc))
        return schedule.slot_for(when, CONFIG["slots"], CONFIG["timezone"])
    if args.auto:
        return schedule.slot_for(datetime.now(timezone.utc), CONFIG["slots"], CONFIG["timezone"])
    sys.exit("give --cron, --auto or --date/--slot")


def fetch_post(day: date, slot: int):
    d = drive.Drive()
    warnings: list[str] = []
    queue = music.load_json(ROOT / "trigger" / "queue.json", [])
    entry = next((x for x in queue if x["date"] == day.isoformat() and x["slot"] == slot), {})
    if entry.get("folder_id"):
        post_folder = drive.DriveFile(entry["folder_id"], entry["folder_name"], drive.FOLDER_MIME)
    else:
        day_folder, day_kids, w = drive.day_posts(d.list_children, d.list_children(drive.root_folder_id()), day)
        warnings += w
        if not day_folder:
            raise RuntimeError(f"no day folder '{day.day}.{day.month:02d}.{day.year}' in the Instagram folder")
        post_folder = drive.find_post_folder(day_kids, slot)
        if not post_folder:
            raise RuntimeError(f"no post folder starting with '{slot:02d}_' in {day_folder.name}")
    key = post_key(day, slot)
    assets = drive.pick_assets(post_folder, d.list_children(post_folder.id), CONFIG["max_carousel_items"],
                               require_caption=captions.override_for(key) is None)
    assets.warnings = warnings + assets.warnings
    skip = music.load_json(ROOT / "review" / "skip.json", {}).get(post_key(day, slot), [])
    if skip:
        before = len(assets.images)
        assets.images = [f for f in assets.images if f"{drive.leading_number(f.name):02d}" not in
                         {str(s).zfill(2) for s in skip}]
        assets.warnings.append(f"removed by review: {sorted(skip)} ({before} -> {len(assets.images)} images)")
        if len(assets.images) < 2:
            raise RuntimeError("fewer than 2 images left after review removals")
    caption = captions.caption_for(key, assets, d.download)
    originals = []
    for f in assets.images:
        data = None
        for _ in range(3):  # Drive downloads occasionally arrive cut short
            try:
                data = d.download(f.id)
                if images.check_decodable(data) == "end-cut":
                    assets.warnings.append(f"{f.name}: file end missing in Drive, picture complete, used")
                break
            except Exception:
                data = None
        if data is None:
            assets.warnings.append(f"BROKEN FILE in Drive, left out: {f.name}")
        else:
            originals.append((f.name, data))
    if len(originals) < 2:
        raise RuntimeError("fewer than 2 readable images")
    return assets, caption, originals


def convert_all(originals, out_dir: Path, pad_to: str | None) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, data in originals:
        jpg, _ = images.to_instagram_jpeg(
            data, CONFIG["image_max_width"], CONFIG["jpeg_quality"], pad_to=pad_to
        )
        p = out_dir / (Path(name).stem + ".jpg")
        p.write_bytes(jpg)
        paths.append(p)
    return paths


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cron")
    ap.add_argument("--auto", action="store_true",
                    help="use the current time: publish if now is inside a posting slot (for external triggers)")
    ap.add_argument("--date")
    ap.add_argument("--slot")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="publish even if state says it is done")
    ap.add_argument("--validate", action="store_true",
                    help="upload to Instagram and build the carousel, but stop before publishing")
    ap.add_argument("--preview-dir", default="preview")
    args = ap.parse_args(argv)

    if (args.cron or args.auto) and CONFIG.get("publishing_paused"):
        print("publishing is paused (config.json: publishing_paused); scheduled run does nothing")
        return 0

    if (args.cron or args.auto) and not os.environ.get("IG_ACCESS_TOKEN"):
        print("IG_ACCESS_TOKEN is not set yet: setup not finished, skipping scheduled run")
        return 0

    target = resolve_target(args)
    if not target:
        print("this run does not fall on a posting slot; nothing to do")
        return 0
    day, slot = target
    key = post_key(day, slot)
    state = music.load_json(STATE_FILE, {})
    if key in state and not args.force and not args.dry_run and not args.validate:
        print(f"{key} already published: {state[key].get('permalink')}")
        return 0

    holds_file = STATE_FILE.with_name("cover_holds.json")
    holds = music.load_json(holds_file, {})
    if key in holds and not args.dry_run:
        print(f"{key} held for cover review")
        return 0
    try:
        assets, caption, originals = fetch_post(day, slot)
    except Exception as e:
        notify(f"⚠️ Instagram {key}: could not read the post from Drive.\n{e}")
        raise

    library = music.load_json(ROOT / "music" / "library.json", [])
    plan = music.load_json(ROOT / "music" / "plan.json", {})
    others = {k: v for k, v in state.items() if k != key}
    song, song_index, why = music.pick_song(key, library, plan, others)

    work = Path(args.preview_dir) / key.replace("#", "_slot")
    jpgs = convert_all(originals, work, pad_to=None)

    bars = borders(jpgs[0])
    if bars:
        detail = ", ".join(f"{side} {percent}%" for side, percent in bars.items())
        if args.dry_run:
            print("COVER BLOCKED", key, detail)
            return 1
        row = next((x for x in music.load_json(ROOT / "trigger/queue.json", [])
                    if post_key(date.fromisoformat(x["date"]), x["slot"]) == key), {})
        link = "https://drive.google.com/drive/folders/" + row["folder_id"] if row.get("folder_id") else ""
        holds[key] = dict(at=row.get("at"), title=assets.title, file=jpgs[0].name,
                          borders=bars, folder=link, checked=datetime.now(timezone.utc).isoformat())
        holds_file.parent.mkdir(parents=True, exist_ok=True)
        holds_file.write_text(json.dumps(holds, ensure_ascii=False, indent=2) + "\n")
        notify(f"⛔ Karuselė „{assets.title}“ ({row.get('at') or key}) sulaikyta. "
               f"Viršelyje {jpgs[0].name} aptiktos juodos juostos ({detail}). "
               f"Pakeisk viršelį ir po patikros suplanuok iš naujo. {link}")
        return 0

    summary = {
        "post": key,
        "folder": assets.folder_name,
        "title": assets.title,
        "images": [p.name for p in jpgs],
        "caption": caption,
        "song": song,
        "song_reason": why,
        "warnings": assets.warnings,
    }
    (work / "caption.txt").write_text(caption + "\n", encoding="utf-8")
    (work / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))

    if args.dry_run:
        print(f"\nDRY RUN: nothing published. Preview in {work}")
        return 0

    ig = Instagram(os.environ["IG_ACCESS_TOKEN"], os.environ.get("IG_USER_ID") or "me", CONFIG["graph_api_base"])
    if ig.user_id == "me":
        ig.user_id = str(ig.me()["user_id"])

    # Safety net if a previous run published but could not save state.
    for m in ([] if args.validate else ig.recent_media(10)):
        if (m.get("caption") or "").strip() == caption.strip():
            print(f"identical caption already on the account: {m.get('permalink')}; not posting again")
            state[key] = {"media_id": m["id"], "permalink": m.get("permalink"), "song": song,
                          "song_index": song_index, "recovered": True}
            STATE_FILE.parent.mkdir(exist_ok=True)
            STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))
            return 0

    subdir = f"{key.replace('#', '_slot')}_{int(time.time())}"
    try:
        urls = host_images(jpgs, subdir)
        try:
            children = [ig.create_carousel_item(u) for u in urls]
        except InstagramError as e:
            if not e.is_aspect_ratio:
                raise
            print(f"aspect ratio rejected ({e}); retrying padded to {CONFIG['fallback_aspect']}")
            jpgs = convert_all(originals, work / "padded", pad_to=CONFIG["fallback_aspect"])
            urls = host_images(jpgs, subdir + "_padded")
            children = [ig.create_carousel_item(u) for u in urls]
        for c in children:
            ig.wait_ready(c)
        carousel = ig.create_carousel(children, caption)
        ig.wait_ready(carousel)
        if args.validate:
            msg = (f"🧪 Testas OK: {assets.title} ({len(children)} nuotr.) pilnai paruoštas Instagram'e, "
                   "bet NEpublikuotas. Juodraštis niekur nematomas ir išsitrins per 24 val.")
            notify(msg)
            return 0
        media_id = ig.publish(carousel)
        link = ig.permalink(media_id)
    except Exception as e:
        what = "test (validate)" if args.validate else "publish"
        notify(f"❌ Instagram {key} ({assets.title}) {what} FAILED.\n{e}")
        raise

    state[key] = {
        "media_id": media_id,
        "permalink": link,
        "title": assets.title,
        "images": len(jpgs),
        "song": song,
        "song_index": song_index,
        "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))

    msg = f"✅ Išėjo: {assets.title} ({len(jpgs)} nuotr.)\n{link}"
    if song:
        msg += f"\n\n🎵 Pridėk dainą ({why}):\n{song}\n(telefone: ⋯ → Edit → Add music → Saved)"
    else:
        msg += f"\n\n🎵 {why}"
    msg += "\n\n🙈 Paslėpk like'us: ⋯ → Hide like count\n📲 Istorija: po postu ➤ Share → Add to story"
    if assets.warnings:
        msg += "\n\n⚠️ " + "\n⚠️ ".join(assets.warnings)
    notify(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
