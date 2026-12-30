#!/usr/bin/env python3
"""Refresh the homepage's two public feeds, preserving each last good snapshot.

Runs from the repository root. No credentials or external dependencies.
Only marker-delimited homepage sections and the two JSON caches are updated.
The Imgur gallery is deliberately editorially curated and stored locally.
"""
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
import json
import re
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
CMS = "https://cms.tyclifford.com/feed.xml"
DID = "did:plc:wdolp7qjekv5jqgz7h2r5peb"
BSKY = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?" + urlencode(
    {"actor": DID, "limit": 20, "filter": "posts_no_replies"}
)
CAP = 2 * 1024 * 1024

def fetch(url):
    req = Request(url, headers={"User-Agent": "tyclifford.com public-feed updater/1.0",
                                "Accept": "application/rss+xml, application/atom+xml, application/json, text/xml"})
    with urlopen(req, timeout=25) as resp:
        if urlparse(resp.geturl()).scheme != "https" or urlparse(resp.geturl()).hostname != urlparse(url).hostname:
            raise ValueError("unexpected redirect host")
        content = resp.read(CAP + 1)
    if len(content) > CAP:
        raise ValueError("upstream response too large")
    return content

class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip += 1
        elif tag in {"p", "div", "br", "li", "blockquote"} and not self.skip:
            self.parts.append(" ")
    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.skip:
            self.skip -= 1
        elif tag in {"p", "div", "li", "blockquote"} and not self.skip:
            self.parts.append(" ")
    def handle_data(self, text):
        if not self.skip:
            self.parts.append(text)

def plain(value, limit=200):
    parser = PlainText()
    parser.feed(str(value or ""))
    text = " ".join("".join(parser.parts).split())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip() + "…"
    return text

def safe_url(value, host=None):
    value = str(value or "").strip()
    p = urlparse(value)
    if (p.scheme != "https" or not p.hostname or p.username or p.password
            or any(c.isspace() or ord(c) < 32 for c in value)):
        return ""
    if host and p.hostname != host:
        return ""
    return value

def iso_date(value):
    value = str(value or "").strip()
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(value).date().isoformat()
        except (ValueError, TypeError, AttributeError, OverflowError):
            return ""

def localname(tag):
    return tag.split("}")[-1]

def children(node, name):
    return [c for c in node if localname(c.tag) == name]

def child_text(node, *names):
    for name in names:
        for c in children(node, name):
            v = "".join(c.itertext()).strip()
            if v:
                return v
    return ""

def parse_writing(raw):
    # Standard ElementTree does not resolve remote entities. Reject DTDs outright.
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("DTD not allowed")
    xml = ET.fromstring(raw)
    items = [n for n in xml.iter() if localname(n.tag) in {"item", "entry"}]
    found = []
    seen = set()
    for item in items:
        title = plain(child_text(item, "title"), 200)
        links = [c.get("href") or (c.text or "") for c in children(item, "link")
                 if c.get("rel", "alternate") == "alternate"]
        url = next((u for x in links if (u := safe_url(x, "cms.tyclifford.com"))), "")
        d = iso_date(child_text(item, "pubDate", "published", "updated", "date"))
        category = next((plain(c.get("term") or c.text, 40) for c in children(item, "category") if c.get("term") or c.text), "Blog")
        excerpt = plain(child_text(item, "description", "summary", "encoded", "content"), 190)
        if title and url and d and url not in seen:
            seen.add(url)
            found.append({"title":title,"category":category,"date":d,"excerpt":excerpt,"url":url})
    if not found:
        raise ValueError("no usable CMS items")
    return sorted(found, key=lambda x: x["date"], reverse=True)[:3]

