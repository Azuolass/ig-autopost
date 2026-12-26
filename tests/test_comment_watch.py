import json
import random
from datetime import datetime, timedelta, timezone
from autopost import comments as c, comment_watch as w
from tests.test_reliability import comment_env

def test_watch_rotates(tmp_path):
    now = datetime.now(timezone.utc)
    popular = tmp_path / 'likes.json'
    popular.write_text(json.dumps({'notified':{'viral':{'likes':730}}}))
    class API:
        user_id = 'me'
        def edge(self, path, max_items=None, **kw):
            return [{'id':str(i),'comments_count':int(i==149),'timestamp':now.isoformat()} for i in range(max_items or 160)]
    state = {}
    seen = set()
    for i in range(3):
        at = now+timedelta(minutes=i*5)
        for m in w.select(API(),state,c.CONFIG['comments'],at,popular):
            seen.add(m['id'])
            state['scans'][m['id']] = dict(at=at.isoformat(),count=m.get('comments_count'),unanswered=1,excluded=0)
        w.audit(state,at)
    assert {'149','159','viral'} <= seen
    assert state['audit']['unanswered']==12
    assert state['audit']['unverified']==0

def test_reopen_old_skips(comment_env):
    ig,_ = comment_env
    call = ig._call
    def old(method,path,**kw):
        page=call(method,path,**kw)
        if path=='post/comments' and kw.get('after'):
            page['data'][0]['timestamp']=(datetime.now(timezone.utc)-timedelta(days=14)).isoformat()
        return page
    ig._call=old
    s=c.load_state()
    s['seen']['target']={'action':'too old','ts':datetime.now(timezone.utc).isoformat()}
    c.save_state(s)
    c.main([])
    c.main([])
    assert ig.sent==['target/replies']

def test_manual_answer(comment_env):
    ig,_=comment_env
    ig.existing_reply=True
    c.main([])
    assert not ig.sent
    assert c.load_state()['seen']['target']['action']=='already answered'

def test_no_reply_after_window(comment_env):
    ig,_=comment_env
    call=ig._call
    def old(method,path,**kw):
        page=call(method,path,**kw)
        if path=='post/comments' and kw.get('after'):
            page['data'][0]['timestamp']=(datetime.now(timezone.utc)-timedelta(days=31)).isoformat()
        return page
    ig._call=old
    c.main([])
    assert not ig.sent

def test_products():
    matcher=c.Matcher(json.loads(c.TEMPLATES_FILE.read_text()))
    for query,template in [('what are the dimensions?', 'sizes'), ('how much is shipping?', 'shipping_fee'),
                           ('what is this made of?', 'canvas_or_poster'), ('how expensive is this?', 'price')]:
        assert template in c.decide(query,matcher,random.Random())[1]

def test_do_not_send_when_thread_is_unreadable(comment_env):
    ig,_=comment_env
    call=ig._call
    def unreadable(method,path,**kw):
        if method=='GET' and path=='target/replies':
            raise c.InstagramError('unavailable')
        return call(method,path,**kw)
    ig._call=unreadable
    c.main([])
    assert not ig.sent
    assert c.load_state()['audit']['unverified']==1

def test_owner_reply_style():
    data=json.loads(c.TEMPLATES_FILE.read_text())
    matcher=c.Matcher(data)
    def answer(text):
        return c.decide(text,matcher,random.Random(1))[0]
    assert set(data['emoji_only']['replies']) == set('🫡🧨🚀🔥🙌🖤💯👏')
    assert answer('how much is shipping?') == 'which country are you ordering from?'
    assert answer('do you ship to Canada?') == 'which country are you ordering from?'
    assert answer('Messi vs Ronaldo?') is None
    assert answer('Ronaldo 🔥') == '🐐'
    assert answer('???') is None
    assert answer('🔥🔥') in data['emoji_only']['replies']
    assert all(x not in json.dumps(data['templates'],ensure_ascii=False) for x in ('🤔','🤫'))

