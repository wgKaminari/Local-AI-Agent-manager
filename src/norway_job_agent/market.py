"""Market-wide job-board searches: every employer, not one company at a time.

Employer boards (Greenhouse, Workday, ...) only ever show the companies a user
has configured. These providers search a whole market for each role query:

* arbeitsagentur - Germany's federal employment agency (official public API)
* arbeitnow       - German tech job board (free public API)
* djinni, dou     - Ukrainian IT job boards (public RSS feeds)
* remotive, remoteok, himalayas - remote-job boards (free public APIs)
* hackernews      - Hacker News "Who is hiring?" threads, see hackernews.py
* us_employers    - a few hundred US company boards, see employer_pack.py
* adzuna          - Adzuna's US job search with the user's free key, see adzuna.py
* linkedin        - LinkedIn's public guest job search; opt-in, see linkedin_public.py

Downloads never touch the database, so providers may run concurrently. Every
result is checked against the query that found it: boards return loosely
related adverts, and only relevant ones are kept.
"""

from __future__ import annotations

import base64
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode

from .countries import COUNTRIES
from .profile import _role_terms, _role_text, contains_phrase
from .sources import (
    MAX_ATS_RESPONSE_BYTES, SourceError, _fetch, _job, _link, _plain, _set_location_countries,
)

REQUEST_PAUSE = 0.3
# Words that do not identify a role. German adverts add gender markers.
_STOPWORDS = frozenset({
    "and", "or", "the", "of", "in", "for", "with", "a", "an", "to", "at", "on", "og", "i", "und", "der",
    "die", "das", "für", "mit", "m", "w", "d", "f", "x", "div", "all", "genders", "senior", "junior", "lead",
})
REMOTE = ("NO", "US", "DE", "UA", "EU")
# Title words that say little about a role on their own. For a multi-word
# search, a title needs one of the more specific words ("DevOps" in "Linux
# DevOps") before an advert without text counts as a candidate.
GENERIC_WORDS = frozenset({
    "engineer", "ingeniør", "ingenieur", "developer", "utvikler", "entwickler", "manager", "leder", "specialist",
    "spesialist", "spezialist", "consultant", "konsulent", "berater", "analyst", "analytiker", "senior", "junior",
    "data", "it", "software", "system", "systems", "technician", "tekniker", "assistant", "assistent", "research",
    "researcher", "scientist", "forsker", "officer", "advisor", "rådgiver", "architect", "arkitekt", "administrator",
    "lead", "head", "intern", "trainee", "medarbeider", "fagarbeider", "engineering", "mitarbeiter", "remote",
})


def specific_tokens(query: str) -> list[str]:
    """The query words that identify a role on their own (none for "Data Engineer")."""
    return [token for token in query_tokens(query) if token not in GENERIC_WORDS]


@dataclass(frozen=True)
class Provider:
    name: str
    countries: tuple[str, ...]
    homepage: str
    opt_in: bool = False
    # Providers that answer one keyword search per request. The others publish
    # one recent feed, which is downloaded once and filtered for every query.
    per_query: bool = True
    max_queries: int = 12
    note: str = ""


PROVIDERS: dict[str, Provider] = {
    "arbeitsagentur": Provider("Bundesagentur für Arbeit", ("DE",), "https://www.arbeitsagentur.de/jobsuche/",
                               max_queries=16, note="Germany's federal job agency: most German vacancies, official free API."),
    "arbeitnow": Provider("Arbeitnow", ("DE", "EU"), "https://www.arbeitnow.com/", per_query=False,
                          note="German and European tech and English-speaking jobs; free public API."),
    "jobicy": Provider("Jobicy", ("EU", "US", "NO", "DE"), "https://jobicy.com/", per_query=False,
                       note="Remote jobs for Europe and the USA, by region; free public API. Jobs link to Jobicy."),
    "eu_employers": Provider("European tech employers", ("EU", "NO", "DE"),
                             "https://github.com/wgKaminari/Local-AI-Agent-manager/blob/main/docs/market-search.md#european-tech-employers",
                             per_query=False, note="Verified career boards of European tech companies (Greenhouse, Lever, "
                                                   "Ashby), each read at most once a day."),
    "djinni": Provider("Djinni", ("UA",), "https://djinni.co/jobs/", note="Ukrainian IT jobs; public RSS feed."),
    "dou": Provider("DOU", ("UA",), "https://jobs.dou.ua/", note="Ukrainian IT jobs; public RSS feed."),
    "remotive": Provider("Remotive", REMOTE, "https://remotive.com/", note="Remote jobs; country follows each job's stated eligibility."),
    "remoteok": Provider("Remote OK", REMOTE, "https://remoteok.com/", per_query=False,
                         note="Remote jobs; country follows each job's stated eligibility."),
    "himalayas": Provider("Himalayas", REMOTE, "https://himalayas.app/jobs", max_queries=8,
                          note="Remote jobs; country follows each job's stated eligibility."),
    "hackernews": Provider("Hacker News: Who is hiring?", REMOTE, "https://news.ycombinator.com/submitted?id=whoishiring",
                           per_query=False, note="Monthly hiring threads of mostly US and remote tech startups; "
                                                 "read through Hacker News' official search API."),
    "us_employers": Provider("US tech employers", ("US",), "https://github.com/wgKaminari/Local-AI-Agent-manager/blob/main/docs/market-search.md#us-tech-employers",
                             per_query=False, note="A few hundred verified US company career boards (Greenhouse, Lever, "
                                                   "Ashby, Workday), each read at most once a day."),
    "adzuna": Provider("Adzuna", ("US",), "https://www.adzuna.com/", per_query=False, max_queries=20,
                       note="Adverts from across US job sites: your roles, then the newest IT jobs. Needs your free "
                            "key from developer.adzuna.com (paste it below); about 72 requests a day, so the key's "
                            "free monthly allowance lasts the whole month."),
    "linkedin": Provider("LinkedIn public search", ("NO", "US", "DE", "UA", "EU"), "https://www.linkedin.com/jobs/",
                         opt_in=True, max_queries=6,
                         note="No login. Slow and polite, but LinkedIn's terms forbid automated access; off until you enable it."),
}
DEFAULT_ENABLED = {name: not provider.opt_in for name, provider in PROVIDERS.items()}
# Refreshes keep IT jobs only unless switched off in Settings.
DEFAULT_IT_ONLY = True
# Too large for a live "Search job sites" query; refreshes read it.
REFRESH_ONLY = frozenset({"us_employers", "eu_employers"})
# Lists from these providers carry no advert text; descriptions are loaded
# when a vacancy is opened, and during collection for role matches.
LAZY_DETAILS = frozenset({"arbeitsagentur", "linkedin", "djinni"})
DJINNI_COMPANY = "Company on Djinni"


