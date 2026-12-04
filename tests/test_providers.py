import io
import json
import unittest
import urllib.error
from unittest import mock

from pdftranslate import providers as pv


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def answer(text):
    return FakeResponse(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


def http_error(code, retry_after=None):
    headers = {"Retry-After": str(retry_after)} if retry_after else {}
    return urllib.error.HTTPError("u", code, "err", headers,
                                  io.BytesIO(b'{"error": {"message": "quota"}}'))


class Requests(unittest.TestCase):
    def capture(self, backend, replies):
        sent = []

        def urlopen(req, timeout=0):
            sent.append(req)
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(pv.urllib.request, "urlopen", urlopen):
            text = backend.chat([{"role": "user", "content": "hi"}])
        return text, sent

    def test_local_turns_thinking_off_and_sends_no_key(self):
        b = pv.make_backend("local", "http://127.0.0.1:8080")
        text, sent = self.capture(b, [answer("<think>x</think>Bonjour")])
        self.assertEqual(text, "Bonjour")
        self.assertEqual(sent[0].full_url, "http://127.0.0.1:8080/v1/chat/completions")
        body = json.loads(sent[0].data)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertIsNone(sent[0].get_header("Authorization"))

    def test_online_sends_key_and_no_local_only_parameters(self):
        b = pv.Backend(pv.PROVIDERS["gemini"]["base"], key="SECRET", model="gemini-x",
                       provider="gemini")
        _, sent = self.capture(b, [answer("Bonjour")])
        self.assertEqual(sent[0].full_url,
                         "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer SECRET")
        body = json.loads(sent[0].data)
        self.assertNotIn("chat_template_kwargs", body)
        self.assertEqual(body["model"], "gemini-x")
        self.assertNotIn("SECRET", b.label)

    def test_rate_limit_waits_and_retries(self):
        b = pv.Backend("https://x/", key="k", model="m", provider="openrouter")
        waits = []
        replies = [http_error(429, retry_after=7), http_error(503), answer("ok")]

        def urlopen(req, timeout=0):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(pv.urllib.request, "urlopen", urlopen), \
                mock.patch("sys.stderr", io.StringIO()):
            out = b.request("chat/completions", {"x": 1}, sleep=waits.append)
        self.assertEqual(out["choices"][0]["message"]["content"], "ok")
        self.assertEqual(waits, [7.0, 10])        # Retry-After, then backoff 5 * 2**1

    def test_quota_used_up_and_bad_key_stop_with_a_clear_error(self):
        b = pv.Backend("https://x/", key="k", model="m", provider="openrouter")
        with mock.patch.object(pv.urllib.request, "urlopen", side_effect=http_error(429)), \
                mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaisesRegex(pv.ProviderError, "quota"):
                b.request("chat/completions", {}, retries=2, sleep=lambda s: None)
        with mock.patch.object(pv.urllib.request, "urlopen", side_effect=http_error(401)):
            with self.assertRaisesRegex(pv.ProviderError, "refused the key"):
                b.request("chat/completions", {}, sleep=lambda s: None)


class Setup(unittest.TestCase):
    def test_missing_key_explains_where_to_get_one(self):
        with self.assertRaisesRegex(pv.ProviderError, "aistudio.google.com"):
            pv.make_backend("gemini", environ={})
        with self.assertRaisesRegex(pv.ProviderError, "OPENROUTER_API_KEY"):
            pv.make_backend("openrouter", environ={})

    def test_model_is_chosen_from_the_service_list(self):
        listing = FakeResponse(json.dumps({"data": [
            {"id": "deepseek/deepseek-chat:free", "context_length": 64000},
            {"id": "qwen/qwen3-235b:free", "context_length": 128000}]}).encode())
        with mock.patch.object(pv.urllib.request, "urlopen", return_value=listing):
            b = pv.make_backend("openrouter", environ={"OPENROUTER_API_KEY": "k"})
        self.assertEqual(b.model, "deepseek/deepseek-chat:free")

    def test_unreachable_list_falls_back_to_a_default_model(self):
        with mock.patch.object(pv.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("offline")):
            b = pv.make_backend("gemini", environ={"GEMINI_API_KEY": "k"})
        self.assertEqual(b.model, pv.PROVIDERS["gemini"]["fallback_model"])

    def test_pick_gemini_flash(self):
        ids = ["models/gemini-2.0-flash", "models/gemini-2.5-flash", "models/gemini-2.5-flash-lite",
               "models/gemini-3.0-flash-preview", "models/gemini-2.5-pro",
               "models/gemini-2.5-flash-image", "models/text-embedding-004"]
        self.assertEqual(pv.pick_gemini_model(ids), "gemini-2.5-flash")   # newest stable flash
        self.assertIsNone(pv.pick_gemini_model(["models/gemini-2.5-pro"]))

    def test_pick_openrouter_free_text_model(self):
        models = [
            {"id": "meta-llama/llama-3.3-70b-instruct:free", "context_length": 131072},
            {"id": "qwen/qwen3-coder:free", "context_length": 262144},
            {"id": "qwen/qwen3-max", "context_length": 262144},                    # paid
            {"id": "deepseek/deepseek-r1:free", "context_length": 8000},           # too small
            {"id": "x/image-gen:free", "context_length": 100000,
             "architecture": {"output_modalities": ["image"]}},
        ]
        self.assertEqual(pv.pick_openrouter_model(models), "qwen/qwen3-coder:free")
        self.assertIsNone(pv.pick_openrouter_model([{"id": "a/b", "context_length": 9e9}]))
        gemmas = [{"id": "google/gemma-4-26b-a4b-it:free", "context_length": 262144},
                  {"id": "google/gemma-4-31b-it:free", "context_length": 262144}]
        self.assertEqual(pv.pick_openrouter_model(gemmas), "google/gemma-4-31b-it:free")


if __name__ == "__main__":
    unittest.main()
