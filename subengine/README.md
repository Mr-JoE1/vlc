# VLC Multi-Source Subtitle Engine (`subengine/`)

A headless, player-agnostic subtitle engine that searches **multiple subtitle
sources in parallel**, dedupes, ranks, and downloads a working subtitle file.
The architecture is ported from **a4kSubtitles**
([a4k-openproject/a4kSubtitles](https://github.com/a4k-openproject/a4kSubtitles),
**358★** — the most-starred multi-source subtitle search addon for Kodi).

Stock VLC queries a single source (OpenSubtitles). This engine adds the full
multi-source pipeline so one "find subtitles" action queries every enabled
provider at once and returns the best-matching result.

## Why model it on a4kSubtitles (358★)

Studying the most-starred implementation (instead of reinventing) gave:

- **Provider plugin contract** — every source implements the same small set of
  functions (`build_search_requests` / `parse_search_response` /
  `build_download_request`). Adding a source = one new module, **zero** changes
  to the orchestrator.
- **IMDB-ID-first metadata** — resolve the title to a `tt…` id once, then every
  provider is queried by that stable id (far more accurate than text search).
- **Parallel threaded search** — all enabled providers run concurrently; a
  5xx/429 marks that provider failed (and is logged) without aborting the rest.
- **Dedup + multi-key ranker** — results are deduped by URL, then ranked by
  preferred language → sync/quality → release format (bluray>web>dvd) → votes.
- **Robust download** — handles raw `.srt`/`.vtt` **and** ZIP/gzip/7z archives
  (SubSource returns ZIPs), with UTF-8-first decoding.

## Pipeline

```
title + year  ──►  IMDB resolver (tt… id)
                     │
        ┌────────────┼────────────┐
        ▼            ▼            ▼
   OpenSubtitles   SubDL      SubSource     (parallel threads)
   (no key)      (free key)  (free key)
        └────────────┼────────────┘
                     ▼
              dedup by URL
                     ▼
              multi-key ranker
                     ▼
              download best  ──►  validate .srt
```

## Providers

| Provider                | Key needed      | Adult coverage            | Endpoints |
|-------------------------|-----------------|---------------------------|-----------|
| OpenSubtitles (quick)   | none            | general (partial adult)   | `opensubtitles-v3.strem.io` |
| SubDL                   | free API key    | **Subscene archive**      | `api.subdl.com/api/v2`, `dl.subdl.com` |
| SubSource               | free API key    | **full Subscene DB**      | `api.subsource.net/api/v1` |

The no-key OpenSubtitles quick path is fully validated. SubDL and SubSource
(the strongest for adult content — they host the Subscene archive) are built and
activate automatically when free keys are provided.

## Usage

```bash
# resolve a title to its IMDB id
python3 engine.py resolve "Caligula" 1979

# search all enabled providers, rank, print top results (JSON)
python3 engine.py search "Caligula" 1979 es

# download + validate the best result for a known URL
python3 engine.py download "<url>" /path/out.srt
```

### Account sign-in / enabling vendors

The engine supports **account sign-in** for keyed vendors — an API key, or
username/password for login-based services. Keys are read from a `keys.json`
file **or** environment variables (env vars override the file). Adding a new
vendor = one provider module; the orchestrator never changes.

`keys.json` (auto-loaded from `./keys.json`, `subengine/keys.json`,
`~/.config/vlc-subengine/keys.json`, or `$SUBENGINE_KEYS`):

```json
{
  "subdl":      { "api_key": "***" },
  "subsource":  { "api_key": "***" },
  "somevendor": { "username": "...", "password": "***" }
}
```

Or via environment variables: `SUBDL_APIKEY`, `SUBSOURCE_APIKEY`,
`OPENSUBTITLES_APIKEY`.

Check which vendors are signed in:

```bash
python3 engine.py keys
```

**Where to get the free keys**
- **SubDL** (Subscene archive — strong adult): create a free account at
  subdl.com, open your panel → **API** section (`subdl.com/panel/api`), copy the
  key. Free: 2,000 searches + 50 downloads/day.
- **SubSource** (full Subscene DB — strong adult): create a free account at
  subsource.net, open your dashboard → **API** tab → *Create an API key*.
  Free: 60/min, 7,200/day.

## Status

- [x] Headless engine (Python stdlib only — no third-party deps)
- [x] IMDB resolver (title+year → `tt…` id)
- [x] No-key OpenSubtitles quick path — **validated end-to-end on an adult title**
      (Caligula, 1979 / `tt0080491`: 44 subs found, Spanish result downloaded at
      77,577 bytes and validated as a genuine multi-cue SRT)
- [x] SubDL + SubSource provider modules (key-gated, Subscene adult archive)
- [ ] VLC subtitle-dialog integration (wire the engine into the fork's player)
- [ ] On-box end-to-end (EroFlix movie → search → load working SRT)

See `DESIGN.md` for the full design and the concrete provider API calls captured
from the a4kSubtitles source.
