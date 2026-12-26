"""Read-only local matching on Instagram runner. Print aggregate counts only."""
import os, random, json
from collections import Counter
from datetime import datetime, timezone, timedelta
from . import comments as C

def run():
    ig=C.Instagram(os.environ["IG_ACCESS_TOKEN"],os.getenv("IG_USER_ID") or "me",C.CONFIG["graph_api_base"])
    me=ig.me()
    assert me["username"].lower()=="successhunters.prints"
    ig.user_id=str(me["user_id"])
    state=C.load_state()
    matcher=C.Matcher(json.loads(C.TEMPLATES_FILE.read_text()))
    pub=json.load(open("state/published.json"))
    links={str(x.get('media_id')):x.get('permalink') for x in pub.values()}
    media={}
    for m in ig.edge(ig.user_id+'/media', fields='id,permalink,timestamp,media_type',limit=50):
        media[m.get('permalink','').rstrip('/')]=m['id']
        if m.get('timestamp','')<'2026-10-19':break
    totals=[Counter(),Counter()]
    for mid in state["carousel_ids"]:
        scan=state["scans"].get(mid,{})
        if not (scan.get('review') or scan.get('error')):continue
        real=media.get((links.get(mid) or '').rstrip('/'))
        err=bool(scan.get('error'))
        if err:print('album',mid,'canonical',real,flush=True)
        try:
            rows=list(ig.edge((real or mid)+'/comments',fields='id,text,timestamp,username,replies{id,username,from{id,username}}',limit=50))
        except C.InstagramError:
            try:rows=list(ig.edge((real or mid)+'/comments',fields='id,text,timestamp,username,replies{id,username}',limit=50))
            except C.InstagramError as e:
                print('unavailable',mid,e.code,e.subcode)
                continue
        for c in rows:
            cid=c['id']
            if not c.get('timestamp') or datetime.fromisoformat(c['timestamp'])<datetime.now(timezone.utc)-timedelta(days=30):continue
            action=state['seen'].get(cid,{}).get('action','')
            if action not in C.watch.REVIEW and not action.startswith('reply failed'):continue
            if C.ours((c.get('replies') or {}).get('data',[]),ig):continue
            if action.startswith('reply failed'):
                try:
                    rr=C.full_thread(ig,cid)
                    print('identity check',mid,'answered' if C.ours(rr,ig) else 'verified')
                except C.InstagramError:print('identity check',mid,'unknown')
                continue
            reply,ids,alert,reason=C.decide(c.get('text') or '',matcher,random.Random(1))
            if reason=='emoji' and not matcher.is_praise(c.get('text') or ''):reason='no match'
            totals[err][reason if not ids or reason=='no match' else ids[0]]+=1
            if reason in ('praise','template','agreement'):print('eligible album',mid,ids)
    print('summary',totals)
if __name__=='__main__':run()