def needs_details(job: dict) -> bool:
    """Lists from some boards omit the advert text (or, on Djinni, the employer)."""
    source = job.get("source")
    if source == "djinni":
        return job.get("company") == DJINNI_COMPANY
    return source in LAZY_DETAILS and not str(job.get("description") or "").strip()
MAX_SEARCHES = 30
# "Collect everything in my fields": broad searches each refresh adds to your
# roles and saved searches. Everything they return is kept (in a supported
# country); matching then happens in the database. LinkedIn is never browsed
# broadly: it refuses more than a few dozen requests.
BROAD_QUERIES = {
    "arbeitsagentur": ["Informatik", "IT", "Software", "Entwickler", "Developer", "Data", "Daten", "Analyst",
                       "Ingenieur", "Engineer", "Mathematik", "Statistik", "Wissenschaftler", "Forschung",
                       "Machine Learning", "Künstliche Intelligenz", "Cloud", "DevOps", "Consultant", "Werkstudent"],
    "remotive": ["category:" + slug for slug in (
        "software-dev", "data", "devops", "qa", "product", "project-management", "design", "customer-support",
        "marketing", "sales-business", "finance-legal", "hr", "writing", "all-others")],
    "himalayas": ["software engineer", "data", "machine learning", "devops", "product manager", "designer",
                  "analyst", "python", "frontend", "backend", "mobile", "security", "marketing", "sales",
                  "customer support", "project manager"],
}
# The Bundesagentur's own IT occupation fields (berufsfeld): about 23,000
# vacancies in October 2026, against 816,000 in all fields.
BA_IT_FIELDS = ("Informatik", "Softwareentwicklung und Programmierung", "IT-Netzwerktechnik, -Administration, -Organisation",
                "IT-Systemanalyse, -Anwendungsberatung und -Vertrieb")
# With "IT jobs only", field-wide browsing covers IT fields only.
IT_BROAD_QUERIES = {
    "arbeitsagentur": ["berufsfeld:" + name for name in BA_IT_FIELDS],
    "remotive": ["category:" + slug for slug in ("software-dev", "data", "devops", "qa", "product", "design")],
    "himalayas": ["software engineer", "data", "machine learning", "devops", "python", "frontend", "backend", "mobile",
                  "security", "cloud", "qa", "product manager", "designer", "analyst"],
}
# Seconds one provider may spend per refresh; the next refresh continues.
REFRESH_SECONDS = 600
LIVE_SECONDS = 90


def validate_market_settings(value) -> dict:
    """Normalize the market section of sources.json."""
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - {"enabled", "searches", "include_related_roles", "linkedin_terms_accepted",
                                                    "collect_everything", "it_only"}:
        raise ValueError("Market search settings must contain enabled providers, saved searches and options.")
    enabled = value.get("enabled", {})
    if not isinstance(enabled, dict) or any(name not in PROVIDERS or not isinstance(flag, bool) for name, flag in enabled.items()):
        raise ValueError("Choose job sites from the supported list, each switched on or off.")
    searches = value.get("searches", [])
    if not isinstance(searches, list) or len(searches) > MAX_SEARCHES or any(
            not isinstance(item, str) or not item.strip() or len(item) > 120 for item in searches):
        raise ValueError(f"Saved searches must be at most {MAX_SEARCHES} phrases of up to 120 characters.")
    related = value.get("include_related_roles", True)
    accepted = value.get("linkedin_terms_accepted", False)
    everything = value.get("collect_everything", True)
    it_only = value.get("it_only", DEFAULT_IT_ONLY)
    if not all(isinstance(flag, bool) for flag in (related, accepted, everything, it_only)):
        raise ValueError("Market search options must be true or false.")
    result = {"enabled": {**DEFAULT_ENABLED, **enabled},
              "searches": list(dict.fromkeys(" ".join(item.split()) for item in searches)),
              "include_related_roles": related, "linkedin_terms_accepted": accepted, "collect_everything": everything,
              "it_only": it_only}
    if result["enabled"]["linkedin"] and not accepted:
        raise ValueError("Confirm LinkedIn's terms notice before enabling LinkedIn public search.")
    return result


def query_tokens(query: str) -> list[str]:
    words = re.findall(r"[\w+#./-]+", _role_text(query))
    return [word.strip("./-") for word in words if word.strip("./-") and word.strip("./-") not in _STOPWORDS]


def matches_query(job: dict, query: str) -> bool:
    """Whether an advert plausibly answers this query.

    A title that names the role (or an equivalent spelling) always counts.
    Otherwise every query word must appear, with at least one in the title:
    "Linux DevOps" keeps "DevOps Engineer" whose advert asks for Linux. A
    provider without advert text in its list gets the benefit of the doubt for
    words that are not in the title, because it searched the full advert.
    """
    title = _role_text(str(job.get("title", "")))
    if any(contains_phrase(title, term) for term in _role_terms(query)):
        return True
    tokens = query_tokens(query)
    if not tokens:
        return False
    in_title = [token for token in tokens if contains_phrase(title, token)]
    if not in_title:
        return False
    description = str(job.get("description") or "")
    if not description:
        return job.get("source") in LAZY_DETAILS
    body = title + "\n" + _role_text(description)
    return all(contains_phrase(body, token) for token in tokens)


