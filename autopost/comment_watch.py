"""Incremental scans. Keep only IDs, timestamps and counts, never comment text."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json

VILNIUS = ZoneInfo("Europe/Vilnius")
REVIEW = {"unclear sentence", "unanswered question", "criticism", "no match", "unknown author"}
REOPEN = {"baseline", "too old", "unanswered question", "unclear sentence", "no match", "unknown author"}
SKIP = {"spam", "debate", "empty", "friend tag", "tag only"}


def select(ig, state, cfg, now, likes_path):
    count = cfg['watch_posts']
    posts = list(ig.edge(f"{ig.user_id}/media", fields="id,permalink,timestamp,comments_count,media_type",
                         limit=50, max_items=count))
    recent = {m['id']: m for m in posts}
    popular = set()
    if likes_path.exists():
        popular.update(json.loads(likes_path.read_text()).get('notified', {}))
    # Every six hours include all media posted in the comment window.
    if not state.get('indexed') or now - datetime.fromisoformat(state['indexed']) >= timedelta(hours=6):
        extra = [m["id"] for m in posts]
        if len(posts) == count:
            for m in ig.edge(f"{ig.user_id}/media", fields="id,timestamp", limit=50):
                if m.get('timestamp') and datetime.fromisoformat(m['timestamp']) < now - timedelta(days=cfg['max_comment_age_days']):
                    break
                if m['id'] not in recent:
                    extra.append(m['id'])
        state.update(indexed=now.isoformat(), extra=extra)
    pool = dict(recent)
    for mid in sorted(popular.union(state.get('extra', []))):
        pool.setdefault(mid, {'id': mid})
    # Keep carousels in rotation even after reels push them out of /media.
    published = likes_path.with_name("published.json")
    if published.exists():
        for info in json.loads(published.read_text()).values():
            if not info.get("media_id") or int(info.get("images") or 0) < 2:
                continue
            mid = str(info["media_id"])
            item = pool.setdefault(mid, {"id": mid})
            item.setdefault("permalink", info.get("permalink", ""))
            item["media_type"] = "CAROUSEL_ALBUM"
    albums = {mid for mid, m in pool.items() if m.get("media_type") == "CAROUSEL_ALBUM"}
    state["carousel_ids"] = sorted(albums)
    scans = state.setdefault('scans', {})
    for mid in list(scans):
        if mid not in pool:
            del scans[mid]
    due = []
    # Revisit the verified matches and incomplete author lookups once after migration.
    revisit = {"17946327117385513", "18035192573681897", "18136534753806587",
               "18133900027650527", "18196159804410632", "18221787514357772"}
    retry_index = {"18080434808453953", "18085958408410793", "18124188403903331",
                   "18503370958097784", "18632089015045802"}
    unavailable = state.setdefault("unavailable_albums", {})
    for mid in list(unavailable):
        if mid in recent or mid not in albums:
            del unavailable[mid]
    for mid, m in pool.items():
        prev = scans.get(mid, {})
        if mid in unavailable:
            if now < datetime.fromisoformat(unavailable[mid]['retry_at']):
                continue
        if mid in revisit | retry_index and not prev.get("verified_v2"):
            due.append((-2 if mid in revisit else -1, "", False, mid))
            continue
        if m.get('comments_count') == 0:
            scans[mid] = {'at': now.isoformat(), 'count': 0, 'unanswered': 0, 'excluded': 0}
            continue
        changed = m.get('comments_count') != prev.get('count')
        age = now - datetime.fromisoformat(prev['at']) if prev else timedelta.max
        album = mid in albums
        interval = 20 if album and mid in recent else 45 if mid in recent or mid in popular else 360
        if changed or age >= timedelta(minutes=interval) or prev.get('retry'):
            urgent = changed or prev.get('retry', False)
            rank = 0 if urgent and album else 1 if album else 2 if urgent else 3
            due.append((rank, prev.get('at',''), mid not in recent, mid))
    due.sort()
    size = cfg['batch_posts']
    # Preserve a rotating slot for old albums and one for other media.
    reserved = []
    for group in (albums, pool.keys()-albums):
        candidates = [row for row in due if row[-1] in group]
        if candidates and len(reserved) < size-1:
            reserved.append(min(candidates, key=lambda row: (row[1],row[0],row[2],row[3])))
    chosen = (due[:size] if due and due[0][0] < 0 else
              [row for row in due if row not in reserved][:size-len(reserved)] + reserved)
    selected = [pool[row[-1]] for row in sorted(chosen)]
    state['coverage'] = dict(latest=len(recent), older_popular=len(popular-set(recent)),
                             tracked=len(pool), queued=len(due)-len(selected))
    return selected


def audit(state, now):
    scans = list(state['scans'].values())
    fresh = [x for x in scans if now-datetime.fromisoformat(x['at']) < timedelta(days=1) and not x.get('error')]
    summary = dict(state['coverage'], checked=now.isoformat(), scanned_24h=len(fresh),
                   unverified=state['coverage']['tracked']-len(fresh),
                   unanswered=sum(x['unanswered'] for x in fresh),
                   excluded=sum(x['excluded'] for x in fresh))
    ids = state.get('carousel_ids', [])
    verified = [state['scans'][mid] for mid in ids if mid in state['scans']
                and not state['scans'][mid].get("error")
                and now-datetime.fromisoformat(state['scans'][mid]['at']) < timedelta(days=1)]
    summary['carousels'] = dict(tracked=len(ids), scanned_24h=len(verified),
        inaccessible=len(state.get("unavailable_albums", {})),
        unverified=len(ids)-len(verified), unanswered=sum(x['unanswered'] for x in verified),
        review=sum(x.get('review',0) for x in verified),
        pending=sum(bool(state['scans'].get(mid,{}).get('retry')) for mid in ids),
        sent_this_run=state.get('carousel_sent',0))
    state['audit'] = summary
    days = state.setdefault('daily', {})
    days[now.astimezone(VILNIUS).date().isoformat()] = summary
    state['daily'] = dict(sorted(days.items())[-31:])
    print('COMMENT AUDIT', json.dumps(summary))
