"""Reply to comments under the account's own posts, using the templates in replies/templates.json.

Runs every 5 minutes. For each configured recent post it pages through comments and,
for comments not handled yet:

  * skips our own comments, spam, and comments we (or a person on the team)
    already replied to;
  * matches the text against the templates (first two matches, in file order)
    and replies "@username <template>";
  * if nothing matches but it is praise, replies with a short thank-you;
  * customer-issue templates (damaged, order status, returns...) and questions
    nothing matched are also sent to Discord for a person to follow up.

Recheck eligible historical comments within the configured window.

    python -m autopost.comments            # live
    python -m autopost.comments --dry-run  # print what it would reply, change nothing
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .instagram import Instagram, InstagramError
from .notify import notify
from . import comment_watch as watch

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())
STATE_FILE = ROOT / "state" / "comments.json"
TEMPLATES_FILE = ROOT / "replies" / "templates.json"
SITE = "successhuntersprints.com"


# ---- matching (pure, unit-tested) -------------------------------------------------

def _compile(patterns: list[str]) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in patterns]


class Matcher:
    def __init__(self, data: dict):
        self.templates = [(t, _compile(t["triggers"])) for t in data["templates"]]
        praise = data.get("praise", {})
        self.praise_on = praise.get("enabled", False)
        self.praise = _compile(praise.get("triggers", []))
        self.praise_replies = praise.get("replies", [])
        self.spam = _compile(data.get("spam", []))
        emoji = data.get("emoji_only", {})
        self.emoji_replies = emoji.get("replies", []) if emoji.get("enabled", False) else []
        agreement = data.get("agreement", {})
        self.agreement = _compile(agreement.get("triggers", []))
        self.agreement_replies = agreement.get("replies", [])
        self.criticism = _compile(data.get("criticism", {}).get("triggers", []))

    def is_agreement(self, text: str) -> bool:
        return bool(self.agreement_replies) and any(p.search(text) for p in self.agreement)

    def is_criticism(self, text: str) -> bool:
        return any(p.search(text) for p in self.criticism)

    def is_emoji_only(self, text: str) -> bool:
        t = text.strip()
        return bool(self.emoji_replies) and bool(t) and not re.search(r"\w", t)

    def is_spam(self, text: str) -> bool:
        return any(p.search(text) for p in self.spam)

    def templates_for(self, text: str, limit: int = 2) -> list[dict]:
        hits = [t for t, pats in self.templates if any(p.search(text) for p in pats)]
        excluded = {x for t in hits for x in t.get("excludes", [])}
        hits = [t for t in hits if t["id"] not in excluded]
        if hits and hits[0].get("alert"):
            return hits[:1]  # a customer issue gets its own focused answer
        return hits[:limit]

    def is_praise(self, text: str) -> bool:
        return self.praise_on and any(p.search(text) for p in self.praise)


def combine(templates: list[dict]) -> str:
    """Join template replies; the shop link appears only once."""
    parts: list[str] = []
    site_seen = False
    for t in templates:
        lines = []
        for para in t["reply"].split("\n\n"):
            if SITE in para and site_seen and para.strip().lower().startswith(
                ("explore", "check", "shop", "you can find", "successhuntersprints")
            ):
                continue
            lines.append(para)
        text = "\n\n".join(lines)
        site_seen = site_seen or SITE in text
        if text.strip():
            parts.append(text)
    # "link in bio" once, at the end
    for i in range(len(parts) - 1):
        if "link in bio" in parts[-1]:
            parts[i] = re.sub(r"\s*link in bio 👀$", "", parts[i]).rstrip()
    return "\n\n".join(p for p in parts if p)


MENTION = re.compile(r"@[\w.]+")
OWN_MENTION = re.compile(r"@successhunters[\w.]*", re.I)


REQUEST = re.compile(r"\?|\b(order|package|refund|help|contact|email|issue|problem|missing|wrong)\b", re.I)


def decide(text: str, matcher: Matcher, rng: random.Random) -> tuple[str | None, list[str], bool, str]:
    """Return (reply or None, template ids, alert, reason).

    @mentions are removed first, so "@successhunters.prints 🫡" counts as emoji only
    and a bare "@friend" tag is skipped.
    """
    if matcher.is_spam(text):
        return None, [], False, "spam"
    text = OWN_MENTION.sub(" ", text)
    had_mention = bool(MENTION.search(text))  # someone else is tagged
    text = MENTION.sub(" ", text).strip()
    if not text:
        return None, [], False, "tag only" if had_mention else "empty"
    if re.fullmatch(r"[?!., …]+", text):
        return None, [], True, "unanswered question"
    if matcher.is_emoji_only(text):
        return rng.choice(matcher.emoji_replies), ["emoji"], False, "emoji"
    if re.search(r"\w\s*(>|<)\s*\w|\bvs\.?\b|better than|\bover\b.*\?", text, re.I):
        return None, [], False, "debate"  # fans arguing who is better: stay out
    hits = matcher.templates_for(text)
    # "DM us your order number" only for a real request. A friendly or unclear
    # comment never gets it; it falls through to thanks / emoji / a person.
    hits = [t for t in hits if not t.get("requires_request") or REQUEST.search(text)]
    if hits and hits[0].get("alert"):  # customer issue first, even inside praise
        return combine(hits), [t["id"] for t in hits], True, "template"
    if matcher.is_criticism(text):
        return None, [], True, "criticism"
    if hits:
        # Only use approved copy, including for expanded shipping triggers.
        parts = hits
        if any(t["id"] == "usa" for t in hits):
            parts = [t for t in hits if t["id"] != "worldwide"]
        return combine(parts), [t["id"] for t in hits], any(t.get("alert") for t in hits), "template"
    if matcher.is_agreement(text):
        return rng.choice(matcher.agreement_replies), ["agreement"], False, "agreement"
    if matcher.is_praise(text):
        if len(re.findall(r"[^\W\d_]{2,}", text)) < 4 and matcher.emoji_replies:
            # short hype ("fire 🔥", "love it 😍") -> one emoji, like the account always did
            return rng.choice(matcher.emoji_replies), ["emoji"], False, "emoji"
        return rng.choice(matcher.praise_replies), ["praise"], False, "praise"
    if "?" in text:
        return None, [], True, "unanswered question"
    if had_mention:
        # friends talking to each other ("@sam you need this") -> stay out of it
        return None, [], False, "friend tag"
    if len(re.findall(r"[^\W\d_]{2,}", text)) >= 4:
        # a full sentence we don't understand (opinion, jab, sarcasm): an emoji can
        # read as agreeing with it, so stay quiet and let a person decide
        return None, [], True, "unclear sentence"
    if matcher.emoji_replies:  # short leftovers get one of our emoji
        return rng.choice(matcher.emoji_replies), ["emoji"], False, "emoji"
    return None, [], False, "no match"


# ---- state ------------------------------------------------------------------------

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {"initialized": False, "seen": {}}


def save_state(state: dict) -> None:
    # forget comments older than 45 days
    cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v.get("ts", "9") >= cutoff}
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False))


# ---- main -------------------------------------------------------------------------

REPORT: list[str] = []


def out(line: str = "") -> None:
    print(line)
    REPORT.append(line)


def ours(rows, ig):
    return any((r.get("username") or (r.get("from") or {}).get("username") or "").lower() == "successhunters.prints"
               or str((r.get("from") or {}).get("id")) == ig.user_id for r in rows)


def full_thread(ig, cid):
    try:
        replies = list(ig.edge(f"{cid}/replies", fields="id,username,from{id,username}", limit=50))
    except InstagramError:
        replies = list(ig.edge(f"{cid}/replies", fields="id,username", limit=50))
    if ours(replies, ig):
        return replies
    for r in replies:
        if not (r.get("username") or (r.get("from") or {}).get("username") or (r.get("from") or {}).get("id")):
            if r.get("id"):
                r.update(ig._call("GET", r["id"], fields="id,username,from{id,username}"))
            if not (r.get("username") or (r.get("from") or {}).get("username") or (r.get("from") or {}).get("id")):
                raise InstagramError("unidentified reply author")
    return replies


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if not os.environ.get("IG_ACCESS_TOKEN"):
        print("IG_ACCESS_TOKEN not set; skipping")
        return 0
    cfg = CONFIG.get("comments", {})
    if not cfg.get("enabled", True) and not args.dry_run:
        print("comment replies disabled in config.json")
        return 0

    matcher = Matcher(json.loads(TEMPLATES_FILE.read_text()))
    ig = Instagram(os.environ["IG_ACCESS_TOKEN"], os.environ.get("IG_USER_ID") or "me", CONFIG["graph_api_base"])
    me = ig.me()
    ig.user_id = str(me["user_id"])
    my_name = (me.get("username") or "").lower()

    now = datetime.now(timezone.utc)
    max_age = timedelta(days=cfg.get("max_comment_age_days", 7))
    if my_name != "successhunters.prints":
        raise RuntimeError("Unexpected Instagram account")
    state = load_state()
    media = watch.select(ig, state, cfg, now, STATE_FILE.with_name("likes.json"))
    # One reviewed batch. Match exact text on its original album only.
    import hashlib
    reviewed = {'18136534753806587': {'f8b7a1a17d80680d1c63c27527d38968abe739d31bf400adaf2c143064b045f1': 'where_to_buy', '772d42ec7be5365af2aa52f806fd3ace64bf343494641a51e028e4c39b8c4454': 'where_to_buy', 'c8751e9963098de5c3c43b063979d380ea72b7a84f14f820982ae8e20361a42c': 'price'}, '17997479967069825': {'156b9a9a5691053a4efee26fab6e45a263e03df2295d075a17faf758495c9861': 'where_to_buy'}, '18221787514357772': {'16f3eda7b611d11c6e8973ea6c9d93cb98c43fbdd2a1ced1a44ccc7b13d4f13c': 'where_to_buy'}, '18178121251458932': {'bfcb41efc15721c4a3de7f71cbeae2c6e684300be19416f04aac66d59d9107f8': 'where_to_buy'}, '18142409782627632': {'0578989112b8642ee5f3fbdd483f236754d396def822f59d55fa280e502e6339': 'praise', '1e557bb616c0f5ba9b83414f851f1887a5f099fe7adf990d726d7a1d50128294': 'emoji'}, '17946327117385513': {'f6099064bc1ab8aa0359340678e5cf9fbc2544225e53e29ce24d461e1aa42ba1': 'praise', 'b020508f6045827d42208bfa094b15ad70278af6bb3c4d0bc9608b14ead21320': 'emoji', '0e02411b62b24a40f5b6a3a1daac35311b6347db776272ce32e3d1754d90efe4': 'emoji', '0243622564b13a2692de6775a6ee3232e9fde79b5948e92c29f595d4d0ea17c6': 'emoji'}, '18083705306408826': {'53821ade1a5e4b38e3fa9be035a14f69fa753da165b2b9b83e475408eea43646': 'agreement', '714bd2ad2a61e4c5a10a75077656d9174e6e5781c3d770e6c9385d1fe30cc913': 'emoji'}, '18175411765466783': {'1443edc5eb1c26a38fa00cb68ab31fe3082fff58555c6fd2a9ae25272a0a3a36': 'agreement', '3e07260886c8291252a0a893b9fe93e2fa5e5e2e6101426d382366ed169913df': 'agreement'}, '18654736921021801': {'7baf9daf9a1f3c509192c1eb72dd177f95f2f4af4f784869c12fc03d2562dffd': 'agreement'}}
    if not args.dry_run and now.isoformat() < '2027-01-02T09:10:00+00:00':
        extra = [{'id': mid} for mid in reviewed if mid in state['carousel_ids']
                 and state['scans'].get(mid,{}).get('review')
                 and state['scans'][mid]['at'] < '2027-01-02T08:37:00']
        media = extra + [x for x in media if x['id'] not in {e['id'] for e in extra}]
    else:
        reviewed = {}
    # a dry run shows decisions for existing comments too, and saves nothing
    first_run = not state.get("initialized") and not args.dry_run
    rng = random.Random()
    budget = cfg.get("max_replies_per_run", 20)
    alerts: list[str] = []
    replied = 0

    state["carousel_sent"] = 0
    remaining = 6
    for m in media:
        scan = {"at": now.isoformat(), "count": m.get("comments_count"), "unanswered": 0, "excluded": 0}
        state["scans"][m["id"]] = scan
        try:
            try:
                comments = list(ig.edge(
                    f"{m['id']}/comments",
                    fields="id,text,username,from{id,username},timestamp,replies{id,username,from{id,username}}",
                    limit=50,
                ))
            except InstagramError:
                comments = list(ig.edge(
                    f"{m['id']}/comments",
                    fields="id,text,username,timestamp,replies{id,username}", limit=50,
                ))
            for c in comments:
                c["username"] = c.get("username") or (c.get("from") or {}).get("username")
        except InstagramError as e:
            scan["error"] = True
            if (e.code, e.subcode) == (100, 33) and m["id"] in state["carousel_ids"]:
                # An unavailable album is never recorded as checked or deleted.
                unavailable = state["unavailable_albums"]
                old = unavailable.get(m["id"])
                unavailable[m["id"]] = dict(code=100, subcode=33, checked=now.isoformat(),
                                            retry_at=(now+timedelta(days=1)).isoformat())
                if old:
                    continue
            out(f"cannot read comments of {m['id']}: {e}")
            alerts.append(f"• Nepavyko perskaityti komentarų: {e}")
            continue
        state["unavailable_albums"].pop(m["id"], None)
        out(f"post {m.get('timestamp', '')[:10]} {m.get('permalink', '')}: "
              f"{len(comments)} comments readable, comments_count={m.get('comments_count')}")
        for c in comments:
            cid = c["id"]
            previous = state["seen"].get(cid, {})
            failed = previous.get("action", "").startswith("reply failed:")
            action = previous.get("action", "")
            user = (c.get("username") or "").lower()
            ts = c.get("timestamp")
            if user == my_name or str((c.get("from") or {}).get("id")) == ig.user_id:
                continue
            if not ts:
                scan["error"] = True
                continue
            if now - datetime.fromisoformat(ts) > max_age:
                continue
            if action in watch.SKIP:
                scan["excluded"] += 1
                continue
            if previous and not failed and action not in watch.REOPEN | watch.REVIEW:
                continue
            if not user:
                scan["unanswered"] += 1
                continue
            attempts = previous.get("attempts", 0)
            if failed and (attempts >= 3 or previous.get("retry_after", "") > now.isoformat()):
                scan["unanswered"] += 1
                scan["retry"] = scan.get("retry", False) or attempts < 3
                continue
            record = {"ts": c.get("timestamp", now.isoformat()), "attempts": attempts}
            state["seen"][cid] = record
            text = c.get("text") or ""
            if first_run:
                record["action"] = "baseline"
                scan["retry"] = True
                continue
            replies = list((c.get("replies") or {}).get("data", []))
            if any((r.get("username") or (r.get("from") or {}).get("username") or "").lower() == my_name
                   or str((r.get("from") or {}).get("id")) == ig.user_id for r in replies):
                record["action"] = "already answered"
                continue
            # Verify the full live thread immediately before any write.
            reply, ids, alert, reason = decide(text, matcher, rng)
            if reason == "emoji" and (action in watch.REOPEN or now - datetime.fromisoformat(ts) > timedelta(days=1)) and not (
                matcher.is_emoji_only(text) or matcher.is_praise(text)
            ):
                reply, ids, reason = None, [], "no match"
            if (not reply and not attempts and action in ('no match','unclear sentence','unanswered question')
                    and reason in ('no match','unclear sentence','unanswered question') and ts < '2027-01-02'):
                fingerprint = hashlib.sha256((m['id']+'\n'+' '.join(text.split())).encode()).hexdigest()
                approved = reviewed.get(m['id'], {}).get(fingerprint)
                if approved:
                    copy = {t['id']:t['reply'] for t,_ in matcher.templates if not t.get('alert')}
                    copy.update(emoji='🔥', praise='appreciate you. 🫡', agreement='💯')
                    if approved in copy:
                        reply, ids, alert, reason = copy[approved], [approved,'review-0102'], False, approved if approved in ('emoji','agreement','praise') else 'template'
            if reply and remaining <= 0:
                if previous:
                    state["seen"][cid] = previous
                else:
                    del state["seen"][cid]
                scan["error"] = True
                scan["retry"] = True
                continue
            if reply or failed or (c.get("replies") or {}).get("paging", {}).get("next"):
                if reply:
                    remaining -= 1
                try:
                    full = full_thread(ig, cid)
                    if not ours(full, ig) and any(not r.get("username") and not r.get("from") and
                            not any(x.get("id") and x["id"] == r.get("id") for x in full) for r in replies):
                        raise InstagramError("unidentified reply author")
                    replies = full
                except InstagramError as e:
                    scan["error"] = True
                    state["seen"][cid] = previous if failed else {
                        **record, "action": f"reply failed: cannot verify replies: {e}"}
                    continue
            if any((r.get("username") or (r.get("from") or {}).get("username") or "").lower() == my_name
                   or (r.get("from") or {}).get("id") == ig.user_id
                   for r in replies):
                record["action"] = "already answered"
                continue

            record.update({"action": reason, "templates": ids})
            sent = False
            if reply and budget > 0:
                message = f"@{c.get('username')} {reply}" if c.get("username") and reason != "emoji" else reply
                message = message.lower()  # house style: no capitals
                if SITE in message and "link in bio" not in message:
                    message = message.replace(SITE, SITE + " or link in bio", 1)
                if args.dry_run:
                    out(f"\n[{reason}: {', '.join(ids)}] @{c.get('username')}: {text}\n--> {message}")
                else:
                    try:
                        budget -= 1  # failures also consume this run's request budget
                        record["attempts"] = attempts + 1
                        ig._call("POST", f"{cid}/replies", message=message)
                        if m["id"] in state["carousel_ids"]:
                            state["carousel_sent"] += 1
                        scan.setdefault("sent_by_type", {})[reason] = scan.get("sent_by_type", {}).get(reason, 0) + 1
                        replied += 1
                        sent = True
                        time.sleep(cfg.get("seconds_between_replies", 4))
                    except InstagramError as e:
                        record["action"] = f"reply failed: {e}"
                        record["retry_after"] = (now + timedelta(minutes=5 * 2 ** attempts)).isoformat()
                        alert = True
            elif reply:
                record["action"] = "deferred (reply budget used)"
                if failed:
                    state["seen"][cid] = previous
                else:
                    del state["seen"][cid]  # try again next run
            elif args.dry_run:
                out(f"\n[{reason}] @{c.get('username')}: {text}\n--> (no reply)")
            if not sent:
                if reason in watch.SKIP:
                    scan["excluded"] += 1
                else:
                    scan["unanswered"] += 1
                    if not reply and reason in watch.REVIEW:
                        scan["review"] = scan.get("review", 0) + 1
                    if reply and record.get("attempts", 0) < 3:
                        scan["retry"] = True
            if alert and (action != reason or reply):
                what = ("atsakyta šablonu, bet reikia žmogaus DM'e" if sent else
                        "atsakyti nepavyko; bus pakartota" if reply and record["attempts"] < 3 else
                        "atsakyti nepavyko po 3 bandymų; reikia žmogaus" if reply else "neatsakytas klausimas")
                alerts.append(f"• @{c.get('username')}: „{text[:200]}\"\n  ({what}) {m.get('permalink', '')}")

    watch.audit(state, now)
    if first_run:
        state["initialized"] = True
        out(f"first run: recorded {len(state['seen'])} existing comments, no replies sent")
    if alerts and not args.dry_run:
        notify("💬 Komentarai, kuriems reikia žmogaus:\n" + "\n".join(alerts[:15]))
    elif alerts:
        out("\nWOULD ALERT:\n" + "\n".join(alerts))
    if not args.dry_run:
        save_state(state)
    print(f"\nreplied: {replied}")
    if args.dry_run:
        report = "\n".join(REPORT)
        (ROOT / "state" / "comments_dryrun.txt").write_text(report + "\n", encoding="utf-8")
        notify("🧪 Komentarų bandymas (niekas neparašyta Instagram'e):\n" + report[-1800:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