def search_queries(profile: dict, market: dict, country: str = "") -> list[str]:
    """Saved searches first, then target and related roles; no duplicate spellings."""
    preferences = profile.get("country_preferences", {}).get(country, {}) if country else {}
    roles = list(preferences.get("target_roles") or profile.get("target_roles", []))
    if market.get("include_related_roles", True):
        roles += list(preferences.get("related_roles") or profile.get("related_roles", []))
    selected, covered = [], set()
    for query in [*market.get("searches", []), *roles]:
        normalized = _role_text(query)
        if not normalized or normalized in covered:
            continue
        selected.append(" ".join(query.split()))
        # One spelling of a role finds the others; skip its aliases.
        covered.update(_role_terms(query))
    return selected


def _iso(value) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError, IndexError):
        return value.strip()


def _json(url: str, **kwargs):
    _, _, body, _ = _fetch(url, max_response_bytes=MAX_ATS_RESPONSE_BYTES, **kwargs)
    try:
        return json.loads(body)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise SourceError("The job site returned invalid data; its API may have changed.") from exc


def _rss(url: str) -> list[dict]:
    _, _, body, _ = _fetch(url, respect_robots=True, max_response_bytes=MAX_ATS_RESPONSE_BYTES)
    if b"<!DOCTYPE" in body[:2000].upper() or b"<!ENTITY" in body.upper():
        raise SourceError("The job feed is not a plain RSS document.")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise SourceError("The job feed is invalid; the site may have changed.") from exc
    return [{child.tag: child.text or "" for child in item} for item in root.iter("item")]


# Remote boards state who may apply. Only explicit regions are interpreted.
_REGIONS = (
    (re.compile(r"\b(?:worldwide|anywhere|global|world)\b", re.I), REMOTE),
    (re.compile(r"\b(?:europe|emea|eu|eea|european union)\b", re.I), ("NO", "DE", "UA", "EU")),
    (re.compile(r"\b(?:americas|north america)\b", re.I), ("US",)),
)


def _remote_countries(restriction: str) -> list[str]:
    from .countries import job_countries
    codes = list(job_countries({"location": restriction}))
    for pattern, regions in _REGIONS:
        if pattern.search(restriction):
            codes.extend(regions)
    return list(dict.fromkeys(codes))


def _remote_job(job: dict, restriction: str) -> dict:
    restriction = " ".join(str(restriction or "").split())
    job["location"] = "Remote" + (f" ({restriction})" if restriction else "")
    codes = _remote_countries(restriction or "Worldwide")
    job["countries"] = codes
    job["raw_json"] = {"remote_eligibility": restriction or "Not stated", "resolved_location_countries": codes}
    return job


# --- Providers -----------------------------------------------------------------

_BA_BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
# The public client key documented at https://jobsuche.api.bund.dev/.
_BA_HEADERS = {"X-API-Key": "jobboerse-jobsuche"}


def _ba_job(item: dict) -> dict | None:
    reference = item.get("referenznummer") or item.get("refnr")
    title = _plain(item.get("stellenangebotsTitel") or item.get("titel") or item.get("hauptberuf"))
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9-]{4,80}", reference) or not title:
        return None
    places = item.get("stellenlokationen") or ([item["arbeitsort"]] if isinstance(item.get("arbeitsort"), dict) else [])
    rows = []
    for place in places if isinstance(places, list) else []:
        address = place.get("adresse", place) if isinstance(place, dict) else {}
        if isinstance(address, dict):
            town = _plain(address.get("ort"))
            region = _plain(address.get("region", "")).replace("_", " ").title()
            city = ", ".join(dict.fromkeys(filter(None, (town, region if region.casefold() not in town.casefold() else ""))))
            land = _plain(address.get("land"))
            rows.append((city, "Germany" if land.upper() in {"DEUTSCHLAND", ""} else land.title()))
    link = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{quote(reference)}"
    job = _job(title=title, company=_plain(item.get("firma") or item.get("arbeitgeber")) or "Employer not named",
               location="; ".join(dict.fromkeys(city for city, _ in rows if city)) or "Germany",
               source="arbeitsagentur", source_id=reference, source_url=link, apply_url=link,
               employment_type="Full-time" if item.get("arbeitszeitVollzeit") else "",
               published_at=(item.get("veroeffentlichungszeitraum") or {}).get("von") or item.get("aktuelleVeroeffentlichungsdatum"))
    _set_location_countries(job, rows or [("Germany", "Germany")])
    if _plain(item.get("hauptberuf")):
        job["raw_json"]["occupation"] = _plain(item.get("hauptberuf"))
    return job


def _arbeitsagentur(query: str, country: str, limit: int, *, since_days: int = 60, deadline: float = 0.0,
                    **_) -> list[dict]:
    """One search; at most 100 pages of 100, the API's own ceiling.

    "berufsfeld:<field>" reads one of the agency's occupation fields instead
    of searching words; its adverts carry that official classification.
    """
    jobs = []
    field_name = query[len("berufsfeld:"):] if query.startswith("berufsfeld:") else ""
    search = {"berufsfeld": field_name} if field_name else {"was": query}
    for page in range(1, 101):
        if deadline and time.monotonic() > deadline:
            raise _Budget(jobs)
        data = _json(f"{_BA_BASE}/pc/v6/jobs?" + urlencode({
            **search, "angebotsart": 1, "veroeffentlichtseit": since_days, "size": 100, "page": page,
        }), headers=_BA_HEADERS)
        items = data.get("ergebnisliste") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict) and "maxErgebnisse" in data:
            items = []
        if not isinstance(items, list):
            raise SourceError("Bundesagentur für Arbeit returned an unexpected search response.")
        found = [job for item in items if isinstance(item, dict) and (job := _ba_job(item))]
        for job in found if field_name else ():
            job["raw_json"].update(it_category=field_name in BA_IT_FIELDS, occupation_field=field_name)
        jobs.extend(found)
        total = data.get("maxErgebnisse") or 0
        if len(jobs) >= limit or len(items) < 100 or page * 100 >= int(total or 0):
            break
        time.sleep(0.1)
    return jobs[:limit]


class _Budget(Exception):
    """A provider's time budget ran out; carries the jobs read so far."""

    def __init__(self, jobs):
        super().__init__("time budget")
        self.jobs = jobs


