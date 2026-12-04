#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VLC multi-source subtitle engine (headless prototype) — architecture ported from
a4kSubtitles (a4k-openproject/a4kSubtitles, 358 stars). Stdlib only.

Pipeline:  resolve IMDB id (title+year)  ->  search provider(s) in parallel
           ->  dedup  ->  rank  ->  download  ->  validate .srt

Current providers:
  * opensubtitles_quick  (no key)  https://opensubtitles-v3.strem.io
Keyed providers (SubDL, SubSource) are stubbed and activate when keys are given.

CLI:
  python3 engine.py resolve "<title>" <year>
  python3 engine.py search  "<title>" <year> <lang>            # en|es|fr|...
  python3 engine.py imdb    <tt-id> <lang>
  python3 engine.py download <url> <dest>
  python3 engine.py keys                                     # show sign-in status

Key / account sign-in (enables keyed vendors; env vars override the file):
  * keys.json  (auto-loaded from ./keys.json, subengine/keys.json,
    ~/.config/vlc-subengine/keys.json, or $SUBENGINE_KEYS):
        {"subdl": {"api_key": "***"}, "subsource": {"api_key": "***"}}
    Vendors that need a login can use {"username": "...", "password": "***"}.
  * env vars: SUBDL_APIKEY, SUBSOURCE_APIKEY, OPENSUBTITLES_APIKEY
