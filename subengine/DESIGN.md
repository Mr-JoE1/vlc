# VLC Multi-Source Subtitle Engine — Design

Fork: **https://github.com/Mr-JoE1/vlc** (public, branch `master`)
Learned from: **a4kSubtitles** (a4k-openproject/a4kSubtitles, 358★) — the most-starred multi-source Kodi subtitle addon. Local reference clone: `~/projects/a4ksubtitles-ref`.

## Goal
Replace/extend stock VLC's single-source (OpenSubtitles) subtitle search with a **multi-source engine** that searches all enabled providers in parallel, merges + ranks results, and downloads the best SRT. Adult coverage comes from the Subscene archive (SubDL + SubSource).

## Why a4kSubtitles is the right model
- 358★, actively maintained (v3.26.x), MIT, 6 providers, tests included.
- Proven architecture: provider plugin contract + generic parallel orchestrator + strong ranker + robust download/decode.
- Its provider list already covers our adult sources (SubDL, SubSource) + OpenSubtitles.

## Architecture (ported from a4kSubtitles)

### 1. Provider plugin contract
Each source = one module implementing:
- `build_auth_request()` -> request | None  (services needing a key/token)
- `parse_auth_response()`
- `build_search_requests(meta)` -> [request]  (a source may fire several parallel searches)
- `parse_search_response(meta, resp)` -> [row]
- `build_download_request(action_args)` -> request
- `display_name`, optional `quick = True`

Normalized result row (the common currency):
```
{service_name, service, lang, lang_code, name(release_name), rating,
 sync('true'/'false'), impaired('true'/'false'), dedup_key?, 
 action_args:{url, lang, filename, ...}}
```
**Lesson: adding a source = 1 module, zero orchestrator changes.**

### 2. Meta / IMDB resolver (lib/video.py) — the smart part
- Primary key = **IMDb ID** (`tt…`). All sources search by it.
- Resolution chain:
  1. media tag / player info (imdb unique id)
  2. `tt\d{7,}` regex in the file name
  3. scrape IMDb suggestion API `https://v2.sg.media-imdb.com/suggestion/<c>/<title_year>.json` (title+year, strict feature/TV-movie + exact-title + year filter)
  4. IMDb GraphQL `https://graphql.imdb.com` (needs headers `referer: https://www.imdb.com/` + `x-imdb-client-name: imdb-web-next` to dodge CloudFront 403) to resolve TV->series, episode->season/ep, year, title
  5. cache imdb_id by meta-hash
- OpenSubtitles file hash = `filesize + 64-bit sum of first & last 64KB` (for hash-exact search).
- season/episode parsed from file name.

### 3. Orchestrator (search.py)
- Run **all enabled providers in parallel threads** (auth-thread chains before search-thread when a key is needed).
- Transport errors (5xx/429) mark that provider failed (log host only, never full URL).
- Merge rows then `prepare_results`:
  - language filter (only requested langs)
  - **dedup** by `dedup_key` or download URL, keep higher rank (synced first; OpenSubtitles dup -> keep no-account quick row to save quota)
  - **ranker** (multi-key): preferred-lang > requested-lang-order > synced > difflib filename-similarity (+ TV S/E offset) > release(bluray>web>dvd>scr)x10 > quality(4k>1080p>720p)x10 > codec x10 > service(netflix..) x10 > audio > color(HDR) > extra > filename-ratio > rating > non-impaired > service-name
  - **limit with reserved seats**: preferred lang takes most, but `min(5, limit//4)` seats kept for other requested langs
- **Cache** `last_results.json` keyed by meta-hash, TTL 4h; **never cache a search where any provider failed**.
- **Quick path**: only `quick=True` providers (no-account OpenSubtitles mirror), 5s timeout, no cache -> subtitles in ~1s; full search only if quick finds nothing.
- Cancellation returns partial results.

### 4. Download pipeline (download.py)
- Per-download temp dir (prune >10min).
- **raw** (direct .srt/.vtt) vs **archive** (zip/gzip/rar/7z — SubSource returns ZIP; pick right episode from season packs by episode number).
- Encoding: try `utf-8-sig` first (keeps UTF-8 Arabic correct), else chardet (only if conf==1.0 or lang matches), else per-lang codepage; cp1251/koi8-r mojibake repair; subtitle cleanup.
- Save as `<media>.<lang>.<ext>`; reject empty files / archives with no subtitle.

### 5. Public API (api.py)
- `search()`, `quick_search()`, `download()`, `auto_load_enabled()` with **mockable video-meta + settings** -> engine is testable headlessly (no player).

## Concrete source calls captured
- **SubDL** (adult, Subscene archive): `GET https://api.subdl.com/api/v2/subtitles/search` header `Authorization: Bearer <key>`; movie params `imdb_id, year, languages(iso1, comma), type=movie`. Rows: `subtitles[]` {release_name, language, hi, url}. Download: `GET https://dl.subdl.com<url>`.
- **SubSource** (adult, full Subscene DB, 2-stage): `GET https://api.subsource.net/api/v1/movies/search` (`searchType=text&q=..&year=..&type=movie` OR `searchType=imdb&imdb=..`) header `X-API-Key` -> `data[].movieId`; then `GET /subtitles?movieId=..&language=..` -> `data[]` {releaseInfo[], language, rating.total, hearingImpaired, subtitleId, link}. Download: `GET /subtitles/<subtitleId>/download` (ZIP).
- **OpenSubtitles quick** (no account, instant): `GET https://opensubtitles-v3.strem.io/subtitles/movie/<imdb>.json` (or `series/<imdb>:<S>:<E>.json`), 5s timeout, no auth -> `subtitles[]` {lang(iso2), url, subtitleFileName, id}. Download: direct URL on `*.strem.io`. dedup_key `opensubtitles:<id>`.
- Optional later: Podnapisi, BSPlayer, Addic7ed (TV), Wyzie aggregator (14 sources / 1 key).

## VLC integration (decision needed)
Stock VLC subtitle search lives in C++ (`modules/text_sub/`, subtitle dialog in `modules/gui/`). Options:
- **(A) Native C++ provider framework** in the fork — most native, most work.
- **(B) Bundled helper** (small static binary or local service implementing the provider framework) that VLC's subtitle dialog calls — fastest to build + test, still "in the fork".
- Keys stored in VLC preferences (SubDL apikey, SubSource apikey, optional OpenSubtitles account).

## Build plan (phased)
1. Scaffold the provider framework + IMDB resolver + ranker (port a4kSubtitles logic) — **headless, unit-tested against real APIs with adult titles** (needs SubDL + SubSource free keys; quick path works with no key).
2. Wire the 3 core providers (SubDL, SubSource, OpenSubtitles-quick) and prove multi-source adult search + download end-to-end (CLI).
3. Integrate into the VLC fork (dialog -> engine -> load .srt track) on the box (VLC 3.7.2 armv7).
4. On-box E2E: open an EroFlix movie, trigger subtitle search, verify multi-source results + a working SRT.

## Keys needed
- SubDL: free API key (instant, no card) — https://subdl.com
- SubSource: free API key — https://subsource.net (dashboard > API)
- OpenSubtitles: none for quick path; free account key for the account-based service (20 dl/day)