def _arbeitsagentur_details(job: dict) -> dict:
    reference = job["source_id"]
    encoded = base64.b64encode(reference.encode("utf-8")).decode("ascii")
    data = _json(f"{_BA_BASE}/pc/v4/jobdetails/{encoded}", headers=_BA_HEADERS)
    if not isinstance(data, dict):
        raise SourceError("Bundesagentur für Arbeit returned no vacancy details.")
    description = _plain(data.get("stellenangebotsBeschreibung") or data.get("stellenbeschreibung"))
    external = _link(data.get("externeUrl") or data.get("allianzpartnerUrl"), job["source_url"])
    return {"description": description, "external_apply_url": external,
            "company": _plain(data.get("arbeitgeber") or data.get("firma"))}


def _arbeitnow(queries: list[str], country: str, limit: int, *, newest: int = 0, max_pages: int = 3, **_) -> list[dict]:
    """The newest pages, stopping at a page older than the last refresh's newest job."""
    jobs = []
    for page in range(1, max_pages + 1):
        data = _json(f"https://www.arbeitnow.com/api/job-board-api?page={page}", respect_robots=True)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SourceError("Arbeitnow returned an unexpected response.")
        for item in items:
            if not isinstance(item, dict) or not item.get("slug") or not _plain(item.get("title")):
                continue
            link = _link(item.get("url"), "https://www.arbeitnow.com/") or f"https://www.arbeitnow.com/jobs/{quote(str(item['slug']))}"
            created = item.get("created_at")
            job = _job(title=_plain(item.get("title")), company=_plain(item.get("company_name")),
                       location=_plain(item.get("location")), description=_plain(item.get("description")),
                       source="arbeitnow", source_id=str(item["slug"]), source_url=link, apply_url=link,
                       employment_type=", ".join(x for x in item.get("job_types") or [] if isinstance(x, str)),
                       published_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created)) if isinstance(created, int) else "")
            if item.get("remote"):
                job["location"] = "; ".join(filter(None, ["Remote", job["location"]]))
            _set_location_countries(job, [(job["location"], None)])
            job["_created"] = created if isinstance(created, int) else 0
            jobs.append(job)
        if len(items) < 100 or (newest and all(not isinstance(item, dict) or (item.get("created_at") or 0) <= newest
                                               for item in items)):
            break
        time.sleep(REQUEST_PAUSE)
    return jobs


def _site_level(site: str, value) -> dict | None:
    """The experience a level-filtered feed guarantees for every job in it.

    Djinni's levels are exact (its "2y" feed lists jobs asking for 24 months);
    DOU's are ranges, whose lower end is the minimum asked.
    """
    if not value:
        return None
    if site == "Djinni":
        years = 0.0 if value == "no_exp" else float(value[:-1]) if re.fullmatch(r"\d{1,2}y", value) else None
        label = "no experience" if years == 0 else f"{years:g} years of experience"
    else:
        found = re.fullmatch(r"(\d+)(?:-(\d+)|plus)", value)
        years = float(found.group(1)) if found else None
        label = (f"{found.group(1)}-{found.group(2)} years of experience" if found and found.group(2)
                 else f"{years:g}+ years of experience") if found else ""
    if years is None:
        return None
    return {"experience_years": years, "source": site, "experience_label": label}


def _djinni_jobs(params: dict) -> list[dict]:
    jobs = []
    for item in _rss("https://djinni.co/jobs/rss/" + ("?" + urlencode(params) if params else "")):
        link = _link(item.get("link"), "https://djinni.co/")
        title = _plain(item.get("title"))
        match = re.search(r"/jobs/(\d+)", link)
        if not link or not title or not match:
            continue
        # The feed omits the employer; opening the vacancy loads it.
        job = _job(title=title, company=DJINNI_COMPANY, location="Ukraine / remote",
                   description=_plain(item.get("description")), source="djinni", source_id=match.group(1),
                   source_url=link, apply_url=link, published_at=_iso(item.get("pubDate")))
        job["countries"] = ["UA"]
        jobs.append(job)
    return jobs


def _djinni(query: str, country: str, limit: int, **_) -> list[dict]:
    return _djinni_jobs({"all_keywords": query})[:limit]


# Djinni's feed returns the newest 100 jobs for any filter and ignores
# paging, so keyword searches reached 1,892 of its 6,172 jobs. Its job
# categories (157 with sub-categories, which parents do not include) split
# the board; a full category is split further by experience, then region.
DJINNI_FEED_SIZE = 100
DJINNI_CRAWL_HOURS = 20
_DJINNI_LEVELS = ("no_exp", "1y", "2y", "3y", "4y", "5y", "6y", "7y", "8y", "9y", "10y")
_DJINNI_REGIONS = ("UKR", "worldwide", "eu", "other")


# Djinni's top categories outside IT roles, and those where the title decides.
_DJINNI_NOT_IT = frozenset({"Marketing", "Sales", "Lead Generation", "SEO", "HR", "Recruiter", "Interviewer", "Finances"})
_DJINNI_MIXED = frozenset({"Design", "Artist", "Support", "Other", "Hardware", "Engineering / CAD Design", "DefTech",
                           "Head Chief", "Lead", "Technical Writing"})


def _djinni_it_category(top: str):
    return False if top in _DJINNI_NOT_IT else None if top in _DJINNI_MIXED else True


def _djinni_categories() -> list[tuple[str, str]]:
    """(category, its top-level category), sub-categories included."""
    _, _, body, _ = _fetch("https://djinni.co/jobs/", respect_robots=True, max_response_bytes=MAX_ATS_RESPONSE_BYTES)
    found = re.search(rb'<script type="application/json" class="tms-data">(.*?)</script>', body, re.S)
    try:
        groups = json.loads(found.group(1))["groups"] if found else None
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceError("Djinni changed its category list; its keyword searches still ran.") from exc
    if not isinstance(groups, list):
        raise SourceError("Djinni changed its category list; its keyword searches still ran.")

    def walk(items, top=None):
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"].strip():
                yield item["key"], top or item["key"]
                yield from walk(item.get("children"), top or item["key"])
    found = {}
    for group in groups if isinstance(groups, list) else []:
        for key, top in walk(group.get("items") if isinstance(group, dict) else None):
            found.setdefault(key, top)
    return list(found.items())


