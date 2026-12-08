#!/usr/bin/env python3
"""Report broken internal links and malformed URLs in a built Jekyll site.

Runs offline against the production build (_site_prod): every link that
points into this site is resolved the way a browser would (honoring each
page's <base href>) and checked against the built files, following the
Redirect rules in .htaccess. URLs to other sites are only inventoried, for
the separate external link check.

Given the previous run's report (--previous), the Slack summary leads with
what this update broke or fixed and only counts problems that were already
there, so an unfixed link does not repeat in every post.

The script is report-only. It writes:
  --html PATH              a standalone report page (published on the staging site)
  <out>/report.md          readable report (also appended to the job summary)
  <out>/report.json        all findings; the next run's --previous
  <out>/external-urls.json every external URL and the pages that use it
and sets the `slack_text` step output: a YAML double-quoted string that the
Slack notification embeds as-is.

Standard library only.
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import html
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

REPORT_VERSION = 2
SITE_HOSTS = {"sbn.psi.edu"}
SKIP_SCHEMES = {"mailto", "tel", "javascript", "data", "blob", "about"}
EXTERNAL_SCHEMES = {"http", "https", "ftp"}
# JS files whose string literals are link data rather than library code.
JS_DATA_FILES = ["js/search-data.js", "shape-models/js/*.js"]
LINK_ATTRS = {"href", "src", "poster", "data"}
ZERO_WIDTH = re.compile("[​‌‍⁠﻿]|%E2%80%8[BCD]|%E2%81%A0|%EF%BB%BF", re.I)
NESTED_URL = re.compile(r"https?:/", re.I)
CSS_URL = re.compile(r"url\(\s*(['\"]?)([^'\")]+)\1\s*\)", re.I)
MAX_REDIRECTS = 10
SUGGEST_CUTOFF = 0.85   # minimum similarity for a "did you mean"
SUGGEST_MARGIN = 0.05   # best match must beat the runner-up by this much
SLACK_ITEM_LIMIT = 8
SLACK_TEXT_LIMIT = 2900  # Slack section text limit is 3000

# Plain-language description of each problem, completing
# "On <page>, the link "<text>" ..." (see describe()).
PROBLEMS = {
    "missing": "goes to a page or file that doesn't exist",
    "missing_redirect": "goes through a site redirect to a page that doesn't exist",
    "gone": "goes to a page the site marks as permanently removed",
    "redirect_loop": "goes through site redirects that loop forever",
    "too_many_redirects": "goes through too many site redirects",
    "bad_scheme": "has a typo at the start of the address",
    "missing_slash": "is missing a slash after",
    "missing_colon": "is missing the colon after http/https",
    "zero_width": "contains an invisible character (usually from copy-and-paste)",
    "whitespace": "contains a space",
    "nested_url": "has a full web address pasted inside a shortened link",
    "trailing_punct": "ends with a stray",
    "unparseable": "isn't a valid web address",
    "bad_base": "has a page base address (<base href>) that isn't valid",
    "unreadable": "couldn't be read by the link checker",
}


class Finding:
    """One problem. `code` is a key of PROBLEMS; `target` is the resolved
    path or offending fragment; `suggestion` is an optional corrected link."""

    def __init__(self, code, source, link, text="", target="", suggestion=""):
        self.code, self.source, self.link = code, source, link
        self.text, self.target, self.suggestion = text, target, suggestion

    @property
    def key(self):
        return f"{self.code}\x1f{self.source}\x1f{self.link}"

    def as_dict(self):
        return {"code": self.code, "source": self.source, "link": self.link, "text": self.text,
                "target": self.target, "suggestion": self.suggestion}


def parse_srcset(value: str) -> list[str]:
    """URLs from a srcset attribute (HTML spec candidate parsing, simplified)."""
    urls, i, n = [], 0, len(value)
    while i < n:
        while i < n and (value[i].isspace() or value[i] == ","):
            i += 1
        start = i
        while i < n and not value[i].isspace():
            i += 1
        url = value[start:i]
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            while i < n and value[i] != ",":  # skip descriptors
                i += 1
        if url:
            urls.append(url)
    return urls


class PageParser(HTMLParser):
    """Collects <base href> and every link on a page, with a short
    description of each (the link text, image alt text, or element kind)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.base = None
        self.is_document = False  # False for fragments such as Angular partials
        self.links: list[list[str]] = []  # [url, text]
        self._in_style = False
        self._open_anchors: list[int] = []  # indexes into links
        self._titles: dict[int, str] = {}    # fallback text for each <a>

    def handle_decl(self, decl):
        if decl.lower().startswith("doctype"):
            self.is_document = True

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("html", "head", "body"):
            self.is_document = True
        if tag == "style":
            self._in_style = True
        if tag == "base":
            if self.base is None and a.get("href") is not None:
                self.base = a["href"].strip()
            return
        if tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\"]+)", a.get("content") or "", re.I)
            if m:
                self.links.append([m.group(1), "automatic page redirect"])
            return
        if tag == "form":
            return
        kind = {"img": "image", "script": "script", "link": "stylesheet or icon", "iframe": "embedded frame",
                "video": "video", "audio": "audio", "source": "media file", "object": "embedded object"}.get(tag, tag)
        label = (a.get("alt") or a.get("title") or "").strip() or kind
        if tag == "img" and a.get("alt"):
            for i in self._open_anchors:  # image-only links get the image's alt text
                self.links[i][1] += " " + a["alt"]
        for name, value in attrs:
            if value is None:
                continue
            if name in LINK_ATTRS:
                if tag in ("a", "area"):
                    title = (a.get("title") or a.get("alt") or "").strip()
                    self.links.append([value, "" if tag == "a" else title])
                    if tag == "a":
                        self._open_anchors.append(len(self.links) - 1)
                        self._titles[len(self.links) - 1] = title
                else:
                    self.links.append([value, label])
            elif name == "srcset":
                self.links.extend([u, label] for u in parse_srcset(value))
            elif name == "style":
                self.links.extend([m.group(2), "background image"] for m in CSS_URL.finditer(value))

    def _close_anchor(self):
        i = self._open_anchors.pop()
        if not self.links[i][1].strip():
            self.links[i][1] = self._titles.get(i, "")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag == "style":
            self._in_style = False
        if tag == "a" and self._open_anchors:
            self._close_anchor()

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False
        elif tag == "a" and self._open_anchors:
            self._close_anchor()

    def close(self):
        super().close()
        while self._open_anchors:
            self._close_anchor()

    def handle_data(self, data):
        if self._in_style:
            self.links.extend([m.group(2), "background image"] for m in CSS_URL.finditer(data))
        for i in self._open_anchors:
            self.links[i][1] += " " + data


