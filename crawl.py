"""Polynesia Connect — sitemap generator (crawler).

  python3 crawl.py            → docs/sitemap.xml + docs/sitemap-<type>.xml, state.json

Visits www.polynesiaconnect.com like a search engine (polite: 2 parallel requests, ~1/s each, Brotli-compressed)
and keeps only pages that load (200), are HTML, are not "noindex" and are their own canonical page.
Light weekly crawl (01/12/2026): hubs (home, sections, categories, communes, their pagination) and new pages every
week; each already-known page only every 4th week (rotation), or at once when no hub links to it any more; known
404 / redirected addresses are skipped until their turn comes back (crawl-memory.json).
Empty search pages answer 404 on this site, so they are left out naturally.
Addresses are written exactly as the site links them (accents percent-encoded once).

lastmod = the day a page's title / description / main heading last changed (state.json keeps
a fingerprint per page), so search engines can trust it.
first = the day a page first appeared (state.json), read by the weekly Facebook recap.
Seeds: the home page, the section pages, the pages already in state.json and extra-seeds.txt.
"""
import datetime as dt
import hashlib
import html
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import gzip
import os
try:
    import brotli  # Cloudflare only compresses for clients that accept Brotli (gzip-only → full ~400 KB pages)
except ImportError:  # pragma: no cover
    brotli = None
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "docs"  # served by GitHub Pages
STATE = HERE / "state.json"
MEMORY = HERE / "crawl-memory.json"  # addresses that answered 404 / redirected, with the week they did
HOST = "www.polynesiaconnect.com"
BASE = f"https://{HOST}"
UA = "PolynesiaConnectSitemap/1.0 (+https://www.polynesiaconnect.com)"
MAX_PAGES = 6000
TODAY = dt.date.today().isoformat()
ROTATION = 4  # an already-known page is re-read every 4th week
WEEK = dt.date.today().isocalendar()[1] % ROTATION
WORKERS, DELAY = 2, 1.0  # ~2 requests a second in total
STATS = {"status": {}, "not_found": [], "redirected": [], "fetched": 0, "skipped_known": 0}

# never crawled: accounts, forms, technical pages, search parameters
SKIP = re.compile(r"^/(api|admin|account|login|logout|checkout|join|joindre|rejoindre|signup|register|connect|"
                  r"write-a-review|devpreview|search_results|search|cart|invoice|password|unsubscribe|"
                  r"filedata|uploads|images|css|js|cdn-cgi|404|pc-sitemap-sync|indexnow-key)(/|$)|\.(jpe?g|png|gif|webp|svg|pdf|zip|xml|txt|js|css|ico)$",
                  re.I)
SECTIONS = ["/", "/annonces", "/vehicules", "/immobilier-offres", "/evenements-en-cours", "/emploi", "/entreprises",
            "/produits", "/coupons", "/blog", "/articles", "/photo-albums", "/videos", "/listing"]

# sitemap file per page type (first matching rule wins)
TYPES = [
    ("categories-communes", re.compile(r"^/(?!(?:annonces|immobilier-offres|evenements-en-cours|emploi|produits|coupons|blog|articles|photo-albums|videos|about|vehicules)/)[^/]+/[^/]+$")),
    ("evenements", re.compile(r"^/evenements-en-cours/.+")),
    ("emploi", re.compile(r"^/emploi/.+")),
    ("annonces", re.compile(r"^/annonces/.+")),
    ("vehicules", re.compile(r"^/vehicules/.+")),
    ("immobilier", re.compile(r"^/immobilier-offres/.+")),
    ("articles", re.compile(r"^/(blog|articles|produits|coupons|photo-albums|videos|photos)/.+")),
    ("entreprises", re.compile(r"^/[^/]+/[^/]+/[^/]+(/[^/]+)?$")),  # (pays/)commune/catégorie/entreprise
    ("pages", re.compile(r".*")),
]


# content sections (BD post types + about pages): their sub-pages are posts, listed in the sitemap
SECTION_ROOTS = {"annonces", "immobilier-offres", "evenements-en-cours", "emploi", "produits", "coupons", "blog",
                 "articles", "photo-albums", "videos", "about", "vehicules"}