def parse_bluesky(raw):
    payload = json.loads(raw)
    found = []
    seen = set()
    for item in payload.get("feed", []):
        p = item.get("post", {})
        author = p.get("author", {})
        record = p.get("record", {})
        reason = item.get("reason") or {}
        if author.get("did") != DID or reason.get("$type") or record.get("reply"):
            continue
        uri = str(p.get("uri", ""))
        prefix = f"at://{DID}/app.bsky.feed.post/"
        if not uri.startswith(prefix):
            continue
        key = uri[len(prefix):]
        if not re.fullmatch(r"[A-Za-z0-9._~:-]+", key):
            continue
        created = str(record.get("createdAt", ""))
        try:
            stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stamp = stamp.astimezone(timezone.utc)
        except ValueError:
            continue
        if key in seen:
            continue
        seen.add(key)
        # Text is plain in AT Protocol; HTML is escaped on output.
        content = str(record.get("text") or "").strip()
        if not content:
            content = "Media post — view the original on Bluesky."
        external = (p.get("embed") or {}).get("external") or {}
        link = safe_url(external.get("uri"))
        ext_title = plain(external.get("title"), 160)
        # If the post has an explicit link facet but no preview, use the link.
        if not link:
            for facet in record.get("facets", []):
                for feat in facet.get("features", []):
                    if feat.get("$type") == "app.bsky.richtext.facet#link":
                        link = safe_url(feat.get("uri"))
                        if link:
                            break
                if link:
                    break
        found.append((stamp,{"date":stamp.date().isoformat(),"text":content[:1000],
                 "url":f"https://bsky.app/profile/tyclifford.com/post/{key}",
                 "link":link,"link_title":ext_title or (urlparse(link).hostname if link else "")}))
    if not found:
        raise ValueError("no usable Bluesky posts")
    return [p for _,p in sorted(found,key=lambda x:x[0],reverse=True)[:2]]

def pretty(d, year=False):
    obj=date.fromisoformat(d)
    return f"{obj.strftime('%b')} {obj.day}"+(f", {obj.year}" if year else "")

def write_articles(items):
    rows = []
    for x in items:
        rows.append(f'<article class="article"><span class="type">{escape(x["category"])}</span> · <time datetime="{x["date"]}">{pretty(x["date"],True)}</time><h4><a href="{escape(x["url"],quote=True)}">{escape(x["title"])}</a></h4>' +
                    (f'<p>{escape(x["excerpt"])}</p>' if x["excerpt"] else "") + '</article>')
    return "\n".join(rows)

def write_posts(items):
    rows = []
    for x in items:
        link = (f'<a href="{escape(x["link"],quote=True)}" class="post-link">{escape(x["link_title"])} ↗</a>' if x["link"] else "")
        text = escape(x["text"]).replace("\n","<br>")
        rows.append(f'<article class="post"><div class="post-head"><img class="avatar" src="/social-preview.jpg" alt=""><div class="post-name">Prof. Ty Clifford <small>@tyclifford.com</small></div><time datetime="{x["date"]}">{pretty(x["date"])}</time></div><p>{text}</p>{link}<a class="text-link" href="{escape(x["url"],quote=True)}">View original post ↗</a></article>')
    return "\n".join(rows)

def replace_block(page, key, markup):
    a=f"<!-- BEGIN {key} -->"; b=f"<!-- END {key} -->"
    if page.count(a)!=1 or page.count(b)!=1:
        raise ValueError("missing or duplicate markers: "+key)
    start=page.index(a)+len(a); end=page.index(b)
    if end < start:
        raise ValueError("invalid markers: "+key)
    return page[:start]+"\n"+markup+"\n"+page[end:]

def atomic_text(path, text):
    tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(text,encoding="utf-8")
    tmp.replace(path)

def refresh(root=ROOT, loader=fetch):
    page_path=root/"index.html"
    original=page_path.read_text(encoding="utf-8")
    page=original
    caches={}
    for key,url,parser,renderer in [
        ("WRITING",CMS,parse_writing,write_articles),
        ("BLUESKY",BSKY,parse_bluesky,write_posts),
    ]:
        path=root/f"home-{key.lower()}.json"
        try:
            data=parser(loader(url))
            previous=json.loads(path.read_text(encoding="utf-8"))
            if previous==data:
                print(f"{key}: unchanged")
                continue
            page=replace_block(page,key,renderer(data))
            caches[path]=json.dumps(data,ensure_ascii=False,indent=2)+"\n"
            print(f"{key}: {len(data)} fresh posts")
        except Exception as exc:
            print(f"::warning::{key}: {str(exc)[:300].replace(chr(10),' ')}; retained last good snapshot")
    if page != original:
        atomic_text(page_path,page)
    for path,value in caches.items():
        atomic_text(path,value)

if __name__ == "__main__":
    refresh()
