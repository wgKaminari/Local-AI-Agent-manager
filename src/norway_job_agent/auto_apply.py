"""Auto-apply: your rules pick vacancies, AI prepares them, you choose who sends.

Rules (match %, region, titles, stages, experience, posting age, remote,
companies to skip) select vacancies from the stored matches. For each one, up
to a per-run limit, the configured writer (the local model or your own cloud
key) drafts a cover letter, the application questions are read and answered
from your saved profile only, and the vacancy joins the "Ready to send" queue.

Two modes:

* prepare (default): nothing is sent. You review each prepared application
  and send it yourself (Review & send, or on the employer's site).
* send: additionally submits, without a review step, the applications the
  app's guarded browser delivery supports (a native HTML form on a public
  HTTPS page, every required question answered, no question that needs your
  own decision), at most max_sends_per_day a day. Everything else waits in
  the queue for you. Each attempt is recorded in the delivery history and
  never retried; success is "submitted, unconfirmed" until the employer
  confirms. Stages are never changed automatically.

Settings and the queue live in auto-apply.json in the data folder.
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timezone
from pathlib import Path

FILE = "auto-apply.json"
MODES = ("prepare", "send")
EXPERIENCE = ("fits", "stretch", "above")
DEFAULT_RULES = {
    "enabled": False,
    "mode": "prepare",
    "min_score": 75,
    "countries": [],
    "title_include": [],
    "title_exclude": [],
    "companies_exclude": [],
    "stages": ["new"],
    "experience": ["fits", "stretch"],
    "posted_days": 14,
    "remote_only": False,
    "recommended_only": True,
    "max_per_run": 3,
    "max_sends_per_day": 5,
    "prepare_answers": True,
    "run_after_refresh": True,
}
# Queue states: ready (prepared, waiting for you), needs_input (some
# questions need your own answer), sent (submitted, unconfirmed), uncertain,
# failed (preparation failed; retried next run), dismissed (you removed it).
FINAL = frozenset({"sent", "uncertain", "dismissed"})
MAX_ITEMS = 500
MAX_ATTEMPTS = 2  # A vacancy whose preparation failed twice is left alone.
MAX_LOG = 200
_lock = threading.Lock()


def _path(data_dir: Path) -> Path:
    return Path(data_dir) / FILE


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(data_dir: Path) -> dict:
    try:
        value = json.loads(_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    try:
        rules = validate_rules(value.get("rules") or {})
    except ValueError:
        rules = dict(DEFAULT_RULES)
    items = value.get("items") if isinstance(value.get("items"), dict) else {}
    log = value.get("log") if isinstance(value.get("log"), list) else []
    return {"rules": rules, "items": items, "log": log[-MAX_LOG:]}


def _write(data_dir: Path, value: dict) -> None:
    items = value["items"]
    if len(items) > MAX_ITEMS:
        # Keep the newest records; finished ones go first.
        ordered = sorted(items.items(), key=lambda pair: (pair[1].get("status") not in FINAL, pair[1].get("updated_at", "")))
        value["items"] = dict(ordered[-MAX_ITEMS:])
    path = _path(data_dir)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    partial.replace(path)


def _terms(value, label: str) -> list[str]:
    from .profile import split_terms
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of words or phrases.")
    terms = split_terms(value)
    if len(terms) > 50 or any(len(term) > 120 for term in terms):
        raise ValueError(f"{label} may hold at most 50 phrases of up to 120 characters.")
    return terms


def _number(value, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label} must be a whole number from {low} to {high}.")
    return value


def validate_rules(value) -> dict:
    """Normalize auto-apply rules; unknown fields are refused."""
    from .countries import COUNTRIES
    from .storage import STATUSES
    if not isinstance(value, dict) or set(value) - set(DEFAULT_RULES):
        raise ValueError("Auto-apply settings contain unknown fields.")
    rules = {**DEFAULT_RULES, **value}
    for key in ("enabled", "remote_only", "recommended_only", "prepare_answers", "run_after_refresh"):
        if not isinstance(rules[key], bool):
            raise ValueError(f"Auto-apply option {key.replace('_', ' ')} must be on or off.")
    if rules["mode"] not in MODES:
        raise ValueError("Choose whether auto-apply only prepares applications or also sends them.")
    rules["min_score"] = _number(rules["min_score"], "Lowest match %", 0, 100)
    rules["posted_days"] = _number(rules["posted_days"], "Posted within (days)", 0, 365)
    rules["max_per_run"] = _number(rules["max_per_run"], "Applications prepared per run", 1, 25)
    rules["max_sends_per_day"] = _number(rules["max_sends_per_day"], "Applications sent per day", 0, 50)
    countries = rules["countries"]
    if not isinstance(countries, list) or any(code not in COUNTRIES for code in countries):
        raise ValueError("Choose auto-apply regions from the supported list.")
    rules["countries"] = list(dict.fromkeys(countries))
    stages = rules["stages"]
    if not isinstance(stages, list) or not stages or any(stage not in STATUSES for stage in stages):
        raise ValueError("Choose at least one stage for auto-apply.")
    rules["stages"] = list(dict.fromkeys(stages))
    experience = rules["experience"]
    if not isinstance(experience, list) or not experience or any(level not in EXPERIENCE for level in experience):
        raise ValueError("Choose experience levels: fits, stretch or above.")
    rules["experience"] = list(dict.fromkeys(experience))
    rules["title_include"] = _terms(rules["title_include"], "Titles to include")
    rules["title_exclude"] = _terms(rules["title_exclude"], "Titles to skip")
    rules["companies_exclude"] = _terms(rules["companies_exclude"], "Companies to skip")
    return rules


def read_rules(data_dir: Path) -> dict:
    return _read(data_dir)["rules"]


def save_rules(data_dir: Path, rules: dict) -> dict:
    rules = validate_rules(rules)
    with _lock:
        value = _read(data_dir)
        value["rules"] = rules
        _write(data_dir, value)
    return rules


def _title_ok(title: str, rules: dict) -> bool:
    from .profile import _role_text, contains_phrase, role_matches
    text = _role_text(title)
    if any(contains_phrase(text, _role_text(term)) for term in rules["title_exclude"]):
        return False
    if not rules["title_include"]:
        return True
    return any(role_matches(title, term) or contains_phrase(text, _role_text(term)) for term in rules["title_include"])


def candidates(data_dir: Path, rules: dict | None = None, *, limit: int = 100) -> list[dict]:
    """Vacancies the rules select, best match first, without queue records."""
    from . import service
    rules = validate_rules(rules) if rules is not None else read_rules(data_dir)
    items = _read(data_dir)["items"]
    regions = rules["countries"] or [""]
    seen, found = set(), []
    for region in regions:
        page = service.list_page(data_dir, view="for-you" if rules["recommended_only"] else "discover",
                                 status=",".join(rules["stages"]), country=region, experience=",".join(rules["experience"]),
                                 sort="score", limit=500, posted=rules["posted_days"], min_score=rules["min_score"],
                                 remote=rules["remote_only"])
        for job in page["jobs"]:
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            record = items.get(str(job["id"]))
            if record and (record.get("status") != "failed" or record.get("attempts", 1) >= MAX_ATTEMPTS):
                continue
            company = str(job.get("company") or "").casefold()
            if any(term.casefold() in company for term in rules["companies_exclude"]):
                continue
            if not _title_ok(str(job.get("title") or ""), rules):
                continue
            found.append(job)
    found.sort(key=lambda job: (job.get("match", {}).get("score") or job.get("score") or 0), reverse=True)
    return found[:limit]


def preview(data_dir: Path, rules: dict | None = None) -> dict:
    """What the rules would pick now, for the settings page."""
    picked = candidates(data_dir, rules, limit=50)
    return {"count": len(picked), "jobs": [_summary(job) for job in picked[:10]]}


def _summary(job: dict) -> dict:
    score = (job.get("match") or {}).get("score", job.get("score"))
    return {"id": job["id"], "title": job.get("title", ""), "company": job.get("company", ""),
            "location": job.get("location", ""), "score": score}


def _sends_today(items: dict) -> int:
    today = date.today().isoformat()
    return sum(1 for item in items.values() if item.get("sent_at", "")[:10] == today and item.get("sent_by") != "you")


def _sendable(application: dict | None) -> str:
    """Why a prepared application cannot be sent automatically ('' when it can)."""
    if not application:
        return "No application form was read."
    form = application.get("form") or {}
    if form.get("provider") != "html" or not isinstance(form.get("delivery"), dict):
        return "The employer's form needs its own website (an applicant system, login or CAPTCHA)."
    answers = {answer["field_id"]: answer for answer in application.get("answers", [])}
    for field in form.get("fields", []):
        answer = answers.get(field["id"])
        if field.get("type") == "file":
            return "The form asks for a file upload."
        if field.get("required") and (not answer or answer.get("status") != "draft"):
            return "A required question needs your own answer."
    return ""


def _send(data_dir: Path, job_id: int, application: dict) -> dict:
    from . import service
    from .browser_delivery import BrowserApplicationSession, BrowserDeliveryError
    session = BrowserApplicationSession(headless=True)
    try:
        answers = [{"field_id": answer["field_id"], "answer": answer.get("answer", ""),
                    "selected_options": answer.get("selected_options", [])}
                   for answer in application["answers"] if answer.get("status") == "draft"]
        try:
            preview = session.prepare(application["form"], answers, application.get("attachments"))
        except BrowserDeliveryError as exc:
            return {"status": "blocked", "message": str(exc)}
        return service.send_reviewed_application(data_dir, job_id, session, preview)
    finally:
        session.close()


def _log(value: dict, message: str) -> None:
    value["log"].append({"at": _now(), "message": message})
    value["log"] = value["log"][-MAX_LOG:]


def run(data_dir: Path, *, progress=None, trigger: str = "manual") -> dict:
    """Prepare (and in send mode, send) up to max_per_run selected vacancies."""
    from . import service
    with _lock:
        value = _read(data_dir)
    rules = value["rules"]
    if trigger == "refresh" and not (rules["enabled"] and rules["run_after_refresh"]):
        return {"skipped": True, "reason": "Auto-apply is off."}
    picked = candidates(data_dir, rules, limit=rules["max_per_run"])
    report = {"selected": len(picked), "prepared": 0, "needs_input": 0, "sent": 0, "failed": 0, "items": []}
    for index, job in enumerate(picked, 1):
        job_id = job["id"]
        label = f"{job.get('title', '')} at {job.get('company', '')}"
        if progress is not None:
            progress(f"Auto-apply {index} of {len(picked)}: writing for {label}…")
        previous = value["items"].get(str(job_id)) or {}
        record = {"job_id": job_id, "title": job.get("title", ""), "company": job.get("company", ""),
                  "location": job.get("location", ""), "score": _summary(job)["score"],
                  "created_at": _now(), "notes": [], "attempts": int(previous.get("attempts", 0)) + 1}
        application = None
        try:
            letter = service.write_letter(data_dir, job_id, persist=True, progress=progress)
            record["letter_id"] = letter.get("id")
            if rules["prepare_answers"]:
                try:
                    discovered = service.discover_application(data_dir, job_id)
                    if discovered["form"].get("fields"):
                        application = service.prepare_application(data_dir, job_id, discovered["form"], persist=True,
                                                                  progress=progress)
                    else:
                        record["notes"].append("No application questions could be read; the cover letter is ready.")
                except Exception as exc:  # A form that cannot be read leaves the letter usable.
                    record["notes"].append(f"Application questions were not prepared: {exc}")
            missing = [answer["label"] for answer in (application or {}).get("answers", [])
                       if answer.get("status") == "needs_input"]
            record["missing"] = missing[:20]
            record["status"] = "needs_input" if missing else "ready"
            report["needs_input" if missing else "prepared"] += 1
        except Exception as exc:
            record.update(status="failed", error=str(exc)[:500])
            report["failed"] += 1
        if record["status"] in {"ready", "needs_input"} and rules["mode"] == "send" and rules["enabled"]:
            with _lock:
                sends = _sends_today(_read(data_dir)["items"])
            reason = _sendable(application) if sends < rules["max_sends_per_day"] else "Today's sending limit is reached."
            if reason:
                record["notes"].append(f"Not sent automatically: {reason}")
            else:
                if progress is not None:
                    progress(f"Auto-apply: sending {label}…")
                try:
                    result = _send(data_dir, job_id, application)
                except Exception as exc:
                    result = {"status": "blocked", "message": f"The automatic send could not start: {exc}"}
                record["send_result"] = result
                if result.get("status") in {"submitted_unconfirmed", "uncertain"}:
                    record["status"] = "sent" if result["status"] == "submitted_unconfirmed" else "uncertain"
                    record["sent_at"] = _now()
                    report["sent"] += 1
                else:
                    record["notes"].append(f"Not sent: {result.get('message', 'blocked')}")
        record["updated_at"] = _now()
        with _lock:
            value = _read(data_dir)
            value["items"][str(job_id)] = record
            _log(value, f"{record['status'].replace('_', ' ').capitalize()}: {label}")
            _write(data_dir, value)
        report["items"].append({key: record.get(key) for key in ("job_id", "title", "company", "status")})
    with _lock:
        value = _read(data_dir)
        _log(value, f"Run ({trigger}): {report['selected']} selected, {report['prepared']} ready, "
                    f"{report['needs_input']} need your input, {report['sent']} sent, {report['failed']} failed.")
        _write(data_dir, value)
    return report


def queue(data_dir: Path) -> dict:
    value = _read(data_dir)
    items = sorted(value["items"].values(), key=lambda item: item.get("updated_at", ""), reverse=True)
    counts = {}
    for item in items:
        counts[item.get("status", "")] = counts.get(item.get("status", ""), 0) + 1
    return {"rules": value["rules"], "items": items, "counts": counts, "log": list(reversed(value["log"][-50:])),
            "sent_today": _sends_today(value["items"])}


def update_item(data_dir: Path, job_id: int, status: str) -> dict:
    """You mark a queued vacancy as sent by you, dismissed, or ready again."""
    if status not in {"sent", "dismissed", "ready"}:
        raise ValueError("Choose sent, dismissed or ready.")
    with _lock:
        value = _read(data_dir)
        record = value["items"].get(str(job_id))
        if record is None:
            raise ValueError("This vacancy is not in the auto-apply queue.")
        record["status"] = status
        record["updated_at"] = _now()
        if status == "sent":
            record.setdefault("sent_at", _now())
            record["sent_by"] = "you"
        _log(value, f"You marked {record.get('title', '')} at {record.get('company', '')} as {status}.")
        _write(data_dir, value)
    return record
