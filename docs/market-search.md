# Whole-market search: investigation and rework (0.6.0)

## The problem

A web search for a role such as "Linux DevOps" finds dozens of vacancies; the
app showed a handful. The investigation, run against the real database on
17 October 2026, found five causes.

| Cause | Evidence |
|---|---|
| **Only individual employers were searched.** All 92 configured sources were single companies (66 Greenhouse, 23 Ashby, ...), mostly US tech firms. Germany, the USA and Ukraine had no market-wide source at all. | The database held 165 German vacancies in total. Germany's federal job agency alone listed 1,351 "DevOps" and 294 "Linux DevOps" vacancies that day. |
| **NAV read about 3% of Norway per refresh.** The collector read 5 feed pages per run; 90 days of NAV's feed is about 169 pages (167,000 updates). Only titles matching the profile *at that moment* were kept, and the position then moved on, so skipped adverts were never revisited. NAV was also skipped whenever another country was selected. | NAV's saved position had not moved since 11 September. |
| **Search matched the whole phrase literally.** "Linux DevOps" only matched adverts containing exactly "linux devops". | 0 results, although 18 stored adverts contained both words. |
| **The search box never asked any site.** It filtered the local database only. | — |
| **Strict, diluted role matching.** Exact title phrases with few spellings; the skill score divided by all 17 profile skills, so a strong advert scored low. | — |

## The new design

```
                      saved searches + target roles (+ related roles)
                                         │
     ┌───────────────────────────────────┼───────────────────────────────────┐
     ▼                                   ▼                                   ▼
NAV full index                 Whole-market job sites                  Employer boards
(market-index.db:              Arbeitsagentur, Arbeitnow, Djinni,      Greenhouse, Lever, Ashby,
 every Norwegian title)        DOU, Remotive, Remote OK, Himalayas,    Workday, career sitemaps
     │                         opt-in LinkedIn public search                 │
     └────────── relevance check per query ── full advert loading ───────────┘
                                         │
                               vacancies.db (one record per site)
                                         │
                 word-by-word search · cross-site duplicate merging · role matching
```

* **Market providers** (`market.py`) share one interface: one search per query
  where the site supports it, otherwise one recent feed filtered locally. Every
  result is checked against the query that found it (`matches_query`), so loose
  site results do not flood Discover. Downloads run in parallel and never touch
  the database; each site is then saved as one transaction, where a single
  conflicting advert skips only itself.
* **NAV index** (`nav_index.py`): each refresh reads the feed to its tail into
  a separate, rebuildable SQLite cache. Searches match all indexed titles
  locally; matches are downloaded in full (4 parallel requests) and multi-word
  searches are confirmed in the advert text. Adverts are recorded as checked
  only after they are safely stored, so a failed run retries them.
* **Live search** (`service.market_search`): **Search job sites** on Discover
  searches every enabled site for the typed query at once.
* **Lazy adverts**: Bundesagentur für Arbeit and LinkedIn list no advert text;
  Djinni lists no employer. The app loads them when a vacancy is opened, and
  during refreshes for role matches within a small per-site budget.
* **Duplicates** across sites are merged for display only (title without gender
  markers, employer without legal suffix, first city). The employer's own
  posting is shown first; two postings on the same site stay separate.
* **Search** matches every word in any order, keeps quoted phrases, treats role
  spellings as the same search, and ranks titles naming the search first.
* **Matching** adds German/Norwegian/Ukrainian role spellings, "close roles"
  (MLOps, NLP, LLM, computer-vision engineers; decision scientists; quants) as
  related roles when the profile targets that field, and caps the skill score at
  five skills.

## Sites that forbid or block automation

| Site | Route in the app |
|---|---|
| LinkedIn | Opt-in public guest search: no login, honest User-Agent, 5 s between requests, at most 24 requests per refresh, one-hour pause on any refusal. Or job-alert emails. |
| FINN | Its terms forbid automated collection (robots.txt cites Norwegian copyright law). Saved-search alert emails via **Job alerts**; links keep their FINN code. |
| Indeed, StepStone, Glassdoor, robota.ua | Anti-bot protection (Cloudflare and similar). The app does not bypass it. Alert emails are recognised by their advert codes. |