# location × category combination pages (thin duplicates): never listed, never explored
COMBO_ROOT = re.compile(r"^/(french-polynesia|france|(%c3%ae|i|î)les-[^/]*)(/|$)", re.I)
MAX_PAGINATION = 60
# technical / account pages that answer 200 but must not be indexed
NOT_LISTED = re.compile(r"^/(favoris|favoriteswidget\.php|mon-compte|sitemap-generator|discussion|reviews|audio|"
                        r"specialities|account|members?|pays-de-la-loire|pc-sitemap-sync|indexnow-key)(/|$)", re.I)
EMPTY = re.compile(r"aucun r(é|&eacute;)sultat|no results found", re.I)


def fetch(path, query=""):
    url = BASE + path + (f"?{query}" if query else "")
    # compressed transfer: ~90 KB instead of ~400 KB per page. Cloudflare answers gzip-only clients uncompressed,
    # so ask for Brotli first (the `brotli` package is installed by the workflow)
    enc = "br, gzip" if brotli else "gzip"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html", "Accept-Encoding": enc})
    STATS["fetched"] += 1
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                final = urllib.parse.urlsplit(r.geturl())
                ctype = r.headers.get("Content-Type", "")
                raw = r.read() if "html" in ctype else b""
                ce = r.headers.get("Content-Encoding", "").lower()
                if raw and ce == "gzip":
                    raw = gzip.decompress(raw)
                elif raw and ce == "br" and brotli:
                    raw = brotli.decompress(raw)
                body = raw.decode("utf-8", "replace")
                count(r.status)
                return r.status, final, body
        except urllib.error.HTTPError as e:
            count(e.code)
            return e.code, None, ""
        except Exception:  # noqa: BLE001 — network hiccup: retry once
            if attempt:
                count(0)
                return 0, None, ""
            time.sleep(3)


def count(status):
    STATS["status"][str(status)] = STATS["status"].get(str(status), 0) + 1


def due(path):
    """This page's turn in the 4-week rotation."""
    return int(hashlib.sha1(path.encode()).hexdigest()[:8], 16) % ROTATION == WEEK


def norm(href, current, keep_page=False):
    """(path, query) of an internal link — query kept only for ?page=N when asked — or None."""
    href = html.unescape(href.strip())
    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    u = urllib.parse.urlsplit(urllib.parse.urljoin(BASE + current, href))
    if u.scheme not in ("http", "https") or u.netloc.lower() not in (HOST, HOST.replace("www.", "")):
        return None
    path = urllib.parse.quote(urllib.parse.unquote(u.path), safe="/-_.~'!*()")  # one encoding, whatever the link used
    path = re.sub(r"/{2,}", "/", path) or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    path = re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), path)
    if SKIP.search(path) or re.search(r"/(connect|writeareview|write-a-review)$", path) or COMBO_ROOT.match(path):
        return None
    page = re.fullmatch(r"page=(\d+)", u.query or "")
    query = f"page={page.group(1)}" if keep_page and page and 1 < int(page.group(1)) <= MAX_PAGINATION else ""
    if u.query and not query and not keep_page:
        pass
    return path, query


def segments(path):
    return [x for x in path.split("/") if x]


def is_hub(path):
    """Pages whose links are explored: home, section pages, categories / cities (one segment)."""
    return len(segments(path)) <= 1


CATEGORY_PAGES = set()  # /commune/catégorie and /région/catégorie pages linked from business profiles


def worth_visiting(path):
    seg = segments(path)
    if len(seg) <= 1 or path in CATEGORY_PAGES:
        return True
    if seg[0] in SECTION_ROOTS:
        return len(seg) == 2
    return len(seg) in (3, 4)  # business profile: commune/catégorie/entreprise, sometimes pays/commune/catégorie/entreprise


def page_info(body):
    head = body[: body.find("</head>") + 7] if "</head>" in body else body[:20000]
    robots = re.search(r'<meta[^>]+name=["\']robots["\'][^>]+content=["\']([^"\']+)', head, re.I)
    canon = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)', head, re.I)
    title = re.search(r"<title[^>]*>(.*?)</title>", head, re.S | re.I)
    desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)', head, re.I)
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S | re.I)
    clean = lambda m: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(m.group(1)))).strip() if m else ""  # noqa: E731
    return {
        "noindex": bool(robots and "noindex" in robots.group(1).lower()),
        "canonical": canon.group(1) if canon else None,
        "profile": '"LocalBusiness"' in body,
        # only the visible page: the new design's scripts contain "Aucun résultat" (dropdown search) on every page,
        # which made every page without LocalBusiness data look like an empty search (31/10/2026: 789 pages dropped)
        "empty": bool(EMPTY.search(re.sub(r"<(script|style|template)\b.*?</\1>", " ", body, flags=re.S | re.I))),
        "member": "member_profile" in body or '"LocalBusiness"' in body,
        "fingerprint": hashlib.sha1("|".join(clean(x) for x in (title, desc, h1)).encode()).hexdigest()[:16],
        # rel="nofollow" links are skipped: the site uses none, and Cloudflare's AI Labyrinth adds hidden ones
        "links": [m.group(2) for m in re.finditer(r'<a\s([^>]*?)href=["\']([^"\']+)["\']([^>]*)>', body, re.I)
                  if not re.search(r'rel=["\'][^"\']*nofollow', m.group(1) + m.group(3), re.I)],
    }


