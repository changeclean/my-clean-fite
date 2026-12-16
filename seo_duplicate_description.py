#!/usr/bin/env python3
"""Repair duplicate descriptions using existing, verifiable page-specific content."""
from collections import Counter, defaultdict
from pathlib import Path
from html.parser import HTMLParser
import html
import json
import re
import xml.etree.ElementTree as ET
from seo_recovery_audit import ROOT, SITE, NS, local, Page

def norm(s):
    return " ".join(s.split())

class Content(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.in_body = False
        self.ignore = 0
        self.active = None
        self.buf = []
        self.h1 = []
        self.blocks = []
        self.feed(source)
    def handle_starttag(self, tag, attrs):
        if tag == "body": self.in_body = True
        if not self.in_body: return
        if tag in ("script", "style", "noscript", "template"): self.ignore += 1
        if not self.ignore and self.active is None and tag in ("h1", "h2", "h3", "p"):
            self.active = tag
            self.buf = []
    def handle_endtag(self, tag):
        if self.in_body and tag in ("script", "style", "noscript", "template") and self.ignore:
            self.ignore -= 1
        if self.active == tag and not self.ignore:
            value = norm(" ".join(self.buf))
            if tag == "h1" and value: self.h1.append(value)
            elif value: self.blocks.append(value)
            self.active = None
        if tag == "body": self.in_body = False
    def handle_data(self, data):
        if self.active and not self.ignore: self.buf.append(data)

def topic(title):
    return norm(re.split(r"\s*[|｜]\s*", title, maxsplit=1)[0].removesuffix("체인지클린").strip(" -"))

def htopic(s):
    return norm(re.sub(r"(?:깨끗함이 바뀌는\s*)?체인지클린\s*$", "", s).strip(" -"))

def key(s):
    return re.sub(r"[\s·ㆍ/,\-]+", "", s).casefold()

def supported(s, h1):
    # Require substantive page topic to appear in the visible primary heading.
    return len(s) >= 7 and bool(key(s)) and key(s) in key(h1)

def iter_urls():
    visited = set()
    def visit(url):
        if url in visited: return
        visited.add(url)
        p = local(url)
        if not p: raise ValueError("Missing sitemap: " + url)
        root = ET.parse(p).getroot()
        if root.tag == f"{{{NS}}}sitemapindex":
            for node in root.findall(f"{{{NS}}}sitemap"):
                yield from visit(node.findtext(f"{{{NS}}}loc").strip())
        elif root.tag == f"{{{NS}}}urlset":
            for node in root.findall(f"{{{NS}}}url"):
                yield node.findtext(f"{{{NS}}}loc").strip()
        else: raise ValueError("Unknown sitemap type")
    yield from visit(SITE + "/sitemap.xml")

class MetaTag(HTMLParser):
    def __init__(self, s):
        super().__init__(convert_charrefs=True)
        self.attrs = {}
        self.feed(s)
    def handle_starttag(self, tag, attrs):
        if tag == "meta": self.attrs = dict(attrs)

HEAD = re.compile(r"<head\b[^>]*>[\s\S]*?</head\s*>", re.I)
META = re.compile(r"<meta\b(?:[^>'\"]|\"[^\"]*\"|'[^']*')*>", re.I)
CONTENT = re.compile(r"(\bcontent\s*=\s*)([\"'])(.*?)\2", re.I | re.S)

def replace_description(source, old, new):
    def patch_head(m):
        def patch_tag(tag):
            attrs = MetaTag(tag.group()).attrs
            k = (attrs.get("name") or attrs.get("property") or "").lower()
            if k not in ("description", "og:description", "twitter:description"):
                return tag.group()
            if norm(attrs.get("content") or "") != old:
                return tag.group()
            escaped = html.escape(new, quote=True)
            return CONTENT.sub(lambda c: c[1] + c[2] + escaped + c[2], tag.group(), count=1)
        return META.sub(patch_tag, m.group())
    return HEAD.sub(patch_head, source, count=1)

def run(apply):
    items = {}
    groups = defaultdict(list)
    all_descriptions = Counter()
    counts = Counter()
    for url in iter_urls():
        p = local(url)
        if not p or p in items or p.suffix.lower() != ".html": continue
        source = p.read_bytes().decode("utf-8")
        page = Page(source)
        if page.noindex or len(page.canon) != 1 or local(page.canon[0]) != p: continue
        items[p] = (url, page.title, page.desc)
        counts["audited"] += 1
        if page.desc:
            groups[page.desc].append(p)
            all_descriptions[page.desc] += 1
        else: counts["missing_or_ambiguous_description"] += 1
    if counts["audited"] < 1000: raise SystemExit("Incomplete audit; refusing changes")
    duplicates = {d: paths for d, paths in groups.items() if len(paths) > 1}
    counts["duplicate_groups_before"] = len(duplicates)
    counts["duplicate_excess_before"] = sum(len(x)-1 for x in duplicates.values())
    updates, unresolved = [], []
    for old, paths in sorted(duplicates.items()):
        data = []
        for p in sorted(paths):
            url, title, _ = items[p]
            source = p.read_bytes().decode("utf-8")
            c = Content(source)
            h1 = htopic(c.h1[0]) if len(c.h1) == 1 else ""
            t = topic(title)
            # Prefer the visible heading; use no fabricated location, claim, or case study.
            identity = t if supported(t, h1) else h1
            if len(identity) < 7 or len(identity) > 85 or "청소" not in identity:
                identity = ""
            data.append((p, source, c, identity))
        identities = Counter(key(d[3]) for d in data if d[3])
        # Shared boilerplate and repeated headings do not establish distinct search intent.
        block_frequency = Counter()
        for _, _, c, _ in data:
            block_frequency.update(set(key(b) for b in c.blocks))
        for p, source, c, identity in data:
            url, title, _ = items[p]
            if not identity or identities[key(identity)] != 1:
                unresolved.append({"url":url,"reason":"same_or_unclear_visible_topic"})
                continue
            # A unique primary heading is evidence. Keep the verified existing summary,
            # removing only its common leading topic where possible.
            suffix = old
            if key(identity) in key(old):
                # Do not replace a description with a cosmetic variation of itself.
                unresolved.append({"url":url,"reason":"topic_already_in_description"})
                continue
            # Select a factual, page-specific explanatory sentence, never reviews or live claims.
            specific = []
            for b in c.blocks:
                if not 25 <= len(b) <= 110: continue
                if block_frequency[key(b)] != 1: continue
                if re.search(r'후기|리뷰|★★★★★|고객님|어제|실시간|전화|주소:|©|[\"“”]|예약 신청|[0-9,]+\s*원|%|당일 가능|보장|최고|1등', b): continue
                if not re.search(r'범위|견적|작업|상담|안내|확인|절차|청소', b): continue
                if key(identity) not in key(b) and not any(w in b for w in ("창틀","욕실","주방","폐기물","수납","오염","공간")): continue
                specific.append(b)
            # Only use a verified common informational statement if no unique body sentence exists.
            if specific:
                tail = sorted(specific, key=lambda b:(len(b),b))[0]
            elif any("청소 범위" in b for b in c.blocks) and any("견적" in b or "예약" in b for b in c.blocks):
                tail = "청소 범위와 견적 상담 방법을 확인하세요."
            else:
                unresolved.append({"url":url,"reason":"insufficient_supported_summary"})
                continue
            candidate = norm(identity + " 안내. " + tail)
            if not 25 <= len(candidate) <= 150 or candidate == old or all_descriptions[candidate]:
                unresolved.append({"url":url,"reason":"candidate_not_distinct"})
                continue
            edited = replace_description(source, old, candidate)
            before, after = Page(source), Page(edited)
            if after.desc != candidate or before.title != after.title or before.canon != after.canon or before.body != after.body or before.links != after.links:
                raise SystemExit("Metadata safety check failed: " + str(p))
            if source[source.lower().index("</head"): ] != edited[edited.lower().index("</head"): ]:
                raise SystemExit("Body byte equality failed: " + str(p))
            updates.append({"url":url,"before":old,"after":candidate})
            all_descriptions[old] -= 1
            all_descriptions[candidate] += 1
            if apply: p.write_bytes(edited.encode("utf-8"))
    counts["descriptions_changed"] = len(updates)
    counts["duplicate_groups_after"] = sum(n > 1 for n in all_descriptions.values())
    counts["duplicate_excess_after"] = sum(max(0,n-1) for n in all_descriptions.values())
    counts["unresolved_pages"] = len(unresolved)
    report = {"applied":apply,"counts":dict(counts),"updates":updates,"unresolved":unresolved}
    (ROOT / "duplicate_description_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"counts":dict(counts),"sample_updates":updates[:5],"sample_unresolved":unresolved[:5]},ensure_ascii=False,indent=2))

if __name__ == "__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    run(parser.parse_args().apply)
