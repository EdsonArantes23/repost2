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
    return dict(title=str(title),body=str(desc if video else body),video=video,url=url)

class Official:
    def __init__(self,e):
        self.e=e; self.thread=int(os.getenv('OFFICIAL_THREAD_ID',str(e.thread))); self.interval=max(60,int(os.getenv('OFFICIAL_INTERVAL','120'))); self.wake=asyncio.Event(); self.last='Нет проверок'
        e.run('CREATE TABLE IF NOT EXISTS official_posts(url TEXT PRIMARY KEY,state TEXT NOT NULL, payload TEXT)')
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
        async with httpx.AsyncClient(timeout=20,follow_redirects=True,headers={'User-Agent':'BLUECORE News Reader/1.0'}) as client:
            while True:
                try:
                    if self.enabled(): await self.scan(client,bot)
                except asyncio.CancelledError: raise
                except Exception as exc: self.last=str(exc)[:300]; log.warning('Official: %s',self.last)
                try: await asyncio.wait_for(self.wake.wait(),self.interval)
                except asyncio.TimeoutError: pass
                self.wake.clear()
    async def scan(self,client,bot):
        urls=await sitemap_links(client)
        seeded=self.e.db.execute("SELECT 1 FROM settings WHERE key='official_seeded'").fetchone()
        if not seeded:
            with self.e.db:
                self.e.db.executemany("INSERT OR IGNORE INTO official_posts VALUES(?,'seen',NULL)",[(u,) for u in urls]); self.e.db.execute("INSERT INTO settings VALUES('official_seeded','1')")
            self.last=f'Первичная проверка: {len(urls)} старых ссылок'; return
        for u in reversed(urls): self.e.run("INSERT OR IGNORE INTO official_posts VALUES(?,'pending',NULL)",(u,))
        for row in self.e.db.execute("SELECT url,payload FROM official_posts WHERE state='pending' ORDER BY rowid LIMIT 20").fetchall():
            if not self.enabled(): break
            u=row[0]
            try:
                if row[1]: d=json.loads(row[1])
                else:
                    r=await client.get(u); r.raise_for_status()
                    if not mens_category(r.text):
                        self.e.run("UPDATE official_posts SET state='category_unknown' WHERE url=?",(u,)); log.info('Official category not confirmed: %s',u); continue
                    d=article(r.text,u); self.e.run('UPDATE official_posts SET payload=? WHERE url=?',(json.dumps(d),u))
                # Publish a short factual preview rather than copying the entire copyrighted article.
                body=d['body']; excerpt=body[:240].rsplit(' ',1)[0]+'…' if len(body)>240 else body
                text='<b>'+escape(d['title'][:500])+'</b>\n\n'+('Video inside\n\n' if d['video'] else '')+escape(excerpt)+'\n\n'+escape(u)
                await bot.send_message(chat_id=self.e.chat,message_thread_id=self.thread,text=text,parse_mode='HTML',disable_web_page_preview=False)
                self.e.run("UPDATE official_posts SET state='sent' WHERE url=?",(u,))
            except Exception as exc: log.warning('Official article %s: %s',u,exc)
        self.last=f'Sitemap: {len(urls)} ссылок | '+time.strftime('%H:%M:%S UTC',time.gmtime())
