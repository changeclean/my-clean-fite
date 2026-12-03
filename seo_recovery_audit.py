#!/usr/bin/env python3
"""Conservative recovery: repair missing OG metadata and audit existing sitemap URLs."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, unquote, urljoin
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
SITE = "https://clever-griffin-93819d.netlify.app"
HOST = urlsplit(SITE).netloc
HEAD = re.compile(r"</head\s*>", re.I)
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
ET.register_namespace("", NS)
def q(name): return "{" + NS + "}" + name

def local(url):
    u = urlsplit(url)
    if u.scheme != "https" or u.netloc != HOST or u.query or u.fragment:
        return None
    parts = unquote(u.path).strip("/")
    p = ROOT / parts
    if u.path.endswith("/") or not parts:
        p = p / "index.html"
    elif not p.suffix:
        p = p / "index.html"
    try:
        p.resolve().relative_to(ROOT)
    except ValueError:
        return None
    return p if p.is_file() and not p.is_symlink() else None

class Page(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.in_head = self.in_title = self.in_body = False
        self.skip = 0
        self.titles, self.meta, self.canon, self.links, self.body = [], defaultdict(list), [], [], []
        self.feed(source)
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "head": self.in_head = True
        if tag == "body": self.in_body = True
        if self.in_head:
            if tag == "title": self.in_title = True
            if tag == "meta":
                key = (a.get("property") or a.get("name") or "").lower()
                self.meta[key].append(a.get("content") or "")
            if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
                self.canon.append(a.get("href") or "")
        if self.in_body:
            if tag in ("script", "style", "noscript"): self.skip += 1
            if tag == "a" and a.get("href"): self.links.append(a["href"])
    def handle_endtag(self, tag):
        if tag == "head": self.in_head = False
        if tag == "title": self.in_title = False
        if tag == "body": self.in_body = False
        if self.in_body and tag in ("script", "style", "noscript") and self.skip: self.skip -= 1
    def handle_data(self, data):
        if self.in_title: self.titles.append(data)
        if self.in_body and not self.skip and data.strip(): self.body.append(data.strip())
    @property
    def title(self): return " ".join("".join(self.titles).split())
    @property
    def desc(self):
        vals = self.meta.get("description", [])
        return " ".join(vals[0].split()) if len(vals) == 1 else ""
    @property
    def noindex(self):
        return any(re.search(r"\b(noindex|none)\b", v, re.I)
                   for k in ("robots", "yeti") for v in self.meta.get(k, []))

def repair(source, page, canonical):
    tags = []
    for k, val in (("og:title", page.title), ("og:description", page.desc),
                   ("og:url", canonical), ("og:type", "website"), ("og:site_name", "체인지클린")):
        if k not in page.meta and val:
            tags.append('<meta property="' + k + '" content="' + html.escape(val, quote=True) + '">')
    if not tags or not HEAD.search(source): return source, 0
    return HEAD.sub(lambda m: "\n" + "\n".join(tags) + "\n" + m.group(), source, count=1), len(tags)

def run(apply):
    counts = Counter()
    issues = defaultdict(list)
    def issue(kind, value):
        counts[kind] += 1
        issues[kind].append(value)
    visited_maps, seen_urls, seen_files = set(), set(), set()
    hashes, descriptions = {}, {}
    pages = {}
    def visit(sitemap):
        if sitemap in visited_maps: return
        visited_maps.add(sitemap)
        p = local(sitemap)
        if not p or p.suffix != ".xml":
            issue("missing_sitemap", sitemap); return
        try: root = ET.parse(p).getroot()
        except ET.ParseError:
            issue("invalid_sitemap_xml", sitemap); return
        if root.tag == q("sitemapindex"):
            for node in root.findall(q("sitemap")):
                visit((node.findtext(q("loc")) or "").strip())
            return
        if root.tag != q("urlset"):
            issue("invalid_sitemap_type", sitemap); return
        changed = False
        for node in root.findall(q("url")):
            loc = node.find(q("loc"))
            url = (loc.text or "").strip() if loc is not None else ""
            counts["sitemap_entries"] += 1
            if url in seen_urls: issue("duplicate_sitemap_url", url)
            seen_urls.add(url)
            file = local(url)
            if not file or file.suffix.lower() != ".html":
                issue("missing_or_non_html_local_target", url); continue
            if file not in pages:
                try:
                    source = file.read_bytes().decode("utf-8")
                    pages[file] = (source, Page(source))
                except (UnicodeError, ValueError):
                    issue("unreadable_html", url); continue
            source, page = pages[file]
            if page.noindex:
                issue("noindex", url); continue
            canonical = page.canon[0] if len(page.canon) == 1 else ""
            if not canonical or local(canonical) != file:
                issue("canonical_missing_or_mismatch", url); continue
            if url != canonical:
                issue("noncanonical_sitemap_url", url)
                # Only correct index.html aliases where both URLs map to the same file.
                if url.endswith("/index.html") and canonical == url[:-len("index.html")]:
                    if loc is not None:
                        loc.text = canonical
                        changed = True
                        counts["sitemap_aliases_corrected"] += 1
            if file in seen_files: continue
            seen_files.add(file)
            counts["unique_html_audited"] += 1
            if not page.title: issue("missing_title", url)
            if not page.desc: issue("missing_empty_or_duplicate_description", url)
            elif page.desc in descriptions: issue("identical_description", [url, descriptions[page.desc]])
            else: descriptions[page.desc] = url
            for key in ("og:title", "og:description"):
                vals = page.meta.get(key, [])
                if not vals or not vals[0].strip(): issue("missing_or_empty_" + key, url)
                if vals and (len(vals) != 1 or not vals[0].strip()):
                    issue("existing_og_needs_manual_review", [url, key])
            if not any(local(urljoin(canonical, link)) for link in page.links):
                issue("no_resolvable_internal_link", url)
            body = " ".join(" ".join(page.body).split())
            if body:
                digest = hashlib.sha256(body.encode()).hexdigest()
                if digest in hashes: issue("identical_visible_body", [url, hashes[digest]])
                else: hashes[digest] = url
            if page.title and page.desc:
                edited, added = repair(source, page, canonical)
                if added:
                    check = Page(edited)
                    assert check.title == page.title and check.desc == page.desc and check.canon == page.canon
                    assert check.body == page.body and check.links == page.links
                    assert repair(edited, check, canonical)[0] == edited
                    counts["html_changed"] += 1
                    counts["og_tags_added"] += added
                    if apply: file.write_bytes(edited.encode("utf-8"))
        if changed and apply:
            ET.indent(root, space="  ")
            p.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n")

    visit(SITE + "/sitemap.xml")
    if not counts["unique_html_audited"]:
        raise SystemExit("No eligible sitemap HTML found; refusing to proceed")
    rss = ROOT / "rss.xml"
    if rss.is_file():
        root = ET.parse(rss).getroot()
        channel = root.find("channel")
        if channel is None: raise SystemExit("Invalid RSS channel")
        existing = {(item.findtext("link") or "").strip() for item in channel.findall("item")}
        for url in existing:
            if not local(url): issue("rss_target_missing", url)
        for area in ("incheon", "bucheon", "gimpo", "goyang"):
            url = SITE + "/areas/" + area + "/"
            file = local(url)
            if not file or url in existing: continue
            page = Page(file.read_bytes().decode("utf-8"))
            if page.noindex or page.canon != [url] or not page.title or not page.desc: continue
            item = ET.SubElement(channel, "item")
            ET.SubElement(item, "title").text = page.title
            ET.SubElement(item, "link").text = url
            ET.SubElement(item, "guid", {"isPermaLink": "true"}).text = url
            ET.SubElement(item, "description").text = page.desc
            # Evergreen existing guides: do not invent a publication date.
            counts["rss_items_added"] += 1
        if counts["rss_items_added"] and apply:
            build = channel.find("lastBuildDate")
            if build is None: build = ET.SubElement(channel, "lastBuildDate")
            build.text = format_datetime(datetime.now(timezone.utc))
            ET.indent(root, space="  ")
            rss.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n")
    report = {"applied": apply, "counts": dict(counts), "issues": dict(issues)}
    (ROOT / "seo_recovery_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["counts"], ensure_ascii=False, indent=2))

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    run(parser.parse_args().apply)
