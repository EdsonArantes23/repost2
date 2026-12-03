import asyncio, json, logging, os, re, time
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
        if p.hostname=='www.chelseafc.com' and re.match(r'^/en/(?:news/article|video)/[^/]+',p.path):
            u=BASE+p.path.rstrip('/')
            if u not in result: result.append(u)
    return result

SITEMAP=BASE+'/en/sitemap.xml'
API=BASE+'/en/api/news/listing/7rJyiGvKIDGe6kNF0jRwJ5'
HEADERS={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36','Accept':'application/json'}

def normalize(u):
    q=urlsplit(urljoin(BASE,u))
    if q.hostname=='www.chelseafc.com' and re.fullmatch(r'/en/(?:news/article|video)/[^/]+/?',q.path):
        return BASE+q.path.rstrip('/')

def is_mens(value):
    if isinstance(value,dict): return any(is_mens(value.get(k)) for k in ('name','title','label','slug','value'))
    if isinstance(value,list): return any(is_mens(v) for v in value)
    return re.sub(r'[^a-z]','',str(value).lower())=='mensteam'

async def listing(client):
    r=await client.get(API,headers=HEADERS); r.raise_for_status(); data=r.json()
    if isinstance(data,dict): data=data.get('items',data.get('initialContent',{}).get('items',[]))
    if not isinstance(data,list) or not data: raise ValueError('Empty news listing')
    result={}
    for item in data:
        if not isinstance(item,dict): continue
        u=normalize(item.get('url') or '')
        if u: result[u]=item
    if not result: raise ValueError('No valid listing URLs')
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
        r=await client.get(u); r.raise_for_status()
        kind,entries=parse_sitemap(r.content)
        if kind=='sitemapindex': pending.extend(x for x,_ in entries if x not in visited)
        else:
            for x,modified in entries:
                q=urlsplit(x)
                if re.match(r'^/en/(?:news/article|video)/[^/]+/?$',q.path):
                    found[BASE+q.path.rstrip('/')]=modified
    if not found: raise ValueError('Sitemap: no article URLs found')
    return sorted(found,key=lambda u:found[u],reverse=True)

def mens_category(html):
    soup=BeautifulSoup(html,'html.parser')
    for a in soup.select('a[href]'):
        if urlsplit(urljoin(BASE,a['href'])).path.rstrip('/')=='/en/news/category/mens-team':
            # Global navigation is not evidence of article category.
            if a.find_parent(['nav','header','footer']): continue
            if a.find_parent('article') or a.find_parent(attrs={'class':re.compile('breadcrumb|categor|tag',re.I)}): return True
    for m in soup.select('meta[property="article:section"],meta[name="article:section"]'):
        if re.fullmatch(r"men(?:’|'|)s team",m.get('content','').strip(),re.I): return True
    for script in soup.select('script[type="application/ld+json"]'):
        try: obj=json.loads(script.get_text())
        except (ValueError,TypeError): continue
        def walk(x):
            if isinstance(x,dict):
                v=x.get('articleSection',[]); v=v if isinstance(v,list) else [v]
                if any(re.fullmatch(r"men(?:’|'|)s team",str(y).strip(),re.I) for y in v): return True
                return any(walk(y) for y in x.values())
            return isinstance(x,list) and any(walk(y) for y in x)
        if walk(obj): return True
    return False

def article(html,url):
    s=BeautifulSoup(html,'html.parser'); data=[]
    def walk(x):
        if isinstance(x,dict):
            if any(t in str(x.get('@type','')) for t in ('Article','VideoObject')): data.append(x)
            for v in x.values(): walk(v)
        elif isinstance(x,list):
            for v in x: walk(v)
    for script in s.select('script[type="application/ld+json"]'):
        try: walk(json.loads(script.get_text()))
        except (ValueError,TypeError): pass
    def meta(k):
        t=s.find('meta',attrs={'property':k}) or s.find('meta',attrs={'name':k}); return t.get('content','') if t else ''
    d=next((x for x in data if 'Article' in str(x.get('@type'))),{})
    v=next((x for x in data if 'VideoObject' in str(x.get('@type'))),{})
    h=s.select_one('h1'); title=d.get('headline') or (h.get_text(' ',strip=True) if h else '') or v.get('name') or meta('og:title')
    video='/en/video/' in url or meta('og:type').startswith('video') or bool(v and not d)
    root=s.select_one('article') or s.select_one('main')
    body=d.get('articleBody') or ('\n\n'.join(p.get_text(' ',strip=True) for p in root.select('p') if p.get_text(strip=True)) if root else '')
    desc=v.get('description') or meta('og:description') or d.get('description','')
    if not title or (not video and not body): raise ValueError('Article content unavailable')
    return dict(title=str(title),body=str(desc if video else body),description=str(desc),video=video,url=url)

class Official:
    def __init__(self,e):
        self.e=e; self.thread=int(os.getenv('OFFICIAL_THREAD_ID',str(e.thread))); self.interval=max(60,int(os.getenv('OFFICIAL_INTERVAL','120'))); self.wake=asyncio.Event(); self.test_lock=asyncio.Lock(); self.last='Нет проверок'
        e.run('CREATE TABLE IF NOT EXISTS official_posts(url TEXT PRIMARY KEY,state TEXT NOT NULL, payload TEXT)')
        e.run('CREATE TABLE IF NOT EXISTS official_retry(url TEXT PRIMARY KEY, attempts INTEGER, next_at REAL)')
        e.run('CREATE TABLE IF NOT EXISTS official_ids(id TEXT PRIMARY KEY)')
        saved=e.db.execute("SELECT value FROM settings WHERE key='official_thread_id'").fetchone()
        if saved: self.thread=int(saved[0])
    def set_thread(self,thread):
        if not 1<=thread<=2147483647: raise ValueError('Invalid topic ID')
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_thread_id',?)",(str(thread),))
        self.thread=thread
    def enabled(self):
        r=self.e.db.execute("SELECT value FROM settings WHERE key='official_enabled'").fetchone(); return bool(r and r[0]=='1')
    def toggle(self,on):
        self.e.run("INSERT OR REPLACE INTO settings VALUES('official_enabled',?)",(str(int(on)),)); self.wake.set()
    async def loop(self,bot):
        async with httpx.AsyncClient(timeout=20,follow_redirects=True,headers={**HEADERS,'Accept':'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'}) as client:
            while True:
                try:
                    if self.enabled(): await self.scan(client,bot)
                except asyncio.CancelledError: raise
                except Exception as exc: self.last=str(exc)[:300]; log.warning('Official: %s',self.last)
                try: await asyncio.wait_for(self.wake.wait(),self.interval)
                except asyncio.TimeoutError: pass
                self.wake.clear()
    async def send_article(self,bot,d,target,test=False):
        title=str(d['title'])[:500]
        # Prefer publisher-provided description, not a cut-off body paragraph.
        description=str(d.get('description') or '').strip()
        if not description and not d.get('video'):
            description=str(d.get('body','')).split('\n\n')[0].strip()
        # Keep a brief source excerpt; never end with a dangling heading.
        words=description.split()
        if len(words)>25:
            description=' '.join(words[:25]).rstrip(',:;')+'…'
        if description.endswith(':'): description=''
        parts=[('<b>🧪 TEST</b>\n' if test else '')+'<b>'+escape(title)+'</b>']
        if d.get('video'): parts.append('Video inside')
        elif description: parts.append(escape(description))
        parts.append(escape(target))
        await bot.send_message(chat_id=self.e.chat,message_thread_id=self.thread,text='\n\n'.join(parts),parse_mode='HTML',disable_web_page_preview=False)

    async def test_latest(self,bot,count):
        if count not in (1,3,5): raise ValueError('Invalid test count')
        if self.test_lock.locked(): return 'Тест уже выполняется.'
        async with self.test_lock:
            sent=0; errors=0; checked=0; seen=set()
            async with httpx.AsyncClient(timeout=20,follow_redirects=True,headers={**HEADERS,'Accept':'text/html,application/xhtml+xml,*/*'}) as client:
                try: items=await listing(client); urls=list(items)
                except Exception: items={}; urls=await sitemap_links(client)
                for u in urls[:30]:
                    if sent>=count: break
                    target=KNOWN_ALIAS.get(u,u)
                    if target in seen: continue
                    checked+=1
                    try:
                        r=await client.get(target); r.raise_for_status()
                        target=normalize(str(r.url)) or target
                        if target in seen: continue
                        if not (is_mens(items.get(u,{}).get('category')) or mens_category(r.text)): continue
                        d=article(r.text,target)
                        await self.send_article(bot,d,target,test=True)
                        seen.add(target); sent+=1
                    except Exception as exc:
                        errors+=1; log.warning('Official test %s: %s',target,exc)
            return f'Тест: отправлено {sent}/{count}, проверено {checked}, ошибок {errors}. База антидублей не изменена.'

    async def scan(self,client,bot):
        items={}; source='API'
        try: items=await listing(client)
        except Exception as exc:
            log.warning('Official listing unavailable: %s',exc); source='Sitemap'
        urls=list(items) if items else await sitemap_links(client)
        seeded=self.e.db.execute("SELECT 1 FROM settings WHERE key='official_seeded'").fetchone()
        if not seeded:
            with self.e.db:
                self.e.db.executemany("INSERT OR IGNORE INTO official_posts VALUES(?,'seen',NULL)",[(u,) for u in urls]); self.e.db.execute("INSERT INTO settings VALUES('official_seeded','1')")
            self.last=f'Первичная проверка: {len(urls)} старых ссылок'; return
        with self.e.db:
            self.e.db.executemany("INSERT OR IGNORE INTO official_posts VALUES(?,'pending',NULL)",[(u,) for u in reversed(urls)])
        sent=0; errors=0
        rows=self.e.db.execute("SELECT p.url,p.payload FROM official_posts p LEFT JOIN official_retry r ON p.url=r.url WHERE p.state='pending' AND (r.next_at IS NULL OR r.next_at<=?) ORDER BY p.rowid LIMIT 20",(time.time(),)).fetchall()
        for u,payload in rows:
            if not self.enabled(): break
            target=KNOWN_ALIAS.get(u,u); item=items.get(target,{})
            ident=str(item.get('id') or '')
            try:
                if target!=u and self.e.db.execute("SELECT 1 FROM official_posts WHERE url=? AND state='sent'",(target,)).fetchone() or ident and self.e.db.execute('SELECT 1 FROM official_ids WHERE id=?',(ident,)).fetchone():
                    self.e.run("UPDATE official_posts SET state='seen' WHERE url=?",(u,)); continue
                if payload: d=json.loads(payload)
                else:
                    r=await client.get(target); r.raise_for_status()
                    target=normalize(str(r.url)) or target
                    if not (is_mens(item.get('category')) or mens_category(r.text)):
                        if item.get('category'):
                            self.e.run("UPDATE official_posts SET state='category_unknown' WHERE url=?",(u,)); continue
                        raise ValueError('Men’s Team category not confirmed')
                    try: d=article(r.text,target)
                    except ValueError:
                        if not item.get('title'): raise
                        soup=BeautifulSoup(r.text,'html.parser'); meta=soup.select_one('meta[property="og:description"]')
                        d=dict(title=str(item['title']),body=meta.get('content','') if meta else '',video='video' in str(item.get('type','')).lower() or '/en/video/' in target,url=target)
                    self.e.run('UPDATE official_posts SET payload=? WHERE url=?',(json.dumps(d),u))
                target=d.get('url',target)
                if target!=u and self.e.db.execute("SELECT 1 FROM official_posts WHERE url=? AND state='sent'",(target,)).fetchone():
                    self.e.run("UPDATE official_posts SET state='seen' WHERE url=?",(u,)); continue
                await self.send_article(bot,d,target)
                with self.e.db:
                    self.e.db.execute("UPDATE official_posts SET state='sent' WHERE url IN (?,?)",(u,target))
                    self.e.db.execute("INSERT OR IGNORE INTO official_posts VALUES(?,'sent',NULL)",(target,))
                    if ident: self.e.db.execute('INSERT OR IGNORE INTO official_ids VALUES(?)',(ident,))
                    self.e.db.execute('DELETE FROM official_retry WHERE url=?',(u,))
                sent+=1
            except Exception as exc:
                errors+=1
                row=self.e.db.execute('SELECT attempts FROM official_retry WHERE url=?',(u,)).fetchone(); attempts=(row[0] if row else 0)+1
                delay=[120,300,900,1800,3600,21600][min(attempts-1,5)]
                self.e.run('INSERT OR REPLACE INTO official_retry VALUES(?,?,?)',(u,attempts,time.time()+delay))
                log.warning('Official article %s: %s; retry in %ss',target,exc,delay)
        self.last=f'{source}: {len(urls)} ссылок | отправлено {sent} | ошибок {errors} | '+time.strftime('%H:%M:%S UTC',time.gmtime())
