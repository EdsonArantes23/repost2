"""Offline regression tests. No real Telegram or Chelsea network requests.
Run: python -m unittest -v test_official.py
Set CHELSEA_FIXTURE_DIR to a directory of saved Chelsea HTML pages for archive tests.
"""
import asyncio, json, os, sqlite3, sys, time, types, unittest
from datetime import datetime, timezone
from html import escape, unescape
from pathlib import Path
from unittest.mock import patch
import httpx
import official as o

class Engine:
    def __init__(self):
        self.chat=-100123; self.thread=28
        self.db=sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
        self.run("INSERT INTO settings VALUES('official_thread_id','86')")
        self.run("INSERT INTO settings VALUES('official_enabled','1')")
    def run(self,sql,args=()):
        with self.db: return self.db.execute(sql,args)

class BadRequest(Exception): pass
class RetryAfter(Exception):
    retry_after=600
class TimedOut(Exception): pass
class Bot:
    def __init__(self,fail_at=None,exc=None,photo_fail=False):
        self.calls=[]; self.attempts=0; self.photos=[]; self.fail_at=fail_at; self.exc=exc; self.photo_fail=photo_fail
    async def send_message(self,**kwargs):
        self.attempts+=1
        if self.attempts==self.fail_at: raise self.exc
        self.calls.append(kwargs); return types.SimpleNamespace(message_id=len(self.calls))
    async def send_photo(self,**kwargs):
        if self.photo_fail: raise BadRequest('invalid photo')
        self.photos.append(kwargs)
    async def send_media_group(self,**kwargs): await self.send_photo(**kwargs)

class InputMediaPhoto:
    def __init__(self,x): self.media=x

def item(slug='new',ident=None,title=None,category="Men's Team",kind='Article'):
    path='/en/video/' if kind=='Video' else '/en/news/gallery/' if kind=='Gallery' else '/en/news/article/'
    return {'url':path+slug,'id':ident or slug,'title':title or slug,'category':{'title':category},'type':kind}

def markup(name,props):
    return f'<div data-component="{name}" data-props="{escape(json.dumps(props),quote=True)}"></div>'

def listing(items,page=1,title="Men's Team"):
    return markup('NewsListModule',{'title':title,'initialContent':{'items':items,'pagination':{'currentPage':page}}})

def article(title='News',body='Chelsea match report.',date=None,category="Men's Team",image=False):
    d={'articleHeaderDetails':{'title':title,'category':{'title':category},'date':date or datetime.now(timezone.utc).isoformat()},'header':{}}
    if image: d['header']['backgroundImage']={'file':{'url':'https://img.chelseafc.com/image/upload/test.jpg'}}
    return markup('ArticleHeader',d)+'<div class="news-article-page__body"><contentful-rich-text><p>'+escape(body)+'</p></contentful-rich-text></div>'

def client(routes,requests=None):
    def respond(r):
        if requests is not None: requests.append(str(r.url))
        result=routes.get(str(r.url))
        if result is None: return httpx.Response(404)
        if isinstance(result,tuple): return httpx.Response(result[0],headers=result[1],text=result[2])
        if isinstance(result,dict): return httpx.Response(200,json=result)
        return httpx.Response(200,text=result)
    return httpx.AsyncClient(transport=httpx.MockTransport(respond))

