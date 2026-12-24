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
    posts = list(ig.edge(f"{ig.user_id}/media", fields="id,permalink,timestamp,comments_count",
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
    scans = state.setdefault('scans', {})
    for mid in list(scans):
        if mid not in pool:
            del scans[mid]
    due = []
    for mid, m in pool.items():
        prev = scans.get(mid, {})
        if m.get('comments_count') == 0:
            scans[mid] = {'at': now.isoformat(), 'count': 0, 'unanswered': 0, 'excluded': 0}
            continue
        changed = m.get('comments_count') != prev.get('count')
        age = now - datetime.fromisoformat(prev['at']) if prev else timedelta.max
        priority = mid in popular or mid in recent
        if changed or age >= timedelta(minutes=45 if priority else 360) or prev.get('retry'):
            due.append((not (changed or prev.get('retry')), prev.get('at',''), mid not in recent, mid))
    selected = [pool[mid] for *_, mid in sorted(due)[:cfg['batch_posts']]]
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
    state['audit'] = summary
    days = state.setdefault('daily', {})
    days[now.astimezone(VILNIUS).date().isoformat()] = summary
    state['daily'] = dict(sorted(days.items())[-31:])
    print('COMMENT AUDIT', json.dumps(summary))