def listed(path, info):
    """Does this (loaded, indexable, self-canonical) page belong in the sitemap?"""
    seg = segments(path)
    if NOT_LISTED.match(path) or (info["empty"] and not info["profile"]):
        return False
    if len(seg) == 1 and info["member"]:  # personal accounts without commune/category (private individuals)
        return False
    return len(seg) <= 1 or seg[0] in SECTION_ROOTS or info["profile"] or path in CATEGORY_PAGES


def crawl(seeds, known=(), memory=None):
    """Returns (pages fetched and listed, known pages kept without fetching, addresses visited)."""
    memory = memory if memory is not None else {"404": {}, "301": {}}
    seen, queue, pages, fetched, linked = set(), [], {}, set(), set()

    def push(item, force=False):
        if not item or item in seen or not (item[1] or worth_visiting(item[0])):
            return
        path, query = item
        if not query and not force and not due(path):
            if path in memory["301"]:  # known redirect: go straight to its destination
                return push((memory["301"][path], ""))
            if path in memory["404"]:  # known dead address: wait for its turn
                return
            if path in known and not is_hub(path):  # known page, not its week: keep it as it is
                linked.add(path)
                return
        seen.add(item)
        queue.append(item)

    def run():
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            nonlocal queue
            while queue and len(seen) <= MAX_PAGES:
                batch, queue = queue[:20], queue[20:]
                results = pool.map(lambda it: (time.sleep(DELAY), fetch(*it))[1], batch)
                for (path, query), (status, final, body) in zip(batch, results):
                    if not query:
                        fetched.add(path)
                    if status == 404 and not query:
                        memory["404"][path] = TODAY
                        STATS["not_found"].append(path)
                    elif not query:
                        memory["404"].pop(path, None)
                    if status != 200 or not body or final is None or final.netloc.lower() != HOST:
                        continue
                    info = page_info(body)
                    links = info.pop("links")
                    if is_hub(path):  # explore categories / sections, including their pagination
                        for href in links:
                            push(norm(href, path, keep_page=True))
                    elif info["profile"]:  # "Recherches similaires": the category-in-a-city pages of this business
                        for href in links:
                            item = norm(href, path)
                            if item and len(segments(item[0])) == 2 and segments(item[0])[0] not in SECTION_ROOTS:
                                CATEGORY_PAGES.add(item[0])
                                push(item)
                    if query:  # a ?page=N view: only used to discover links
                        continue
                    final_path = (norm(final.path, "/") or (path, ""))[0]
                    if final_path != path:  # redirected: record the destination instead
                        memory["301"][path] = final_path
                        STATS["redirected"].append(path)
                        push((final_path, ""))
                        continue
                    memory["301"].pop(path, None)
                    canon = (norm(info["canonical"], path) or (None, ""))[0] if info["canonical"] else path
                    if info["noindex"] or (canon and canon != path):
                        push((canon, "") if canon else None)
                        continue
                    if listed(path, info):
                        pages[path] = info["fingerprint"]

    for s in seeds:
        push((s, "") if isinstance(s, str) else s)
    run()
    # known ads / events / jobs / articles that no section page links to any more (sold, deleted, renamed…): check them
    # now rather than in 4 weeks. Business profiles and commune × trade pages are often not linked (by design): rotation.
    orphans = [p for p in known if p not in fetched and p not in linked and not is_hub(p)
               and segments(p)[0] in SECTION_ROOTS and (p, "") not in seen]
    for p in orphans:
        push((p, ""), force=True)
    run()
    kept = {p for p in known if p not in fetched}
    STATS["skipped_known"] = len(kept)
    return pages, kept, len(seen)