def _djinni_everything(run: "ProviderRun", tags: list[str], state: dict, seen: set, deadline: float, progress=None,
                       it_only: bool = False) -> None:
    """Read all of Djinni once a day; other refreshes read its newest jobs."""
    from datetime import datetime, timezone
    last = state.get("djinni_full_read")
    try:
        due = not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() > DJINNI_CRAWL_HOURS * 3600
    except (TypeError, ValueError):
        due = True
    if not due:
        _keep(run, _djinni_jobs({}), tags, "UA", seen)
        return
    categories = [(key, top) for key, top in _djinni_categories() if not (it_only and top in _DJINNI_NOT_IT)]
    tops = dict(categories)
    slices = [{"primary_keyword": key} for key, _ in categories]
    complete = True
    for index, params in enumerate(slices):
        if time.monotonic() > deadline:
            complete = False
            break
        found = _djinni_jobs(params)
        category = _djinni_it_category(tops[params["primary_keyword"]])
        level = _site_level("Djinni", params.get("exp_level"))
        for job in found:
            job["raw_json"] = {"board_category": params["primary_keyword"],
                               **({"it_category": category} if category is not None else {}),
                               **({"site_requirements": level} if level else {})}
        _keep(run, found, tags, "UA", seen)
        if len(found) >= DJINNI_FEED_SIZE:
            # A full feed hides older jobs: narrow it.
            if "exp_level" not in params:
                slices.extend({**params, "exp_level": level} for level in _DJINNI_LEVELS)
            elif "region" not in params:
                slices.extend({**params, "region": region} for region in _DJINNI_REGIONS)
        if progress is not None and index % 50 == 49:
            progress(f"Djinni: {index + 1} of {len(slices)} category feeds, {len(run.jobs):,} vacancies…")
        time.sleep(REQUEST_PAUSE)
    if complete:
        state["djinni_full_read"] = datetime.now(timezone.utc).isoformat()
        run.summary_note = f"Read all {len(categories)} Djinni categories in {len(slices)} feeds."
    else:
        run.has_more = True
        run.stopped = "Time budget reached; the next refresh reads all of Djinni again."


def _dou(query: str, country: str, limit: int, **_) -> list[dict]:
    return _dou_jobs({"category": query[9:]} if query.startswith("category:") else {"search": query})[:limit]


def _dou_jobs(params: dict) -> list[dict]:
    jobs = []
    for item in _rss("https://jobs.dou.ua/vacancies/feeds/" + ("?" + urlencode(params) if params else "")):
        link = _link(item.get("link"), "https://jobs.dou.ua/").split("?", 1)[0]
        match = re.search(r"/companies/([^/]+)/vacancies/(\d+)", link)
        raw_title = _plain(item.get("title"))
        if not match or not raw_title:
            continue
        # Titles read "Role в Company, salary, city or віддалено (remote)".
        title, _, rest = raw_title.rpartition(" в ")
        if not title:
            title, rest = raw_title, ""
        company, _, extra = rest.partition(",")
        company = company.strip() or match.group(1).replace("-", " ").title()
        # Salary parts hold digits or start with від/до ("from"/"up to").
        places = [part.strip() for part in extra.split(",")
                  if part.strip() and not re.search(r"\d|\$|€", part) and not re.match(r"(?:від|до)\s", part.strip())]
        location = "; ".join("Remote" if place.casefold() in {"віддалено", "remote"} else place for place in places)
        job = _job(title=title.strip(), company=company, location=", ".join(filter(None, [location, "Ukraine"])),
                   description=_plain(item.get("description")), source="dou", source_id=match.group(2),
                   source_url=link, apply_url=link, published_at=_iso(item.get("pubDate")))
        job["countries"] = ["UA"]
        jobs.append(job)
    return jobs


# DOU's feed returns the newest 25 jobs for any filter and ignores paging, so
# its 35 category feeds reached 718 of about 5,500 jobs. A crawl reads every
# category from DOU's own list, splitting a full feed by experience, then by
# city and remote work: about 1,300 feeds, more than one refresh can read, so
# the queue carries over to the next refresh. A new pass starts once a day.
DOU_FEED_SIZE = 25
DOU_CRAWL_HOURS = 20
_DOU_LEVELS = ("0-1", "1-3", "3-5", "5plus")
_DOU_NOT_IT = frozenset({"Account Manager", "Assistant", "Copywriter", "Finance", "HR", "Legal", "Marketing",
                         "Office Manager", "Procurement", "Sales", "SEO"})
_DOU_MIXED = frozenset({"Design", "Support", "Other", "Technical Writer", "Hardware", "Animator", "Artist", "C-level",
                        "Військова справа"})


def _dou_it_category(name: str):
    return False if name in _DOU_NOT_IT else None if name in _DOU_MIXED else True


def _dou_filters() -> tuple[list[str], list[str]]:
    """DOU's own category and city lists, read from its vacancies page."""
    import html as html_text
    from urllib.parse import unquote
    _, _, body, _ = _fetch("https://jobs.dou.ua/vacancies/", respect_robots=True, max_response_bytes=MAX_ATS_RESPONSE_BYTES)
    page = html_text.unescape(body.decode("utf-8", "replace"))
    select = re.search(r'<select[^>]*name="category"[^>]*>(.*?)</select>', page, re.S)
    categories = [value for value in re.findall(r'<option value="([^"]+)"', select.group(1))] if select else []
    if not categories:
        raise SourceError("DOU changed its category list; its keyword searches still ran.")
    cities = list(dict.fromkeys(unquote(city).replace("+", " ") for city in re.findall(r'href="[^"]*/vacancies/\?city=([^"&]+)"', page)))
    return categories, cities


