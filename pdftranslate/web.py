"""Web app for a small team: upload a PDF, translate it, correct it, download it.

    PDFTRANSLATE_PASSWORD=... GEMINI_API_KEY=... pdftranslate web

Everyone with the password shares the documents, the glossary and the translation
memory. The API key stays on the server. Settings (environment variables):

    PDFTRANSLATE_PASSWORD    the team's password, 12 characters or more (required)
    PDFTRANSLATE_PROVIDER    gemini (default), openrouter or local
    GEMINI_API_KEY / OPENROUTER_API_KEY
    PDFTRANSLATE_MODEL       model name (default: chosen automatically)
    PDFTRANSLATE_SERVER      address of the model server, for the provider "local"
    PDFTRANSLATE_MODEL_SERVICE   systemd user service that runs the local model: started
                             when a document arrives, stopped after 10 idle minutes
    PDFTRANSLATE_HTTPS=1     the site is served over HTTPS by a proxy in front of it
    PDFTRANSLATE_KEEP_HOURS  documents are deleted after this time (default 24)
    PDFTRANSLATE_MAX_MB, PDFTRANSLATE_MAX_PAGES    upload limits (default 50 and 60)
"""
import argparse
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

from . import termbase
from .providers import PROVIDERS, local_ok

LANGUAGES = {"Arabic": "AR", "Chinese": "ZH", "Dutch": "NL", "English": "EN", "French": "FR",
             "German": "DE", "Greek": "EL", "Italian": "IT", "Japanese": "JA", "Polish": "PL",
             "Portuguese": "PT", "Russian": "RU", "Spanish": "ES", "Turkish": "TR"}
JOB_ID = re.compile(r"[0-9a-f]{32}")
JOB_TIMEOUT = 3600
LOGIN_WINDOW, LOGIN_TRIES = 900, 10      # wrong passwords per address in 15 minutes
MAX_WAITING = 20
MODEL_IDLE, MODEL_START = 600, 240       # seconds


class ModelService:
    """Runs the local model only while there is work, to leave the GPU free. A model that
    somebody else started is used, but never stopped."""

    def __init__(self, unit, server):
        self.unit, self.server = unit, server
        self.started = bool(unit)        # it may still run from before a restart of the web app

    def _systemctl(self, verb):
        subprocess.run(["systemctl", "--user", verb, self.unit], check=True, timeout=120)

    def ensure(self):
        if not self.unit or local_ok(self.server):
            return True
        self.started = True
        self._systemctl("start")
        end = time.time() + MODEL_START
        while time.time() < end:
            if local_ok(self.server):
                return True
            time.sleep(2)
        return False

    def idle(self):
        if self.started:
            self.started = False
            self._systemctl("stop")


