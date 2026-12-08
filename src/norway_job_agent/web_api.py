"""Private loopback API for the local desktop web interface.

The session token is embedded only in our own HTML. All API calls require it,
including reads; Origin, Fetch Metadata and exact Host checks add independent
protection against other websites reaching the local application's private data.
"""
from __future__ import annotations

import copy
import json
import secrets
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from . import auto_apply, cloud_ai, gmail, phone_access, runtime_setup, service
from .adzuna import key_status as adzuna_status
from .browser_delivery import BrowserApplicationSession
from .company_catalog import company_catalog, job_board_catalog
from .countries import COUNTRIES
from .storage import JobStore


def _object(value, label="Request"):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    return value


def _text(value, label, maximum=50000):
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{label} must be text of at most {maximum:,} characters.")
    return value


def _job_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("Choose an existing vacancy.")
    return value


def _same_token(supplied, expected):
    # compare_digest's text form rejects non-ASCII headers with TypeError.
    return isinstance(supplied, str) and secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


# What a vacancy card renders; the detail view fetches the full record.
_LIST_FIELDS = ("id", "title", "company", "location", "source", "status", "notes", "is_active", "countries",
                "published_at", "discovered_at", "deadline", "also_on", "email")


def _list_match(match):
    """The match summary a vacancy card renders; details come from /api/jobs/<id>."""
    experience = match.get("experience") or {}
    return {"score": match.get("score"), "track": match.get("track"), "expired": match.get("expired", False),
            "excluded_terms": match.get("excluded_terms", []),
            "experience": {key: experience.get(key) for key in ("status", "candidate_years", "minimum_years")},
            # Mandatory languages your profile does not meet, for a card badge.
            "language_gaps": [gap.get("language") for gap in (match.get("languages") or {}).get("gaps", [])][:3]}


# One-click stage buttons on every vacancy card, chosen in Settings.
DEFAULT_QUICK_MARKS = ("applied", "rejected")
MAX_QUICK_MARKS = 4


def _quick_marks(value):
    from .storage import STATUS_ORDER
    if not isinstance(value, (list, tuple)) or len(value) > MAX_QUICK_MARKS or any(
            not isinstance(item, str) or item not in STATUS_ORDER or item == "new" for item in value):
        raise ValueError(f"Choose up to {MAX_QUICK_MARKS} stages for quick marks.")
    return [item for item in STATUS_ORDER if item in value]


# The web workspace's side panel: "auto" folds it on narrow windows.
SIDEBAR_MODES = ("auto", "collapsed", "expanded")
# Color styles (see app.css); amber is the original look.
PALETTES = ("amber", "ocean", "forest", "violet", "rose", "teal", "graphite", "nord")


def _list_width_ok(value):
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and 320 <= value <= 4000)