"""
import os
import re
import json
import sys
import gzip
import zipfile
import difflib
import tempfile
import threading
import urllib.request
import urllib.error
from urllib.parse import urlparse

UA = "Mozilla/5.0 (X11; Linux x86_64) VLC-SubEngine/0.1"

# ISO 639-1 (user input) -> set of ISO 639-2 forms used by OpenSubtitles/strem.io
ISO1_TO_639_2 = {
    "en": {"eng"}, "es": {"spa"}, "fr": {"fra", "fre"}, "de": {"deu"}, "it": {"ita"},
    "pt": {"por"}, "ru": {"rus"}, "ar": {"ara"}, "ja": {"jpn"}, "ko": {"kor"},
    "zh": {"zho", "chi", "cmn"}, "tr": {"tur"}, "nl": {"nld", "dut"},
    "pl": {"pol"}, "sv": {"swe"}, "no": {"nor"}, "da": {"dan"}, "fi": {"fin"},
    "el": {"ell", "gre"}, "he": {"heb"}, "hi": {"hin"}, "id": {"ind"},
    "vi": {"vie"}, "th": {"tha"}, "uk": {"ukr"}, "ro": {"ron"}, "cs": {"ces"},
    "hu": {"hun"}, "fa": {"fas", "pes"}, "fa_": None,
}

def http_get(url, headers=None, timeout=15):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers, r.read()

# ----------------------------------------------------------------------------
# 0) Key / account sign-in — supports API keys AND username/password vendors
# ----------------------------------------------------------------------------
KEYS_ENV = {"subdl": "SUBDL_APIKEY", "subsource": "SUBSOURCE_APIKEY",
            "opensubtitles": "OPENSUBTITLES_APIKEY"}

def _key_file_candidates():
    c = []
    if os.environ.get("SUBENGINE_KEYS"):
        c.append(os.environ["SUBENGINE_KEYS"])
    c.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "keys.json"))
    c.append(os.path.join(os.getcwd(), "keys.json"))
    c.append(os.path.expanduser("~/.config/vlc-subengine/keys.json"))
    return c

_CONFIG_CACHE = None
def load_config(force=False):
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None and not force:
        return _CONFIG_CACHE
    cfg = {}
    for p in _key_file_candidates():
        if p and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    cfg = json.load(f) or {}
                cfg["_source"] = p
                break
            except Exception as e:
                print("config: cannot read %s: %s" % (p, e), file=sys.stderr)
    _CONFIG_CACHE = cfg
    return cfg

def provider_credentials(name):
    """Credentials for a provider. Env var overrides keys.json. Supports both
    api_key and username/password (for vendors that require a login)."""
    c = load_config().get(name, {}) or {}
    creds = {"api_key": c.get("api_key", ""), "username": c.get("username", ""),
             "password": c.get("password", "")}
    env = KEYS_ENV.get(name, "")
    if env and os.environ.get(env):
        creds["api_key"] = os.environ[env]
    return creds

def is_enabled(name):
    c = provider_credentials(name)
    return bool(c["api_key"] or c["username"])

# ----------------------------------------------------------------------------
# 1) IMDB resolver  (title + year -> tt id)  — from a4kSubtitles lib/video.py
# ----------------------------------------------------------------------------
def resolve_imdb_id(title, year):
    title = (title or "").strip()
    year = str(year or "").strip()
    if not title:
        return None
    q = (title.lower().replace(" ", "_") + ("_%s" % year if year else ""))[:20]
    first = q[:1]
    url = "https://v2.sg.media-imdb.com/suggestion/%s/%s.json" % (first, q)
    try:
        status, _, body = http_get(url, timeout=10)
        if status != 200:
            return None
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception as e:
        print("resolve_imdb_id: %s" % e, file=sys.stderr)
        return None
    t = title.lower()
    for r in data.get("d", []):
        if r.get("q") not in ("feature", "TV movie"):
            continue
        if (r.get("l") or "").lower() != t:
            continue
        if year and str(r.get("y")) != year:
            continue
        return r.get("id")
    # relax: exact title, any type, closest year
    for r in data.get("d", []):
        if (r.get("l") or "").lower() == t:
            return r.get("id")
    return None

# ----------------------------------------------------------------------------
# 2) Provider: OpenSubtitles quick (NO key)  — a4kSubtitles opensubtitles_quick
# ----------------------------------------------------------------------------
STREM_HOST = "opensubtitles-v3.strem.io"
STREM_DL_DOMAIN = "strem.io"

def search_opensubtitles_quick(imdb_id, langs, preferred):
    if not imdb_id or not imdb_id.startswith("tt"):
        return []
    url = "https://%s/subtitles/movie/%s.json" % (STREM_HOST, imdb_id)
    try:
        status, hdr, body = http_get(url, timeout=8)
        if status != 200:
            return []
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception as e:
        print("opensubtitles_quick: %s" % e, file=sys.stderr)
        return []
    wanted = set()
    for L in langs:
        wanted |= ISO1_TO_639_2.get(L.lower(), {L.lower()})
    rows = []
    for item in data.get("subtitles", []):
        lang2 = (item.get("lang") or "").lower()
        if lang2 not in wanted:
            continue
        url_dl = item.get("url") or ""
        host = urlparse(url_dl).netloc.lower()
        if not url_dl.startswith("https://") or not host.endswith(STREM_DL_DOMAIN):
            continue
        name = item.get("subtitleFileName") or item.get("movieReleaseName") or ("OpenSubtitles %s" % item.get("id"))
        rows.append({
            "service_name": "opensubtitles",
            "service": "OpenSubtitles",
            "lang": lang2,
            "name": name,
            "id": item.get("id"),
            "dedup_key": "opensubtitles:%s" % item.get("id") if item.get("id") else None,
            "impaired": False, "ai": False, "fpo": False,
            "releaseFormat": (item.get("releaseFormat") or "").lower(),
            "releaseOther": (item.get("releaseOther") or ""),
            "fpsMilli": int(item.get("fpsMilli") or 0),
            "downloads": 0, "votes_correct": 0, "votes_incorrect": 0,
            "action_args": {"url": url_dl, "lang": lang2, "filename": name, "raw": True},
        })
    return rows

# ----------------------------------------------------------------------------
# 3) Provider: SubDL (keyed)  — a4kSubtitles services/subdl.py  [STUB until key]
# ----------------------------------------------------------------------------
def search_subdl(imdb_id, year, langs, preferred):
    key = provider_credentials("subdl")["api_key"]
    if not key:
        return []
    iso1 = ",".join(langs)
    params = "imdb_id=%s&type=movie&languages=%s" % (imdb_id, iso1)
    if year:
        params += "&year=%s" % year
    url = "https://api.subdl.com/api/v2/subtitles/search?" + params
    try:
        status, _, body = http_get(url, headers={"Authorization": "Bearer " + key}, timeout=12)
        if status != 200:
            return []
        data = json.loads(body.decode("utf-8", "replace"))
        if "error" in data:
            return []
        rows = []
        for s in data.get("subtitles", []):
            rows.append({
                "service_name": "subdl", "service": "SubDL",
                "lang": (s.get("language") or "").lower(),
                "name": s.get("release_name") or "",
                "impaired": bool(s.get("hi")), "ai": False, "fpo": False,
                "downloads": 0, "votes_correct": 0, "votes_incorrect": 0,
                "dedup_key": None,
                "action_args": {"url": "https://dl.subdl.com" + (s.get("url") or ""),
                                "lang": (s.get("language") or "").lower(),
                                "filename": s.get("release_name") or "", "raw": True},
            })
        return rows
    except Exception as e:
        print("subdl: %s" % e, file=sys.stderr)
        return []

# ----------------------------------------------------------------------------
# 3b) Provider: SubSource (keyed)  — a4kSubtitles services/subsource.py [STUB]
# ----------------------------------------------------------------------------
def search_subsource(title, year, imdb_id, langs, preferred):
    key = provider_credentials("subsource")["api_key"]
    if not key:
        return []
    H = {"X-API-Key": key}
    base = "https://api.subsource.net/api/v1"
    try:
        # stage 1: find movieId (imdb preferred, then text)
        movie_id = None
        for params in (("searchType=imdb&imdb=%s" % imdb_id),
                       ("searchType=text&q=%s&year=%s&type=movie" % (urllib.request.quote(title), year))):
            status, _, body = http_get(base + "/movies/search?" + params, headers=H, timeout=12)
            if status == 200:
                d = json.loads(body.decode("utf-8", "replace"))
                for res in d.get("data", []):
                    if movie_id is None and res.get("movieId"):
                        movie_id = res["movieId"]
                        break
            if movie_id:
                break
        if not movie_id:
            return []
        # stage 2: subtitles for movieId
        status, _, body = http_get(base + "/subtitles?movieId=%s" % movie_id, headers=H, timeout=12)
        if status != 200:
            return []
        d = json.loads(body.decode("utf-8", "replace"))
        if not d.get("success"):
            return []
        rows = []
        for s in d.get("data", []):
            rows.append({
                "service_name": "subsource", "service": "SubSource",
                "lang": (s.get("language") or "").lower(),
                "name": (s.get("releaseInfo") or [""])[0],
                "impaired": bool(s.get("hearingImpaired")), "ai": False, "fpo": False,
                "downloads": 0, "votes_correct": int((s.get("rating") or {}).get("total") or 0),
                "votes_incorrect": 0, "dedup_key": None,
                "action_args": {"url": "%s/subtitles/%s/download" % (base, s.get("subtitleId")),
                                "lang": (s.get("language") or "").lower(),
                                "filename": (s.get("releaseInfo") or [""])[0],
                                "archive": True, "headers": H},
            })
        return rows
    except Exception as e:
        print("subsource: %s" % e, file=sys.stderr)
        return []

# ----------------------------------------------------------------------------
# 4) Orchestrate: parallel search across enabled providers, dedup, rank
# ----------------------------------------------------------------------------
def search_all(imdb_id, title, year, langs, preferred):
    results, failed = [], []
    def run(name, fn):
        try:
            rows = fn()
            results.extend(rows)
        except Exception as e:
            failed.append(name)
            print("provider %s failed: %s" % (name, e), file=sys.stderr)
    threads = [
        threading.Thread(target=run, args=("opensubtitles", lambda: search_opensubtitles_quick(imdb_id, langs, preferred))),
    ]
    if is_enabled("subdl"):
        threads.append(threading.Thread(target=run, args=("subdl", lambda: search_subdl(imdb_id, year, langs, preferred))))
    if is_enabled("subsource"):
        threads.append(threading.Thread(target=run, args=("subsource", lambda: search_subsource(title, year, imdb_id, langs, preferred))))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # dedup by dedup_key / url
    dedup = {}
    for r in results:
        key = r.get("dedup_key") or r["action_args"]["url"]
        if key not in dedup or rank_score(r) > rank_score(dedup[key]):
            dedup[key] = r
    return list(dedup.values()), failed

RELEASE_TIER = {"bluray": 3, "brrip": 3, "webrip": 2, "web-dl": 2, "web": 2, "hdtv": 1, "dvd": 1}
def rank_score(r):
    # a4kSubtitles-style: non-impaired/non-AI first, then release quality, then votes/downloads
    tier = RELEASE_TIER.get(r.get("releaseFormat", ""), 0)
    return (not r["impaired"]) * 1000000 + (not r["ai"]) * 100000 + tier * 10000 \
        + r["votes_correct"] - r["votes_incorrect"] + r["downloads"] // 100

def rank_rows(rows, preferred, limit=15):
    # preferred language first, then score desc
    def key(r):
        return (r["lang"] != preferred_639_2(preferred), -rank_score(r))
    return sorted(rows, key=key)[:limit]

def preferred_639_2(lang):
    return sorted(ISO1_TO_639_2.get(lang.lower(), {lang.lower()}))[0] if ISO1_TO_639_2.get(lang.lower()) else lang.lower()

# ----------------------------------------------------------------------------
# 5) Download + validate  — a4kSubtitles download.py (simplified)
# ----------------------------------------------------------------------------
def download_sub(url, dest, headers=None):
    h = {}
    if headers:
        h.update(headers)
    status, hdr, body = http_get(url, headers=h, timeout=30)
    if status >= 400:
        raise Exception("download failed HTTP %s" % status)
    # gunzip if content-encoding or magic
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    # unzip if archive (SubSource)
    if body[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        import io
        zf = zipfile.ZipFile(io.BytesIO(body))
        sub = None
        for n in zf.namelist():
            if re.search(r"\.(srt|sub|ssa|ass|vtt|smi)$", n, re.I):
                sub = n
                break
        if sub is None:
            raise Exception("archive has no subtitle")
        body = zf.read(sub)
    if not body:
        raise Exception("empty subtitle")
    # try utf-8, else keep bytes (write as-is)
    try:
        text = body.decode("utf-8-sig")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(text)
    except UnicodeDecodeError:
        with open(dest, "wb") as f:
            f.write(body)
    return dest

# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        print(__doc__); return 2
    cmd = sys.argv[1]
    if cmd == "resolve":
        title, year = sys.argv[2], sys.argv[3]
        print(json.dumps({"title": title, "year": year, "imdb_id": resolve_imdb_id(title, year)}))
    elif cmd == "imdb":
        imdb, lang = sys.argv[2], sys.argv[3]
        rows, failed = search_all(imdb, "", "", [lang], lang)
        rows = rank_rows(rows, lang)
        print(json.dumps({"imdb_id": imdb, "failed": failed, "count": len(rows), "results": rows}, indent=2))
    elif cmd == "search":
        title, year, lang = sys.argv[2], sys.argv[3], sys.argv[4]
        imdb = resolve_imdb_id(title, year)
        if not imdb:
            print(json.dumps({"error": "no imdb id", "title": title, "year": year})); return 1
        rows, failed = search_all(imdb, title, year, [lang], lang)
        rows = rank_rows(rows, lang)
        print(json.dumps({"imdb_id": imdb, "title": title, "year": year, "failed": failed,
                          "count": len(rows), "results": rows}, indent=2))
    elif cmd == "download":
        url, dest = sys.argv[2], sys.argv[3]
        download_sub(url, dest)
        print(json.dumps({"ok": True, "dest": dest, "bytes": os.path.getsize(dest)}))
    elif cmd == "keys":
        cfg = load_config()
        out = {"config_file": cfg.get("_source", "(none)"), "providers": {}}
        for name in ("opensubtitles", "subdl", "subsource"):
            c = provider_credentials(name)
            out["providers"][name] = {"enabled": is_enabled(name),
                                      "has_api_key": bool(c["api_key"]),
                                      "has_username": bool(c["username"])}
        out["providers"]["opensubtitles_quick"] = {"enabled": True, "note": "no key required"}
        print(json.dumps(out, indent=2))
    elif cmd == "find":
        title, year, lang, dest = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
        imdb = resolve_imdb_id(title, year)
        if not imdb:
            print(json.dumps({"ok": False, "error": "no imdb id", "title": title, "year": year})); return 1
        rows, failed = search_all(imdb, title, year, [lang], lang)
        rows = rank_rows(rows, lang)
        if not rows:
            print(json.dumps({"ok": False, "imdb_id": imdb, "error": "no subtitles", "failed": failed})); return 1
        top = rows[0]
        try:
            download_sub(top["action_args"]["url"], dest, top["action_args"].get("headers"))
        except Exception as e:
            print(json.dumps({"ok": False, "imdb_id": imdb, "error": "download failed: %s" % e, "top": top["name"]})); return 1
        print(json.dumps({"ok": True, "imdb_id": imdb, "title": title, "lang": top["lang"],
                          "service": top["service"], "name": top["name"], "dest": dest,
                          "bytes": os.path.getsize(dest), "failed": failed, "total_found": len(rows)}))
    else:
        print("unknown command", file=sys.stderr); return 2
    return 0

if __name__ == "__main__":
    sys.exit(main())
