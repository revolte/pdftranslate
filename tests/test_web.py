import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from pdftranslate import termbase, translate as tr

try:
    from pdftranslate import web
except ImportError:
    web = None

PASSWORD = "correct horse battery"
HERE = {"Origin": "http://localhost"}


class FakeModel(BaseHTTPRequestHandler):
    """An OpenAI-compatible server that "translates" by writing FR before each text."""

    def _send(self, body):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        self._send({"data": []})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        user = body["messages"][-1]["content"]
        texts = json.loads(user[user.index("{"):])
        self._send({"choices": [{"message": {"content": json.dumps({k: "FR " + v for k, v in texts.items()})}}]})

    def log_message(self, *a):
        pass


def pdf(*lines):
    doc = tr.pymupdf.open()
    page = doc.new_page()
    for i, t in enumerate(lines):
        page.insert_text((72, 100 + 60 * i), t, fontsize=12)
    return doc.tobytes()


@unittest.skipIf(web is None or tr.pymupdf is None, "Flask or PyMuPDF not installed")
class Web(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.addCleanup(self.model.server_close)
        self.addCleanup(self.model.shutdown)
        env = {"PDFTRANSLATE_PASSWORD": PASSWORD, "PDFTRANSLATE_PROVIDER": "local",
               "PDFTRANSLATE_SERVER": f"http://127.0.0.1:{self.model.server_port}",
               "XDG_DATA_HOME": os.path.join(self.dir, "d"), "XDG_CONFIG_HOME": os.path.join(self.dir, "c")}
        for p in (mock.patch.dict(os.environ, env),
                  mock.patch.object(termbase, "DATA", os.path.join(self.dir, "d", "pdftranslate")),
                  mock.patch.object(termbase, "CONFIG", os.path.join(self.dir, "c", "pdftranslate"))):
            p.start()
            self.addCleanup(p.stop)
        self.app = web.create_app(start=False)
        self.jobs = self.app.jobs
        self.c = self.app.test_client()

    def login(self):
        r = self.c.post("/login", data={"password": PASSWORD}, headers=HERE)
        self.assertEqual(r.status_code, 302)

    def upload(self, data, name="brochure.pdf", **form):
        form = dict({"src": "English", "to": "French", "context": ""}, **form)
        return self.c.post("/jobs", data=dict(form, pdf=(io.BytesIO(data), name)), headers=HERE)

    def run_next(self):
        self.jobs._run(self.jobs.queue.get_nowait())

    def test_everything_needs_the_password(self):
        self.login()
        jid = self.upload(pdf("Hello world")).location.rsplit("/", 1)[1]
        other = self.app.test_client()
        for url in ("/", "/glossary", f"/jobs/{jid}", f"/jobs/{jid}/status", f"/jobs/{jid}/download",
                    f"/jobs/{jid}/a1.png"):
            r = other.get(url)
            self.assertEqual((r.status_code, r.location), (302, "/login"), url)
        for url in ("/jobs", f"/jobs/{jid}/delete", f"/jobs/{jid}/texts", "/glossary"):
            self.assertEqual(other.post(url, headers=HERE).location, "/login", url)
        self.assertIsNotNone(self.jobs.get(jid))

    def test_wrong_passwords_are_limited(self):
        for _ in range(web.LOGIN_TRIES):
            self.assertEqual(self.c.post("/login", data={"password": "x"}, headers=HERE).status_code, 401)
        self.assertEqual(self.c.post("/login", data={"password": PASSWORD}, headers=HERE).status_code, 429)

    def test_login_limit_is_per_visitor_behind_a_proxy(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        env = dict(os.environ, PDFTRANSLATE_HTTPS="1")
        proc = subprocess.Popen([sys.executable, "-m", "pdftranslate", "web", "--port", str(port)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

        def login(visitor, password):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                c.request("POST", "/login", "password=" + password.replace(" ", "+"), {
                    "Content-Type": "application/x-www-form-urlencoded", "Origin": "https://pdf.test",
                    "X-Forwarded-Host": "pdf.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": visitor})
                return c.getresponse().status
            finally:
                c.close()
        for _ in range(100):
            try:
                login("192.0.2.9", "x")
                break
            except OSError:
                time.sleep(0.2)
        self.assertEqual({login("192.0.2.1", "x") for _ in range(web.LOGIN_TRIES)}, {401})
        self.assertEqual(login("192.0.2.1", PASSWORD), 429)
        self.assertEqual(login("192.0.2.2", PASSWORD), 302)

    def test_other_sites_cannot_post(self):
        self.login()
        for h in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
            self.assertEqual(self.c.post("/logout", headers=h).status_code, 403)

    def test_translate_correct_and_download(self):
        self.login()
        r = self.upload(pdf("Hello world", "Second text"), name="../My brochure.pdf", context="--output=/tmp/x")
        url = r.location
        self.assertIn(b"My brochure.pdf", self.c.get(url).data)
        self.run_next()
        self.assertEqual(self.c.get(url + "/status").json["status"], "done", self.jobs.all())
        page = self.c.get(url).data.decode()
        self.assertIn("FR Hello world", page)
        for side in "ab":
            with self.c.get(f"{url}/{side}1.png") as img:
                self.assertEqual(img.data[:4], b"\x89PNG")
        field = re.search(r'name="(t\d+)"[^>]*>FR Hello world<', page).group(1)
        self.c.post(url + "/texts", data={field: "Bonjour <b>le monde</b>"}, headers=HERE)
        self.run_next()
        self.assertIn("Bonjour &lt;b&gt;le monde", self.c.get(url).data.decode())       # escaped
        with self.c.get(url + "/download") as r:
            self.assertIn("My brochure_FR.pdf", r.headers["Content-Disposition"])
            text = tr.pymupdf.open("pdf", r.data)[0].get_text()
        self.assertIn("Bonjour", text)
        self.assertIn("FR Second", text)
        self.c.post(url + "/delete", headers=HERE)
        self.assertEqual(self.c.get(url).status_code, 404)
        self.assertEqual(os.listdir(self.jobs.root), [])

    def test_known_texts_need_no_model(self):
        src, out = os.path.join(self.dir, "x.pdf"), os.path.join(self.dir, "y.pdf")
        with open(src, "wb") as f:
            f.write(pdf("Hello world"))
        argv = [src, "--from=English", "--to=French", "--output=" + out, "--server=http://127.0.0.1:9"]
        self.assertEqual(tr.main(argv), 1)
        m = termbase.Memory()
        m.put("English", "French", "Hello world", "Bonjour", checked=True)
        m.db.close()
        self.assertEqual(tr.main(argv), 0)
        self.assertIn("Bonjour", tr.pymupdf.open(out)[0].get_text())

    def test_bad_files_fail_with_a_message(self):
        self.login()
        self.upload(b"not a pdf")
        self.assertEqual(self.jobs.all(), [])
        self.upload(b"%PDF-1.7 broken")
        self.run_next()
        job = self.jobs.all()[0]
        self.assertEqual(job["status"], "failed")
        self.assertIn("PDF", job["message"])
        self.assertNotIn("Traceback", job["message"])

    def test_crash_gives_a_clear_message(self):
        self.login()
        self.upload(pdf("Hello"))
        code = "import sys; print('Traceback (most recent call last):'); [print('line', i) for i in range(99)]; sys.exit(1)"
        real = web.subprocess.Popen
        with mock.patch.object(web.subprocess, "Popen", lambda argv, **kw: real([argv[0], "-c", code], **kw)):
            self.run_next()
        self.assertIn("could not be handled", self.jobs.all()[0]["message"])

    def test_languages_and_ids_are_checked(self):
        self.login()
        self.assertEqual(self.upload(pdf("Hello"), to="../../x").status_code, 400)
        self.assertEqual(self.c.get("/glossary?src=../x&to=French").status_code, 400)
        for jid in ("..", "%2e%2e", "0" * 31, "g" * 32):
            self.assertEqual(self.c.get(f"/jobs/{jid}/status").status_code, 404)

    def test_glossary_is_saved(self):
        self.login()
        r = self.c.post("/glossary", data={"src": "English", "to": "French", "text": "boat,nacelle\r\nseabass,bar"},
                        headers=HERE, follow_redirects=True)
        self.assertIn(b"Saved: 2 terms", r.data)
        self.assertEqual(len(termbase.Glossary.load([termbase.default_glossary_path("English", "French")])), 2)

    def test_old_documents_are_deleted(self):
        self.login()
        self.upload(pdf("Old"))
        self.upload(pdf("New"))
        new, old = self.jobs.all()
        self.jobs.update(old["id"], created=time.time() - 25 * 3600, status="done")
        self.jobs.clean()
        self.assertEqual([j["id"] for j in self.jobs.all()], [new["id"]])

    def test_model_service_runs_only_while_needed(self):
        calls, up = [], iter([False, False, True])
        m = web.ModelService("model.service", "http://x")
        with mock.patch.object(m, "_systemctl", calls.append), mock.patch.object(web.time, "sleep"), \
                mock.patch.object(web, "local_ok", lambda s: next(up)):
            self.assertTrue(m.ensure())
            m.idle()
            m.idle()
        self.assertEqual(calls, ["start", "stop"])
        with mock.patch.object(m, "_systemctl", calls.append), mock.patch.object(web, "local_ok", lambda s: True):
            m.ensure()                             # started by somebody else: left alone
            m.idle()
        self.assertEqual(calls, ["start", "stop"])

    def test_keys_are_hidden_and_settings_checked(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "SECRETKEY"}):
            self.assertEqual(web.hide_keys("bad key SECRETKEY"), "bad key ***")
        with mock.patch.dict(os.environ, {"PDFTRANSLATE_PASSWORD": "short"}):
            self.assertIn("PASSWORD", web.settings_error())
        with mock.patch.dict(os.environ, {"PDFTRANSLATE_PROVIDER": "gemini", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            self.assertIn("GEMINI_API_KEY", web.settings_error())


if __name__ == "__main__":
    unittest.main()