class TestOfficial(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{'OFFICIAL_REPUBLISH_AUTHORIZED':'0','OFFICIAL_CATCHUP_PAGES':'0'},clear=False); self.env.start()
        self.telegram=patch.dict(sys.modules,{'telegram':types.SimpleNamespace(InputMediaPhoto=InputMediaPhoto)});self.telegram.start()
        self.e=Engine(); self.o=o.Official(self.e); self.o.last_discovery=time.time(); self.bot=Bot()
        self.e.run("INSERT INTO settings VALUES('official_seeded','1')")
    def tearDown(self): self.e.db.close();self.env.stop();self.telegram.stop()
    def state(self,url):
        row=self.e.db.execute('SELECT state FROM official_posts WHERE url=?',(url,)).fetchone();return row[0] if row else None
    async def scan(self,items,bot=None,extra=None):
        routes={o.CATEGORY:listing(items)};routes.update(extra or {})
        async with client(routes) as c: await self.o.scan(c,bot or self.bot)
    def due(self): self.e.run('UPDATE official_retry SET next_at=0')
    async def test_fresh_news_no_article_fetch_in_link_mode(self):
        i=item(); await self.scan([i]); self.assertEqual(len(self.bot.calls),1);self.assertEqual(self.bot.calls[0]['message_thread_id'],86);self.assertEqual(self.state(o.BASE+i['url']),'sent')
    async def test_existing_seed_and_sent_not_reposted(self):
        i=item();u=o.BASE+i['url'];self.e.run("INSERT INTO official_posts VALUES(?,'sent',NULL)",(u,));await self.scan([i]); self.assertFalse(self.bot.calls)
    async def test_first_boot_seeds_without_flood(self):
        self.e.run("DELETE FROM settings WHERE key='official_seeded'");await self.scan([item('old')]);self.assertFalse(self.bot.calls);await self.scan([item('fresh'),item('old')]);self.assertEqual(len(self.bot.calls),1);self.assertIn('fresh',self.bot.calls[0]['text'])
    async def test_large_legacy_backlog_does_not_starve_new_post(self):
        self.e.db.executemany("INSERT INTO official_posts VALUES(?,'pending',NULL)",[(o.BASE+'/en/news/article/old'+str(x),) for x in range(31000)]);self.e.db.commit()
        await self.scan([item('fresh')]);self.assertEqual(len(self.bot.calls),1);self.assertIn('fresh',self.bot.calls[0]['text']);self.assertIn('31000',self.o.status())
    async def test_old_pending_rediscovered_gets_sent(self):
        i=item();u=o.BASE+i['url'];self.e.run("INSERT INTO official_posts VALUES(?,'pending',NULL)",(u,));self.e.run('INSERT INTO official_retry VALUES(?,2,?)',(u,time.time()+900));await self.scan([i]);self.due();await self.scan([i]);self.assertEqual(self.state(u),'sent')
    async def test_legacy_partial_send_not_duplicated(self):
        i=item();u=o.BASE+i['url'];self.e.run("INSERT INTO official_posts VALUES(?,'pending',?)",(u,'{"parser_version":4}'));self.e.run('INSERT INTO official_retry VALUES(?,2,0)',(u,));await self.scan([i]);self.assertEqual(self.state(u),'uncertain');self.assertFalse(self.bot.calls)
    async def test_dedup_content_id_changed_url(self):
        await self.scan([item('first','same-id')]);await self.scan([item('second','same-id')]);self.assertEqual(len(self.bot.calls),1)
    async def test_dedup_two_aliases_same_scan(self):
        await self.scan([item('first','same-id'),item('second','same-id')]);self.assertEqual(len(self.bot.calls),1)
    async def test_link_fallback_missing_article(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1'; await self.scan([item()]);self.assertIn('Read the full article',self.bot.calls[0]['text']);self.assertEqual(len(self.bot.calls),1)
    async def test_full_body_and_photo(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';i=item();u=o.BASE+i['url'];await self.scan([i],extra={u:article('Hello','A complete story.',image=True)});self.assertIn('A complete story.',self.bot.calls[0]['text']);self.assertEqual(len(self.bot.photos),1)
    async def test_photo_failure_does_not_resend_text(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';i=item();u=o.BASE+i['url'];b=Bot(photo_fail=True);await self.scan([i],b,{u:article(image=True)});await self.scan([i],b,{u:article(image=True)});self.assertEqual(self.state(u),'sent');self.assertEqual(len(b.calls),1);self.assertIn('media_error',self.o.diagnostics())
    async def test_split_resume_after_explicit_rejection(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';i=item();u=o.BASE+i['url'];b=Bot(fail_at=2,exc=BadRequest('message rejected'));body='A long article sentence. '*500
        await self.scan([i],b,{u:article(body=body)});self.assertEqual(len(b.calls),1);self.assertEqual(self.state(u),'pending');self.due();self.o=o.Official(self.e);self.o.last_discovery=time.time();await self.scan([i],b,{u:article(body=body)});self.assertEqual(self.state(u),'sent');self.assertGreater(len(b.calls),2);self.assertEqual(sum('Part 1/' in m['text'] for m in b.calls),1)
    async def test_unknown_telegram_delivery_no_auto_duplicate(self):
        i=item();u=o.BASE+i['url'];b=Bot(fail_at=1,exc=TimedOut('timeout'));await self.scan([i],b);await self.scan([i],b);self.assertEqual(self.state(u),'uncertain');self.assertEqual(b.attempts,1)
    async def test_restart_during_send_mark_uncertain(self):
        i=item();u=o.BASE+i['url'];self.o.register({u:{**i,'mens_listing':True}});self.e.run("INSERT INTO official_outbox VALUES(?,?,?,?,?,0,'sending',0,NULL,?)",(u,u,86,'["hello"]','[]',time.time()));self.o=o.Official(self.e);self.assertEqual(self.state(u),'uncertain')
    async def test_rate_limit_stops_fallback_requests(self):
        requests=[]
        async with client({o.CATEGORY:(429,{'Retry-After':'1200'},'rate limit')},requests) as c: await self.o.scan(c,self.bot);await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY]);self.assertGreater(self.o.blocked_until()-time.time(),1190)
    async def test_login_redirect_article_falls_back_to_public_title(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';i=item();u=o.BASE+i['url'];r=[]
        async with client({o.CATEGORY:listing([i]),u:(302,{'Location':'/en/account/silentlogin'},'')},r) as c: await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),1);self.assertTrue(all('silentlogin' not in x for x in r))
    async def test_public_api_fallback_filter(self):
        async with client({o.CATEGORY:'changed markup',o.CATEGORY_API:{'items':[item('men'),item('women',category="Women's Team")]}}) as c: await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),1);self.assertIn('men',self.bot.calls[0]['text']);self.assertEqual(self.o.last_source,'Men’s Team API')
    async def test_latest_news_fallback_filter(self):
        async with client({o.CATEGORY:'changed markup',o.CATEGORY_API:'invalid json',o.LATEST:listing([item('men'),item('women',category="Women's Team")],title='Latest')}) as c: await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),1);self.assertEqual(self.o.last_source,'Latest News (Men’s Team filter)')
    async def test_recent_sitemap_bounded_and_category_verified(self):
        recent=datetime.now(timezone.utc).isoformat();old='2020-01-01';u=o.BASE+item('fresh')['url'];w=o.BASE+item('women')['url'];old_u=o.BASE+item('old')['url'];xml='<urlset>'+''.join(f'<url><loc>{x}</loc><lastmod>{d}</lastmod></url>' for x,d in [(u,recent),(w,recent),(old_u,old)])+'</urlset>'
        async with client({o.SITEMAP:xml,u:article('Fresh',category="Men's Team"),w:article('Women',category="Women's Team")}) as c:await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),1);self.assertIsNone(self.state(old_u));self.assertEqual(self.state(w),'category_unknown')
    async def test_sitemap_recent_modification_not_old_publication(self):
        recent=datetime.now(timezone.utc).isoformat();u=o.BASE+item('old')['url'];xml=f'<urlset><url><loc>{u}</loc><lastmod>{recent}</lastmod></url></urlset>'
        async with client({o.SITEMAP:xml,u:article(date='2020-01-01')}) as c:await self.o.scan(c,self.bot)
        self.assertEqual(self.state(u),'expired');self.assertFalse(self.bot.calls)
    async def test_sitemap_cap(self):
        recent=datetime.now(timezone.utc).isoformat();xml='<urlset>'+''.join(f'<url><loc>{o.BASE}/en/news/article/{x}</loc><lastmod>{recent}</lastmod></url>' for x in range(100))+'</urlset>'
        async with client({o.SITEMAP:xml}) as c: self.assertEqual(len(await o.sitemap_links(c)),40)
    async def test_disabled_no_discovery_loop_not_tested_direct_scan(self):
        self.o.toggle(False); self.assertFalse(self.o.enabled()); self.o.toggle(True);self.assertTrue(self.o.enabled())
    async def test_wrong_topic_is_blocked(self):
        with self.assertRaises(ValueError): self.o.set_thread(28)
        self.o.thread=28;await self.scan([item()]);self.assertFalse(self.bot.calls);self.assertIn('отдельную тему',self.o.last)
    async def test_current_page_validation(self):
        with self.assertRaises(ValueError): o.category_items(listing([item()],3),expected_page=1)
    async def test_catchup_old_does_not_post(self):
        os.environ['OFFICIAL_CATCHUP_PAGES']='1';self.o.last_discovery=0;i=item('fresh');j=item('old');u=o.BASE+j['url'];routes={o.CATEGORY:listing([i]),o.CATEGORY+'?page=2':listing([j],2),o.CATEGORY+'?page=3':listing([j],3),u:article(date='2020-01-01')}
        async with client(routes) as c:await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),1);self.assertEqual(self.state(u),'expired')
    async def test_retry_after_respected(self):
        b=Bot(fail_at=1,exc=RetryAfter('slow down'));i=item();await self.scan([i,item('another')],b);self.assertEqual(b.attempts,1);self.assertGreater(self.e.db.execute('SELECT next_at FROM official_retry').fetchone()[0]-time.time(),590)
    async def test_source_failure_does_not_block_prepared_queue(self):
        i=item();b=Bot(fail_at=1,exc=BadRequest('thread not found'));await self.scan([i],b);self.due()
        async with client({o.CATEGORY:(503,{},'failed')}) as c:await self.o.scan(c,b)
        self.assertEqual(self.state(o.BASE+i['url']),'sent')
    async def test_telegram_text_length_unicode(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';d={'title':'Headline <&>','body':'🎉 long word and text. '*1200};ms=o.article_messages(d,o.BASE+'/en/news/article/test');self.assertGreater(len(ms),1)
        for m in ms: self.assertLessEqual(o.units(unescape(m.replace('<b>','').replace('</b>',''))),4096)
        self.assertIn(o.BASE+'/en/news/article/test',ms[-1]);self.assertNotIn(o.BASE+'/en/news/article/test',ms[0])

class RecoveryTests(TestOfficial):
    # Inherit the fixture setup, but run just the added recovery tests (see suite below).
    async def test_login_listing_public_latest(self):
        requests=[]; red=(302,{'Location':'/en/account/silentlogin?token=SECRET_TEST'},'')
        async with client({o.CATEGORY:red,o.LATEST:listing([item('fresh'),item('women',category="Women's Team")],title='Latest')},requests) as c:
            await self.o.scan(c,self.bot);await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY,o.LATEST,o.LATEST]);self.assertEqual(len(self.bot.calls),1)
        self.assertEqual(self.o.last_source,'Latest News (Men’s Team filter)');self.assertEqual(self.o.blocked_until(),0)
        self.assertNotIn('SECRET_TEST',self.o.diagnostics());self.assertIn('HTTP 302',self.o.diagnostics())
    async def test_two_login_gates_stop(self):
        requests=[];red=(302,{'Location':'/en/account/silentlogin'},'')
        async with client({o.CATEGORY:red,o.LATEST:red},requests) as c:
            await self.o.scan(c,self.bot);await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY,o.LATEST]);self.assertFalse(self.bot.calls);self.assertGreater(self.o.blocked_until(),time.time())
    async def test_route_cooldown_persists_restart_and_recovers(self):
        requests=[];red=(302,{'Location':'/en/account/silentlogin'},'')
        async with client({o.CATEGORY:red,o.LATEST:listing([item('one')],title='Latest')},requests) as c: await self.o.scan(c,self.bot)
        self.o=o.Official(self.e);self.assertGreater(self.o.route_until('category'),time.time());self.assertGreater(self.o.last_ok,0)
        self.e.run("UPDATE settings SET value='0' WHERE key='official_route_until_category'");self.o.last_discovery=time.time()
        async with client({o.CATEGORY:listing([item('two'),item('one')])},requests) as c: await self.o.scan(c,self.bot)
        self.assertEqual(len(self.bot.calls),2);self.assertEqual(self.o.last_source,'Men’s Team HTML')
    async def test_login_category_and_public_sitemap(self):
        requests=[];red=(302,{'Location':'/en/account/silentlogin'},'');u=o.BASE+item('fresh')['url'];date=datetime.now(timezone.utc).isoformat();xml=f'<urlset><url><loc>{u}</loc><lastmod>{date}</lastmod></url></urlset>'
        async with client({o.CATEGORY:red,o.LATEST:(503,{},''),o.SITEMAP:xml,u:article('Fresh')},requests) as c: await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY,o.LATEST,o.SITEMAP,u]);self.assertEqual(len(self.bot.calls),1)
    async def test_sitemap_login_article_not_sent_or_repeated(self):
        requests=[];u=o.BASE+item('fresh')['url'];date=datetime.now(timezone.utc).isoformat();xml=f'<urlset><url><loc>{u}</loc><lastmod>{date}</lastmod></url></urlset>'
        async with client({o.SITEMAP:xml,u:(302,{'Location':'/en/account/silentlogin'},'')},requests) as c: await self.o.scan(c,self.bot);await self.o.scan(c,self.bot)
        self.assertFalse(self.bot.calls);self.assertEqual(requests.count(u),1);self.assertEqual(self.state(u),'category_unknown')
    async def test_known_gated_article_not_requested(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1'; requests=[]; row={**item('premium'),'requiresLogin':True}
        async with client({o.CATEGORY:listing([row])},requests) as c: await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY]);self.assertEqual(len(self.bot.calls),1);self.assertFalse(self.bot.photos)
    async def test_diagnostic_report_redacts_redirect_query(self):
        async with client({o.CATEGORY:(302,{'Location':'/en/account/silentlogin?token=SECRET_TOKEN'},''),o.LATEST:listing([item('fresh')],title='Latest')}) as c: await self.o.scan(c,self.bot)
        report=self.o.diagnostic_report();self.assertIn('HTTP 302',report);self.assertIn('/en/account/silentlogin',report);self.assertNotIn('SECRET_TOKEN',report)
    async def test_explicit_403_stops_all(self):
        requests=[]
        async with client({o.CATEGORY:(403,{},'Forbidden'),o.LATEST:listing([item('fresh')],title='Latest')},requests) as c: await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY]);self.assertFalse(self.bot.calls);self.assertGreater(self.o.blocked_until(),time.time())
    async def test_article_login_public_headline_only_with_permission(self):
        os.environ['OFFICIAL_REPUBLISH_AUTHORIZED']='1';u=o.BASE+item('fresh')['url']
        await self.scan([item('fresh')],extra={u:(302,{'Location':'/en/account/silentlogin?secret=hidden'},'')})
        self.assertEqual(len(self.bot.calls),1);self.assertIn('Read the full article',self.bot.calls[0]['text']);self.assertFalse(self.bot.photos);self.assertNotIn('secret=hidden',self.o.diagnostics())

    async def test_default_first_page_only_even_after_restart(self):
        requests=[];self.o.last_discovery=0
        red=(302,{'Location':'/en/account/silentlogin'},'')
        async with client({o.CATEGORY:listing([item('fresh')]),o.CATEGORY+'?page=2':red},requests) as c:
            await self.o.scan(c,self.bot)
            self.o=o.Official(self.e)
            await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY,o.CATEGORY]);self.assertEqual(len(self.bot.calls),1)
        self.assertEqual(self.state(o.BASE+item('fresh')['url']),'sent')
    async def test_optional_pagination_login_does_not_pause_first_page(self):
        os.environ['OFFICIAL_CATCHUP_PAGES']='1';self.o.last_discovery=0;requests=[]
        red=(302,{'Location':'/en/account/silentlogin'},'')
        async with client({o.CATEGORY:listing([item('fresh')]),o.CATEGORY+'?page=2':red},requests) as c:
            await self.o.scan(c,self.bot)
            self.o=o.Official(self.e);await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY,o.CATEGORY+'?page=2',o.CATEGORY]);self.assertEqual(len(self.bot.calls),1)
        self.assertGreater(self.o.route_until('pagination'),time.time());self.assertEqual(self.o.route_until('category'),0)
    async def test_legacy_global_pause_expires_then_first_page_works(self):
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_blocked_until',?)",(str(time.time()+60),));requests=[]
        async with client({o.CATEGORY:listing([item('fresh')])},requests) as c:
            await self.o.scan(c,self.bot);self.assertEqual(requests,[])
            self.e.run("UPDATE settings SET value='0' WHERE key='official_blocked_until'")
            await self.o.scan(c,self.bot)
        self.assertEqual(requests,[o.CATEGORY]);self.assertEqual(len(self.bot.calls),1)

