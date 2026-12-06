#!/usr/bin/env python3
"""
Build a static page for every indexed film — the "Filmopedia" — plus the sitemap.

Reads   : data/films.json, data/people.json   (written by enrich.py)
          MatM_XXXX.vtt / MatM_XXXX.chapters.vtt on R2 (the episode transcripts)
          the publicist embargo list (the matm-publicist worker)
Writes  : film/<slug>/index.html   one per film, plain HTML search engines can read
          sitemap.xml              home, privacy, copyright and every film page
          data/films.json          adds "u" (the page slug) to each film, so the
                                   Film Index can link its posters to the pages

Run it after enrich.py, from the repo root (the GitHub Action does both):

    python3 tools/enrich.py && python3 tools/build_pages.py

Pages are rebuilt from scratch every run, so a fix in data/overrides.json flows
through on the next run. Films in an embargoed episode get no page until the
embargo lifts and this runs again.
"""

import argparse
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

SITE = "https://matm.com.au"
R2 = "https://pub-fca72aca0d2a44489ca717888abac149.r2.dev"
EMBARGO_URL = "https://matm-publicist.2bzbk74ry7.workers.dev/embargo"
POSTER = "https://image.tmdb.org/t/p/w500"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")

# Fixed pages that belong in the sitemap alongside the film pages.
STATIC_PAGES = [          # (path, lastmod — None means "newest episode", changefreq, priority)
    ("/", None, "weekly", "1.0"),
    ("/films", None, "weekly", "0.8"),
    ("/privacy", "2026-04-28", "yearly", "0.3"),
    ("/copyright", "2026-05-08", "yearly", "0.3"),
]


# ---------------------------------------------------------------- helpers

def esc(s):
    return html.escape(str(s or ""), quote=True)