def _appearance(data_dir):
    """Share the legacy desktop preference file without importing Tk widgets."""
    result = {"theme": "light", "sidebar_visible": True, "quick_marks": list(DEFAULT_QUICK_MARKS),
              "sidebar": "auto", "list_width": None, "palette": "amber"}
    try:
        saved = json.loads((data_dir / "appearance.json").read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            if saved.get("theme") in ("light", "dark"):
                result["theme"] = saved["theme"]
            if isinstance(saved.get("sidebar_visible"), bool):
                result["sidebar_visible"] = saved["sidebar_visible"]
            if saved.get("sidebar") in SIDEBAR_MODES:
                result["sidebar"] = saved["sidebar"]
            if "list_width" in saved and _list_width_ok(saved["list_width"]):
                result["list_width"] = saved["list_width"]
            if saved.get("palette") in PALETTES:
                result["palette"] = saved["palette"]
            try:
                result["quick_marks"] = _quick_marks(saved.get("quick_marks", DEFAULT_QUICK_MARKS))
            except ValueError:
                pass
    except (OSError, ValueError):
        pass
    return result


class _State:
    def __init__(self, data_dir, app):
        self.data_dir, self.app = data_dir, app
        self.lock = threading.RLock()
        self.worker = ThreadPoolExecutor(max_workers=4, thread_name_prefix="local-job")
        self.tasks, self.uploads, self.previews, self.revisions = {}, {}, {}, {}
        self.active_actions, self.saved_edits = set(), {}
        self.gmail_connect_cancel = None
        self.credentials = tempfile.TemporaryDirectory(prefix="job-agent-credentials-")
        self.closing = False

    def task(self, callback, *, executor=None, key=None):
        with self.lock:
            if self.closing:
                raise ValueError("The application is closing.")
            if key is not None and key in self.active_actions:
                raise ValueError("This action is already running. Let it finish first.")
            if sum(t["status"] == "running" for t in self.tasks.values()) >= 12:
                raise ValueError("Several actions are already running. Let one finish first.")
            # Keep polling results long enough for a busy UI, with a bounded cache.
            for task_key in list(self.tasks):
                if len(self.tasks) < 200:
                    break
                if self.tasks[task_key]["status"] != "running":
                    del self.tasks[task_key]
            identifier = secrets.token_urlsafe(24)
            self.tasks[identifier] = {"status": "running", "message": "Working…", "result": None, "error": None}
            if key is not None:
                self.active_actions.add(key)

        def progress(message, *, partial=None):
            # partial: an answer as it is being written, shown in the chat.
            with self.lock:
                if partial is not None:
                    self.tasks[identifier]["partial"] = str(partial)[:100_000]
                else:
                    self.tasks[identifier]["message"] = str(message)[:1000]

        def run():
            try:
                result = callback(progress)
                with self.lock:
                    self.tasks[identifier].update(status="done", message="Finished", result=result)
            except (ValueError, RuntimeError, OSError) as exc:
                with self.lock:
                    self.tasks[identifier].update(status="error", message="Action needs attention", error=str(exc))
            except Exception:
                self.app.logger.exception("Local action failed")
                with self.lock:
                    self.tasks[identifier].update(status="error", message="Action needs attention", error="The action could not finish. Details were written to logs/job-agent.log in your private data folder; retry, and include that file if you report the problem.")
            finally:
                with self.lock:
                    self.active_actions.discard(key)

        with self.lock:
            try:
                if self.closing:
                    raise ValueError("The application is closing.")
                (executor or self.worker).submit(run)
            except Exception:
                self.tasks.pop(identifier, None)
                self.active_actions.discard(key)
                raise
        return {"task_id": identifier}

    def expose(self, payload, job_id):
        """Expose opaque file handles, never arbitrary local path authority."""
        result = copy.deepcopy(payload)
        files = result.get("attachments", {})
        result["attachments"], result["attachment_files"] = {}, {}
        if not isinstance(files, dict):
            return result
        with self.lock:
            for field, raw_path in files.items():
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                key = next((key for key, upload in self.uploads.items()
                            if upload["kind"] == "attachment" and str(upload["path"]) == raw_path
                            and (upload.get("job_id") is None or (upload.get("job_id"), upload.get("field")) == (job_id, field))), None)
                if key is None:
                    key = secrets.token_urlsafe(24)
                    self.uploads[key] = {"kind": "attachment", "path": Path(raw_path), "job_id": job_id, "field": field}
                path = self.uploads[key]["path"]
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                result["attachments"][field] = key
                result["attachment_files"][field] = {"upload_id": key, "name": path.name, "size": size}
        return result

    def resolve(self, payload, job_id):
        result = copy.deepcopy(_object(payload, "Application"))
        if result.get("job_id", job_id) != job_id:
            raise ValueError("These answers belong to a different vacancy.")
        from .application_forms import validate_form
        validate_form(result.get("form"))
        result.pop("attachment_files", None)
        files = result.get("attachments", {})
        if not isinstance(files, dict):
            raise ValueError("Choose attachments using the file picker.")
        fields = {item.get("id") for item in result.get("form", {}).get("fields", [])
                  if isinstance(item, dict) and item.get("type") == "file"}
        if set(files) - fields:
            raise ValueError("An attachment does not belong to an upload question.")
        resolved = {}
        with self.lock:
            for field, identifier in files.items():
                upload = self.uploads.get(identifier) if isinstance(identifier, str) else None
                if not upload or upload["kind"] != "attachment" or (upload.get("job_id") is not None and
                        (upload["job_id"], upload.get("field")) != (job_id, field)):
                    raise ValueError("Choose this attachment again using the file picker.")
                resolved[field] = str(upload["path"])
        result["attachments"] = resolved
        result["job_id"] = job_id
        return result

    def changed(self, job_id):
        with self.lock:
            self.revisions[job_id] = self.revisions.get(job_id, 0) + 1

    def remember_edit(self, kind, job_id, value):
        """Keep newer explicit saves current when a slower AI task completes."""
        key = (kind, job_id)
        with self.lock:
            revision = self.saved_edits.get(key, (0, None))[0]
            self.saved_edits[key] = (revision + 1, copy.deepcopy(value))

    def edit_revision(self, kind, job_id):
        with self.lock:
            return self.saved_edits.get((kind, job_id), (0, None))[0]

    def preserve_newer_edit(self, kind, job_id, revision):
        # Caller holds the lock through saving the generated version and this
        # restore, so an explicit save cannot land between these two writes.
        current, value = self.saved_edits.get((kind, job_id), (0, None))
        if current != revision:
            if kind == "application":
                service.save_application(self.data_dir, job_id, value)
            else:
                service.save_edited_letter(self.data_dir, job_id, value)


def create_app(data_dir: Path, token: str | None = None) -> Flask:
    data_dir = Path(data_dir)
    service.initialize(data_dir)
    app = Flask(__name__, static_folder=None)
    app.config.update(LOCAL_TOKEN=token or secrets.token_urlsafe(32), LOCAL_ORIGIN=None,
                      MAX_CONTENT_LENGTH=16 * 1024 * 1024, MAX_FORM_MEMORY_SIZE=16 * 1024 * 1024)
    assets = Path(__file__).parent / "web"
    state = _State(data_dir, app)
    app.extensions["local_state"] = state

    def phone_guard():
        # Requests through the phone listener (marked by it, not by headers).
        origin = app.config.get("PHONE_ORIGIN")
        if not origin or not phone_access.is_private(request.remote_addr or ""):
            return jsonify(error="Phone access is only for devices on your home network."), 403
        if request.host != urlsplit(origin).netloc:
            return jsonify(error="This address is not allowed."), 403
        if request.headers.get("Origin") not in (None, origin) or request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="Requests from another website are not allowed."), 403
        if request.path in {"/", "/manifest.webmanifest", "/api/phone/pair"} or request.path.startswith("/assets/"):
            return None
        access = app.config.get("PHONE_ACCESS")
        g.device = access.device(request.headers.get("X-Session-Token", "")) if access else None
        if g.device is None:
            return jsonify(error="Pair this phone with your PC first.", pair=True), 403
        return None

    def pc_only(what):
        if g.get("phone"):
            raise ValueError(f"{what} happens on your PC. Open Job Agent on the PC to do it.")

    @app.before_request
    def guard():
        g.phone = bool(request.environ.get(phone_access.ENVIRON_KEY))
        g.device = None
        if g.phone:
            return phone_guard()
        origin = app.config["LOCAL_ORIGIN"]
        if origin:
            if request.host != urlsplit(origin).netloc:
                return jsonify(error="This local address is not allowed."), 403
        elif request.host.split(":")[0] not in {"localhost", "127.0.0.1"}:
            return jsonify(error="Use the local application address."), 403
        expected = origin or request.host_url.rstrip("/")
        if request.headers.get("Origin") not in (None, expected) or request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="Requests from another website are not allowed."), 403
        if request.path.startswith("/api/") and not _same_token(request.headers.get("X-Session-Token", ""), app.config["LOCAL_TOKEN"]):
            return jsonify(error="This session has expired. Reopen the application."), 403

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(ValueError)
    def invalid(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(service.SettingsFileError)
    def damaged(exc):
        # The interface offers a one-click restore instead of a dead end.
        return jsonify(error=str(exc), damaged_file=exc.file), 409

    @app.get("/api/updates")
    def check_updates():
        from . import updates
        return jsonify(updates.check())

    @app.post("/api/updates/apply")
    def apply_update():
        from . import updates
        pc_only("Updating the app")
        result = updates.start_update(_text(body().get("tag"), "Version", 40))
        quit_app = app.config.get("QUIT_APP")
        if quit_app is not None:
            # The installer waits for this process to exit before replacing files.
            threading.Timer(1.5, quit_app).start()
        return jsonify(result)

    @app.post("/api/recover")
    def recover():
        from .maintenance import restore_settings_file
        with state.lock:
            return jsonify(message=restore_settings_file(data_dir, _text(body().get("file"), "File", 40)))

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify(error=exc.description), exc.code

    @app.errorhandler(Exception)
    def unexpected(exc):
        app.logger.exception("Local API failed")
        return jsonify(error="This action could not finish. Your private data has not been exposed."), 500

    def body():
        return _object(request.get_json())

    def histories(identifier):
        history = service.application_history(data_dir, identifier)
        for item in history:
            item["payload"] = state.expose(item["payload"], identifier)
        return history

    @app.get("/")
    def index():
        html = (assets / "index.html").read_text(encoding="utf-8")
        # The saved theme is applied before scripts run, avoiding a light flash.
        html = html.replace("__THEME__", _appearance(data_dir)["theme"])
        # A phone never receives the desktop's token; it pairs for its own.
        html = html.replace("__REMOTE__", "1" if g.phone else "")
        token = "" if g.phone else app.config["LOCAL_TOKEN"]
        return html.replace("__SESSION_TOKEN__", token), 200, {"Content-Type": "text/html; charset=utf-8"}

    @app.get("/manifest.webmanifest")
    def manifest():
        # Lets a phone add Job Agent to its home screen like an app.
        return jsonify(name="Job Agent", short_name="Job Agent", start_url="/", scope="/", display="standalone",
                       background_color="#0e0f11", theme_color="#0e0f11", icons=[
                           {"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
                           {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"}]), 200, {
                           "Content-Type": "application/manifest+json"}

    def phone_controller():
        access = app.config.get("PHONE_ACCESS")
        if access is None:
            raise ValueError("Phone access is available in the desktop app.")
        return access

    @app.route("/api/phone", methods=["GET", "POST"])
    def phone():
        pc_only("Managing phone access")
        access = phone_controller()
        if request.method == "POST":
            return jsonify(access.enable() if body().get("enabled") is True else access.disable())
        return jsonify(access.status())

    @app.post("/api/phone/code")
    def phone_code():
        pc_only("Managing phone access")
        return jsonify(phone_controller().new_code())

    @app.delete("/api/phone/devices/<device_id>")
    def phone_device(device_id):
        pc_only("Managing phone access")
        return jsonify(phone_controller().remove(_text(device_id, "Device", 40)))

    @app.post("/api/phone/pair")
    def phone_pair():
        if not g.phone:
            raise ValueError("Pair from the phone.")
        value = body()
        try:
            token = phone_controller().pair(_text(value.get("code", ""), "Pairing code", 20),
                                            _text(value.get("name", ""), "Device name", 200))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        return jsonify(token=token)

    @app.get("/assets/<path:filename>")
    def asset(filename):
        # Only shipped UI assets are reachable; private data is outside this tree.
        if Path(filename).suffix.lower() not in {".js", ".css", ".svg", ".woff2", ".png", ".ico"}:
            return jsonify(error="Asset not found."), 404
        return send_from_directory(assets, filename)

    def _platform():
        return "windows" if sys.platform == "win32" else "linux" if sys.platform.startswith("linux") else sys.platform

    @app.get("/api/bootstrap")
    def bootstrap():
        from .storage import STATUS_ORDER as STATUSES
        from .market import provider_catalog
        from . import __version__
        return jsonify(profile=service.read_profile(data_dir), settings=service.read_settings(data_dir),
                       appearance=_appearance(data_dir), job_sites=provider_catalog(), version=__version__,
                       update_check=bool(app.config.get("UPDATE_CHECK")),
                       countries=COUNTRIES, statuses=STATUSES, catalog=company_catalog(), boards=job_board_catalog(),
                       gmail=gmail.connection_status(data_dir), collection=service.read_collection_report(data_dir),
                       adzuna=adzuna_status(data_dir), ai=cloud_ai.status(data_dir),
                       client={"phone": bool(g.phone), "device": (g.device or {}).get("name", "")},
                       platform=_platform())

    @app.get("/api/jobs")
    def jobs():
        def number(name, default):
            value = request.args.get(name, str(default))
            if not value.isdecimal() or len(value) > 7:
                raise ValueError("Page offset and size must be whole numbers.")
            return int(value)
        result = service.list_page(
            data_dir, view=request.args.get("view", "discover"), query=request.args.get("query", ""),
            status=request.args.get("status", ""), country=request.args.get("country", ""),
            experience=request.args.get("experience") or None, sort=request.args.get("sort", "match"),
            offset=number("offset", 0), limit=number("limit", 200), posted=number("posted", 0),
            min_score=number("min_score", 0), remote=request.args.get("remote") == "1")
        # Descriptions, raw provider JSON and full match evidence are loaded
        # only for the selected vacancy; cards need just these summary fields.
        jobs = [{**{key: job.get(key) for key in _LIST_FIELDS if key in job}, "match": _list_match(job["match"])}
                for job in result["jobs"]]
        return jsonify(jobs=jobs, summary=result["summary"])

    @app.get("/api/discovery/coverage")
    def coverage():
        with state.lock:
            return jsonify(service.discovery_coverage(data_dir, request.args.get("country", "")))

    @app.get("/api/jobs/<int:identifier>")
    def job(identifier):
        with state.lock:
            value = service.get_vacancy(data_dir, identifier)
            with JobStore(data_dir / "vacancies.db") as store:
                deliveries = store.deliveries(identifier)
                insights = store.insights(identifier)
            return jsonify(job=value, letters=service.draft_history(data_dir, identifier), preparations=histories(identifier),
                           deliveries=deliveries, insights=insights, mail=service.mail_history(data_dir, value))

    @app.post("/api/jobs")
    def import_job():
        identifier, created = service.import_vacancy(data_dir, body())
        return jsonify(id=identifier, created=created)

    @app.post("/api/jobs/<int:identifier>/stage")
    def stage(identifier):
        # A quick mark from the list: only the stage changes.
        service.get_vacancy(data_dir, identifier)
        service.update_stage(data_dir, identifier, _text(body().get("status"), "Status", 50))
        return jsonify(ok=True, status=service.get_vacancy(data_dir, identifier)["status"])

    @app.post("/api/jobs/<int:identifier>/workflow")
    def workflow(identifier):
        service.get_vacancy(data_dir, identifier)
        value = body()
        service.update_workflow(data_dir, identifier, _text(value.get("status"), "Status", 50), _text(value.get("notes", ""), "Notes"))
        return jsonify(ok=True)

    @app.route("/api/profile", methods=["GET", "PUT"])
    def profile():
        if request.method == "PUT":
            service.save_profile(data_dir, body())
        return jsonify(service.read_profile(data_dir))

    @app.route("/api/settings", methods=["GET", "PUT"])
    def settings():
        with state.lock:
            if request.method == "PUT":
                value = body()
                _text(value.get("active_country", ""), "Country", 2)
                if not isinstance(value.get("sources"), list):
                    raise ValueError("Settings need a sources list.")
                for source in value["sources"]:
                    _text(_object(source, "Source").get("type"), "Source type", 50)
                service.save_settings(data_dir, value)
            return jsonify(service.read_settings(data_dir))

    @app.route("/api/appearance", methods=["GET", "PUT"])
    def appearance():
        with state.lock:
            values = _appearance(data_dir)
            if request.method == "PUT":
                value = body()
                theme = None
                layout = {"quick_marks", "sidebar", "list_width", "palette"}
                if "theme" in value or not layout & set(value):
                    theme = _text(value.get("theme"), "Theme", 10)
                    if theme not in {"light", "dark"}:
                        raise ValueError("Choose a light or dark theme.")
                    values["theme"] = theme
                if "quick_marks" in value:
                    values["quick_marks"] = _quick_marks(value["quick_marks"])
                if "sidebar" in value:
                    if value["sidebar"] not in SIDEBAR_MODES:
                        raise ValueError("Choose auto, collapsed or expanded for the side panel.")
                    values["sidebar"] = value["sidebar"]
                if "palette" in value:
                    if value["palette"] not in PALETTES:
                        raise ValueError("Choose one of the color styles.")
                    values["palette"] = value["palette"]
                if "list_width" in value:
                    if not _list_width_ok(value["list_width"]):
                        raise ValueError("List width must be between 320 and 4000 pixels.")
                    values["list_width"] = value["list_width"]
                service._write_json(data_dir / "appearance.json", values)
                hook = app.config.get("THEME_CHANGED")
                if hook is not None and theme is not None:
                    try:
                        hook(theme)  # Native title bar colour; cosmetic only.
                    except Exception:
                        app.logger.exception("Could not update the window theme")
            return jsonify(values)

    @app.route("/api/auto-apply", methods=["GET", "PUT"])
    def auto_apply_settings():
        if request.method == "PUT":
            rules = _object(body(), "Auto-apply settings")
            if rules.get("mode") == "send" and auto_apply.read_rules(data_dir)["mode"] != "send":
                pc_only("Turning on automatic sending")
            with state.lock:
                auto_apply.save_rules(data_dir, rules)
        return jsonify(auto_apply.queue(data_dir))

    @app.post("/api/auto-apply/preview")
    def auto_apply_preview():
        return jsonify(auto_apply.preview(data_dir, _object(body(), "Auto-apply settings")))

    @app.post("/api/auto-apply/items/<int:identifier>")
    def auto_apply_item(identifier):
        status = _text(body().get("status"), "Status", 20)
        with state.lock:
            return jsonify(auto_apply.update_item(data_dir, identifier, status))

    @app.route("/api/adzuna-key", methods=["POST", "DELETE"])
    def adzuna_key():
        pc_only("Changing the Adzuna key")
        # The key is checked against Adzuna outside the lock: one request.
        if request.method == "DELETE":
            with state.lock:
                return jsonify(service.delete_adzuna_key(data_dir))
        value = _object(body())
        return jsonify(service.save_adzuna_key(data_dir, _text(value.get("app_id", ""), "Application ID", 64),
                                               _text(value.get("app_key", ""), "Application key", 128)))

    @app.route("/api/ai", methods=["GET", "PUT"])
    def ai_settings():
        with state.lock:
            if request.method == "PUT":
                return jsonify(cloud_ai.save_settings(data_dir, _object(body(), "AI settings")))
            return jsonify(cloud_ai.status(data_dir))

    @app.route("/api/ai/keys/<provider>", methods=["POST", "DELETE"])
    def ai_key(provider):
        pc_only("Adding or removing an AI provider's API key")
        if provider not in cloud_ai.PROVIDERS:
            raise ValueError("Choose Claude, ChatGPT, Gemini or DeepSeek.")
        if request.method == "DELETE":
            with state.lock:
                return jsonify(cloud_ai.delete_key(data_dir, provider))
        # The key is checked with the provider outside the lock: one free request.
        return jsonify(cloud_ai.save_key(data_dir, provider, _text(_object(body()).get("key", ""), "API key", 400)))

    @app.route("/api/mail-applications", methods=["GET", "DELETE"])
    def mail_applications():
        with state.lock:
            if request.method == "DELETE":
                return jsonify(service.forget_mail(data_dir))
            return jsonify(service.mail_overview(data_dir))

    @app.post("/api/mail-applications/stages")
    def mail_stages():
        items = _object(body()).get("items")
        if not isinstance(items, list):
            raise ValueError("Choose the stages to update.")
        clean = []
        for item in items:
            item = _object(item, "Stage")
            clean.append({"job_id": _job_id(item.get("job_id")), "status": _text(item.get("status"), "Status", 20)})
        with state.lock:
            return jsonify(service.apply_mail_stages(data_dir, clean))

    @app.post("/api/mail-applications/add")
    def mail_add():
        message_id = _text(_object(body()).get("message_id"), "Message", 200)
        with state.lock:
            return jsonify(service.add_mail_application(data_dir, message_id))

    @app.get("/api/chats")
    def chats():
        return jsonify(chats=service.list_chats(data_dir))

    @app.route("/api/chats/<int:chat_id>", methods=["GET", "PATCH", "DELETE"])
    def chat(chat_id):
        if request.method == "DELETE":
            return jsonify(deleted=service.delete_chat(data_dir, chat_id))
        if request.method == "PATCH":
            value, changes = _object(body()), {}
            if "use_profile" in value:
                if not isinstance(value["use_profile"], bool):
                    raise ValueError("Choose whether the chat uses your profile.")
                changes["use_profile"] = value["use_profile"]
            if "job_id" in value:
                changes["job_id"] = None if value["job_id"] is None else _job_id(value["job_id"])
            if "title" in value:
                changes["title"] = _text(value["title"], "Title", 120).strip() or "Chat"
            return jsonify(service.update_chat(data_dir, chat_id, changes))
        return jsonify(service.get_chat(data_dir, chat_id))

    @app.post("/api/country")
    def country():
        with state.lock:
            return jsonify(service.select_country(data_dir, _text(body().get("country", ""), "Country", 2)))

    @app.post("/api/sources/add")
    def add_sources():
        value = body()
        with state.lock:
            return jsonify(service.add_catalog_sources(data_dir, value.get("ids"), value.get("country", "")))

    @app.post("/api/jobs/<int:identifier>/letter")
    def save_letter(identifier):
        service.get_vacancy(data_dir, identifier)
        content = _text(body().get("content"), "Cover letter")
        with state.lock:
            result = service.save_edited_letter(data_dir, identifier, content)
            state.remember_edit("letter", identifier, content)
        return jsonify(id=result)

    @app.post("/api/jobs/<int:identifier>/application")
    def save_application(identifier):
        service.get_vacancy(data_dir, identifier)
        value = state.resolve(body(), identifier)
        with state.lock:
            result = service.save_application(data_dir, identifier, value)
            state.remember_edit("application", identifier, value)
            state.changed(identifier)
        return jsonify(id=result, payload=state.expose(value, identifier))

    @app.post("/api/tasks")
    def start_task():
        value = body()
        action = _text(value.get("action"), "Action", 50)
        if action == "gmail-connect":
            pc_only("Connecting Gmail (Google's sign-in opens in a browser)")
        if action == "shortcuts":
            pc_only("Adding desktop shortcuts")
        if action in {"letter", "questions", "answers", "analyze", "interview"}:
            identifier = _job_id(value.get("job_id"))
            service.get_vacancy(data_dir, identifier)
        if action == "collect":
            def callback(progress):
                report = service.collect(data_dir, progress=progress)
                try:
                    report["auto_apply"] = auto_apply.run(data_dir, progress=progress, trigger="refresh")
                except Exception as exc:  # Collection succeeded; auto-apply reports its own problem.
                    app.logger.exception("Auto-apply after refresh failed")
                    report["auto_apply"] = {"error": str(exc)}
                return report
        elif action == "auto-apply":
            callback = lambda progress: auto_apply.run(data_dir, progress=progress, trigger="manual")
        elif action == "market-search":
            query = _text(value.get("query"), "Search", 120)
            market_country = _text(value.get("country", ""), "Country", 2)
            callback = lambda progress: service.market_search(data_dir, query, market_country, progress=progress)
        elif action == "rematch":
            callback = lambda progress: service.refresh_matches(data_dir, progress=progress)
        elif action == "load-details":
            identifier = _job_id(value.get("job_id"))
            def callback(progress):
                job = service.load_details(data_dir, identifier)
                with state.lock:
                    state.changed(identifier)
                return {"id": identifier, "has_description": bool(job.get("description"))}
        elif action == "letter":
            revision = state.edit_revision("letter", identifier)
            def callback(progress):
                result = service.write_letter(data_dir, identifier, persist=False, progress=progress)
                with state.lock:
                    metadata = result.pop("draft_metadata")
                    with JobStore(data_dir / "vacancies.db") as store:
                        result["id"] = store.save_draft(identifier, result["cover_letter"], **metadata)
                    state.preserve_newer_edit("letter", identifier, revision)
                return result
        elif action == "questions":
            manual = _text(value.get("manual_text", ""), "Questions")
            revision = state.edit_revision("application", identifier)
            def callback(progress):
                result = service.discover_application(data_dir, identifier, manual)
                with state.lock:
                    service.save_application(data_dir, identifier, result)
                    state.preserve_newer_edit("application", identifier, revision)
                    state.changed(identifier)
                return state.expose(result, identifier)
        elif action == "answers":
            form = copy.deepcopy(_object(value.get("form"), "Form"))
            from .application_forms import validate_form
            validate_form(form)
            revision = state.edit_revision("application", identifier)
            def callback(progress):
                result = service.prepare_application(data_dir, identifier, form, persist=False, progress=progress)
                note = result.pop("performance_note", None)  # Advice, not application data.
                with state.lock:
                    service.save_application(data_dir, identifier, result)
                    state.preserve_newer_edit("application", identifier, revision)
                    state.changed(identifier)
                exposed = state.expose(result, identifier)
                if note:
                    exposed["performance_note"] = note
                return exposed
        elif action == "analyze":
            callback = lambda progress: service.analyze_job(data_dir, identifier, progress=progress)
        elif action == "interview":
            callback = lambda progress: service.prepare_interview(data_dir, identifier, progress=progress)
        elif action == "reply":
            email = _text(value.get("email"), "Email", 20000)
            goal = _text(value.get("goal", ""), "What to say", 1000)
            language = _text(value.get("language", ""), "Language", 80)
            reply_job = None if value.get("job_id") in (None, "") else _job_id(value.get("job_id"))
            callback = lambda progress: service.draft_reply(data_dir, email, goal=goal, job_id=reply_job,
                                                            language=language, progress=progress)
        elif action == "chat":
            message = _text(value.get("message"), "Message", 10000)
            chat_id = None if value.get("chat_id") in (None, "") else _job_id(value.get("chat_id"))
            chat_job = None if value.get("job_id") in (None, "") else _job_id(value.get("job_id"))
            use_profile = value.get("use_profile", True)
            if not isinstance(use_profile, bool):
                raise ValueError("Choose whether the chat uses your profile.")
            def callback(progress):
                return service.send_chat(data_dir, message, chat_id=chat_id, job_id=chat_job, use_profile=use_profile,
                                         on_text=lambda text: progress("", partial=text), progress=progress)
        elif action == "mail-scan":
            days = value.get("days", 365)
            if not isinstance(days, int) or isinstance(days, bool):
                raise ValueError("Choose how far back to read your email.")
            callback = lambda progress: service.scan_mail(data_dir, days=days, progress=progress)
        elif action == "mail-ai":
            callback = lambda progress: service.ai_read_mail(data_dir, progress=progress)
        elif action == "gmail-ai-read":
            message_ids = value.get("message_ids")
            if not isinstance(message_ids, list) or not message_ids or len(message_ids) > 10 or \
                    any(not isinstance(item, str) or not item.isascii() or len(item) > 200 for item in message_ids):
                raise ValueError("Choose up to 10 emails to read with AI.")
            callback = lambda progress: service.ai_read_alerts(data_dir, message_ids, progress=progress)
        elif action == "ai-models":
            provider = _text(value.get("provider"), "Provider", 20)
            callback = lambda progress: {"provider": provider, "models": cloud_ai.list_models(data_dir, provider)}
        elif action == "suggest-profile":
            cv_text = _text(value.get("cv_text"), "CV")
            callback = lambda progress: service.suggest_profile(data_dir, cv_text, progress=progress)
        elif action == "models":
            callback = lambda progress: {"models": service.available_models()}
        elif action == "setup-status":
            callback = lambda progress: runtime_setup.setup_status(service.read_settings(data_dir)["model"])
        elif action == "start-ollama":
            callback = lambda progress: {"message": runtime_setup.start_ollama()}
        elif action == "install-pdf":
            callback = lambda progress: {"message": runtime_setup.install_pdf_support()}
        elif action == "download-model":
            model = service.read_settings(data_dir)["model"]
            callback = lambda progress: {"models": runtime_setup.download_model(model, progress=progress)}
        elif action == "import-url":
            url = _text(value.get("url"), "Job URL", 5000)
            def callback(progress):
                from .sources import fetch_job_url
                jobs = fetch_job_url(url)
                results = [service.import_vacancy(data_dir, job) for job in jobs]
                return {"ids": [item[0] for item in results], "created": sum(item[1] for item in results)}
        elif action == "gmail-fetch":
            query = _text(value.get("query", gmail.DEFAULT_QUERY), "Gmail query", 5000)
            page_token = _text(value.get("page_token", ""), "Page token", 5000)
            callback = lambda progress: gmail.fetch_candidates(data_dir, service.read_profile(data_dir), query=query, page_token=page_token)
        elif action == "gmail-connect":
            with state.lock:
                upload = state.uploads.get(value.get("upload_id")) if isinstance(value.get("upload_id"), str) else None
            if not upload or upload["kind"] != "gmail":
                raise ValueError("Choose the downloaded Gmail desktop credentials JSON file.")
            path = upload["path"]
            cancel = threading.Event()
            def callback(progress):
                progress("Complete the read-only Gmail connection in your browser.")
                try:
                    if cancel.is_set():
                        raise ValueError("Gmail connection cancelled. Your existing connection was kept.")
                    return gmail.connect(data_dir, path, cancel_event=cancel)
                finally:
                    try:
                        path.unlink(missing_ok=True)
                    finally:
                        with state.lock:
                            if state.gmail_connect_cancel is cancel:
                                state.gmail_connect_cancel = None
        elif action == "gmail-disconnect":
            callback = lambda progress: gmail.disconnect(data_dir)
        elif action == "shortcuts":
            def callback(progress):
                from .windows_integration import _IS_LINUX, create_shortcuts
                created = create_shortcuts()
                if _IS_LINUX:
                    return {"message": f"Added Personal Job Agent to the applications menu{' and the desktop' if len(created) > 1 else ''}. Add it to your favourites or dock from there if you like."}
                return {"message": f"Added {len(created)} shortcuts: Start menu and desktop. Pin the app from the Start menu if you like."}
        else:
            raise ValueError("Choose a supported background action.")
        key = ("application", identifier) if action in {"questions", "answers"} else (action, identifier if action in {"letter", "load-details", "analyze", "interview"} else None)
        if action == "chat":
            key = ("chat", chat_id) if chat_id is not None else None
        if action == "market-search":
            key = ("collect", None)  # One network-wide search at a time.
        if action in {"gmail-connect", "gmail-disconnect", "gmail-fetch", "mail-scan", "mail-ai", "gmail-ai-read"}:
            key = ("gmail-account", None)
        if action == "gmail-connect":
            with state.lock:
                if state.gmail_connect_cancel is not None:
                    raise ValueError("A Gmail connection is already running. Finish or cancel it first.")
                state.gmail_connect_cancel = cancel
                try:
                    return jsonify(state.task(callback, key=key)), 202
                except Exception:
                    state.gmail_connect_cancel = None
                    raise
        return jsonify(state.task(callback, key=key)), 202

    @app.get("/api/tasks/<identifier>")
    def task_status(identifier):
        with state.lock:
            result = copy.deepcopy(state.tasks.get(identifier))
        if result is None:
            return jsonify(error="This action is no longer available."), 404
        return jsonify(result)

    @app.post("/api/upload")
    def upload():
        kind, file = request.form.get("kind"), request.files.get("file")
        extensions = {"cv": {".txt", ".md", ".docx", ".pdf"}, "eml": {".eml"}, "gmail": {".json"},
                      "attachment": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".png", ".jpg", ".jpeg"}}
        if kind not in extensions or file is None or not file.filename:
            raise ValueError("Choose a file and its import type.")
        if kind == "gmail":
            pc_only("Setting up Gmail")
        original_name = file.filename.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(original_name).suffix.lower()
        if suffix not in extensions[kind]:
            raise ValueError("This file type is not supported for this import.")
        # Cyrillic-only and other Unicode stems can disappear during Werkzeug's
        # ASCII sanitization. Keep their recognized extension and a safe fallback.
        stem = secure_filename(original_name[:-len(suffix)]).strip(".")[:80] or "document"
        name = stem + suffix
        limit = {"cv": 15, "eml": 10, "gmail": 1, "attachment": 10}[kind] * 1024 * 1024
        content = file.stream.read(limit + 1)
        if not content or len(content) > limit:
            raise ValueError(f"Choose a nonempty file smaller than {limit // (1024 * 1024)} MB.")
        if kind in {"cv", "eml"}:
            with tempfile.TemporaryDirectory(prefix="job-agent-import-") as directory:
                path = Path(directory) / name
                path.write_bytes(content)
                return jsonify(text=service.import_cv_text(path)) if kind == "cv" else jsonify(candidates=gmail.import_eml(path, service.read_profile(data_dir)))
        identifier = secrets.token_urlsafe(24)
        directory = (data_dir / "uploads" / identifier) if kind == "attachment" else Path(state.credentials.name) / identifier
        directory.mkdir(parents=True)
        path = directory / name
        path.write_bytes(content)
        if kind == "gmail":
            try:
                gmail._client_credentials(path)
            except Exception:
                path.unlink(missing_ok=True)
                raise
        with state.lock:
            state.uploads[identifier] = {"path": path, "kind": kind}
        return jsonify(upload_id=identifier, name=name, size=len(content))

    @app.post("/api/gmail/import")
    def import_emails():
        return jsonify(service.import_email_candidates(data_dir, body().get("candidates")))

    @app.post("/api/gmail/cancel")
    def cancel_gmail():
        with state.lock:
            cancel = state.gmail_connect_cancel
            if cancel is not None:
                cancel.set()
        return jsonify(ok=True, cancel_requested=cancel is not None)

    @app.post("/api/delivery/preview")
    def preview():
        pc_only("Review & send (the employer's form opens in a browser window)")
        value = body()
        identifier = _job_id(value.get("job_id"))
        job = service.get_vacancy(data_dir, identifier)
        if not job.get("is_active", True):
            raise ValueError("This vacancy has been withdrawn.")
        payload = state.resolve(value.get("payload"), identifier)
        from .application_forms import validate_form
        validate_form(payload.get("form"))
        with state.lock:
            if len(state.previews) >= 4:
                raise ValueError("Close an existing browser preview before opening another.")
            preview_id = secrets.token_urlsafe(24)
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reviewed-delivery")
            entry = {"executor": executor, "session": None, "preview": None, "job_id": identifier,
                     "revision": state.revisions.get(identifier, 0), "attempted": False, "closed": False}
            state.previews[preview_id] = entry
        def prepare(progress):
            progress("Opening and filling the supported employer form for your review…")
            session = None
            try:
                session = BrowserApplicationSession()
                entry["session"] = session
                result = session.prepare(payload["form"], payload.get("answers", []), payload.get("attachments", {}))
                with state.lock:
                    entry["preview"] = copy.deepcopy(result)
                return {"preview_id": preview_id, "preview": result}
            except Exception:
                try:
                    if session is not None:
                        session.close()
                finally:
                    with state.lock:
                        state.previews.pop(preview_id, None)
                    executor.shutdown(wait=False)
                raise
        try:
            return jsonify(state.task(prepare, executor=executor)), 202
        except Exception:
            state.previews.pop(preview_id, None)
            executor.shutdown(wait=False)
            raise

    @app.post("/api/delivery/<preview_id>/send")
    def send(preview_id):
        value = body()
        with state.lock:
            entry = state.previews.get(preview_id)
            if not entry or entry["closed"] or entry["attempted"] or not entry["preview"]:
                raise ValueError("Prepare and review a new application before sending.")
            supplied = value.get("token")
            if not _same_token(supplied, entry["preview"]["token"]):
                raise ValueError("This review token does not match the application preview.")
            if state.revisions.get(entry["job_id"], 0) != entry["revision"]:
                raise ValueError("The application was edited after this preview. Prepare and review it again.")
            def deliver(progress):
                with state.lock:
                    if entry["closed"] or state.closing:
                        raise ValueError("This browser preview was closed before sending. No application was sent.")
                    if state.revisions.get(entry["job_id"], 0) != entry["revision"]:
                        raise ValueError("The application was edited before sending. Prepare and review it again.")
                progress("Sending the exact application you reviewed, once…")
                return service.send_reviewed_application(data_dir, entry["job_id"], entry["session"], entry["preview"])
            result = state.task(deliver, executor=entry["executor"])
            entry["attempted"] = True
        return jsonify(result), 202

    @app.post("/api/delivery/<preview_id>/close")
    def close_preview(preview_id):
        with state.lock:
            entry = state.previews.pop(preview_id, None)
            if entry:
                entry["closed"] = True
                entry["executor"].submit(lambda: entry["session"].close() if entry["session"] else None)
                entry["executor"].shutdown(wait=False)
        return jsonify(ok=True)

    return app


def close_resources(app: Flask) -> None:
    """Stop accepting work and close each browser on its owning worker."""
    state = app.extensions["local_state"]
    with state.lock:
        if state.closing:
            return
        state.closing = True
        if state.gmail_connect_cancel is not None:
            state.gmail_connect_cancel.set()
        for entry in state.previews.values():
            entry["closed"] = True
            entry["executor"].submit(lambda entry=entry: entry["session"].close() if entry["session"] else None)
            entry["executor"].shutdown(wait=False)
        state.previews.clear()
    state.worker.shutdown(wait=False, cancel_futures=True)
    state.credentials.cleanup()