def _dou_everything(run: "ProviderRun", tags: list[str], state: dict, seen: set, deadline: float, progress=None,
                    it_only: bool = False) -> None:
    """Read all of DOU across refreshes; between passes read its newest jobs."""
    from datetime import datetime, timezone
    crawl = state.get("dou_crawl") if isinstance(state.get("dou_crawl"), dict) else {}
    last = state.get("dou_full_read")
    try:
        due = not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() > DOU_CRAWL_HOURS * 3600
    except (TypeError, ValueError):
        due = True
    if not crawl.get("queue") and not due:
        _keep(run, _dou_jobs({}), tags, "UA", seen)
        return
    if not crawl.get("queue"):
        categories, cities = _dou_filters()
        crawl = {"queue": [{"category": name} for name in categories if not (it_only and name in _DOU_NOT_IT)],
                 "cities": cities, "feeds": 0}
    queue, cities = crawl["queue"], crawl.get("cities") or []
    read = 0
    while queue:
        if time.monotonic() > deadline:
            break
        params = queue.pop(0)
        found = _dou_jobs(params)
        read += 1
        category = _dou_it_category(params.get("category", ""))
        level = _site_level("DOU", params.get("exp"))
        for job in found:
            job["raw_json"] = {"board_category": params.get("category", ""),
                               **({"it_category": category} if category is not None else {}),
                               **({"site_requirements": level} if level else {})}
        _keep(run, found, tags, "UA", seen)
        if len(found) >= DOU_FEED_SIZE:
            if "exp" not in params:
                queue.extend({**params, "exp": level} for level in _DOU_LEVELS)
            elif "city" not in params and "remote" not in params:
                queue.extend([*({**params, "city": city} for city in cities), {**params, "remote": ""}])
        if progress is not None and read % 100 == 0:
            progress(f"DOU: {read} category feeds this refresh, {len(queue)} to go, {len(run.jobs):,} vacancies…")
        time.sleep(REQUEST_PAUSE)
    crawl["feeds"] = int(crawl.get("feeds", 0)) + read
    if queue:
        state["dou_crawl"] = crawl
        run.has_more = True
        run.stopped = f"Read {read} DOU category feeds; the next refresh continues with {len(queue)} more."
    else:
        state.pop("dou_crawl", None)
        state["dou_full_read"] = datetime.now(timezone.utc).isoformat()
        run.summary_note = f"Finished reading all DOU categories ({crawl['feeds']} feeds)."


def _remotive(query: str, country: str, limit: int, **_) -> list[dict]:
    params = {"category": query[9:]} if query.startswith("category:") else {"search": query}
    data = _json("https://remotive.com/api/remote-jobs?" + urlencode(params), respect_robots=True)
    items = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise SourceError("Remotive returned an unexpected response.")
    jobs = []
    for item in items[:limit]:
        if not isinstance(item, dict) or not item.get("id") or not _plain(item.get("title")):
            continue
        link = _link(item.get("url"), "https://remotive.com/")
        job = _job(title=_plain(item.get("title")), company=_plain(item.get("company_name")),
                   description=_plain(item.get("description")), source="remotive", source_id=str(item["id"]),
                   source_url=link, apply_url=link, employment_type=_plain(item.get("job_type")).replace("_", " "),
                   published_at=_plain(item.get("publication_date")))
        jobs.append(_remote_job(job, _plain(item.get("candidate_required_location"))))
    return jobs


def _remoteok(queries: list[str], country: str, limit: int, **_) -> list[dict]:
    data = _json("https://remoteok.com/api", respect_robots=True)
    if not isinstance(data, list):
        raise SourceError("Remote OK returned an unexpected response.")
    jobs = []
    for item in data:
        if not isinstance(item, dict) or not item.get("id") or not _plain(item.get("position")):
            continue  # The first element is the API's legal notice.
        link = _link(item.get("url"), "https://remoteok.com/") or f"https://remoteok.com/remote-jobs/{quote(str(item['id']))}"
        job = _job(title=_plain(item.get("position")), company=_plain(item.get("company")),
                   description=_plain(item.get("description")), source="remoteok", source_id=str(item["id"]),
                   source_url=link, apply_url=link, published_at=_plain(item.get("date")))
        jobs.append(_remote_job(job, _plain(item.get("location"))))
    return jobs


def _himalayas(query: str, country: str, limit: int, **_) -> list[dict]:
    jobs = []
    for page in (1, 2):
        data = _json("https://himalayas.app/jobs/api/search?" + urlencode({"q": query, "page": page}), respect_robots=True)
        items = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise SourceError("Himalayas returned an unexpected response.")
        for item in items:
            if not isinstance(item, dict) or not _plain(item.get("title")):
                continue
            link = _link(item.get("applicationLink") or item.get("guid"), "https://himalayas.app/")
            if not link:
                continue
            restrictions = item.get("locationRestrictions") or []
            restriction = ", ".join(x for x in restrictions if isinstance(x, str)) if isinstance(restrictions, list) else ""
            published = item.get("pubDate")
            job = _job(title=_plain(item.get("title")), company=_plain(item.get("companyName")),
                       description=_plain(item.get("description") or item.get("excerpt")), source="himalayas",
                       source_id=str(item.get("guid") or link), source_url=link, apply_url=link,
                       employment_type=_plain(item.get("employmentType")),
                       published_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(published)) if isinstance(published, (int, float)) else _plain(published))
            jobs.append(_remote_job(job, restriction or "Worldwide"))
        if len(jobs) >= limit or len(items) < 20:
            break
        time.sleep(REQUEST_PAUSE)
    return jobs[:limit]


# Jobicy's regions for the markets it serves; the UK is part of "europe".
JOBICY_GEOS = ("europe", "usa")