def test_carousel_first_and_archive_rotation(tmp_path):
    now = datetime.now(timezone.utc)
    (tmp_path/'published.json').write_text(json.dumps({'old':{'media_id':'archive','images':9}}))
    class API:
        user_id='me'
        def edge(self,*args,**kwargs):
            return [{'id':str(i),'comments_count':1,'media_type':'VIDEO'} for i in range(12)]+[
                {'id':'new','comments_count':2,'media_type':'CAROUSEL_ALBUM'}]
    state={'scans':{'new':dict(at=now.isoformat(),count=1,unanswered=0,excluded=0)}}
    posts=w.select(API(),state,c.CONFIG['comments'],now,tmp_path/'likes.json')
    assert posts[0]['id']=='new'
    assert posts[1]['id']=='archive'
    assert len(posts)==6
    w.audit(state,now)
    assert state['audit']['carousels']['tracked']==2

def test_count_carousel_replies(comment_env):
    ig,_=comment_env
    c.STATE_FILE.with_name('published.json').write_text(json.dumps({'one':{'media_id':'post','images':3}}))
    c.main([])
    assert c.load_state()['audit']['carousels']['sent_this_run']==1
    c.main([])
    assert c.load_state()['audit']['carousels']['sent_this_run']==0
    assert len(ig.sent)==1

def test_clear_requests_only():
    m=c.Matcher(json.loads(c.TEMPLATES_FILE.read_text()))
    for t in ['Como comprar?', 'Como compro ?', '¿Cómo puedo comprar?']:
        assert c.decide(t,m,random.Random(1))[0]=='link in bio 👀'
    assert c.decide("This post did not miss",m,random.Random(1))[3]=='praise'
    for t in ["How’s your dad?", "Real motion?", "I believe this pic is ai", "Como comprar? fake"]:
        assert not c.decide(t,m,random.Random(1))[0]

def test_hidden_name_owner_id_blocks_reply(comment_env):
    ig,_=comment_env
    call=ig._call
    def hidden(method,path,**kw):
        if method=='GET' and path=='target/replies':
            return {'data':[{'id':'nested'}]}
        if path=='nested':
            return {'id':'nested','from':{'id':'me'}}
        return call(method,path,**kw)
    ig._call=hidden
    c.main([])
    assert not ig.sent
    assert c.load_state()['seen']['target']['action']=='already answered'

def test_unavailable_album_rechecked_without_duplicating(comment_env):
    ig,_=comment_env
    c.STATE_FILE.with_name("published.json").write_text(json.dumps({"one":{"media_id":"post","images":9}}))
    original=ig._call
    def missing(method,path,**kw):
        if path=="post/comments":
            raise c.InstagramError("unavailable",100,33)
        return original(method,path,**kw)
    ig._call=missing
    c.main([])
    assert c.load_state()['audit']['carousels']['inaccessible']==1
    assert not ig.sent
    ig._call=original
    s=c.load_state()
    s['scans']['post']['retry']=True
    c.save_state(s)
    c.main([])
    assert c.load_state()['audit']['carousels']['inaccessible']==0
    assert ig.sent==['target/replies']

def test_archived_album_backoff(comment_env):
    ig,_=comment_env
    c.STATE_FILE.with_name("published.json").write_text(json.dumps({"one":{"media_id":"gone","images":9}}))
    original=ig._call
    def missing(method,path,**kw):
        if path=="gone/comments":
            raise c.InstagramError("unavailable",100,33)
        return original(method,path,**kw)
    ig._call=missing
    c.main([])
    assert 'gone' in c.load_state()['unavailable_albums']
    s=c.load_state()
    now=datetime.now(timezone.utc)
    selected=w.select(ig,s,c.CONFIG["comments"],now+timedelta(hours=7),c.STATE_FILE.with_name('likes.json'))
    assert 'gone' not in [m['id'] for m in selected]
    selected=w.select(ig,s,c.CONFIG["comments"],now+timedelta(hours=25),c.STATE_FILE.with_name('likes.json'))
    assert 'gone' in [m['id'] for m in selected]