class Jobs:
    """The documents on disk (one folder each) and the thread that translates them, one
    at a time: they share one API key and its rate limit."""

    def __init__(self, root, keep_hours=24):
        self.root, self.keep = root, keep_hours * 3600
        os.makedirs(root, mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        self.queue = queue.Queue()
        self.running = None              # (job id, process)
        self.model = ModelService(None, None)

    def start(self):
        for job in reversed(self.all()):           # interrupted by a restart: do them again
            if job["status"] in ("waiting", "running"):
                self.submit(job["id"])
        threading.Thread(target=self._work, daemon=True).start()
        threading.Thread(target=self._clean, daemon=True).start()

    def path(self, jid, *name):
        return os.path.join(self.root, jid, *name)

    def get(self, jid):
        if not JOB_ID.fullmatch(jid):
            return None
        try:
            with open(self.path(jid, "job.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def update(self, jid, **values):
        with self.lock:
            job = self.get(jid)
            if job is None:              # deleted meanwhile
                return
            job.update(values)
            self._write(job)

    def _write(self, job):
        tmp = self.path(job["id"], "job.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        os.replace(tmp, self.path(job["id"], "job.json"))

    def all(self):
        jobs = [self.get(d) for d in os.listdir(self.root)]
        return sorted((j for j in jobs if j), key=lambda j: -j["created"])

    def create(self, upload, **values):
        jid = secrets.token_hex(16)
        os.mkdir(self.path(jid), mode=0o700)
        upload.save(self.path(jid, "source.pdf"))
        self._write(dict(values, id=jid, created=time.time(), status="waiting", progress=0, message=""))
        self.submit(jid)
        return jid

    def submit(self, jid):
        self.update(jid, status="waiting", progress=0, message="")
        self.queue.put(jid)

    def delete(self, jid):
        with self.lock:
            if self.running and self.running[0] == jid:
                self.running[1].kill()
            shutil.rmtree(self.path(jid), ignore_errors=True)

    def _work(self):
        while True:
            try:
                jid = self.queue.get(timeout=MODEL_IDLE)
            except queue.Empty:
                try:
                    self.model.idle()
                except (OSError, subprocess.SubprocessError) as e:
                    print(f"stopping the model: {e}", file=sys.stderr, flush=True)
                continue
            try:
                if self.get(jid) is None:
                    continue
                self.update(jid, message="Starting the model.")
                if self.model.ensure():
                    self.update(jid, message="")
                    self._run(jid)
                else:
                    self.update(jid, status="failed", message="The model did not start.")
            except Exception as e:       # keep the thread alive for the next document
                print(f"job {jid}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                self.update(jid, status="failed", message="Something went wrong on the server.")

    def _run(self, jid):
        env = {k: v for k, v in os.environ.items() if k != "PDFTRANSLATE_PASSWORD"}
        env["PYTHONIOENCODING"] = "utf-8"
        with self.lock:
            if self.get(jid) is None:
                return
            self.update(jid, status="running")
            proc = subprocess.Popen([sys.executable, "-m", "pdftranslate.webjob", self.path(jid)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                    encoding="utf-8", errors="replace")
            self.running = (jid, proc)
        timer = threading.Timer(JOB_TIMEOUT, proc.kill)
        timer.start()
        lines, crash = [], False
        try:
            for line in proc.stdout:
                line = hide_keys(line.strip())
                if not line:
                    continue
                lines = (lines + [line])[-60:]
                crash = crash or line.startswith("Traceback")
                m = re.match(r"translated (\d+)%", line)
                if m:
                    self.update(jid, progress=min(99, int(m.group(1))), message="")
                elif "waiting" in line and "HTTP" in line:
                    self.update(jid, message="The translation service is busy; trying again shortly.")
            code = proc.wait()
        finally:
            timed_out = not timer.is_alive()
            timer.cancel()
            with self.lock:
                self.running = None
        if code == 0:
            self.update(jid, status="done", progress=100, message="")
            return
        print(f"job {jid} failed:\n  " + "\n  ".join(lines), file=sys.stderr, flush=True)
        self.update(jid, status="failed", message=(
            "This took too long and was stopped." if timed_out else
            "Something in this PDF could not be handled. The details are in the server's log." if crash or not lines else
            next((ln for ln in lines if ln.startswith("stopped:")), lines[-1])[:400]))

    def clean(self):
        for job in self.all():
            if time.time() - job["created"] > self.keep and job["status"] not in ("waiting", "running"):
                self.delete(job["id"])

    def _clean(self):
        while True:
            try:
                self.clean()
            except OSError as e:
                print(f"cleaning: {e}", file=sys.stderr, flush=True)
            time.sleep(600)


def hide_keys(text):
    for p in PROVIDERS.values():
        for name in p["env"]:
            if os.environ.get(name):
                text = text.replace(os.environ[name], "***")
    return text


def secret_key(path):
    """The key that signs the login cookies, kept so that a restart logs nobody out."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(path, "rb") as f:
            return f.read()
    with os.fdopen(fd, "wb") as f:
        key = secrets.token_bytes(32)
        f.write(key)
    return key


def settings_error():
    if len(os.environ.get("PDFTRANSLATE_PASSWORD", "")) < 12:
        return "Set PDFTRANSLATE_PASSWORD to a password of 12 characters or more."
    provider = os.environ.get("PDFTRANSLATE_PROVIDER", "gemini")
    if provider != "local" and provider not in PROVIDERS:
        return f"PDFTRANSLATE_PROVIDER must be local, {' or '.join(PROVIDERS)}."
    if provider != "local" and not any(os.environ.get(n) for n in PROVIDERS[provider]["env"]):
        return f"Set {PROVIDERS[provider]['env'][0]} (get a key at {PROVIDERS[provider]['signup']})."
    return None


def create_app(data=None, start=True):
    problem = settings_error()
    if problem:
        raise SystemExit(problem)
    data = data or os.path.join(termbase.DATA, "web")
    os.makedirs(data, mode=0o700, exist_ok=True)
    password = os.environ["PDFTRANSLATE_PASSWORD"]
    provider = os.environ.get("PDFTRANSLATE_PROVIDER", "gemini")
    https = os.environ.get("PDFTRANSLATE_HTTPS") == "1"

    app = Flask(__name__)
    app.secret_key = secret_key(os.path.join(data, "secret.key"))
    app.config.update(
        MAX_CONTENT_LENGTH=int(os.environ.get("PDFTRANSLATE_MAX_MB", "50")) * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=5 * 1024 * 1024, MAX_FORM_PARTS=20000,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=https,
        PERMANENT_SESSION_LIFETIME=7 * 86400)
    if https:                            # exactly one proxy (Caddy, nginx) in front
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    jobs = app.jobs = Jobs(os.path.join(data, "jobs"), float(os.environ.get("PDFTRANSLATE_KEEP_HOURS", "24")))
    if provider == "local":
        jobs.model = ModelService(os.environ.get("PDFTRANSLATE_MODEL_SERVICE"),
                                  os.environ.get("PDFTRANSLATE_SERVER", "http://127.0.0.1:8080"))
    # in the cookie: changes with the password, which logs everybody out
    token = hmac.new(app.secret_key, password.encode(), hashlib.sha256).hexdigest()
    failures, failures_lock = {}, threading.Lock()

    @app.before_request
    def guard():
        if request.method == "POST":     # no other site may post here with a user's cookie
            origin = urlsplit(request.headers.get("Origin") or request.headers.get("Referer") or "")
            if origin.netloc != request.host:
                abort(403)
        if request.endpoint in ("login", "static", "health"):
            return None
        if not hmac.compare_digest(str(session.get("token", "")), token):
            return redirect(url_for("login"))
        return None

    @app.after_request
    def headers(r):
        r.headers["Content-Security-Policy"] = ("default-src 'self'; object-src 'none'; base-uri 'none'; "
                                                "form-action 'self'; frame-ancestors 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "same-origin"     # "no-referrer" would hide Origin too
        r.headers["X-Robots-Tag"] = "noindex"
        if request.endpoint != "static":
            r.headers["Cache-Control"] = "private, no-store"
        if https:
            r.headers["Strict-Transport-Security"] = "max-age=31536000"
        return r

    @app.context_processor
    def common():
        return {"languages": list(LANGUAGES), "logged_in": "token" in session, "keep_hours": jobs.keep / 3600,
                "service": PROVIDERS[provider]["name"] if provider in PROVIDERS else None}

    @app.errorhandler(413)
    def too_large(_):
        return render_template("message.html", text="This file is too large. The limit is "
                               f"{app.config['MAX_CONTENT_LENGTH'] // 1024 // 1024} MB."), 413

    @app.errorhandler(404)
    def missing(_):
        return render_template("message.html", text="This page or document does not exist. "
                               "Documents are deleted automatically after a while."), 404

    @app.get("/health")
    def health():
        return "ok"

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return render_template("login.html")
        now, who = time.time(), request.remote_addr
        with failures_lock:
            for k in [k for k, v in failures.items() if now - v[-1] > LOGIN_WINDOW]:
                del failures[k]
            recent = [t for t in failures.get(who, []) if now - t < LOGIN_WINDOW]
            if len(recent) >= LOGIN_TRIES:
                return render_template("login.html", error="Too many attempts. Try again in 15 minutes."), 429
            given = request.form.get("password", "")
            if not hmac.compare_digest(given.encode(), password.encode()):
                failures[who] = recent + [now]
                return render_template("login.html", error="Wrong password."), 401
            failures.pop(who, None)
        session.clear()
        session.permanent = True
        session["token"] = token
        return redirect(url_for("index"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    def job_or_404(jid):
        return jobs.get(jid) or abort(404)

    def languages_from(form):
        src, to = form.get("src", ""), form.get("to", "")
        if to not in LANGUAGES or (src and src not in LANGUAGES):
            abort(400)
        return src, to

    @app.get("/")
    def index():
        return render_template("index.html", jobs=jobs.all(), last=session.get("last", {}))

    @app.post("/jobs")
    def upload():
        src, to = languages_from(request.form)
        f = request.files.get("pdf")
        if not f or b"%PDF-" not in f.stream.read(1024):
            flash("Choose a PDF file.")
            return redirect(url_for("index"))
        f.stream.seek(0)
        if sum(j["status"] in ("waiting", "running") for j in jobs.all()) >= MAX_WAITING:
            flash("Too many documents are waiting. Try again later.")
            return redirect(url_for("index"))
        context = re.sub(r"\s+", " ", request.form.get("context", "")).strip()[:300]
        name = re.sub(r"[\x00-\x1f/\\]", "_", os.path.basename(f.filename or ""))[-120:] or "document.pdf"
        session["last"] = {"src": src, "to": to}
        jid = jobs.create(f, name=name, src=src, to=to, context=context, provider=provider)
        return redirect(url_for("show", jid=jid))

    @app.get("/jobs/<jid>")
    def show(jid):
        job, done = job_or_404(jid), {"pages": [], "texts": []}
        if job["status"] == "done":
            with open(jobs.path(jid, "texts.json"), encoding="utf-8") as f:
                done = json.load(f)
        return render_template("job.html", job=job, **done)

    @app.get("/jobs/<jid>/status")
    def status(jid):
        return jsonify({k: job_or_404(jid)[k] for k in ("status", "progress", "message")})

    @app.get("/jobs/<jid>/<any(a, b):side><int:n>.png")
    def preview(jid, side, n):
        job_or_404(jid)
        return send_from_directory(os.path.abspath(jobs.path(jid)), f"{side}{n}.png")

    @app.get("/jobs/<jid>/download")
    def download(jid):
        job = job_or_404(jid)
        if job["status"] != "done":
            abort(404)
        name = os.path.splitext(job["name"])[0] + f"_{LANGUAGES[job['to']]}.pdf"
        return send_from_directory(os.path.abspath(jobs.path(jid)), "result.pdf", as_attachment=True,
                                   download_name=name)

    @app.post("/jobs/<jid>/texts")
    def correct(jid):
        job = job_or_404(jid)
        if job["status"] != "done":
            abort(409)
        with open(jobs.path(jid, "texts.json"), encoding="utf-8") as f:
            texts = json.load(f)["texts"]
        memory, n = termbase.Memory(), 0
        try:
            for i, t in enumerate(texts):
                new = re.sub(r"\s+", " ", request.form.get(f"t{i}", "")).strip()[:20000]
                if new and new != termbase.normalize(t["translation"]):
                    memory.put(job["src"], job["to"], t["source"], new, origin=job["name"], checked=True)
                    n += 1
        finally:
            memory.db.close()
        if n:
            jobs.submit(jid)
        else:
            flash("Nothing was changed.")
        return redirect(url_for("show", jid=jid))

    @app.post("/jobs/<jid>/retry")
    def retry(jid):
        if job_or_404(jid)["status"] == "failed":
            jobs.submit(jid)
        return redirect(url_for("show", jid=jid))

    @app.post("/jobs/<jid>/delete")
    def delete(jid):
        job_or_404(jid)
        jobs.delete(jid)
        flash("The document was deleted.")
        return redirect(url_for("index"))

    @app.route("/glossary", methods=["GET", "POST"])
    def glossary():
        values = request.form if request.method == "POST" else {
            "src": request.args.get("src", "English"), "to": request.args.get("to", "French")}
        src, to = languages_from(values)
        path = termbase.default_glossary_path(src, to)
        if request.method == "POST":
            text = request.form.get("text", "").replace("\r\n", "\n").strip() + "\n"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(path + ".tmp", path)
            flash(f"Saved: {len(termbase.Glossary.load([path]))} terms.")
            return redirect(url_for("glossary", src=src, to=to))
        text = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                text = f.read()
        return render_template("glossary.html", src=src, to=to, text=text)

    if start:
        jobs.start()
    return app


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pdftranslate web", description="Web app for a small team.")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default: this computer only; put an HTTPS proxy in front)")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    from waitress import serve
    app = create_app()
    print(f"pdftranslate web: http://{a.host}:{a.port}", flush=True)
    serve(app, host=a.host, port=a.port, threads=8,
          # behind a proxy, ProxyFix needs its headers (the visitor's address, for the login limit)
          clear_untrusted_proxy_headers=os.environ.get("PDFTRANSLATE_HTTPS") != "1",
          max_request_body_size=app.config["MAX_CONTENT_LENGTH"] + 1024 * 1024)
    return 0