def _jobicy(queries: list[str], country: str, limit: int, **_) -> list[dict]:
    """Jobicy's newest remote jobs per region, then your first searches.

    Its terms ask for a credit and for applications to go to the job's own
    Jobicy page, so every vacancy links there.
    """
    jobs, seen = [], set()
    requests = [{"geo": geo, "count": 100} for geo in JOBICY_GEOS]
    requests += [{"geo": geo, "tag": query, "count": 50} for query in queries[:4] for geo in JOBICY_GEOS]
    for index, params in enumerate(requests):
        if index:
            time.sleep(REQUEST_PAUSE)
        data = _json("https://jobicy.com/api/jobs?" + urlencode(params), respect_robots=True)
        items = data.get("jobs") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict) and data.get("jobCount") == 0:
            items = []
        if not isinstance(items, list):
            raise SourceError("Jobicy returned an unexpected response.")
        for item in items:
            if not isinstance(item, dict) or not item.get("id") or not _plain(item.get("jobTitle")):
                continue
            if str(item["id"]) in seen:
                continue
            link = _link(item.get("url"), "https://jobicy.com/")
            if not link:
                continue
            seen.add(str(item["id"]))
            kinds = item.get("jobType") if isinstance(item.get("jobType"), list) else []
            job = _job(title=_plain(item.get("jobTitle")), company=_plain(item.get("companyName")) or "Employer not named",
                       description=_plain(item.get("jobDescription") or item.get("jobExcerpt")), source="jobicy",
                       source_id=str(item["id"]), source_url=link, apply_url=link,
                       employment_type=", ".join(kind for kind in kinds if isinstance(kind, str)),
                       published_at=_plain(item.get("pubDate")))
            jobs.append(_remote_job(job, _plain(item.get("jobGeo")) or "Worldwide"))
            if item.get("jobLevel"):
                job["raw_json"]["seniority"] = _plain(item.get("jobLevel"))
    return jobs


def _hackernews(queries: list[str], country: str, limit: int) -> list[dict]:
    from .hackernews import fetch
    return fetch()


_SEARCHERS = {"arbeitsagentur": _arbeitsagentur, "djinni": _djinni, "dou": _dou,
              "remotive": _remotive, "himalayas": _himalayas}
_FEEDS = {"arbeitnow": _arbeitnow, "remoteok": _remoteok, "hackernews": _hackernews, "jobicy": _jobicy}


@dataclass
class ProviderRun:
    provider: str
    jobs: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    fetched: int = 0
    details_loaded: int = 0
    has_more: bool = False
    stopped: str = ""
    # Complete employer boards read: (source, id prefix, ids) for retirement.
    snapshots: list = field(default_factory=list)
    summary: str = ""
    summary_note: str = ""

    def report(self) -> dict:
        provider = PROVIDERS[self.provider]
        coverage = self.summary or (
            f"Searched {provider.name} with {len(self.queries)} search{'' if len(self.queries) == 1 else 'es'}: "
            f"{self.fetched} results, {len(self.jobs)} new or updated vacancies kept.")
        if self.summary_note:
            coverage += " " + self.summary_note
        if self.details_loaded:
            coverage += f" Loaded {self.details_loaded} full adverts for role matches."
        if self.stopped:
            coverage += " " + self.stopped
        if self.errors:
            coverage += f" {len(self.errors)} searches failed: {self.errors[0]}"
        return {"source": {"type": "market", "provider": self.provider, "name": provider.name},
                "ok": bool(self.jobs) or not self.errors, "fetched": self.fetched, "scanned": self.fetched,
                "available": self.fetched, "matched": len(self.jobs), "has_more": self.has_more,
                "coverage": coverage, **({"error": self.errors[0]} if self.errors and not self.jobs else {})}


def _keep(run: ProviderRun, found: list[dict], tags: list[str], country: str, seen: set) -> None:
    """Keep every vacancy a site returned in a supported country.

    Nothing is discarded for relevance: matching happens in the database, so
    a later search or profile change can use any collected advert. The
    role and saved searches an advert answers are recorded as tags, which let
    the local search find job-site adverts whose text is not loaded yet.
    """
    run.fetched += len(found)
    for job in found:
        job.pop("_created", None)
        key = (job["source"], job["source_id"])
        if key in seen:
            continue
        # A job restricted to other countries (often remote "Spain only") or
        # with no recognisable country cannot be placed in a supported market.
        if not job.get("countries") or (country and country not in job["countries"]):
            continue
        seen.add(key)
        job.setdefault("raw_json", {})
        if isinstance(job["raw_json"], dict):
            job["raw_json"]["matched_queries"] = [query for query in tags if matches_query(job, query)][:5]
        run.jobs.append(job)


