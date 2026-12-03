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
        if p.hostname=='www.chelseafc.com' and re.match(r'^/en/(?:news/article|news/gallery|video)/[^/]+',p.path):
            u=BASE+p.path.rstrip('/')
            if u not in result: result.append(u)
    return result

SITEMAP=BASE+'/en/sitemap.xml'
API=BASE+'/en/api/news/listing/7rJyiGvKIDGe6kNF0jRwJ5'
HEADERS={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36','Accept':'application/json'}

def normalize(u):
    q=urlsplit(urljoin(BASE,u))
    if q.hostname=='www.chelseafc.com' and re.fullmatch(r'/en/(?:news/article|news/gallery|video)/[^/]+/?',q.path):
        return BASE+q.path.rstrip('/')

def is_mens(value):
    if isinstance(value,dict): return any(is_mens(value.get(k)) for k in ('name','title','label','slug','value'))
    if isinstance(value,list): return any(is_mens(v) for v in value)
    return re.sub(r'[^a-z]','',str(value).lower())=='mensteam'

def props(soup, name):
    node=soup.select_one(f'[data-component="{name}"]')
    return json.loads(node.get('data-props','{}')) if node else {}

def category_items(html):
    data=props(BeautifulSoup(html,'html.parser'),'NewsListModule')
    if not is_mens(data.get('title')): raise ValueError('Men’s Team listing not confirmed')
    result={}
    for item in data.get('initialContent',{}).get('items',[]):
        u=normalize(item.get('url') or '')
        if u: result[u]={**item,'mens_listing':True}
    if not result: raise ValueError('Empty Men’s Team listing')
    return result

async def listing(client):
    r=await client.get(CATEGORY); r.raise_for_status()
    return category_items(r.text)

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
                if re.match(r'^/en/(?:news/article|news/gallery|video)/[^/]+/?$',q.path):
                    found[BASE+q.path.rstrip('/')]=modified
    if not found: raise ValueError('Sitemap: no article URLs found')
    return sorted(found,key=lambda u:found[u],reverse=True)

def mens_category(html):
    soup=BeautifulSoup(html,'html.parser')
    h=props(soup,'ArticleHeader').get('articleHeaderDetails',{})
    v=props(soup,'VideoDetails').get('videoDetail',{})
    return is_mens(h.get('category')) or any(t.get('url')=='/en/news/tag/men' for t in v.get('tags',[]) if isinstance(t,dict))

def article(html,url):
    s=BeautifulSoup(html,'html.parser')
    h=props(s,'ArticleHeader').get('articleHeaderDetails',{})
    v=props(s,'VideoDetails').get('videoDetail',{})
    video='/en/video/' in url
    gallery='/en/news/gallery/' in url
    if props(s,'ArticleLoginOverlay').get('requiresLogin') or v.get('requiresLogin'):
        raise ValueError('Restricted content')
    title=(v if video else h).get('title')
    if not title: raise ValueError('Missing publication header')
    blocks=[]; images=[]
    def add_image(img):
        u=(img or {}).get('file',{}).get('url','')
        if u.startswith('http://'): u='https://'+u[7:]
        if urlsplit(u).hostname in ('img.chelseafc.com','res.cloudinary.com') and u not in images: images.append(u)
    add_image(v.get('image') if video else h.get('header',{}).get('backgroundImage'))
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
    return dict(title=title,body='\n\n'.join(blocks),description=v.get('description',''),video=video,gallery=gallery,images=images,url=url,parser_version=4)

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
    if not d.get('video') and os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')!='1':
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
        messages=article_messages(d,target,test)
        for message in messages:
            await bot.send_message(chat_id=self.e.chat,message_thread_id=self.thread,text=message,parse_mode='HTML',disable_web_page_preview=(message!=messages[-1]))
        if os.getenv('OFFICIAL_REPUBLISH_AUTHORIZED','0')=='1' and not d.get('video'):
            from telegram import InputMediaPhoto
            photos=d.get('images',[])
            for i in range(0,len(photos),10):
                batch=photos[i:i+10]
                if len(batch)==1: await bot.send_photo(chat_id=self.e.chat,message_thread_id=self.thread,photo=batch[0])
                else: await bot.send_media_group(chat_id=self.e.chat,message_thread_id=self.thread,media=[InputMediaPhoto(x) for x in batch])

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
                        if not (items.get(u,{}).get('mens_listing') or mens_category(r.text)): continue
                        d=article(r.text,target)
                        await self.send_article(bot,d,target,test=True)
                        seen.add(target); sent+=1
                    except Exception as exc:
                        errors+=1; log.warning('Official test %s: %s',target,exc)
            return f'Тест: отправлено {sent}/{count}, проверено {checked}, ошибок {errors}. База антидублей не изменена.'

    async def scan(self,client,bot):
        items={}; source='Men’s Team HTML'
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
                if payload and json.loads(payload).get('parser_version')==4: d=json.loads(payload)
                else:
                    r=await client.get(target); r.raise_for_status()
                    target=normalize(str(r.url)) or target
                    if not (item.get('mens_listing') or mens_category(r.text)):
                        if item.get('category'):
                            self.e.run("UPDATE official_posts SET state='category_unknown' WHERE url=?",(u,)); continue
                        raise ValueError('Men’s Team category not confirmed')
                    d=article(r.text,target)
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