## Measured on a copy of the real data (17 October 2026)

| | Before | After one refresh |
|---|---|---|
| German vacancies | 165 | 981 |
| "Data Scientist" in Germany | 16 | 100 |
| "For you" role matches in Germany | — | 379 |
| Ukrainian vacancies | 0 | 329 |
| Germany refresh | — | 50 s |
| Ukraine refresh | — | 38 s |

## Remaining limits

* The USA has no free, key-less national job API like NAV or the
  Bundesagentur. Since 0.7.5, US coverage comes from the US tech employers
  job site (below), Hacker News, remote boards, configured employer boards
  and the opt-in LinkedIn search. Free keyed APIs (Adzuna, Jooble, USAJobs)
  would add more and could be added later.
* NAV excludes FINN-origin adverts.
* Board adverts are not withdrawn explicitly; those not seen by any search for
  30 days leave Discover (saved ones stay).

## 0.7.0: collect everything, match in the database

Version 0.6.0 still discarded every job-site result that did not answer the
search that found it, so a new search or a changed profile could not use it.
Now collection and matching are separate stages:

1. **Collect broadly.** With *Collect everything in my fields* (default on),
   each refresh adds field-wide searches to your roles and saved searches:
   twenty German field terms at Bundesagentur für Arbeit (up to the API's
   10,000 results each, then incrementally by publication date per term),
   all IT categories at Djinni, DOU and Remotive, the newest Arbeitnow pages
   (until adverts already collected), field searches at Himalayas, and every
   active NAV advert. Everything in a supported country is kept and tagged
   with the searches it answers. Each site has a time budget; an unfinished
   site continues on the next refresh. LinkedIn stays search-only.
2. **Store derived data.** Schema version 4 adds `job_matches` (each job's
   match, countries and duplicate group, computed once) and `jobs_fts` (an
   FTS5 index). Triggers keep the index in sync and discard a stored match
   only when a job's content, stage or activity really changes; a refresh
   that merely sees a job again recomputes nothing. A saved profile change
   re-matches everything in the background.
3. **List from the database.** Views filter, count and sort stored results
   in SQL and load 80 records per page. Search combines the FTS index (word
   prefixes, phrases, whole short words) with a title substring check for
   German compounds, plus role aliases and the job-site tags.
4. **Clean up.** After every refresh, vacancies withdrawn or retired by their
   source, job-site adverts no search has seen, and adverts past their
   deadline are removed after 30 days, unless you saved, staged, annotated,
   drafted, prepared, sent, added or imported them.

### Measured on a copy of the real data (18 October 2026)

| | Before (0.6.0 data) | After one collect-everything refresh per country |
|---|---|---|
| Germany | 165 | 52,502 (refresh 9 min; Bundesagentur 51,503) |
| Norway | 266 | 9,537 (refresh 10 min; 9,240 full NAV adverts, 538 left for the next refresh) |
| Ukraine | 0 | 2,920 (refresh 1 min; Djinni 1,894, DOU 712) |
| Active vacancies | 3,869 | 68,221 |
| Data files | 56 MB | 313 MB |

Upgrading the existing database to schema 4 and storing its first matches
took 5.5 s for 4,249 vacancies. On 68,221 vacancies, a Discover page took
0.76 s, Germany 0.6 s, For you 0.66 s and a search about 0.25 s; the
interface opened in 1.6 s. The previous design needed 2 s per list for
4,600 vacancies.

## US tech employers

Norway and Germany publish nearly every vacancy through free government
APIs (NAV, Bundesagentur für Arbeit); the USA does not, and Indeed,
LinkedIn, Glassdoor and ZipRecruiter forbid automated collection. In 0.7.4
the USA therefore had about 3,900 vacancies against 52,800 in Germany.

0.7.5 adds two job sites, both on by default:

* **US tech employers** reads 332 public career boards of US employers that
  are not already in the employer directory: 286 Greenhouse, Lever and Ashby
  boards (OpenAI, Anthropic, Databricks, Stripe, SpaceX, Anduril, Waymo, ...)
  and 46 Workday boards (NVIDIA, Capital One, Visa, Disney, Johnson &
  Johnson, ...). The list lives in `data/us_employer_boards.json`; each board
  was downloaded with the app's own collector on 19 October 2026, and slugs
  that belonged to a different company (for example a veterinary clinic
  called Archer) were removed. Greenhouse, Lever and Ashby boards are read
  whole and retire postings they no longer list. Workday has no whole-board
  feed, so each Workday employer is searched for your first two roles (25
  adverts each). Jobs in any supported country are kept, so a US company's
  Berlin office counts for Germany.
* **Hacker News: Who is hiring?** reads the latest two monthly threads
  through HN's official search API (two requests per thread). The first line
  of each post gives company, role and place; posts naming no supported
  country are skipped, and a fully remote post naming no region counts as
  open everywhere, like the remote boards.

Boards are a job site rather than configured sources, so they do not count
toward the 250-source limit, need no setup, and updates can add boards.
Boards you configured yourself are skipped here. Each board is read at most
once every 20 hours: a full pass downloads about 450 MB (SpaceX and Anduril
publish over 20 MB each, so the download limit for whole boards is now
48 MB). A refresh that runs out of its 10-minute budget continues with the
boards it did not reach. Workday and Hacker News adverts that no refresh has
seen for 30 days leave Discover, like other job-site adverts.

### Measured on a copy of the real data (19 October 2026)

One refresh across Norway, Germany, Ukraine and the USA, 14 minutes:

| | Before | After |
|---|---|---|
| US vacancies | 3,543 | 27,320 |
| US "For you" (fit your experience) | 306 | 1,973 |
| US tech employers | — | 306 of 333 boards read, 23,728 vacancies kept |
| Hacker News | — | 215 posts |
| All countries "For you" | ~1,500 | 3,230 |

## 0.7.6: all of Djinni, and Adzuna for the USA

**Djinni.** Its RSS feed returns the newest 100 jobs for any filter and
ignores paging, so 36 keyword searches reached 1,892 of the 6,172 jobs on the
site. Djinni's job categories split the board: 157 categories including
sub-categories (a parent such as JavaScript does not include React.js). A
category that fills its 100-job feed is split by experience level, and a
level that is still full by region. A live run read 415 feeds in 5.6 minutes
and found 6,136 unique jobs. The full crawl runs at most once every 20 hours;
refreshes in between read the newest-jobs feed and your role searches.

**Adzuna.** The only free whole-market US source; it needs the user's own
key (developer.adzuna.com). The key is entered under Settings & activity →
Job sites, checked with one search, saved in `adzuna-key.json` (not in
sources.json or backups) and never sent back to the page, which shows only
the last characters of the Application ID. Adzuna's terms allow 25 requests a
minute, 250 a day, 1,000 a week and 2,500 a month by default; the app stays
under 90% of each, counts requests in market-state.json, pauses 2.6 seconds
between requests, and uses at most 40 per refresh and 2 per live search.
Searches cover your saved searches and roles in the USA, adverts from the
last 30 days, newest first, 50 per page. Results carry an excerpt of the
advert and link to Adzuna, which the terms ask to credit as the source.

## 0.7.7: IT jobs only, and one job counted once

The country totals in 0.7.6 (USA 27,000, Germany 49,000, Norway 9,900,
Ukraine 3,000) counted every kind of job the sources returned: NAV lists
nurses and teachers, the Bundesagentur's broad searches ("IT", "Ingenieur")
returned civil and mechanical engineers, and US employer boards include
sales and legal roles. Measured by title, only 31% (USA), 35% (Germany), 4%
(Norway) and 57% (Ukraine) were IT jobs.

* **IT jobs only** (setting, on by default) keeps IT vacancies alone.
  Official classifications decide where a source has one: NAV's occupation
  category "IT" or a STYRK-08 code 25xx/35xx/1330 (NAV's feed has no
  category, so each advert's details are read once; non-IT adverts are
  remembered and not read again until NAV changes them), the Bundesagentur's
  four IT occupation fields (now read whole instead of word searches),
  Djinni's and DOU's categories (Marketing, Sales, HR, Legal and similar are
  no longer read) and Adzuna's IT category. Otherwise `it_jobs.py` decides
  from the title in English, German, Norwegian and Ukrainian; a vague title
  needs three IT technologies in its advert, and known traps
  ("Projektentwickler", "utvikle deg", CNC programmers) never count.