def search_provider(name: str, queries: list[str], country: str = "", *, limit_per_query: int = 100,
                    role_terms: list[str] = (), detail_budget: int = 0, state: dict | None = None,
                    progress=None, broad: bool = False, seconds: float = REFRESH_SECONDS,
                    skip_boards: frozenset[str] = frozenset(), credentials: dict | None = None,
                    request_budget: int = 0, it_only: bool = False) -> ProviderRun:
    """Search one provider for several queries. Network only; never raises.

    broad adds the provider's field-wide searches and reads deeper, for a
    refresh that collects everything; incremental positions live in state.
    skip_boards names employer boards already configured as sources;
    credentials and request_budget serve keyed APIs (Adzuna). it_only
    narrows field-wide browsing to IT; the caller still filters each advert.
    """
    run = ProviderRun(name)
    provider = PROVIDERS[name]
    state = state if state is not None else {}
    queries = list(queries[:provider.max_queries])
    tags = list(queries)
    if broad and name in BROAD_QUERIES:
        covered = {query.casefold() for query in queries}
        extra = IT_BROAD_QUERIES.get(name, BROAD_QUERIES[name]) if it_only else BROAD_QUERIES[name]
        queries += [query for query in extra if query.casefold() not in covered]
    run.queries = list(queries)
    seen: set = set()
    if not queries and not (broad and name in {"djinni", "dou"}):
        return run
    deadline = time.monotonic() + seconds
    try:
        if name == "linkedin":
            from .linkedin_public import search as linkedin_search
            linkedin_search(run, queries, country, state, progress=progress)
            _filter_linkedin(run, tags, country)
        elif name == "adzuna":
            from . import adzuna
            if credentials is None:
                run.stopped = "Add your free Adzuna key under Settings & activity → Job sites."
            else:
                adzuna.search(run, queries, credentials, state, budget=request_budget, deadline=deadline, progress=progress,
                              it_only=it_only,
                              keep=lambda run, jobs, tags: _keep(run, jobs, tags, "US", seen))
        elif name in {"us_employers", "eu_employers"}:
            from . import employer_pack
            options = {} if name == "us_employers" else {"pack": name}
            employer_pack.collect(run, tags, state, skip=skip_boards, deadline=deadline, progress=progress,
                                  keep=lambda run, jobs, tags: _keep(run, jobs, tags, "", seen), **options)
        elif name == "arbeitnow":
            newest = int(state.get("arbeitnow_newest") or 0)
            found = _arbeitnow(queries, country, limit_per_query, newest=newest, max_pages=(10 if not newest else 5) if broad else 3)
            if found:
                state["arbeitnow_newest"] = max([newest, *(job.get("_created", 0) for job in found)])
            _keep(run, found, tags, country, seen)
        elif name in _FEEDS:
            _keep(run, _FEEDS[name](queries, country, limit_per_query), tags, country, seen)
        else:
            synced = state.setdefault("arbeitsagentur_synced", {}) if name == "arbeitsagentur" else {}
            today = time.strftime("%Y-%m-%d")
            for index, query in enumerate(queries):
                if time.monotonic() > deadline:
                    run.has_more = True
                    run.stopped = "Time budget reached; the next refresh continues with the remaining searches."
                    break
                options = {}
                if name == "arbeitsagentur" and broad:
                    last = synced.get(query)
                    days = (time.mktime(time.strptime(today, "%Y-%m-%d")) - time.mktime(time.strptime(last, "%Y-%m-%d"))) // 86400 if last else None
                    options = {"since_days": int(min(60, days + 1)) if days is not None else 60, "deadline": deadline}
                limit = 10000 if (broad and name == "arbeitsagentur") else limit_per_query
                try:
                    _keep(run, _SEARCHERS[name](query, country, limit, **options), [query] if query in tags else [], country, seen)
                    if name == "arbeitsagentur" and broad:
                        synced[query] = today
                except _Budget as stop:
                    _keep(run, stop.jobs, [query] if query in tags else [], country, seen)
                    run.has_more = True
                    run.stopped = "Time budget reached; the next refresh continues with the remaining searches."
                    break
                except SourceError as exc:
                    run.errors.append(f"{query}: {exc}")
                if progress is not None and broad and len(queries) > 10 and index % 5 == 4:
                    progress(f"{provider.name}: {index + 1} of {len(queries)} searches, {len(run.jobs):,} vacancies…")
                if index + 1 < len(queries):
                    time.sleep(REQUEST_PAUSE)
            if name == "djinni" and broad and not run.has_more:
                _djinni_everything(run, tags, state, seen, deadline, progress, it_only=it_only)
            if name == "dou" and broad and not run.has_more:
                _dou_everything(run, tags, state, seen, deadline, progress, it_only=it_only)
    except (SourceError, OSError) as exc:
        run.errors.append(str(exc))
    if detail_budget and name in LAZY_DETAILS and role_terms:
        _load_role_details(run, role_terms, detail_budget, state)
    return run


def _filter_linkedin(run: ProviderRun, tags: list[str], country: str) -> None:
    found, run.jobs = run.jobs, []
    run.fetched = 0
    _keep(run, found, tags, "", set())  # LinkedIn already searched this country.


def _load_role_details(run: ProviderRun, role_terms: list[str], budget: int, state: dict | None) -> None:
    from .profile import role_matches
    for job in run.jobs:
        if run.details_loaded >= budget or run.stopped:
            break
        if not needs_details(job) or not any(role_matches(job["title"], role) for role in role_terms):
            continue
        try:
            apply_details(job, fetch_details(job, state))
            run.details_loaded += 1
        except SourceError as exc:
            if job["source"] == "linkedin" and ("slow down" in str(exc) or "budget" in str(exc)):
                run.stopped = run.stopped or str(exc)
                break
        time.sleep(REQUEST_PAUSE if job["source"] != "linkedin" else 0)


def fetch_details(job: dict, state: dict | None = None) -> dict:
    """Load one advert's full text from a provider whose list omits it."""
    if job.get("source") == "arbeitsagentur":
        return _arbeitsagentur_details(job)
    if job.get("source") == "linkedin":
        from .linkedin_public import details
        return details(job, state if state is not None else {})
    if job.get("source") == "djinni":
        from .sources import fetch_job_url
        found = fetch_job_url(job["source_url"])
        return {"description": found[0].get("description", ""), "company": found[0].get("company", ""),
                "employment_type": found[0].get("employment_type", ""),
                "site_requirements": found[0].get("site_requirements") or {}}
    raise SourceError("This vacancy's source already includes its full description.")


def apply_details(job: dict, details: dict) -> dict:
    if details.get("description"):
        job["description"] = details["description"]
    if details.get("company") and job.get("company") in {"", DJINNI_COMPANY, "Employer not named", "Company on LinkedIn"}:
        job["company"] = details["company"]
    if details.get("employment_type") and not job.get("employment_type"):
        job["employment_type"] = details["employment_type"]
    raw = job.get("raw_json") if isinstance(job.get("raw_json"), dict) else {}
    if details.get("external_apply_url"):
        # Kept separate so the board's record never merges into the employer's.
        raw["external_apply_url"] = details["external_apply_url"]
    if details.get("seniority"):
        raw["seniority"] = details["seniority"]
    if details.get("site_requirements"):
        # The advert page is more specific than a feed's level filter.
        raw["site_requirements"] = {**(raw.get("site_requirements") or {}), **details["site_requirements"]}
    job["raw_json"] = raw
    return job


def providers_for(country: str, enabled: dict) -> list[str]:
    return [name for name, provider in PROVIDERS.items()
            if enabled.get(name) and (not country or country in provider.countries)]


def provider_catalog() -> list[dict]:
    return [{"id": name, "name": provider.name, "countries": list(provider.countries), "homepage": provider.homepage,
             "opt_in": provider.opt_in, "note": provider.note} for name, provider in PROVIDERS.items()]


def country_name(code: str) -> str:
    return {"US": "United States"}.get(code, COUNTRIES.get(code, ""))