def main():
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    extra = (HERE / "extra-seeds.txt").read_text().split() if (HERE / "extra-seeds.txt").exists() else []
    memory = json.loads(MEMORY.read_text()) if MEMORY.exists() else {"404": {}, "301": {}}
    # seeds: hubs (always) + this week's quarter of the known pages; the rest are kept unless they turn out gone
    seeds = SECTIONS + sorted(p for p in state if is_hub(p) or due(p)) + [x for x in (norm(s, "/") for s in extra) if x]
    # commune × trade pages already known stay known: the new business profiles (31/10/2026) no longer link to them
    # ("Recherches similaires"), which was the only way the crawler found them
    for p in state:
        seg = segments(p)
        if len(seg) == 2 and seg[0] not in SECTION_ROOTS:
            CATEGORY_PAGES.add(p)
    t0 = time.time()
    pages, kept, visited = crawl(seeds, known=set(state), memory=memory)
    # lastmod: keep the date while the fingerprint is unchanged
    new_state = {p: state[p] for p in kept if p not in pages}  # not this week's turn: unchanged
    for path, fp in pages.items():
        old = state.get(path)
        new_state[path] = {"fp": fp, "lastmod": old["lastmod"] if old and old["fp"] == fp else TODAY,
                           # first = the day the page was first found (weekly Facebook recap: "new this week");
                           # pages from before this field existed keep their oldest known date
                           "first": (old.get("first") or old["lastmod"]) if old else TODAY}
    added = sorted(set(new_state) - set(state))
    removed = sorted(set(state) - set(new_state))
    changed = sorted(p for p in new_state if p in state and state[p]["fp"] != new_state[p]["fp"])

    OUT.mkdir(exist_ok=True)
    for f in OUT.glob("sitemap*.xml"):
        f.unlink()
    groups = {}
    for path in sorted(new_state):
        name = next(n for n, rx in TYPES if rx.match(path))
        groups.setdefault(name, []).append(path)
    index = ['<?xml version="1.0" encoding="UTF-8"?>', '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for name, paths in sorted(groups.items()):
        rows = [f"<url><loc>{html.escape(BASE + p)}</loc><lastmod>{new_state[p]['lastmod']}</lastmod></url>" for p in paths]
        (OUT / f"sitemap-{name}.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                                                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                                                 + "\n".join(rows) + "\n</urlset>\n")
        last = max(new_state[p]["lastmod"] for p in paths)
        index.append(f"<sitemap><loc>{SITEMAP_BASE}/sitemap-{name}.xml</loc><lastmod>{last}</lastmod></sitemap>")
    index.append("</sitemapindex>")
    (OUT / "sitemap.xml").write_text("\n".join(index) + "\n")
    STATE.write_text(json.dumps(new_state, ensure_ascii=False, indent=0, sort_keys=True))
    MEMORY.write_text(json.dumps(memory, ensure_ascii=False, indent=0, sort_keys=True))
    (HERE / "changes.json").write_text(json.dumps({"date": TODAY, "added": added, "changed": changed, "removed": removed,
                                                   "requests": STATS["fetched"], "status": STATS["status"],
                                                   "not_found": sorted(set(STATS["not_found"])),
                                                   "redirected": sorted(set(STATS["redirected"]))},
                                                  ensure_ascii=False, indent=1))
    print(f"{len(new_state)} pages in the sitemap ({visited} addresses visited, {STATS['fetched']} requests, "
          f"{STATS['skipped_known']} known pages kept without fetching, {time.time() - t0:.0f}s) · "
          f"{len(added)} new, {len(changed)} changed, {len(removed)} gone")
    print(f"answers: {STATS['status']}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:  # shown on the run's page; non-200 answers listed so dead links surface the same week
        with open(summary, "a") as f:
            f.write(f"### Sitemap {TODAY}\n\n{len(new_state)} pages · {STATS['fetched']} requests · answers "
                    f"{STATS['status']}\n\n")
            for label, key in (("404 (dead addresses)", "not_found"), ("Redirected", "redirected")):
                rows = sorted(set(STATS[key]))
                if rows:
                    f.write(f"**{label}: {len(rows)}**\n\n" + "\n".join(f"- `{r}`" for r in rows[:100]) + "\n\n")
    for name, paths in sorted(groups.items()):
        print(f"  sitemap-{name}.xml: {len(paths)}")


SITEMAP_BASE = (sys.argv[1] if len(sys.argv) > 1 else "https://patryk-hd.github.io/polynesiaconnect-sitemap").rstrip("/")

if __name__ == "__main__":
    main()