* **One job counted once.** The duplicate key is now title, employer and
  country, without the city: copies on other sites, re-posts on one site and
  one role posted for several cities of a country show as one vacancy that
  lists its other postings. A posting you saved or applied to always stays
  visible; a Berlin and a Seattle opening stay separate. Exact duplicates
  (same site and advert ID) were already impossible.
* **DOU** is crawled like Djinni: DOU's own 59 categories (48 IT), each full
  25-job feed split by experience, then by city and remote work. A pass is
  about 1,600 feeds, so it continues over two refreshes.
* **Adzuna** reads your roles, then the newest adverts in its IT category,
  about 72 requests (3,600 adverts) a day.
* **Speed.** Deleting a vacancy checks every table that refers to it; the job
  identity table (275,000 rows on real data) had no index on the job, so
  removing 50,000 non-IT adverts took hours. With the index it takes 37 s.
  Identical sources configured twice now download once.

### Measured on a copy of the real data (20 October 2026), without an Adzuna key

| | Before (all jobs) | Unique IT jobs | IT market for comparison |
|---|---|---|---|
| USA | 27,286 | 11,011 | over 600,000 active tech postings (CompTIA, June 2026) |
| Germany | 49,379 | 20,917 | about 23,000 in the Bundesagentur's IT fields |
| Norway | 9,864 | 502 | 521 adverts in arbeidsplassen.no's IT category (includes FINN) |
| Ukraine | 3,005 | 5,267 | Djinni and DOU IT categories (many jobs are on both) |

Germany and Norway now hold close to their whole public IT market. The USA
stays a small share of a much larger market: the big US job sites forbid
automated collection, so US coverage grows mainly through Adzuna's IT
category once a key is added. Djinni's feed does not name the employer, so a
Ukrainian job posted on both Djinni and DOU can still count twice.

## 0.12.0: Europe

"Europe" is a new region next to Norway, Germany, Ukraine and the USA: the
EU, the EEA, the UK, Switzerland and the Western Balkans. Its view also lists
Norway and Germany, which keep their own markets and views. A vacancy is
placed in Europe when its location names a European country or city
(Amsterdam, London, Kraków, Zürich…), when structured data gives a European
ISO country code (NL, GB, PL…; in free text "IT" or "ES" are ordinary words),
or when a remote job is open to "Europe", "EMEA" or "EU". American namesakes
keep their state: Paris, TX and Poland, OH are in the USA.

Job sites serving Europe:

* **Jobicy** (new, on by default): remote jobs for Europe and the USA through
  its free public API, newest first and for your first four searches. Its
  terms ask for a credit and for applications to go to the job's Jobicy page,
  so every vacancy links there.
* **European tech employers** (new, on by default), below.
* Arbeitnow, Remotive, Remote OK, Himalayas, Hacker News and the opt-in
  LinkedIn public search (location "European Union") now serve Europe too.

The source library adds 67 European employers (53 with a verified automatic
collector) and 22 European job boards (EURES, EuroTechJobs, Landing.jobs,
Just Join IT, No Fluff Jobs, jobs.ch, karriere.at, Platsbanken, Jobindex,
Duunitori and others) for research, alerts and manual import.

## European tech employers

67 public career boards of European tech companies (Greenhouse, Lever and
Ashby), shipped in `data/eu_employer_boards.json` and read like the US pack:
whole boards, each at most once a day, skipping boards you configured
yourself. On 8 December 2026 they listed 4,452 postings, 2,489 of them in
Europe outside Norway and Germany, 984 in Germany and 44 in Norway: Monzo,
N26, Celonis, Wolt, SumUp, Deliveroo, Doctolib, Alan, Qonto, Helsing, n8n,
ICEYE, Enpal, Legora, Lovable, Faculty, Intercom, Flix, Mollie and others.
Boards in the US pack are not repeated.

### Workday back-off

Workday career sites refuse bursts of requests with HTTP 429. When one does,
the remaining Workday boards of that refresh are not asked, and Workday
boards wait 20 hours. The report states this once instead of listing one
failure per board. The app never disguises itself as a browser to get around
a refusal.
