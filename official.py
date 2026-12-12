import asyncio, json, logging, os, re, time
from datetime import datetime, timezone
from html import escape
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET
import httpx
from bs4 import BeautifulSoup

BASE='https://www.chelseafc.com'
CATEGORY=BASE+'/en/news/category/mens-team'
log=logging.getLogger('official')

def links(html):
    soup=BeautifulSoup(html,'html.parser'); result=[]
    for a in soup.select('a[href]'):
        u=urljoin(BASE,a['href']); p=urlsplit(u)
        if p.hostname=='www.chelseafc.com' and re.match(r'^/en/(?:news/article|news/gallery|video)/[^/]+',p.path):
            u=BASE+p.path.rstrip('/')
            if u not in result: result.append(u)
    return result

SITEMAP=BASE+'/en/sitemap.xml'
LATEST=BASE+'/en/news/latest-news'
# Public category API path advertised in the saved Men's Team page.
CATEGORY_API=BASE+'/en/api/news/listing/5TYvQnKZmE3loixqO6AV85/category'
RECOVERY_SECONDS=72*3600
MAX_SITEMAP_CANDIDATES=40
VERSION='5.2 First Page Reliability'
HEADERS={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36','Accept':'application/json'}

def normalize(u):
    if not isinstance(u,str): return None
    q=urlsplit(urljoin(BASE,u))
    if q.hostname=='www.chelseafc.com' and re.fullmatch(r'/en/(?:news/article|news/gallery|video)/[^/]+/?',q.path):
        return BASE+q.path.rstrip('/')

def is_mens(value):
    if isinstance(value,dict): return any(is_mens(value.get(k)) for k in ('name','title','label','slug','value'))
    if isinstance(value,list): return any(is_mens(v) for v in value)
    return re.sub(r'[^a-z]','',str(value).lower())=='mensteam'

def props(soup, name):
    node=soup.select_one(f'[data-component="{name}"]')
    if not node: return {}
    value=json.loads(node.get('data-props','{}'))
    return value if isinstance(value,dict) else {}

def is_mens_category(value):
    return is_mens(value) or (isinstance(value,dict) and value.get('url')=='/en/news/category/mens-team')

def stamp(value):
    if not value: return None
    try:
        d=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if d.tzinfo is None: d=d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except (ValueError,TypeError,OverflowError): return None

def clean_item(item, trusted=False):
    if not isinstance(item,dict): return None
    u=normalize(item.get('url') or '')
    title=item.get('title')
    if not u or not isinstance(title,str) or not title.strip(): return None
    # The Men's Team page itself is authoritative for its videos/galleries.
    if not trusted and not is_mens_category(item.get('category')) and not any(is_mens_category(t) or t.get('url')=='/en/news/tag/men' for t in (item.get('tags') or []) if isinstance(t,dict)):
        return None
    return u,{**item,'mens_listing':True}

def category_items(html, *, trusted=True, expected_page=None):
    soup=BeautifulSoup(html,'html.parser')
    data=props(soup,'NewsListModule')
    if trusted and not is_mens(data.get('title') or data.get('newsList',{}).get('title')):
        raise ValueError('Men’s Team listing not confirmed')
    content=data.get('initialContent') or {}
    if not isinstance(content,dict): raise ValueError('Invalid listing content')
    pagination=content.get('pagination') or {}
    if expected_page is not None and pagination.get('currentPage') is not None and str(pagination['currentPage'])!=str(expected_page):
        raise ValueError('Unexpected listing page (possible stale response)')
    result={}
    for item in content.get('items') or []:
        pair=clean_item(item,trusted)
        if pair: result[pair[0]]=pair[1]
    if not result: raise ValueError('No confirmed Men’s Team items')
    return result

class SourceBlocked(Exception):
    def __init__(self,message,delay=900):
        super().__init__(message); self.delay=delay

class LoginRedirect(Exception):
    def __init__(self,url,target,status):
        self.url=url; self.target=target; self.status=status
        super().__init__(f'HTTP {status} {safe_url(url)} -> {safe_url(target)} (login required)')

def safe_url(url):
    # Never persist redirect query strings, tokens, cookies or headers.
    p=urlsplit(str(url))
    return (p.scheme+'://'+(p.hostname or '')+p.path)[:240] if p.hostname else p.path[:240]

def trace_http(client,url,detail):
    cb=getattr(client,'bluecore_trace',None)
    if cb: cb('http',safe_url(url),detail)


async def public_get(client,url,accept=None):
    # Normal public redirects only; never follow the silent-login endpoint.
    for _ in range(5):
        p=urlsplit(url)
        if p.scheme!='https' or p.hostname!='www.chelseafc.com' or p.username or p.password:
            raise ValueError('Unexpected source host')
        started=time.monotonic()
        try:
            r=await client.get(url,follow_redirects=False,headers={'Accept':accept} if accept else None)
        except httpx.RequestError as exc:
            trace_http(client,url,f'{type(exc).__name__}; {int((time.monotonic()-started)*1000)} ms')
            raise
        location=r.headers.get('Location','')
        detail=f'HTTP {r.status_code}; {int((time.monotonic()-started)*1000)} ms; {len(r.content)} bytes; {r.headers.get("Content-Type", "").split(";")[0]}'
        if location: detail+='; redirect='+safe_url(urljoin(url,location))
        trace_http(client,url,detail)
        if r.status_code in (401,403,429):
            raw=r.headers.get('Retry-After','')
            try: delay=max(900,int(raw))
            except ValueError:
                from email.utils import parsedate_to_datetime
                try: delay=max(900,int(parsedate_to_datetime(raw).timestamp()-time.time()))
                except (ValueError,TypeError,OverflowError): delay=900
            raise SourceBlocked(f'Chelsea HTTP {r.status_code}; {safe_url(url)}; access/rate limit',delay)
        if r.status_code in (301,302,303,307,308):
            loc=r.headers.get('Location','')
            target=urljoin(url,loc)
            if not loc: raise ValueError('Redirect without Location')
            if re.search(r'/(?:account|login|signin|sign-in|silentlogin|auth|oauth2?|authorize|sso)(?:/|$)',urlsplit(target).path,re.I):
                raise LoginRedirect(url,target,r.status_code)
            url=target; continue
        r.raise_for_status()
        if len(r.content)>12_000_000: raise ValueError('Source response too large')
        return r
    raise ValueError('Too many public redirects')

async def listing(client,page=1):
    url=CATEGORY if page==1 else f'{CATEGORY}?page={page}'
    r=await public_get(client,url)
    if urlsplit(str(r.url)).path.rstrip('/')!=urlsplit(CATEGORY).path: raise ValueError('Unexpected category redirect')
    return category_items(r.text,expected_page=page)

async def latest_listing(client):
    r=await public_get(client,LATEST)
    return category_items(r.text,trusted=False)

async def category_api(client):
    # The category endpoint is taken from the archived NewsListModule, not a guessed private API.
    r=await public_get(client,CATEGORY_API,'application/json')
    data=r.json()
    if not isinstance(data,dict): raise ValueError('Unexpected category API response')
    for key in ('data','content','initialContent','result'):
        if isinstance(data.get(key),dict) and 'items' in data[key]:
            data=data[key]; break
    rows=data.get('items')
    if not isinstance(rows,list): raise ValueError('Missing category API items')
    # Require explicit men's tags here: the live API response schema has not been verified.
    result={}
    for item in rows:
        pair=clean_item(item,False)
        if pair: result[pair[0]]=pair[1]
    if not result: raise ValueError('No verified Men’s Team API items')
    return result

KNOWN_ALIAS={BASE+'/en/news/article/chelsea-vs-liverpool-preview-tv-channel-kick-off-time-and-how-to-watch':BASE+'/en/news/article/chelsea-vs-liverpool-preview-tv-channel-kick-off-time-how-to-watch-26-27'}


def parse_sitemap(raw):
    root=ET.fromstring(raw)
    kind=root.tag.rsplit('}',1)[-1]
    if kind not in ('urlset','sitemapindex'): raise ValueError('Unexpected sitemap XML root: '+kind)
    entries=[]
    for item in root:
        loc=item.find('{*}loc'); modified=item.find('{*}lastmod')
        if loc is not None and loc.text:
            u=loc.text.strip(); q=urlsplit(u)
            if q.scheme=='https' and q.hostname=='www.chelseafc.com':
                entries.append((u,modified.text if modified is not None and modified.text else ''))
    return kind,entries

async def sitemap_links(client):
    pending=[SITEMAP]; visited=set(); found={}
    while pending:
        u=pending.pop(0)
        if u in visited: continue
        if len(visited)>=40: raise ValueError('Sitemap index exceeds 40 files')
        visited.add(u)
        r=await public_get(client,u); kind,entries=parse_sitemap(r.content)
        if kind=='sitemapindex': pending.extend(x for x,_ in entries if x not in visited)
        else:
            for x,modified in entries:
                q=urlsplit(x)
                if re.match(r'^/en/(?:news/article|news/gallery|video)/[^/]+/?$',q.path):
                    found[BASE+q.path.rstrip('/')]=modified
    if not found: raise ValueError('Sitemap: no article URLs found')
    now=time.time()
    recent={u:stamp(modified) for u,modified in found.items()}
    return sorted((u for u,t in recent.items() if t is not None and now-RECOVERY_SECONDS<=t<=now+86400),key=lambda u:recent[u],reverse=True)[:MAX_SITEMAP_CANDIDATES]

def mens_category(html):
    soup=BeautifulSoup(html,'html.parser')
    h=props(soup,'ArticleHeader').get('articleHeaderDetails',{})
    v=props(soup,'VideoDetails').get('videoDetail',{})
    return is_mens_category(h.get('category')) or is_mens_category(v.get('category')) or any(t.get('url')=='/en/news/tag/men' or is_mens_category(t) for t in (v.get('tags') or []) if isinstance(t,dict))

def article(html,url):
    s=BeautifulSoup(html,'html.parser')
    header=props(s,'ArticleHeader'); h=header.get('articleHeaderDetails',{})
    v=props(s,'VideoDetails').get('videoDetail',{})
    video='/en/video/' in url
    gallery='/en/news/gallery/' in url
    if props(s,'ArticleLoginOverlay').get('requiresLogin') or h.get('requiresLogin') or v.get('requiresLogin'):
        raise ValueError('Restricted content')
    title=(v if video else h).get('title')
    if not title: raise ValueError('Missing publication header')
    blocks=[]; images=[]
    def add_image(img):
        u=(img or {}).get('file',{}).get('url','')
        if u.startswith('http://'): u='https://'+u[7:]
        if urlsplit(u).scheme=='https' and urlsplit(u).hostname in ('img.chelseafc.com','res.cloudinary.com') and u not in images: images.append(u)
    add_image(v.get('image') if video else header.get('header',{}).get('backgroundImage'))
    if not video:
        root=s.select_one('.news-gallery-page__body' if gallery else '.news-article-page__body')
        if not root: raise ValueError('Missing publication body')
        summary=root.select_one('.news-gallery-page__summary, .news-article-page__summary')
        if summary: blocks.append(summary.get_text(' ',strip=True))
        for rich in root.select('contentful-rich-text'):
            for node in rich.select('p,h2,h3,h4,li,blockquote'):
                if node.find_parent(['li','blockquote']) or node.find_parent(attrs={'data-component':True}): continue
                if node.name in ('li','blockquote') and node.find(['p','li']):
                    text=node.get_text(' ',strip=True)
                else: text=node.get_text(' ',strip=True)
                if text and text not in blocks: blocks.append(text)
        for node in root.select('[data-component="FullWidthImage"]'):
            add_image(json.loads(node.get('data-props','{}')).get('image'))
        if not blocks: raise ValueError('Missing publication text')
    return dict(title=title,body='\n\n'.join(blocks),description=v.get('description',''),video=video,gallery=gallery,images=images,url=url,published=h.get('date') or v.get('releaseDate'),parser_version=5)

def units(text):
    return len(text.encode('utf-16-le'))//2

def split_text(text,limit):
    chunks=[]; current=''
    def add(piece,separator):
        nonlocal current
        if current and units(current+separator+piece)>limit:
            chunks.append(current); current=''
        current=current+separator+piece if current else piece
    for paragraph in re.split(r'\n\s*\n|\n',text.strip()):
        paragraph=paragraph.strip()
        if not paragraph: continue
        if units(paragraph)<=limit:
            add(paragraph,'\n\n'); continue
        for i,sentence in enumerate(re.split(r'(?<=[.!?])\s+',paragraph)):
            if units(sentence)<=limit:
                add(sentence,' ' if i else '\n\n'); continue
            for word in sentence.split():
                if units(word)<=limit: add(word,' '); continue
                if current: chunks.append(current); current=''
                piece=''
                for char in word:
                    if units(piece+char)>limit: chunks.append(piece); piece=''
                    piece+=char
                current=piece
    if current: chunks.append(current)
    return chunks

def article_messages(d,target,test=False):
    title=str(d['title'])[:500]
    prefix=('🧪 TEST\n' if test else '')+title
    body='🎬 Video inside' if d.get('video') else str(d.get('body') or '').strip()
    if d.get('gallery'): body+='\n\n📷 Photo gallery'
    if not d.get('video') and (d.get('link_only') or os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1'):
        body='📷 Photo gallery' if d.get('gallery') else 'Read the full article on the official website.'
    budget=4096-units(prefix)-units(target)-80
    if budget<100: raise ValueError('Article URL too long')
    chunks=split_text(body,budget) or ['']
    messages=[]
    for i,chunk in enumerate(chunks,1):
        header=('<b>🧪 TEST</b>\n' if test else '')+'<b>'+escape(title)+'</b>'
        if len(chunks)>1: header+=f'\n<b>Part {i}/{len(chunks)}</b>'
        parts=[header]
        if chunk: parts.append(escape(chunk))
        if i==len(chunks): parts.append(escape(target))
        messages.append('\n\n'.join(parts))
    return messages

class Official:
    def __init__(self,e):
        self.e=e
        self.thread=int(os.getenv('OFFICIAL_THREAD_ID','0'))
        self.interval=max(60,int(os.getenv('OFFICIAL_INTERVAL','120')))
        self.wake=asyncio.Event(); self.test_lock=asyncio.Lock(); self.scan_lock=asyncio.Lock()
        self.last='Нет проверок'; self.last_source='—'; self.last_error='—'; self.last_ok=0
        self.last_discovery=0; self.last_sitemap=0
        for sql in (
            'CREATE TABLE IF NOT EXISTS official_posts(url TEXT PRIMARY KEY,state TEXT NOT NULL,payload TEXT)',
            'CREATE TABLE IF NOT EXISTS official_retry(url TEXT PRIMARY KEY,attempts INTEGER,next_at REAL)',
            'CREATE TABLE IF NOT EXISTS official_ids(id TEXT PRIMARY KEY)',
            '''CREATE TABLE IF NOT EXISTS official_work(url TEXT PRIMARY KEY, metadata TEXT NOT NULL, discovered REAL NOT NULL, rank INTEGER NOT NULL, last_seen REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS official_outbox(url TEXT PRIMARY KEY, target TEXT NOT NULL, topic INTEGER NOT NULL, messages TEXT NOT NULL, images TEXT NOT NULL, next_part INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending', full_text INTEGER NOT NULL DEFAULT 0, error TEXT, updated REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS official_log(ts REAL NOT NULL, kind TEXT NOT NULL, url TEXT, detail TEXT NOT NULL)''',
            'CREATE INDEX IF NOT EXISTS official_work_rank ON official_work(rank,last_seen)',
            'CREATE INDEX IF NOT EXISTS official_posts_state ON official_posts(state)',
            'CREATE INDEX IF NOT EXISTS official_log_ts ON official_log(ts)',
        ): e.run(sql)
        saved=e.db.execute("SELECT value FROM settings WHERE key='official_thread_id'").fetchone()
        if saved: self.thread=int(saved[0])
        # A crash during a Telegram request has an unknown delivery outcome; never blindly resend it.
        with e.db:
            e.db.execute("UPDATE official_outbox SET state='uncertain',error='Restart during send',updated=? WHERE state='sending'",(time.time(),))
            e.db.execute("UPDATE official_posts SET state='uncertain' WHERE url IN (SELECT url FROM official_outbox WHERE state='uncertain') AND state='pending'")
        self.last_ok=float(self.setting('official_last_ok','0') or 0)
        self.last_source=self.setting('official_last_source','—')
        self.log_event('startup','',f'{VERSION}; topic={self.thread}')

    def setting(self,key,default=''):
        row=self.e.db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        return row[0] if row else default

    def log_event(self,kind,url,detail):
        detail=str(detail).replace('\n',' ')[:360]
        self.e.run('INSERT INTO official_log VALUES(?,?,?,?)',(time.time(),kind,url,detail))
        if kind in ('error','blocked','uncertain','media_error','route_login'):
            self.last_error=f'{kind}: {detail}'
            log.warning('Official %s %s: %s',kind,url,detail)
        else: log.info('Official %s %s: %s',kind,url,detail)

    def valid_topic(self):
        return 1<=self.thread<=2147483647 and self.thread!=self.e.thread

    def set_thread(self,thread):
        if not 1<=thread<=2147483647 or thread==self.e.thread: raise ValueError('Укажите отдельную тему, не тему X')
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_thread_id',?)",(str(thread),))
        self.thread=thread; self.wake.set()

    def enabled(self): return self.setting('official_enabled')=='1'
    def toggle(self,on):
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_enabled',?)",(str(int(on)),)); self.wake.set()

    def blocked_until(self): return float(self.setting('official_blocked_until','0') or 0)
    def block(self,exc):
        until=max(self.blocked_until(),time.time()+exc.delay)
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_blocked_until',?)",(str(until),))
        self.log_event('blocked','',f'{exc}; next check UTC {time.strftime("%H:%M:%S",time.gmtime(until))}')

    def status(self):
        db=self.e.db
        active=db.execute("SELECT count(*) FROM official_work w JOIN official_posts p ON p.url=w.url WHERE p.state='pending'").fetchone()[0]
        legacy=db.execute("SELECT count(*) FROM official_posts p WHERE p.state='pending' AND NOT EXISTS(SELECT 1 FROM official_work w WHERE w.url=p.url)").fetchone()[0]
        uncertain=db.execute("SELECT count(*) FROM official_posts WHERE state='uncertain'").fetchone()[0]
        total=db.execute("SELECT count(*) FROM official_posts WHERE state='sent'").fetchone()[0]
        return (f'🔵 Официальный сайт | {VERSION}\nРежим: {"Включён" if self.enabled() else "Выключен"}\n'
                f'Тема Latest News: {self.thread or "не задана"}\nТема X: {self.e.thread}\n'
                f'Тема: {"настроена" if self.valid_topic() else "укажите отдельную тему"}\n'
                f'Интервал: {self.interval} сек. | источник: {self.last_source}\n'
                f'Очередь: {active} | отправлено всего: {total}\n'
                f'Старые непроверенные ссылки вне очереди: {legacy} | неясная доставка: {uncertain}\n'
                f'Последняя успешная проверка: {time.strftime("%Y-%m-%d %H:%M:%S UTC",time.gmtime(self.last_ok)) if self.last_ok else "нет"}\n'
                f'{self.last}\nПоследняя ошибка: {self.last_error}'
                + ('\nОбщая пауза до '+time.strftime('%H:%M:%S UTC',time.gmtime(self.blocked_until())) if time.time()<self.blocked_until() else '')
                + ''.join('\n'+n+': login-пауза до '+time.strftime('%H:%M:%S UTC',time.gmtime(self.route_until(n))) for n in ('category','pagination','latest','sitemap') if time.time()<self.route_until(n)))

    def diagnostics(self):
        rows=self.e.db.execute('SELECT ts,kind,url,detail FROM official_log ORDER BY rowid DESC LIMIT 12').fetchall()
        uncertain=self.e.db.execute("SELECT url FROM official_posts WHERE state='uncertain' ORDER BY rowid DESC LIMIT 5").fetchall()
        prefix='Неясные отправки (до 5, проверьте наличие в теме):\n'+'\n'.join(r[0] for r in uncertain)+'\n\n' if uncertain else ''
        return (self.status()+'\n\n'+prefix+'Последние события официального сайта:\n'+'\n'.join(f'{time.strftime("%H:%M:%S",time.gmtime(r[0]))} {r[1]} | {r[2] or "—"}\n{r[3]}' for r in rows))[:3800]

    def diagnostic_report(self):
        rows=self.e.db.execute('SELECT ts,kind,url,detail FROM official_log ORDER BY rowid DESC LIMIT 200').fetchall()
        lines=[self.status(),'','UTC | event | public URL | detail']
        for r in rows:
            lines.append(f'{time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(r[0]))} | {r[1]} | {r[2] or "—"} | {r[3]}')
        return '\n'.join(lines)+'\n'

    async def loop(self,bot):
        async with httpx.AsyncClient(timeout=httpx.Timeout(15,connect=8),follow_redirects=False,headers={**HEADERS,'Accept':'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'}) as client:
            while True:
                self.wake.clear()
                try:
                    if self.enabled():
                        async with self.scan_lock: await self.scan(client,bot)
                except asyncio.CancelledError: raise
                except Exception as exc:
                    self.last=f'Ошибка проверки: {type(exc).__name__}: {str(exc)[:240]}'
                    self.log_event('error','',self.last)
                try: await asyncio.wait_for(self.wake.wait(),self.interval)
                except asyncio.TimeoutError: pass

    def route_until(self,name):
        return float(self.setting('official_route_until_'+name,'0') or 0)

    def pause_route(self,name,exc):
        until=max(self.route_until(name),time.time()+900)
        self.e.run('INSERT OR REPLACE INTO settings VALUES(?,?)',('official_route_until_'+name,str(until)))
        self.log_event('route_login',safe_url(exc.url),f'{exc}; route {name} paused until {time.strftime("%H:%M:%S UTC",time.gmtime(until))}')

    async def discover(self,client,catchup=False):
        client.bluecore_trace=self.log_event
        if time.time()<self.blocked_until():
            raise SourceBlocked('Пауза после ограничения доступа',int(self.blocked_until()-time.time()))
        result={}; errors=[]; restricted=set()
        # Category HTML and its own API are one route. If login is required,
        # do not request the API as a way to obtain that gated listing.
        routes=[('category','Men’s Team HTML',listing),('category','Men’s Team API',category_api),('latest','Latest News (Men’s Team filter)',latest_listing)]
        for group,name,fn in routes:
            if time.time()<self.route_until(group):
                restricted.add(group); continue
            try:
                result=await fn(client)
                self.last_source=name
                self.log_event('source_ok','',f'{name}: {len(result)} confirmed public items')
                break
            except SourceBlocked: raise
            except LoginRedirect as exc:
                self.pause_route(group,exc); restricted.add(group)
                errors.append(f'{name}: login required')
                # Independently published Latest News is a public listing of its own.
                # Do not follow login redirects or retrieve any gated article.
                continue
            except Exception as exc:
                detail=f'{name}: {type(exc).__name__}: {str(exc)[:110]}'
                errors.append(detail); self.log_event('source_error','',detail)
        if result:
            if errors: self.log_event('fallback','', '; '.join(errors))
            # Page 1 is sufficient for normal polling. Optional historical pagination
            # is disabled by default and has an independent cooldown.
            if catchup and os.getenv('OFFICIAL_CATCHUP_PAGES','0')=='1' and self.last_source=='Men’s Team HTML' and time.time()>=self.route_until('pagination'):
                for page in (2,3):
                    try:
                        extra=await listing(client,page)
                        if not set(extra)-set(result): break
                        result.update({u:{**d,'catchup':True} for u,d in extra.items() if u not in result})
                    except SourceBlocked as exc:
                        self.block(exc); break
                    except LoginRedirect as exc:
                        self.pause_route('pagination',exc); break
                    except Exception as exc:
                        self.log_event('fallback','',f'Page {page}: {type(exc).__name__}: {str(exc)[:120]}'); break
            return result
        # Two independent login redirects indicate a likely site-wide restriction.
        # Do not continue to other URLs in that situation.
        if restricted=={'category','latest'}:
            until=min(self.route_until('category'),self.route_until('latest'))
            raise SourceBlocked('Both official listings require login; no public listing available',max(1,int(until-time.time())))
        # Public sitemap is an independently published index. Only recent URLs
        # with a separately accessible public article and verified category qualify.
        if time.time()<self.route_until('sitemap'):
            raise ValueError('; '.join(errors)+'; sitemap login cooldown')
        if self.last_sitemap and time.time()-self.last_sitemap<1800:
            raise ValueError('; '.join(errors)+'; sitemap cooldown')
        self.last_sitemap=time.time()
        try: urls=await sitemap_links(client)
        except LoginRedirect as exc:
            self.pause_route('sitemap',exc)
            raise SourceBlocked('Public sitemap requires login',900) from exc
        self.last_source='Recent sitemap (verified articles only)'
        self.log_event('fallback','', '; '.join(errors))
        return {u:{'sitemap':True} for u in urls}

    def register(self,items):
        db=self.e.db; now=time.time()
        seeded=self.setting('official_seeded')=='1'
        if not items: return False
        # An empty/new database must not broadcast its initial history.
        if not seeded:
            with db:
                db.executemany("INSERT OR IGNORE INTO official_posts VALUES(?,'seen',NULL)",[(u,) for u in items])
                db.executemany('INSERT OR IGNORE INTO official_ids VALUES(?)',[(str(d['id']),) for d in items.values() if d.get('id')])
                db.execute("INSERT OR REPLACE INTO settings VALUES('official_seeded','1')")
            self.last=f'Первичная проверка: {len(items)} старых ссылок; новые будут опубликованы автоматически'
            return False
        with db:
            for rank,(u,d) in enumerate(items.items()):
                ident=str(d.get('id') or '')
                canonical=KNOWN_ALIAS.get(u,u)
                if ident and db.execute('SELECT 1 FROM official_ids WHERE id=?',(ident,)).fetchone():
                    db.execute("INSERT OR IGNORE INTO official_posts VALUES(?,'seen',NULL)",(u,)); continue
                if canonical!=u and db.execute("SELECT 1 FROM official_posts WHERE url=? AND state IN ('seen','sent')",(canonical,)).fetchone():
                    db.execute("INSERT OR IGNORE INTO official_posts VALUES(?,'seen',NULL)",(u,)); continue
                row=db.execute('SELECT state,payload FROM official_posts WHERE url=?',(u,)).fetchone()
                if row and row[0] not in ('pending','category_unknown'):
                    if ident and row[0] in ('sent','seen'): db.execute('INSERT OR IGNORE INTO official_ids VALUES(?)',(ident,))
                    continue
                previous_work=db.execute('SELECT 1 FROM official_work WHERE url=?',(u,)).fetchone()
                # Legacy v4 could have sent text then failed on an image. Such attempts are ambiguous.
                # Preserve them for review instead of causing a duplicate.
                if row and row[0]=='pending' and row[1] and not previous_work:
                    db.execute("UPDATE official_posts SET state='uncertain' WHERE url=?",(u,))
                    db.execute('INSERT INTO official_log VALUES(?,?,?,?)',(now,'uncertain',u,'Legacy v4 delivery may have been partially sent; inspect Telegram'))
                    continue
                db.execute("INSERT OR IGNORE INTO official_posts VALUES(?,'pending',NULL)",(u,))
                if row and row[0]=='category_unknown' and d.get('mens_listing'):
                    db.execute("UPDATE official_posts SET state='pending',payload=NULL WHERE url=?",(u,))
                    db.execute('DELETE FROM official_retry WHERE url=?',(u,))
                db.execute('''INSERT INTO official_work(url,metadata,discovered,rank,last_seen) VALUES(?,?,?,?,?)
                    ON CONFLICT(url) DO UPDATE SET metadata=excluded.metadata,rank=excluded.rank,last_seen=excluded.last_seen''',
                    (u,json.dumps(d,ensure_ascii=False),now,rank,now))
                # Fresh listing candidates previously delayed by a huge sitemap backlog become due.
                if not previous_work and row and row[0]=='pending' and not row[1]:
                    db.execute('UPDATE official_retry SET next_at=min(next_at,?) WHERE url=?',(now,u))
        return True

    def mark(self,u,state):
        with self.e.db:
            self.e.db.execute('UPDATE official_posts SET state=? WHERE url=?',(state,u))
            self.e.db.execute('DELETE FROM official_retry WHERE url=?',(u,))

    def telegram_until(self): return float(self.setting('official_telegram_until','0') or 0)

    def telegram_pause(self,exc):
        raw=getattr(exc,'retry_after',None)
        if raw is None: return
        try: delay=max(1,float(raw.total_seconds() if hasattr(raw,'total_seconds') else raw))+1
        except (ValueError,TypeError): return
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_telegram_until',?)",(str(max(self.telegram_until(),time.time()+delay)),))

    def retry(self,u,exc):
        self.telegram_pause(exc)
        row=self.e.db.execute('SELECT attempts FROM official_retry WHERE url=?',(u,)).fetchone(); attempts=(row[0] if row else 0)+1
        delay=[120,300,900,1800,3600,21600][min(attempts-1,5)]
        raw=getattr(exc,'retry_after',None)
        if raw is not None:
            try: delay=max(delay,int(raw.total_seconds() if hasattr(raw,'total_seconds') else raw))
            except (ValueError,TypeError): pass
        self.e.run('INSERT OR REPLACE INTO official_retry VALUES(?,?,?)',(u,attempts,time.time()+delay))
        self.log_event('error',u,f'{type(exc).__name__}: {str(exc)[:200]}; retry in {delay}s')

    def link_data(self,item,target):
        if not item.get('mens_listing') or not item.get('title'): raise ValueError('No public listing title')
        return dict(title=item['title'],body='',video='/en/video/' in target,gallery='/en/news/gallery/' in target,images=[],url=target,link_only=True,parser_version=5)

    async def prepare(self,client,u,item):
        target=KNOWN_ALIAS.get(u,u)
        # Never request a publication which the public listing explicitly marks as restricted.
        if item.get('mens_listing') and (item.get('requiresLogin') is True or item.get('isPremiumContent') is True):
            self.log_event('article_login',target,'Public listing marks content as restricted; headline/link only')
            return self.link_data(item,target)
        # Link-only mode needs no article fetch at all when the category listing is verified.
        if item.get('mens_listing') and (os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1' or time.time()<self.blocked_until()):
            # Catch-up pages may contain old posts. Check age when possible before auto-posting.
            if not item.get('catchup'): return self.link_data(item,target)
        try:
            r=await public_get(client,target)
            resolved=normalize(str(r.url))
            if not resolved: raise ValueError('Not a publication page')
            target=resolved
            if not (item.get('mens_listing') or mens_category(r.text)):
                self.mark(u,'category_unknown'); return None
            d=article(r.text,target)
            if item.get('sitemap') or item.get('catchup'):
                published=stamp(d.get('published'))
                if published is None or published<time.time()-RECOVERY_SECONDS or published>time.time()+3600:
                    self.mark(u,'expired'); return None
            return d
        except LoginRedirect as exc:
            self.log_event('article_login',target,str(exc))
            if item.get('mens_listing') and not item.get('catchup'):
                return self.link_data(item,target)
            self.mark(u,'category_unknown')
            return None
        except SourceBlocked as exc:
            self.block(exc)
            if item.get('mens_listing') and not item.get('catchup'):
                self.log_event('fallback',u,'Source blocked; public listing title/link only')
                return self.link_data(item,target)
            raise
        except Exception as exc:
            if item.get('mens_listing') and not item.get('catchup'):
                # A confirmed public title can still be published when the article is restricted or its markup changes.
                self.log_event('fallback',u,f'Link only: {type(exc).__name__}: {str(exc)[:160]}')
                return self.link_data(item,target)
            raise

    async def send_photos(self,bot,photos,topic,url):
        if not photos or os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1': return
        from telegram import InputMediaPhoto
        for i in range(0,len(photos),10):
            if time.time()<self.telegram_until(): break
            batch=photos[i:i+10]
            try:
                if len(batch)==1: await bot.send_photo(chat_id=self.e.chat,message_thread_id=topic,photo=batch[0])
                else: await bot.send_media_group(chat_id=self.e.chat,message_thread_id=topic,media=[InputMediaPhoto(x) for x in batch])
            except Exception as exc:
                self.telegram_pause(exc)
                self.log_event('media_error',url,f'{type(exc).__name__}: {str(exc)[:180]}; text already delivered, no resend')
                break

    async def send_article(self,bot,d,target,test=False):
        if not self.valid_topic(): raise ValueError('Set a separate Latest News topic first')
        topic=self.thread; messages=article_messages(d,target,test)
        for i,message in enumerate(messages):
            await bot.send_message(chat_id=self.e.chat,message_thread_id=topic,text=message,parse_mode='HTML',disable_web_page_preview=(i!=len(messages)-1))
        if not d.get('video'): await self.send_photos(bot,d.get('images',[]),topic,target)

    async def test_latest(self,bot,count):
        if count not in (1,3,5): raise ValueError('Invalid test count')
        if not self.valid_topic(): return 'Сначала укажите отдельную тему Latest News.'
        if time.time()<self.telegram_until(): return 'Пауза после Telegram RetryAfter; тест не выполняется.'
        if self.test_lock.locked() or self.scan_lock.locked(): return 'Выполняется проверка. Повторите после её завершения.'
        if time.time()<self.blocked_until(): return 'Пауза после ограничения доступа Chelsea; тест не выполняется.'
        async with self.test_lock,self.scan_lock:
            sent=0; errors=0; checked=0; seen=set()
            async with httpx.AsyncClient(timeout=15,follow_redirects=False,headers={**HEADERS,'Accept':'text/html,application/xhtml+xml,*/*'}) as client:
                try: items=await self.discover(client)
                except SourceBlocked as exc: self.block(exc); return str(exc)
                for u,item in list(items.items())[:30]:
                    if sent>=count or time.time()<self.telegram_until(): break
                    target=KNOWN_ALIAS.get(u,u)
                    if target in seen: continue
                    checked+=1
                    try:
                        # Test must never change official_posts or dedup state.
                        if item.get('mens_listing') and (os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1' or item.get('requiresLogin') is True or item.get('isPremiumContent') is True):
                            d=self.link_data(item,target)
                        else:
                            try:
                                r=await public_get(client,target); target=normalize(str(r.url)) or target
                                if not (item.get('mens_listing') or mens_category(r.text)): continue
                                d=article(r.text,target)
                                if item.get('sitemap') and (stamp(d.get('published')) or 0)<time.time()-RECOVERY_SECONDS: continue
                            except SourceBlocked as exc:
                                self.block(exc); raise
                            except Exception:
                                if not item.get('mens_listing'): raise
                                d=self.link_data(item,target)
                        await self.send_article(bot,d,target,test=True)
                        seen.add(target); sent+=1
                    except Exception as exc:
                        errors+=1; self.log_event('error',u,f'Test: {type(exc).__name__}: {str(exc)[:180]}')
                        self.telegram_pause(exc)
                        if isinstance(exc,SourceBlocked) or time.time()<self.telegram_until(): break
            return f'Тест: отправлено {sent}/{count}, проверено {checked}, ошибок {errors}. База антидублей не изменена.'

    async def deliver(self,client,bot,u,item):
        db=self.e.db; ident=str(item.get('id') or '')
        if ident and db.execute('SELECT 1 FROM official_ids WHERE id=?',(ident,)).fetchone(): self.mark(u,'seen'); return False
        out=db.execute('SELECT target,topic,messages,images,next_part,state,full_text FROM official_outbox WHERE url=?',(u,)).fetchone()
        if out is None:
            d=await self.prepare(client,u,item)
            if d is None: return False
            target=d['url']
            if target!=u and db.execute("SELECT 1 FROM official_posts WHERE url=? AND state IN ('sent','seen','uncertain')",(target,)).fetchone(): self.mark(u,'seen'); return False
            messages=article_messages(d,target)
            full=int(os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')=='1' and not d.get('link_only') and not d.get('video'))
            photos=d.get('images',[]) if full else []
            with db:
                db.execute('UPDATE official_posts SET payload=? WHERE url=?',(json.dumps(d,ensure_ascii=False),u))
                db.execute('INSERT INTO official_outbox(url,target,topic,messages,images,next_part,state,full_text,updated) VALUES(?,?,?,?,?,0,\'pending\',?,?)',(u,target,self.thread,json.dumps(messages,ensure_ascii=False),json.dumps(photos),full,time.time()))
            out=(target,self.thread,json.dumps(messages),json.dumps(photos),0,'pending',full)
        target,topic,raw_messages,raw_images,next_part,state,full=out
        if state=='uncertain': self.mark(u,'uncertain'); return False
        if state=='sent': self.mark(u,'sent'); return False
        if topic!=self.thread:
            if next_part:
                self.e.run("UPDATE official_outbox SET state='uncertain',error='Topic changed after partial delivery' WHERE url=?",(u,)); self.mark(u,'uncertain'); return False
            self.e.run('UPDATE official_outbox SET topic=? WHERE url=?',(self.thread,u)); topic=self.thread
        if full and os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1':
            if next_part:
                self.e.run("UPDATE official_outbox SET state='uncertain',error='Republish permission changed' WHERE url=?",(u,)); self.mark(u,'uncertain'); return False
            self.e.run('DELETE FROM official_outbox WHERE url=?',(u,)); return await self.deliver(client,bot,u,item)
        messages=json.loads(raw_messages)
        for i in range(next_part,len(messages)):
            if not self.enabled() or time.time()<self.telegram_until(): return False
            if self.thread!=topic:
                # Settings changed between awaited calls; keep the remainder on hold.
                return False
            self.e.run("UPDATE official_outbox SET state='sending',updated=? WHERE url=?",(time.time(),u))
            try:
                await bot.send_message(chat_id=self.e.chat,message_thread_id=topic,text=messages[i],parse_mode='HTML',disable_web_page_preview=(i!=len(messages)-1))
            except asyncio.CancelledError: raise
            except Exception as exc:
                if type(exc).__name__ in ('BadRequest','Forbidden','RetryAfter','InvalidToken','ChatMigrated'):
                    # Telegram explicitly rejected the request, so retrying the same part is safe.
                    self.e.run("UPDATE official_outbox SET state='pending',error=?,updated=? WHERE url=?",(str(exc)[:300],time.time(),u)); raise
                self.e.run("UPDATE official_outbox SET state='uncertain',error=?,updated=? WHERE url=?",(str(exc)[:300],time.time(),u)); self.mark(u,'uncertain')
                self.log_event('uncertain',u,f'{type(exc).__name__}: delivery outcome unknown; no automatic duplicate')
                return False
            self.e.run("UPDATE official_outbox SET next_part=?,state='pending',error=NULL,updated=? WHERE url=?",(i+1,time.time(),u))
        # Commit text delivery before optional photos; image failure must not resend text.
        with db:
            db.execute("UPDATE official_outbox SET state='sent',updated=? WHERE url=?",(time.time(),u))
            db.execute("UPDATE official_posts SET state='sent' WHERE url IN (?,?)",(u,target))
            db.execute("INSERT OR IGNORE INTO official_posts VALUES(?,'sent',NULL)",(target,))
            db.execute('DELETE FROM official_retry WHERE url=?',(u,))
            if ident: db.execute('INSERT OR IGNORE INTO official_ids VALUES(?)',(ident,))
        self.log_event('sent',u,f'topic={topic}, parts={len(messages)}')
        await self.send_photos(bot,json.loads(raw_images),topic,u)
        return True

    async def scan(self,client,bot):
        client.bluecore_trace=self.log_event
        if not self.valid_topic(): self.last='Укажите отдельную тему Latest News (не тему X)'; return
        source_error=''; items={}; initialized=True
        if time.time()>=self.blocked_until():
            try:
                items=await self.discover(client,catchup=not self.last_discovery or time.time()-self.last_discovery>1200)
                if items:
                    initialized=self.register(items)
                    self.last_discovery=time.time(); self.last_ok=self.last_discovery
                    with self.e.db:
                        self.e.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('official_last_ok',str(self.last_ok)))
                        self.e.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('official_last_source',self.last_source))
                    self.last_error='—'
                    self.log_event('discovery','',f'{self.last_source}: {len(items)} links')
                else: source_error='Свежих подтверждённых ссылок нет'
            except SourceBlocked as exc: self.block(exc); source_error=str(exc)
            except Exception as exc:
                source_error=f'{type(exc).__name__}: {str(exc)[:210]}'
                self.log_event('error','',source_error)
        else: source_error='Пауза после ограничения доступа Chelsea'
        if not initialized:
            self.log_event('seeded','',f'Initial baseline: {len(items)} public items; existing headlines not broadcast')
            return
        # Only candidates rediscovered by the new bounded scanner, not the legacy sitemap queue.
        db=self.e.db; now=time.time()
        with db:
            db.execute("""UPDATE official_posts SET state='expired' WHERE state='pending' AND url IN
                (SELECT w.url FROM official_work w WHERE w.last_seen<? AND NOT EXISTS(SELECT 1 FROM official_outbox o WHERE o.url=w.url))""",(now-RECOVERY_SECONDS,))
            db.execute("DELETE FROM official_log WHERE ts<?",(now-14*86400,))
        rows=db.execute("""SELECT p.url,w.metadata FROM official_posts p JOIN official_work w ON w.url=p.url
            LEFT JOIN official_retry r ON r.url=p.url LEFT JOIN official_outbox o ON o.url=p.url
            WHERE p.state='pending' AND (r.next_at IS NULL OR r.next_at<=?)
            ORDER BY CASE WHEN o.url IS NOT NULL AND o.next_part>0 THEN 0 ELSE 1 END,w.last_seen DESC,w.rank ASC LIMIT 20""",(now,)).fetchall()
        sent=0; errors=0
        for u,raw in rows:
            if not self.enabled() or not self.valid_topic() or time.time()<self.telegram_until(): break
            item=json.loads(raw)
            # When blocked, only a prepared outbox or a verified public listing title is available.
            if time.time()<self.blocked_until() and not db.execute('SELECT 1 FROM official_outbox WHERE url=?',(u,)).fetchone():
                if not item.get('mens_listing') or item.get('catchup'): continue
            try:
                if await self.deliver(client,bot,u,item): sent+=1
            except SourceBlocked as exc:
                self.retry(u,exc); errors+=1; break
            except Exception as exc:
                self.retry(u,exc); errors+=1
                if type(exc).__name__ in ('Forbidden','RetryAfter','InvalidToken','ChatMigrated') or type(exc).__name__=='BadRequest' and ('thread' in str(exc).lower() or 'chat' in str(exc).lower()): break
        self.last=f'{self.last_source}: {len(items)} ссылок | отправлено {sent} | ошибок доставки {errors} | '+time.strftime('%H:%M:%S UTC',time.gmtime())
        if source_error: self.last+='\nИсточник: '+source_error[:260]
        if time.time()<self.telegram_until(): self.last+='\nTelegram: пауза RetryAfter до '+time.strftime('%H:%M:%S UTC',time.gmtime(self.telegram_until()))