def slugify(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "film"


def fetch_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace") if r.status == 200 else None
    except Exception:                                   # noqa: BLE001 - absent is normal
        return None


def stamp_to_sec(s):
    h, m, rest = ([0] + s.strip().split(":"))[-3:]
    return int(h) * 3600 + int(m) * 60 + float(rest)


def parse_vtt(text):
    cues = []
    for block in re.split(r"\r?\n\r?\n", text or ""):
        lines = [l for l in block.splitlines() if l.strip()]
        t = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if t is None:
            continue
        a, b = lines[t].split("-->")
        body = " ".join(lines[t + 1:]).strip()
        if body:
            cues.append((stamp_to_sec(a), stamp_to_sec(b.split()[0]), body))
    return cues


def parse_date(s):
    try:
        return datetime.strptime(s, "%d %B %Y").date()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- wikidata
# Wikidata is CC0 (public domain), so anything taken from it needs no licence
# or attribution. Matched on the TMDB id (P4947) we already hold for each film.

WD_SPARQL = "https://query.wikidata.org/sparql"
WD_UA = "MatM-site-builder/1.0 (https://matm.com.au)"
WD_FIELDS = [            # (key, property, label shown on the page)
    ("orig",    "P1476", "Original title"),
    ("country", "P495",  "Country"),
    ("lang",    "P364",  "Language"),
    ("writer",  "P58",   "Written by"),
    ("based",   "P144",  "Based on"),
    ("music",   "P86",   "Music"),
    ("dop",     "P344",  "Cinematography"),
    ("editor",  "P1040", "Editing"),
    ("studio",  "P272",  "Production"),
    ("awards",  "P166",  "Awards"),
]
WD_CAP = {"writer": 4, "studio": 3, "awards": 6, "country": 4}


def wikidata_batch(ids):
    sel, opt = [], []
    for key, prop, _ in WD_FIELDS:
        if key == "orig":
            opt.append("OPTIONAL { ?f wdt:P1476 ?orig . }")
            sel.append("(SAMPLE(?orig) AS ?orig_)")
        else:
            opt.append("OPTIONAL { ?f wdt:%s ?%s_i . ?%s_i rdfs:label ?%s . FILTER(LANG(?%s)='en') }"
                       % (prop, key, key, key, key))
            sel.append('(GROUP_CONCAT(DISTINCT ?%s; separator="|") AS ?%s_)' % (key, key))
    q = ("SELECT ?t (SAMPLE(?f) AS ?item) %s WHERE { VALUES ?t { %s } ?f wdt:P4947 ?t . %s } GROUP BY ?t"
         % (" ".join(sel), " ".join('"%s"' % i for i in ids), " ".join(opt)))
    req = urllib.request.Request(
        WD_SPARQL + "?" + urllib.parse.urlencode({"query": q}),
        headers={"User-Agent": WD_UA, "Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rows = json.load(r)["results"]["bindings"]
    out = {}
    for row in rows:
        rec = {"q": row["item"]["value"].rsplit("/", 1)[-1]}
        for key, _, _ in WD_FIELDS:
            v = row.get(key + "_", {}).get("value", "")
            vals = [x for x in v.split("|") if x and not re.match(r"^Q\d+$", x)] if key != "orig" else ([v] if v else [])
            if vals:
                rec[key] = vals[:WD_CAP.get(key, 3)]
        out[row["t"]["value"]] = rec
    return out


def wikidata(tmdb_ids, cache_path, refresh=False):
    """
    Facts per TMDB id. Only films missing from the cache (data/wikidata.json) are
    queried, so the weekly run asks about this week's films and nothing else;
    --refresh-wikidata re-asks about everything. The query service rate-limits
    hard at times, so a refused batch waits and retries rather than failing.
    """
    try:
        facts = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        facts = {}
    ids = sorted({str(i) for i in tmdb_ids if i})
    todo = ids if refresh else [i for i in ids if i not in facts]
    asked = 0
    for n in range(0, len(todo), 250):
        batch = todo[n:n + 250]
        for attempt in range(4):
            try:
                got = wikidata_batch(batch)
                facts.update(got)
                for i in batch:                      # remember misses too, so they are not re-asked weekly
                    facts.setdefault(i, {})
                asked += len(batch)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 3:
                    wait = int(exc.headers.get("Retry-After") or 65)
                    print("wikidata: rate-limited, waiting %ds" % wait)
                    time.sleep(min(wait, 120))
                    continue
                print("wikidata: query failed (%s) - keeping the cached copy" % exc)
                break
            except Exception as exc:                 # noqa: BLE001
                print("wikidata: query failed (%s) - keeping the cached copy" % exc)
                break
        time.sleep(2)
    if asked:
        cache_path.write_text(json.dumps(facts, ensure_ascii=False, sort_keys=True, indent=0), encoding="utf-8")
    return {k: v for k, v in facts.items() if v}, asked


# ---------------------------------------------------------------- release years
# films.json's "y" is the year of the episode, which is what the lookups match
# on. The page shows the film's own release year from TMDB instead (Chopin, a
# Sonata in Paris is a 2025 film reviewed in 2026). Cached, so only new films
# are looked up.

def release_years(tmdb_ids, key, cache_path):
    try:
        years = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        years = {}
    todo = sorted({str(i) for i in tmdb_ids if i} - set(years))

    def one(i):
        try:
            with urllib.request.urlopen("https://api.themoviedb.org/3/movie/%s?api_key=%s" % (i, key), timeout=20) as r:
                d = (json.load(r).get("release_date") or "")[:4]
                return i, int(d) if d.isdigit() else None
        except Exception:                              # noqa: BLE001
            return i, "skip"
    if todo and key:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for i, y in pool.map(one, todo):
                if y != "skip":
                    years[i] = y
        cache_path.write_text(json.dumps(years, sort_keys=True, indent=0), encoding="utf-8")
    return years


# ---------------------------------------------------------------- transcripts

def episode_transcript(ep):
    """(cues, chapters) for an episode; either may be empty."""
    cues = parse_vtt(fetch_text("%s/MatM_%04d.vtt" % (R2, ep)))
    chapters = [(a, b, name) for a, b, name in
                parse_vtt(fetch_text("%s/MatM_%04d.chapters.vtt" % (R2, ep)))]
    return cues, chapters


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


INTRO = re.compile(r"^.{0,400}?\bI'?m Madel(?:e)?ine Swain\.?\s*", re.I | re.S)
OUTRO = re.compile(
    r"\s*(?:(?:And\s+)?that'?s (?:all|it) (?:(?:from|for) me\b|for this time\b)"
    r"|(?:And )?before I go,? a reminder\b"
    r"|Remember,? (?:that )?you can catch up\b"
    r"|\w+,? (?:at |that |the )*(?:the )?movies,? (?:was|is|which) produced\b"
    r"|Stay safe\b[^.]{0,40}\bthanks for listening\b"
    r"|Thanks for listening\.?\s*$).*$", re.I | re.S)


def tidy(text):
    # Older transcripts predate the proper-noun correction step.
    text = re.sub(r"\bMadeline\b", "Madeleine", text)
    text = INTRO.sub("", text, count=1)
    text = OUTRO.sub("", text, count=1)
    return re.sub(r"\s+", " ", text).strip()


def film_text(film, cues, chapters, films_in_ep):
    """The part of the episode transcript that belongs to this film."""
    if not cues:
        return ""
    if chapters:
        want = norm(film.get("ch") or film["t"])
        ch = next((c for c in chapters if norm(c[2]) == want), None)
        if not ch:
            return ""
        start, end = ch[0] - 0.25, ch[1]
        if ch is chapters[-1]:
            end = float("inf")                     # the last chapter stops short of the audio
        picked = [c for c in cues if start <= c[0] < end]
        if picked and picked[0][2][:1].islower():
            # Opens mid-sentence: borrow the start of that sentence from the cue before.
            k = cues.index(picked[0])
            if k:
                lead = re.split(r"(?<=[.!?])\s+", cues[k - 1][2])[-1]
                picked = [(cues[k - 1][0], cues[k - 1][1], lead)] + picked
        idx = chapters.index(ch)
        prev_name = chapters[idx - 1][2] if idx else None
        next_name = chapters[idx + 1][2] if idx + 1 < len(chapters) else None
        return trim_edges(tidy(" ".join(c[2] for c in picked)), ch[2], prev_name, next_name)
    elif films_in_ep == 1:
        picked = cues                              # one film, no chapters needed
    else:
        return ""                                  # several films and nothing to split them by
    return tidy(" ".join(c[2] for c in picked))


def _sentences(text):
    return re.split(r"(?<=[.!?])\s+(?=[A-Z\"'‘“])", text)


def _mentions(sentence, name):
    n = norm(name)
    n = re.sub(r"^the ", "", n)
    return bool(n) and (" %s " % n) in (" %s " % norm(sentence))


def trim_edges(text, name, prev_name, next_name):
    """
    Chapter breaks sit at cue boundaries, so a chapter can open with the tail
    of the previous review or close with the lead-in to the next one. Start at
    the first sentence that names this film (within the first few), and stop
    before a closing sentence that names the next film.
    """
    s = _sentences(text)
    if prev_name and s and not s[0][:1].islower() and not _mentions(s[0], name):
        for i, sen in enumerate(s[1:3], 1):
            if _mentions(sen, name) and not re.search(r"\b(rated|runs for)\b", sen):
                s = s[i:]
                break
    # A closing hand-over that doesn't name the next film yet ("As is the new
    # film from …", "Also screening in selected cinemas is …").
    while s and re.match(r"^(As is|Also (screening|showing|opening|in cinemas|out|on)|And now)\b", s[-1]) \
            and not _mentions(s[-1], name):
        s = s[:-1]
    # "And before I go, a quick word about <another film>" belongs to that film.
    for i, sen in enumerate(s[1:], 1):
        if re.match(r"^(?:And |Now |But )?(?:finally,? )?(?:just )?before I go\b", sen, re.I) \
                and not _mentions(sen, name):
            s = s[:i]
            break
    if next_name:
        for i in range(len(s) - 1, max(len(s) - 4, 0) - 1, -1):
            if _mentions(s[i], next_name) and not _mentions(s[i], name):
                s = s[:i]
                break
    return " ".join(s).strip()


def paragraphs(text, per=3):
    sentences = _sentences(text)
    sentences = [x for x in sentences if x.strip()]
    return [" ".join(sentences[i:i + per]) for i in range(0, len(sentences), per)]


# ---------------------------------------------------------------- page

PAGE_CSS = """
:root{--black:#0c0c0c;--dark:#141414;--mid:#1e1e1e;--border:#2e2e2e;--gold:#c9a84c;--gold-lt:#e2c97e;--cream:#f0ead8;--grey:#aaaaaa}
*{box-sizing:border-box}
body{margin:0;background:var(--black);color:var(--cream);font-family:'Lato',sans-serif;font-weight:300;line-height:1.7}
.sprocket{position:fixed;top:0;bottom:0;width:56px;z-index:50;pointer-events:none;background-color:#111;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='56' height='52'%3E%3Crect width='56' height='52' fill='%23111111'/%3E%3Crect x='8' y='10' width='40' height='32' rx='6' ry='6' fill='%23cfc8b4'/%3E%3C/svg%3E");background-repeat:repeat-y}
.sprocket-left{left:0}.sprocket-right{right:0}
nav{position:fixed;top:0;left:0;right:0;z-index:100;background:rgba(12,12,12,.92);backdrop-filter:blur(8px);border-bottom:1px solid var(--border);padding:0 2rem;display:flex;align-items:center;justify-content:space-between;height:60px}
.nav-brand{font-family:'Playfair Display',serif;font-size:1.1rem;letter-spacing:.05em;color:var(--gold);text-decoration:none;display:inline-flex;align-items:center;gap:.45rem}
.nav-brand:hover{color:var(--gold-lt)}
.nav-left{display:flex;align-items:center;gap:1.4rem}
.nav-index{white-space:nowrap;font-size:.78rem;letter-spacing:.12em;text-transform:uppercase;color:var(--grey);text-decoration:none;border-left:1px solid var(--border);padding-left:1.4rem}
.nav-index:hover{color:var(--gold)}
.nav-links{list-style:none;display:flex;gap:2rem;margin:0;padding:0;font-size:.78rem;letter-spacing:.12em;text-transform:uppercase}
.nav-links a{color:var(--grey);text-decoration:none}.nav-links a:hover{color:var(--gold)}
main{max-width:980px;margin:0 auto;padding:6.5rem 5rem 3rem}
.eyebrow{font-size:.72rem;letter-spacing:.22em;text-transform:uppercase;color:var(--gold);margin:0 0 1.6rem}
.eyebrow a{color:var(--gold);text-decoration:none}
.film{display:grid;grid-template-columns:260px 1fr;gap:2.4rem;align-items:start}
.film img,.film .poster-missing{width:100%;height:auto;aspect-ratio:2/3;object-fit:cover;border:1px solid var(--border);border-radius:3px;background:var(--mid)}
.poster-missing{display:flex;align-items:center;justify-content:center;font-family:'Playfair Display',serif;font-size:4rem;color:#444}
h1{font-family:'Playfair Display',serif;font-weight:600;font-size:clamp(2rem,4.5vw,2.9rem);line-height:1.15;margin:0 0 .3rem}
h1 .year{font-weight:400;color:var(--grey);font-size:.6em}
.meta{font-size:.85rem;color:#8a8a8a;margin:0 0 1.2rem}
.credit{font-size:.95rem;color:var(--grey);margin:0 0 .35rem}
.credit b{font-weight:400;color:#8e8e8e}
.credit a,.genres a{color:inherit;text-decoration:none;border-bottom:1px dotted #444}
.credit a:hover,.genres a:hover{color:var(--gold-lt);border-bottom-color:var(--gold)}
.genres{font-size:.8rem;color:#6f6f6f;letter-spacing:.05em;margin:.8rem 0 0}
.links{display:flex;flex-wrap:wrap;gap:.55rem;margin-top:1.6rem;font-size:.8rem;letter-spacing:.06em}
.links a{color:#909090;text-decoration:none;border:1px solid var(--border);border-radius:3px;padding:.35rem .8rem}
.links a:hover{border-color:var(--gold);color:var(--gold-lt)}
.links a.listen{border-color:rgba(201,168,76,.5);color:var(--gold)}
.links a.out{border-color:transparent;color:#707070;padding:.35rem .4rem}
.review .when a.play{color:var(--gold);text-decoration:none;margin-left:.6rem}
body.player-open main{padding-bottom:12rem}
@media (max-width:900px){.player-caption{padding:.5rem 1rem}.player-controls{gap:.7rem;padding:.6rem 1rem}.player-meta{display:none}}
.facts{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:1.1rem 0 0;font-size:.85rem}
.facts dt{color:#7a7a7a;letter-spacing:.04em}.facts dd{margin:0;color:var(--grey)}
.review{margin-top:3rem;padding-top:2rem;border-top:1px solid var(--border)}
.review h2{font-family:'Playfair Display',serif;font-weight:400;font-size:1.5rem;margin:0 0 .2rem}
.review .when{font-size:.8rem;color:#7c7c7c;margin:0 0 1.3rem}
.review p.t{font-size:1.04rem;color:#ddd6c4;margin:0 0 1.05rem;max-width:44em}
.review .none{color:var(--grey);font-style:italic}
.note{font-size:.75rem;color:#5e5e5e;margin-top:1.4rem;font-style:italic}
footer{padding:3rem 2rem;text-align:center;border-top:1px solid var(--border);font-size:.78rem;letter-spacing:.08em;color:#555}
footer a{color:#555}footer a:hover{color:var(--gold)}
footer .tmdb{margin-top:.85rem;font-size:.68rem;color:#444}
@media (max-width:760px){.sprocket{display:none}main{padding:5.5rem 1.4rem 2rem}.film{grid-template-columns:1fr}.film img,.film .poster-missing{max-width:240px}.nav-links{display:none}nav{padding:0 1.2rem}}
"""


def play_attrs(f, title):
    """What the page's player needs to play this review: episode, chapter and title."""
    return ' data-ep="%d" data-ch="%s" data-t="%s"' % (f["e"], esc(f.get("ch") or f["t"]), esc(title))


# The film pages use the Film Index's own player, lifted from films.html at build
# time, so the two always look and behave the same. Listen and Feedback keep their
# /?ep= links, so without JavaScript they still go to the home page player.
PLAYER = {"css": "", "html": "", "js": ""}


def player_parts(src):
    def between(a, b):
        i = src.index(a); j = src.index(b, i)
        return src[i:j]
    css = between("/* ── Audio Player", ".episode-card {")
    html_ = between("<!-- Feedback Modal -->", "<footer>")
    js = between("// ---------------------------------------------------------------- player",
                 "// ---------------------------------------------------------------- render")
    glue = """
  function title(f) { return f.n || f.t; }
  function chapterParam(f) { return f.ch || f.t; }
  wirePlayer();
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[data-ep]');
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    playFilm({ e: +a.dataset.ep, t: a.dataset.t, ch: a.dataset.ch }, a.dataset.feedback === '1');
  });
"""
    return {"css": css, "html": html_, "js": "(function () {\n  'use strict';\n" + js + glue + "})();"}


def head_block(head_src):
    """Consent, analytics and Tag Manager exactly as films.html loads them."""
    m = re.search(r"<head>(.*?)<meta charset", head_src, re.S)
    return m.group(1).rstrip() if m else ""


CY = datetime.now().year


def render(group, people, genres, epdates, tracking, facts):
    latest = group[0]
    title = latest.get("n") or latest["t"]
    year = latest.get("ry") or latest.get("y")
    slug = latest["u"]
    url = "%s/film/%s/" % (SITE, slug)
    director = people.get(str(latest.get("d"))) if latest.get("d") else None
    cast = [people[str(c)] for c in latest.get("c", []) if str(c) in people]
    gnames = [genres.get(str(g)) for g in latest.get("g", []) if genres.get(str(g))]
    first = group[0]
    when = epdates.get(str(first["e"]), "")

    bits = ["Madeleine Swain's review of %s%s" % (title, " (%s)" % year if year else "")]
    if director:
        bits.append("directed by " + director)
    if cast:
        bits.append("with " + ", ".join(cast[:2]))
    desc = "%s review: " % title + ", ".join(bits) + ". MatM, Madeleine at the Movies on Golden Days Radio%s." % (", " + when if when else "")
    keywords = "%s review, %s, MatM, Madeleine at the Movies, Madeleine Swain, film review, Golden Days Radio" % (title, title)
    if director:
        keywords += ", " + director

    ld_movie = {"@type": "Movie", "name": title}
    if year:
        ld_movie["dateCreated"] = str(year)
    if director:
        ld_movie["director"] = {"@type": "Person", "name": director}
    if cast:
        ld_movie["actor"] = [{"@type": "Person", "name": n} for n in cast]
    if latest.get("p"):
        ld_movie["image"] = POSTER + latest["p"]
    if latest.get("m"):
        ld_movie["sameAs"] = "https://www.imdb.com/title/%s/" % latest["m"]
    if gnames:
        ld_movie["genre"] = gnames

    reviews_html = []
    ld_reviews = []
    for f in group:
        ep = f["e"]
        d = epdates.get(str(ep), "")
        listen = "/?ep=%d&chapter=%s" % (ep, urllib.parse.quote(f.get("ch") or f["t"]))
        pdata = play_attrs(f, title)
        paras = paragraphs(f.get("_text", ""))
        heading = "Madeleine&rsquo;s review" if len(group) == 1 else "Review &middot; Episode %d" % ep
        body = "".join('<p class="t">%s</p>' % esc(p) for p in paras) if paras else \
            '<p class="none">A transcript of this review isn&rsquo;t available yet &mdash; ' \
            '<a href="%s" style="color:var(--gold)"%s>listen to it here</a>.</p>' % (esc(listen), pdata)
        play = ' <a class="play" href="%s"%s>&#9654; Listen</a>' % (esc(listen), pdata) if len(group) > 1 else ""
        reviews_html.append(
            '<section class="review"><h2>%s</h2><p class="when">Episode %d%s &middot; Golden Days Radio 95.7FM%s</p>%s</section>'
            % (heading, ep, " &middot; " + esc(d) if d else "", play, body))
        r = {"@type": "Review", "itemReviewed": ld_movie,
             "author": {"@type": "Person", "name": "Madeleine Swain"},
             "publisher": {"@type": "Organization", "name": "Madeleine at the Movies", "url": SITE + "/"},
             "url": url, "name": "%s review — MatM, Madeleine at the Movies (episode %d)" % (title, ep),
             "keywords": keywords}
        dd = parse_date(d)
        if dd:
            r["datePublished"] = dd.isoformat()
        if paras:
            r["reviewBody"] = " ".join(paras)
        ld_reviews.append(r)
    ld = ld_reviews[0] if len(ld_reviews) == 1 else {"@graph": ld_reviews}
    ld = dict({"@context": "https://schema.org"}, **ld)

    f0 = group[0]
    listen0 = "/?ep=%d&chapter=%s" % (f0["e"], urllib.parse.quote(f0.get("ch") or f0["t"]))
    links = ['<a class="listen" href="%s"%s>Listen</a>' % (esc(listen0), play_attrs(f0, title)),
             '<a href="%s&amp;feedback=1"%s data-feedback="1">Feedback</a>' % (esc(listen0), play_attrs(f0, title))]
    if latest.get("m"):
        links.append('<a class="out" href="https://www.imdb.com/title/%s/" target="_blank" rel="noopener">IMDb</a>' % esc(latest["m"]))
    links.append('<a class="out" href="https://www.rottentomatoes.com/search?search=%s" target="_blank" rel="noopener">RT</a>'
                 % esc(urllib.parse.quote(title)))

    poster = ('<img src="%s%s" alt="%s poster" width="500" height="750">' % (POSTER, esc(latest["p"]), esc(title))
              if latest.get("p") else '<div class="poster-missing">%s</div>' % esc(title[:1]))
    # Names and genres open the Film Index filtered to them, as they do on the cards.
    def plink(pid, name):
        return '<a href="/films?person=%s" title="More films with %s">%s</a>' % (pid, esc(name), esc(name))
    credits = ""
    if director:
        credits += '<p class="credit"><b>dir.</b> %s</p>' % plink(latest["d"], director)
    cast_ids = [c for c in latest.get("c", []) if str(c) in people]
    if cast_ids:
        credits += '<p class="credit">%s</p>' % ", ".join(plink(c, people[str(c)]) for c in cast_ids)
    gids = [g for g in latest.get("g", []) if genres.get(str(g))]
    if gids:
        credits += '<p class="genres">%s</p>' % " · ".join(
            '<a href="/films?genre=%s" title="More %s films">%s</a>' % (g, esc(genres[str(g)]), esc(genres[str(g)]))
            for g in gids)
    wd = facts.get(str(latest.get("i")), {})
    rows = []
    for key, _, label in WD_FIELDS:
        vals = wd.get(key)
        if not vals:
            continue
        if key == "orig" and norm(vals[0]) == norm(title):
            continue                               # only worth showing when it differs
        if key == "writer" and director and vals == [director]:
            label = "Written &amp; directed by"
        rows.append("<dt>%s</dt><dd>%s</dd>" % (label, esc(", ".join(vals))))
        if key == "lang":
            ld_movie["inLanguage"] = vals[0]
        elif key == "country":
            ld_movie["countryOfOrigin"] = [{"@type": "Country", "name": v} for v in vals]
        elif key == "writer":
            ld_movie["author"] = [{"@type": "Person", "name": v} for v in vals]
        elif key == "music":
            ld_movie["musicBy"] = [{"@type": "Person", "name": v} for v in vals]
        elif key == "studio":
            ld_movie["productionCompany"] = [{"@type": "Organization", "name": v} for v in vals]
        elif key == "awards":
            ld_movie["award"] = vals
    if wd.get("q"):
        ld_movie.setdefault("sameAs", [])
        if isinstance(ld_movie["sameAs"], str):
            ld_movie["sameAs"] = [ld_movie["sameAs"]]
        ld_movie["sameAs"].append("https://www.wikidata.org/wiki/" + wd["q"])
    details = '<dl class="facts">%s</dl>' % "".join(rows) if rows else ""

    eps = ", ".join("Ep %d · %s" % (f["e"], epdates.get(str(f["e"]), "")) for f in group)

    return """<!DOCTYPE html>
<html lang="en">
<head>
%(tracking)s
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>%(title)s%(yr)s review &mdash; MatM, Madeleine at the Movies</title>
  <meta name="description" content="%(desc)s" />
  <meta name="keywords" content="%(kw)s" />
  <meta name="robots" content="index, follow" />
  <link rel="canonical" href="%(url)s" />
  <meta property="og:type" content="article" />
  <meta property="og:url" content="%(url)s" />
  <meta property="og:title" content="%(title)s%(yr)s review &mdash; MatM, Madeleine at the Movies" />
  <meta property="og:description" content="%(desc)s" />
  %(ogimg)s
  <meta property="og:site_name" content="Madeleine at the Movies" />
  <meta property="og:locale" content="en_AU" />
  <link rel="stylesheet" href="/fonts/fonts.css" />
  <style>%(css)s%(player_css)s</style>
  <script type="application/ld+json">%(ld)s</script>
</head>
<body>
  <div class="sprocket sprocket-left"></div>
  <div class="sprocket sprocket-right"></div>
  <nav>
    <div class="nav-left">
      <a class="nav-brand" href="/" title="Madeleine at the Movies"><span aria-hidden="true">&larr;</span> MatM</a>
      <a class="nav-index" id="nav-index" href="/films" title="Back to the Film Index"><span aria-hidden="true">&larr;</span> Index</a>
    </div>
    <ul class="nav-links">
      <li><a href="/#about">About</a></li>
      <li><a href="/#episodes">Episodes</a></li>
      <li><a href="/films">Films</a></li>
    </ul>
  </nav>
  <main>
    <p class="eyebrow"><a href="/">Madeleine at the Movies</a> &middot; <a href="/films">Film Index</a></p>
    <article>
      <div class="film">
        %(poster)s
        <div>
          <h1>%(title)s%(yrspan)s</h1>
          <p class="meta">%(eps)s</p>
          %(credits)s
          %(details)s
          <div class="links">%(links)s</div>
        </div>
      </div>
      %(reviews)s
      <p class="note">Transcribed automatically from the broadcast, so the odd word may be misheard.</p>
    </article>
  </main>
%(player_html)s
  <footer>
    <p><a href="/copyright">&copy; %(cy)s</a> Madeleine at the Movies &nbsp;&middot;&nbsp; <a href="/">matm.com.au</a> &nbsp;&middot;&nbsp; Golden Days Radio &nbsp;&middot;&nbsp; <a href="/privacy">Privacy Policy</a> &nbsp;&middot;&nbsp; <a href="/privacy#cookies" data-cookie-settings>Cookie settings</a></p>
    <p class="tmdb">Film details and posters from TMDB; additional details from Wikidata (CC0). This product uses the TMDB API but is not endorsed or certified by TMDB.</p>
  </footer>
  <script>%(player_js)s</script>
  <script>
  (function () {
    // Arrived from the Film Index? Go back to that view, filters and all.
    try {
      var r = new URL(document.referrer);
      if (r.origin === location.origin && (r.pathname === '/films' || r.pathname === '/films.html')) {
        document.getElementById('nav-index').href = r.pathname + r.search;
      }
    } catch (e) {}
  })();
  </script>
</body>
</html>
""" % {
        "tracking": tracking, "title": esc(title), "yr": " (%s)" % year if year else "",
        "yrspan": ' <span class="year">(%s)</span>' % year if year else "",
        "desc": esc(desc), "kw": esc(keywords), "url": esc(url),
        "ogimg": '<meta property="og:image" content="%s%s" />' % (POSTER, esc(latest["p"])) if latest.get("p") else "",
        "css": PAGE_CSS, "ld": json.dumps(ld, ensure_ascii=False).replace("</", "<\\/"),
        "poster": poster, "eps": esc(eps), "credits": credits, "details": details, "links": "".join(links),
        "reviews": "".join(reviews_html), "cy": CY,
        "player_css": PLAYER["css"], "player_html": PLAYER["html"], "player_js": PLAYER["js"],
    }


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--refresh-wikidata", action="store_true", help="re-query every film, not just new ones")
    args = ap.parse_args()
    repo = Path(args.repo)

    films_path = repo / "data/films.json"
    data = json.loads(films_path.read_text(encoding="utf-8"))
    people = json.loads((repo / "data/people.json").read_text(encoding="utf-8"))
    genres, epdates = data.get("genres", {}), data.get("episodes", {})
    films_src = (repo / "films.html").read_text(encoding="utf-8")
    tracking = head_block(films_src)
    PLAYER.update(player_parts(films_src))

    try:
        embargoes = json.loads(fetch_text(EMBARGO_URL, 10) or "{}")
    except ValueError:
        embargoes = {}
    now_ms = datetime.now().timestamp() * 1000
    blocked = {int(k) for k, v in embargoes.items() if isinstance(v, dict) and v.get("until", 0) > now_ms}

    films = data["films"]
    key = os.environ.get("TMDB_KEY") or (re.search(r"TMDB_KEY\s*=\s*'([^']+)'",
          (repo / "index.html").read_text(encoding="utf-8")) or [None, None])[1]
    years = release_years([f.get("i") for f in films], key, repo / "data/release_years.json")
    facts, asked = wikidata([f.get("i") for f in films], repo / "data/wikidata.json", args.refresh_wikidata)
    print("wikidata: %d of %d films have details (%d looked up this run)" % (len(facts), len(films), asked))
    # Slugs: title + year, falling back to the TMDB id on the rare clash.
    by_id, slug_owner = {}, {}
    for f in films:
        by_id.setdefault(f.get("i") or ("%s|%s" % (f["t"], f.get("y"))), []).append(f)
    # A film that already has a page keeps its address (enrich.py carries "u"
    # forward); only new films get a slug made for them, after those are reserved.
    for key, group in by_id.items():
        kept = next((f["u"] for f in group if f.get("u")), None)
        if kept:
            slug_owner[kept] = key
            for f in group:
                f["u"] = kept
    for key, group in by_id.items():
        if any(f.get("u") for f in group):
            continue
        group.sort(key=lambda f: -f["e"])
        base = "%s-%s" % (slugify(group[0].get("n") or group[0]["t"]), group[0].get("y") or "")
        base = base.strip("-")
        slug = base if slug_owner.get(base, key) == key else "%s-%s" % (base, key)
        slug_owner[slug] = key
        for f in group:
            f["u"] = slug

    for f in films:
        f["ry"] = years.get(str(f.get("i")))

    # Transcripts, one fetch per episode.
    eps = sorted({f["e"] for f in films})
    with ThreadPoolExecutor(max_workers=12) as pool:
        tx = dict(zip(eps, pool.map(episode_transcript, eps)))
    per_ep = {}
    for f in films + data.get("held", []):
        per_ep[f["e"]] = per_ep.get(f["e"], 0) + 1
    with_text = 0
    for f in films:
        cues, chapters = tx.get(f["e"], ([], []))
        f["_text"] = film_text(f, cues, chapters, per_ep.get(f["e"], 1))
        with_text += bool(f["_text"])

    out = repo / "film"
    if out.exists():
        shutil.rmtree(out)
    pages = []
    for key, group in by_id.items():
        group = [f for f in group if f["e"] not in blocked]
        if not group:
            for f in by_id[key]:
                f.pop("u", None)                  # no page yet, so no poster link
            continue
        p = out / group[0]["u"] / "index.html"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render(group, people, genres, epdates, tracking, facts), encoding="utf-8")
        newest = parse_date(epdates.get(str(group[0]["e"]), ""))
        pages.append((group[0]["u"], newest))

    for f in films:
        f.pop("_text", None)
        f.pop("ry", None)
    films_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # The home page changes when an episode is added, so date it by the newest
    # episode rather than today — that way a run with nothing new changes nothing.
    newest_ep = max((parse_date(v) for v in epdates.values() if parse_date(v)), default=None)
    today = newest_ep.isoformat() if newest_ep else datetime.now().date().isoformat()
    urls = ['  <url><loc>%s%s</loc><lastmod>%s</lastmod><changefreq>%s</changefreq><priority>%s</priority></url>'
            % (SITE, path, lm or today, freq, pri) for path, lm, freq, pri in STATIC_PAGES]
    for slug, d in sorted(pages, key=lambda x: (x[1] or datetime.min.date()), reverse=True):
        urls.append('  <url><loc>%s/film/%s/</loc>%s<changefreq>monthly</changefreq><priority>0.7</priority></url>'
                    % (SITE, slug, "<lastmod>%s</lastmod>" % d.isoformat() if d else ""))
    (repo / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls) + "\n</urlset>\n", encoding="utf-8")

    print("film pages: %d (%d films with a transcript, %d held for embargo)"
          % (len(pages), with_text, sum(1 for f in films if f["e"] in blocked)))
    print("sitemap.xml: %d urls" % len(urls))


if __name__ == "__main__":
    sys.exit(main())