class Site:
    def __init__(self, root: Path, base_path: str):
        self.root = root
        self.base_path = "/" + base_path.strip("/") + "/"
        self.origin = f"https://{sorted(SITE_HOSTS)[0]}"
        self.root_url = self.origin + self.base_path
        self._listing: dict[Path, set[str]] = {}
        self._all_paths: list[str] | None = None
        self.redirects = self._load_redirects()

    # --- filesystem, case-sensitive regardless of the host OS ---
    def _names(self, d: Path) -> set[str]:
        if d not in self._listing:
            try:
                self._listing[d] = set(os.listdir(d))
            except (FileNotFoundError, NotADirectoryError):
                self._listing[d] = set()
        return self._listing[d]

    def exists(self, rel: str) -> bool:
        """`rel` is a decoded, site-relative path; exact case."""
        cur = self.root
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        for part in parts:
            if part == ".." or not cur.is_dir() or part not in self._names(cur):
                return False
            cur = cur / part
        if cur.is_dir():
            return True  # Apache adds the trailing slash or serves the index
        return not rel.endswith("/")

    def suggest(self, rel: str, source: str = "") -> str:
        """The one existing path clearly closest to a missing `rel`, or ''.
        Never the page the link is on (a page linking to itself)."""
        if not rel.endswith("/") and self.exists(rel + ".html") and rel + ".html" != source:
            return rel + ".html"
        if self._all_paths is None:
            paths = []
            for dirpath, dirnames, filenames in os.walk(self.root):
                d = Path(dirpath).relative_to(self.root).as_posix()
                d = "" if d == "." else d + "/"
                paths += [d + n + "/" for n in dirnames] + [d + n for n in filenames]
            self._all_paths = paths
        want = rel.lstrip("/")
        scored = sorted(((difflib.SequenceMatcher(None, want, p).ratio(), p) for p in self._all_paths
                         if p != source and abs(len(p) - len(want)) <= max(4, len(want) // 4)), reverse=True)[:2]
        if not scored or scored[0][0] < SUGGEST_CUTOFF:
            return ""
        if len(scored) > 1 and scored[0][0] - scored[1][0] < SUGGEST_MARGIN:
            return ""
        return scored[0][1]

    # --- .htaccess Redirect rules. RewriteRules are deliberately ignored:
    # the shape-models catch-all would mask every missing file there. ---
    def _load_redirects(self) -> list[tuple[str, str | None]]:
        rules = []
        pat = re.compile(r'^\s*Redirect(?:Permanent|Temp)?\s+(?:(\d{3}|permanent|temp|seeother|gone)\s+)?("[^"]+"|\S+)(?:\s+("[^"]+"|\S+))?', re.I)
        for ht in sorted(self.root.rglob(".htaccess")):
            for line in ht.read_text(encoding="utf-8", errors="replace").splitlines():
                m = pat.match(line)
                if not m:
                    continue
                status, src, dst = m.group(1), m.group(2).strip('"'), (m.group(3) or "").strip('"')
                gone = (status or "").lower() == "gone" or status == "410"
                rules.append((src, None if gone else dst))
        return rules

    def redirect_for(self, decoded_path: str):
        """Apache Redirect: prefix match on whole path segments, decoded URL path."""
        for src, dst in self.redirects:
            if decoded_path == src or decoded_path.startswith(src.rstrip("/") + "/"):
                return src, dst, decoded_path[len(src):]
        return None

    def is_site_host(self, parts) -> bool:
        return parts.scheme in ("http", "https") and parts.hostname in SITE_HOSTS

    def site_rel(self, decoded_path: str) -> str | None:
        """Site-relative path for a decoded URL path under base_path, else None."""
        if decoded_path == self.base_path.rstrip("/"):
            return ""
        if decoded_path.startswith(self.base_path):
            return decoded_path[len(self.base_path):]
        return None


def load_ignores(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")]


def malformed(link: str):
    """(code, target, suggestion) if the URL as written is malformed, else None."""
    if ZERO_WIDTH.search(link):
        return "zero_width", "", ZERO_WIDTH.sub("", link)
    if re.search(r"\s", link.strip()):
        return "whitespace", "", ""
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", link)
    if m:
        scheme = m.group(1).lower()
        rest = link[len(m.group(0)):]
        if scheme not in SKIP_SCHEMES | EXTERNAL_SCHEMES:
            close = difflib.get_close_matches(scheme, ["https", "http"], n=1, cutoff=0.6)
            return "bad_scheme", m.group(0), (close[0] + ":" + rest) if close else ""
        if scheme in EXTERNAL_SCHEMES and not rest.startswith("//"):
            return "missing_slash", m.group(0), m.group(0) + "//" + rest.lstrip("/")
    elif re.match(r"^https?//", link, re.I):
        return "missing_colon", "", re.sub(r"^(https?)//", r"\1://", link, flags=re.I)
    elif NESTED_URL.search(link):
        return "nested_url", "", ""
    if re.search(r"[.,;]$", link) and not re.search(r"(^|/)\.{1,2}$", link):
        return "trailing_punct", link[-1], link[:-1]
    return None


class JSLinks:
    """String literals that look like links in the JS data files, plus
    `<base>.basepath + '...'` concatenations resolved across all of them:
    dataset keys (`'Hudson_radar': {... basepath: '...'}`), aliases
    (`const Hudson = Datasets['Hudson_radar']`) and `var basepath = '...'`."""

    LITERAL = re.compile(r"'([^'\\\n]*)'|\"([^\"\\\n]*)\"")
    CONCAT = re.compile(r"(?:(\w+)\.)?basepath\s*\+\s*'([^']*)'")

    def __init__(self, texts: dict[str, str]):
        self.texts = texts
        self.keyed: dict[str, str] = {}
        self.unresolved: dict[str, set[str]] = defaultdict(set)
        for text in texts.values():
            for m in re.finditer(r"['\"]?(\w+)['\"]?\s*:\s*\{[^{}]*?basepath\s*:\s*'([^']*)'", text, re.S):
                self.keyed[m.group(1)] = m.group(2)

    def links(self, name: str) -> list[str]:
        text = self.texts[name]
        bases = dict(self.keyed)
        for m in re.finditer(r"(?:const|let|var)\s+(\w+)\s*=\s*\w+\[\s*['\"](\w+)['\"]\s*\]", text):
            if m.group(2) in self.keyed:
                bases[m.group(1)] = self.keyed[m.group(2)]
        plain = re.search(r"var\s+basepath\s*=\s*'([^']*)'", text)
        if plain:
            bases[""] = plain.group(1)
        out, tails = [], set()
        for m in self.CONCAT.finditer(text):
            tails.add(m.start(2) - 1)
            alias = m.group(1) or ""
            if alias in bases:
                out.append(bases[alias] + m.group(2))
            else:
                self.unresolved[name].add(f"{alias or '(bare)'}.basepath")
        for m in self.LITERAL.finditer(text):
            s = m.group(1) if m.group(1) is not None else m.group(2)
            if m.start() in tails or not s or " " in s:
                continue
            if re.match(r"^(https?:|hh?ttps?:|//)", s, re.I) or re.match(r"^[\w.-]+/[\w./%:-]*\.\w{1,5}$|^[\w.-]+/[\w./%:-]*/$", s):
                out.append(s)
        return out


def check(site: Site, ignores: list[str]):
    findings: list[Finding] = []
    external: dict[str, set[str]] = defaultdict(set)
    reported_redirects = set()
    link_ignores = [p for p in ignores if not p.startswith("page:")]
    page_ignores = [p[len("page:"):].strip() for p in ignores if p.startswith("page:")]

    def ignored(*values):
        return any(fnmatch.fnmatchcase(v, p) for v in values if v for p in link_ignores)

    def ignored_page(rel_page):
        return any(fnmatch.fnmatchcase(rel_page, p) for p in page_ignores)

    def check_link(source: str, base_url: str, link: str, text: str = ""):
        link = link.strip()
        if not link or link.startswith("#") or "{{" in link or "{%" in link:
            return  # same-page anchors and client-side template bindings
        if re.match(r"^(%s):" % "|".join(SKIP_SCHEMES), link, re.I):
            return
        bad = malformed(link)
        if bad and not ignored(link):
            findings.append(Finding(bad[0], source, link, text, bad[1], bad[2]))
            return
        try:
            url = urljoin(base_url, link)
            parts = urlsplit(url)
            parts.hostname  # raises on malformed hosts such as an unclosed '['
        except ValueError:
            if not ignored(link):
                findings.append(Finding("unparseable", source, link, text))
            return
        if ignored(link, url):
            return
        resolve(source, link, url, text)

    def resolve(source: str, link: str, url: str, text: str):
        parts = urlsplit(url)
        if not site.is_site_host(parts):
            if parts.scheme in EXTERNAL_SCHEMES:
                external[url.split("#")[0]].add(source)
            return
        path = unquote(parts.path)  # decode exactly once
        seen = {path}
        for _ in range(MAX_REDIRECTS + 1):
            hit = site.redirect_for(path)
            if not hit:
                break
            src, dst, rest = hit
            if dst is None:
                findings.append(Finding("gone", source, link, text, src))
                return
            target = dst + quote(rest, safe="/")  # Apache appends what followed the prefix
            bad = malformed(target)
            if bad:
                if src not in reported_redirects:
                    reported_redirects.add(src)
                    findings.append(Finding(bad[0], ".htaccess", target, f"redirect for {src}", bad[1], bad[2]))
                return
            try:
                tparts = urlsplit(urljoin(site.root_url, target))
            except ValueError:
                return
            if not site.is_site_host(tparts):
                if tparts.scheme in EXTERNAL_SCHEMES:
                    external[urljoin(site.root_url, target).split("#")[0]].add(".htaccess")
                return
            path = unquote(tparts.path)
            if path in seen:
                findings.append(Finding("redirect_loop", source, link, text, path))
                return
            seen.add(path)
        else:
            findings.append(Finding("too_many_redirects", source, link, text, path))
            return
        rel = site.site_rel(path)
        if rel is None:
            # Same host but outside this site (e.g. /sbn/...): not ours to check offline.
            external[site.origin + quote(path, safe="/")].add(source)
            return
        if not site.exists(rel):
            code = "missing_redirect" if len(seen) > 1 else "missing"
            findings.append(Finding(code, source, link, text, rel, site.suggest(rel, source)))

    root = site.root
    for page in sorted(root.rglob("*.html")):
        rel_page = page.relative_to(root).as_posix()
        if ignored_page(rel_page):
            continue
        parser = PageParser()
        try:
            parser.feed(page.read_text(encoding="utf-8", errors="replace"))
            parser.close()
        except Exception as exc:  # malformed HTML should not stop the run
            findings.append(Finding("unreadable", rel_page, "", "", type(exc).__name__))
            continue
        page_url = site.root_url + quote(rel_page, safe="/")
        base_url = page_url
        if parser.base is not None:
            try:
                base_url = urljoin(page_url, parser.base)
                urlsplit(base_url).hostname
            except ValueError:
                findings.append(Finding("bad_base", rel_page, parser.base))
                continue
        elif not parser.is_document:
            # A fragment is rendered inside a full page, and every full page
            # sets <base href> to the site root.
            base_url = site.root_url
        for link, text in parser.links:
            check_link(rel_page, base_url, link, " ".join(text.split()))

    for css in sorted(root.rglob("*.css")):
        rel_css = css.relative_to(root).as_posix()
        if ignored_page(rel_css):
            continue
        for m in CSS_URL.finditer(css.read_text(encoding="utf-8", errors="replace")):
            check_link(rel_css, site.root_url + quote(rel_css, safe="/"), m.group(2), "background image")

    js_files = {js.relative_to(root).as_posix(): js.read_text(encoding="utf-8", errors="replace")
                for pattern in JS_DATA_FILES for js in sorted(root.glob(pattern))}
    js = JSLinks(js_files)
    for rel_js in js_files:
        if ignored_page(rel_js):
            continue
        for link in js.links(rel_js):
            check_link(rel_js, site.root_url, link)

    # Redirect targets are checked even when nothing links to the old URL.
    for src, dst in site.redirects:
        if dst:
            check_link(".htaccess", site.root_url, dst, f"redirect for {src}")

    uniq = {}
    for f in findings:
        uniq.setdefault(f.key, f)
    diagnostics = {k: sorted(v) for k, v in js.unresolved.items()}
    return sorted(uniq.values(), key=lambda f: (f.source, f.link)), external, diagnostics


# ---------------------------------------------------------------- reporting

def load_previous(path: Path | None):
    """The previous run's findings, or None if unavailable."""
    if not path or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != REPORT_VERSION:
            return None
        return [Finding(d["code"], d["source"], d["link"], d.get("text", ""), d.get("target", ""), d.get("suggestion", ""))
                for d in data.get("findings", [])]
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Fmt:
    """Renders the pieces of a sentence for one output: slack, md or html.
    Everything passed in is treated as untrusted text."""

    def __init__(self, kind: str, pages_url: str):
        self.kind, self.pages_url = kind, pages_url

    def esc(self, s: str) -> str:
        if self.kind == "html":
            return html.escape(s)
        if self.kind == "slack":
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return s

    def code(self, s: str, limit: int = 120) -> str:
        if self.kind == "slack" and len(s) > limit:
            s = s[: limit - 1] + "…"
        if self.kind == "html":
            return f"<code>{html.escape(s)}</code>"
        s = self.esc(s).replace("`", "'")
        return f"`{s.replace('|', '/')}`" if self.kind == "md" else f"`{s}`"

    def quote(self, s: str, limit: int = 60) -> str:
        if self.kind == "slack":
            s = re.sub(r"[*_~`]", "", s)
            s = s if len(s) <= limit else s[: limit - 1] + "…"
        return "“" + self.esc(s) + "”"

    def link(self, url: str, label: str) -> str:
        if self.kind == "html":
            return f'<a href="{html.escape(url)}">{html.escape(label)}</a>'
        if self.kind == "slack":
            return f"<{url}|{self.esc(label).replace('|', '/')}>"
        return f"[{label}]({url})"

    def page(self, rel: str) -> str:
        """A site page, linked on the staging site when we know its URL."""
        if self.pages_url:
            return self.link(self.pages_url + quote(rel, safe="/"), rel)
        return self.code(rel)


def where(source: str, fmt: Fmt) -> str:
    """Where the problem is, as a reader would recognize it."""
    if source == ".htaccess":
        return "In the site's redirect rules (.htaccess)"
    if source.endswith(".js"):
        what = "shape model viewer data" if source.startswith("shape-models/") else "site search data"
        return f"In the {what} ({fmt.code(source)})"
    if source.endswith(".css"):
        return f"In the stylesheet {fmt.code(source)}"
    return "On " + fmt.page(source)


def subject(f: Finding, fmt: Fmt) -> str:
    if f.source == ".htaccess" and f.text.startswith("redirect for "):
        return "the " + fmt.esc(f.text)
    return f"the link {fmt.quote(f.text)}" if f.text else "a link"


def describe(f: Finding, sources: list[str], fmt: Fmt, more_pages: bool = True) -> str:
    """One plain-language sentence for a problem (grouped across pages)."""
    loc = where(sources[0], fmt)
    if more_pages and len(sources) > 1:
        loc += f" (and {plural(len(sources) - 1, 'more page')})"
    subj = subject(f, fmt)
    if f.code in ("missing", "missing_redirect"):
        is_page = f.target.endswith((".html", "/")) or "." not in f.target.rsplit("/", 1)[-1]
        problem = PROBLEMS[f.code].replace("page or file", "page" if is_page else "file")
        sentence = f"{loc}, {subj} {problem}: {fmt.code(f.link)}"
        if f.suggestion:
            sentence += f". Did you mean {fmt.page(f.suggestion)}?"
    elif f.code in ("bad_scheme", "missing_slash", "missing_colon", "trailing_punct") and f.suggestion:
        sentence = f"{loc}, {subj} has a typo in its address: {fmt.code(f.link)} should be {fmt.code(f.suggestion)}"
    elif f.code == "zero_width":
        sentence = f"{loc}, {subj} {PROBLEMS[f.code]}: {fmt.code(f.link)}. Retyping the address fixes it"
    elif f.code in ("unreadable", "bad_base"):
        sentence = f"{loc}, the page {PROBLEMS[f.code]}"
    else:
        sentence = f"{loc}, {subj} {PROBLEMS[f.code]}: {fmt.code(f.link)}"
    return sentence + ("" if sentence.endswith(("?", ".")) else ".")


def describe_fixed(f: Finding, sources: list[str], fmt: Fmt) -> str:
    loc = where(sources[0], fmt)
    if len(sources) > 1:
        loc += f" (and {plural(len(sources) - 1, 'more page')})"
    return f"{loc}, {subject(f, fmt)} that went to {fmt.code(f.link)} now works or is gone."


def grouped(findings):
    """[(first finding, [sources...])], most widespread first."""
    groups: dict[tuple, list[Finding]] = defaultdict(list)
    for f in findings:
        groups[(f.code, f.link)].append(f)
    out = [(fs[0], sorted(f.source for f in fs)) for fs in groups.values()]
    return sorted(out, key=lambda g: (-len(g[1]), g[0].link))


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class Summary:
    """What changed since the previous run, counted in distinct problems
    (one bad link, however many pages repeat it), which is how a reader
    thinks about "a broken link"."""

    def __init__(self, findings, previous):
        problem = lambda f: (f.code, f.link)
        self.findings, self.compared = findings, previous is not None
        prev_keys = {f.key for f in previous} if previous is not None else set()
        self.new = [f for f in findings if f.key not in prev_keys] if self.compared else list(findings)
        self.old = [f for f in findings if f.key in prev_keys]
        current = {problem(f) for f in findings}
        self.fixed = [f for f in (previous or []) if problem(f) not in current]
        self.new_count = len({problem(f) for f in self.new})
        self.old_count = len({problem(f) for f in self.old})
        self.fixed_count = len({problem(f) for f in self.fixed})


CLEAN = "every link to a page or file on this site works"
NOT_CHECKED = "Links to other websites aren't checked here."


def render_slack(s: Summary, pages_url: str, report_url: str) -> str:
    fmt = Fmt("slack", pages_url)
    report = fmt.link(report_url, "full report") if report_url else ""
    fixed = f" This update fixed {plural(s.fixed_count, 'broken link')}." if s.fixed_count else ""
    if not s.findings:
        return f":white_check_mark: *Internal links OK:* {CLEAN}.{fixed}\n_{NOT_CHECKED}_"
    if not s.new:
        head = (f"this update fixed {plural(s.fixed_count, 'broken link')} and didn't add any"
                if s.fixed_count else "this update didn't add any broken links")
        tail = f"{plural(s.old_count, 'older broken link')} still waiting to be fixed"
        return f":white_check_mark: *Internal link check:* {head}.\n_{tail}" + (f" (see the {report})._" if report else "._")

    if s.compared:
        lines = [f":warning: *Internal link check: this update added {plural(s.new_count, 'broken link')}*"]
    else:
        lines = [f":warning: *Internal link check:* found {plural(s.new_count, 'broken link')} "
                 "(no earlier report to compare with, so some may be older)"]
    tail = []
    if s.fixed_count:
        tail.append(f"It also fixed {plural(s.fixed_count, 'broken link')}.")
    if s.old_count:
        tail.append(f"{plural(s.old_count, 'older broken link')} still waiting to be fixed.")
    footer = " ".join(tail)
    groups = grouped(s.new)
    reserve = len(footer) + len(report) + 60
    shown = 0
    for f, sources in groups[:SLACK_ITEM_LIMIT]:
        line = "• " + describe(f, sources, fmt)
        if len("\n".join(lines + [line])) + reserve > SLACK_TEXT_LIMIT:
            break
        lines.append(line)
        shown += 1
    if len(groups) > shown:
        lines.append(f"…and {len(groups) - shown} more")
    if report:
        footer = (footer + " " if footer else "") + f"See the {report}."
    if footer:
        lines.append(f"_{footer}_")
    return "\n".join(lines)


def render_md(s: Summary, pages_url: str, external, diagnostics) -> str:
    fmt = Fmt("md", pages_url)
    md = ["## Internal link check", ""]
    if not s.findings:
        md.append(f"Internal links OK: {CLEAN}. {NOT_CHECKED}")
    elif s.compared:
        md.append(f"This update added {plural(s.new_count, 'broken link')} and fixed {s.fixed_count}; "
                  f"{s.old_count} older one(s) still waiting to be fixed.")
    else:
        md.append(f"Found {plural(s.new_count, 'broken link')}; no earlier report to compare with.")
    sections = [("Added by this update", s.new if s.compared else []),
                ("Still waiting to be fixed", s.old), ("Broken links", [] if s.compared else s.new)]
    for title, subset in sections:
        if subset:
            md += ["", f"### {title}", ""] + ["- " + describe(f, src, fmt) for f, src in grouped(subset)]
    if s.fixed:
        md += ["", "### Fixed by this update", ""] + ["- " + describe_fixed(f, src, fmt) for f, src in grouped(s.fixed)]
    md += ["", f"{len(external)} external URLs were inventoried for the external link check (not checked here)."]
    if diagnostics:
        md += ["", "Unresolved `basepath` concatenations in JS data files (links skipped):"]
        md += [f"- {name}: {', '.join(v)}" for name, v in diagnostics.items()]
    return "\n".join(md) + "\n"


HTML_STYLE = """
:root { --bg:#fff; --fg:#1d2329; --muted:#5d6873; --line:#dde2e7; --ok:#1a7f37; --okbg:#e8f5ec;
        --warn:#9a6700; --warnbg:#fff4d6; --code:#f3f5f7; --link:#0b5cad; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14181c; --fg:#e4e8ec; --muted:#9aa5b0; --line:#2c343c; --ok:#56d364; --okbg:#13261a;
          --warn:#e3b341; --warnbg:#2b2310; --code:#1f252b; --link:#6cb6ff; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif; }
main { max-width:52rem; margin:0 auto; padding:2rem 1rem 4rem; }
h1 { font-size:1.6rem; margin:0 0 .25rem; }
h2 { font-size:1.15rem; margin:2rem 0 .5rem; padding-bottom:.3rem; border-bottom:1px solid var(--line); }
.meta { color:var(--muted); margin:0 0 1.5rem; font-size:.95rem; }
.status { padding:1rem 1.25rem; border-radius:10px; font-size:1.1rem; font-weight:600; }
.status.ok { background:var(--okbg); color:var(--ok); }
.status.warn { background:var(--warnbg); color:var(--warn); }
.status small { display:block; font-weight:400; color:var(--fg); font-size:.95rem; margin-top:.25rem; }
ul { padding-left:1.2rem; } li { margin:.6rem 0; }
code { background:var(--code); padding:.1em .35em; border-radius:4px; font-size:.88em; overflow-wrap:anywhere; }
a { color:var(--link); overflow-wrap:anywhere; }
details { margin-top:.25rem; color:var(--muted); font-size:.95rem; } details ul { margin:.25rem 0; }
.about { color:var(--muted); font-size:.95rem; }
"""


def _sub(parts: list[str]) -> str:
    text = "; ".join(p for p in parts if p)
    return f"<small>{text[:1].upper()}{text[1:]}.</small>" if text else ""


def render_html(s: Summary, pages_url: str, commit: str, commit_url: str, checked_at: str) -> str:
    fmt = Fmt("html", pages_url)

    def items(subset, fixed=False):
        out = []
        for f, sources in grouped(subset):
            text = describe_fixed(f, sources[:1], fmt) if fixed else describe(f, sources, fmt, more_pages=False)
            extra = ""
            if len(sources) > 1:
                others = "".join(f"<li>{where(p, fmt)}</li>" for p in sources[1:])
                extra = f"<details><summary>Also on {plural(len(sources) - 1, 'more page')}</summary><ul>{others}</ul></details>"
            out.append(f"<li>{text}{extra}</li>")
        return "<ul>" + "".join(out) + "</ul>"

    if not s.findings:
        status = f'<div class="status ok">✅ Internal links OK: {CLEAN}.'
        status += f"<small>This update fixed {plural(s.fixed_count, 'broken link')}.</small>" if s.fixed_count else ""
        status += "</div>"
    elif not s.new:
        status = (f'<div class="status ok">✅ This update didn\'t add any broken links.'
                  f"<small>{plural(s.old_count, 'older broken link')} still waiting to be fixed"
                  + (f"; this update fixed {s.fixed_count}" if s.fixed_count else "") + ".</small></div>")
    elif s.compared:
        status = (f'<div class="status warn">⚠️ This update added {plural(s.new_count, "broken link")}.'
                  + _sub([f"{plural(s.old_count, 'older broken link')} still waiting to be fixed" if s.old_count else "",
                          f"this update fixed {plural(s.fixed_count, 'broken link')}" if s.fixed_count else ""])
                  + "</div>")
    else:
        status = (f'<div class="status warn">⚠️ Found {plural(s.new_count, "broken link")}.'
                  "<small>There was no earlier report to compare with, so some of these may be older.</small></div>")

    body = [status]
    if s.compared and s.new:
        body.append(f"<h2>Added by this update ({s.new_count})</h2>" + items(s.new))
    if s.old:
        body.append(f"<h2>Still waiting to be fixed ({s.old_count})</h2>" + items(s.old))
    if not s.compared and s.new:
        body.append(f"<h2>Broken links ({s.new_count})</h2>" + items(s.new))
    if s.fixed:
        body.append(f"<h2>Fixed by this update ({s.fixed_count})</h2>" + items(s.fixed, fixed=True))

    commit_html = fmt.link(commit_url, commit[:7]) if commit and commit_url else html.escape(commit[:7])
    meta = f"Checked {html.escape(checked_at)}" + (f" · update {commit_html}" if commit else "")
    about = ("<h2>What this checks</h2><p class=\"about\">Every link from this site to another page or file on "
             "this site, and the site's redirect rules, checked against this update's build. It also catches typos "
             "in any web address, such as <code>hhttps://</code>. " + NOT_CHECKED + " Page links open the staging "
             "site, which was built from the same update.</p>")
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex\"><title>Internal link check</title>"
            f"<style>{HTML_STYLE}</style></head><body><main><h1>Internal link check</h1>"
            f"<p class=\"meta\">{meta}</p>{''.join(body)}{about}</main></body></html>\n")


def yaml_quote(s: str) -> str:
    """A YAML double-quoted scalar (safe to paste into the Slack payload)."""
    out = []
    for ch in s:
        cp = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif cp < 0x20 or cp == 0x7F:
            out.append("\\x%02x" % cp)
        elif cp > 0xFFFF:
            out.append("\\U%08x" % cp)
        elif cp > 0x7E:
            out.append("\\u%04x" % cp)
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def checked_at_text() -> str:
    now = datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        now = now.astimezone(ZoneInfo("America/Phoenix"))
        return now.strftime("%B %-d, %Y at %-I:%M %p") + " Tucson time"
    except Exception:
        return now.strftime("%B %-d, %Y at %H:%M UTC")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--site", required=True, type=Path, help="built site directory, e.g. _site_prod")
    ap.add_argument("--base-path", default="/pds/", help="URL path the site is served under")
    ap.add_argument("--pages-url", default="", help="URL of the staging site, for clickable page links")
    ap.add_argument("--previous", type=Path, help="report.json from the previous deployed run")
    ap.add_argument("--html", type=Path, help="also write the report as a standalone page here")
    ap.add_argument("--report-url", default="", help="where the --html page will be published")
    ap.add_argument("--ignore-file", type=Path, default=Path(__file__).with_name("ignore.txt"))
    ap.add_argument("--out", type=Path, default=Path("link-check"))
    args = ap.parse_args(argv)

    if not args.site.is_dir():
        sys.exit(f"site directory not found: {args.site}")
    pages_url = args.pages_url.rstrip("/") + "/" if args.pages_url else ""
    site = Site(args.site, args.base_path)
    findings, external, diagnostics = check(site, load_ignores(args.ignore_file))
    summary = Summary(findings, load_previous(args.previous))

    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo, run_id, sha = (os.environ.get(k, "") for k in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_SHA"))
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""
    report_url = args.report_url if args.html and args.report_url else run_url

    slack = render_slack(summary, pages_url, report_url)
    md = render_md(summary, pages_url, external, diagnostics)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(md, encoding="utf-8")
    (args.out / "report.json").write_text(json.dumps(
        {"version": REPORT_VERSION, "findings": [f.as_dict() for f in findings]}, indent=2), encoding="utf-8")
    (args.out / "external-urls.json").write_text(json.dumps({u: sorted(s) for u, s in sorted(external.items())}, indent=2), encoding="utf-8")
    if args.html:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        commit_url = f"{server}/{repo}/commit/{sha}" if repo and sha else ""
        args.html.write_text(render_html(summary, pages_url, sha, commit_url, checked_at_text()), encoding="utf-8")

    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(md)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"slack_text={yaml_quote(slack)}\n")
            fh.write(f"finding_count={len(findings)}\n")
    print(md)
    print("--- slack ---\n" + slack)


if __name__ == "__main__":
    main()