# Avoid running the inherited base tests a second time.
for _name in dir(TestOfficial):
    if _name.startswith('test_') and _name not in RecoveryTests.__dict__: setattr(RecoveryTests,_name,None)

class ArchiveTests(unittest.TestCase):
    def setUp(self): self.root=Path(os.environ.get('CHELSEA_FIXTURE_DIR','/mnt/data'))
    def find(self,pattern):
        files=list(self.root.glob(pattern));
        if not files: self.skipTest('Archived HTML not available')
        return files[0].read_text(encoding='utf-8')
    def test_real_mens_listing(self):
        s=self.find('*news_category_mens-team_page=3.htm');d=o.category_items(s,expected_page=3);self.assertEqual(len(d),12);self.assertTrue(any('/en/video/' in x for x in d))
    def test_real_liverpool_article(self):
        s=self.find('*news_article_chelsea-vs-liverpool-preview*htm');d=o.article(s,o.BASE+'/en/news/article/chelsea-vs-liverpool-preview-tv-channel-kick-off-time-how-to-watch-26-27');self.assertTrue(o.mens_category(s));self.assertGreater(len(d['body']),1800);self.assertGreaterEqual(len(d['images']),2);self.assertIn('Liverpool',d['title'])
    def test_real_long_article(self):
        s=self.find('*news_article_despair-to-bedlam*htm');d=o.article(s,o.BASE+'/en/news/article/despair-to-bedlam-chelseas-five-latest-premier-league-comeback-wins');self.assertGreater(len(d['body']),3500);self.assertGreaterEqual(len(d['images']),3);self.assertNotIn('Recommended',d['body'])
    def test_real_gallery(self):
        s=self.find('*news_gallery_training-gallery*htm');d=o.article(s,o.BASE+'/en/news/gallery/training-gallery-palace-preparations-complete');self.assertTrue(d['gallery']);self.assertGreaterEqual(len(d['images']),11)
    def test_real_video(self):
        s=self.find('*_en_video_xabi*htm');d=o.article(s,o.BASE+'/en/video/xabi-alonso-celebrates-the-match-winning-goal-against-crystal-palace-or');self.assertTrue(d['video']);self.assertTrue(o.mens_category(s));self.assertTrue(d['published'])

if __name__=='__main__': unittest.main()
