"""Tests for the WhatsApp template handoff alert in app.py.

Run:  python test_handoff_alert.py
No WhatsApp, Gemini, or Flask install is needed: the outside services are
replaced with simple fakes so we can check exactly what the bot would send.
"""
import os
import sys
import tempfile
import types
import unittest

# Settings must exist before app.py is imported.
os.environ["OWNER_WHATSAPP"] = "923009999999"
os.environ["WHATSAPP_TOKEN"] = "test-token"
os.environ["PHONE_NUMBER_ID"] = "123456"
os.environ["HANDOFF_TEMPLATE_NAME"] = "nexoraa_handoff_alert"
os.environ["HANDOFF_TEMPLATE_LANGUAGE"] = "en"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")

# --- fakes for modules app.py imports ---
sent = []          # every fake HTTP POST lands here
next_status = [200]


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {}


def fake_post(url, json=None, headers=None, timeout=None):
    sent.append({"url": url, "json": json, "headers": headers})
    return FakeResponse(next_status[0], "error" if next_status[0] >= 300 else "")


requests_fake = types.ModuleType("requests")
requests_fake.post = fake_post
requests_fake.get = lambda *a, **k: FakeResponse()
requests_fake.RequestException = Exception
sys.modules["requests"] = requests_fake

dotenv_fake = types.ModuleType("dotenv")
dotenv_fake.load_dotenv = lambda *a, **k: None
sys.modules["dotenv"] = dotenv_fake


class FakeFlask:
    def __init__(self, name):
        pass

    def get(self, rule):
        return lambda fn: fn

    def route(self, rule, methods=None):
        return lambda fn: fn

    def run(self, **kwargs):
        pass


flask_fake = types.ModuleType("flask")
flask_fake.Flask = FakeFlask
flask_fake.request = types.SimpleNamespace()
sys.modules["flask"] = flask_fake

brain_fake = types.ModuleType("brain")
brain_fake.get_reply = lambda history, text: ("reply", False)
brain_fake.transcribe = lambda data, mime: ""
sys.modules["brain"] = brain_fake

import app  # noqa: E402


class TemplateAlertTests(unittest.TestCase):
    def setUp(self):
        sent.clear()
        next_status[0] = 200

    def test_template_is_sent_first_with_clean_variables(self):
        app.notify_team("923001234567", "I want\nto   pay\tplease", "Connecting you\nwith the team")
        self.assertEqual(len(sent), 1)  # template only, no duplicate text
        payload = sent[0]["json"]
        self.assertEqual(payload["to"], "923009999999")
        self.assertEqual(payload["type"], "template")
        self.assertEqual(payload["template"]["name"], "nexoraa_handoff_alert")
        self.assertEqual(payload["template"]["language"]["code"], "en")
        params = [p["text"] for p in payload["template"]["components"][0]["parameters"]]
        self.assertEqual(
            params,
            ["923001234567", "I want to pay please",
             "Connecting you with the team", "3", "923001234567"],
        )

    def test_falls_back_to_normal_text_if_template_fails(self):
        next_status[0] = 400  # e.g. template not approved yet
        app.notify_team("923001234567", "I want to pay", "Connecting you")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["json"]["type"], "template")
        self.assertEqual(sent[1]["json"]["type"], "text")
        self.assertIn("wa.me/923001234567", sent[1]["json"]["text"]["body"])

    def test_long_customer_message_is_shortened(self):
        app.notify_team("923001234567", "x" * 500, "ok")
        params = [p["text"] for p in sent[0]["json"]["template"]["components"][0]["parameters"]]
        self.assertLessEqual(len(params[1]), 250)
        self.assertTrue(params[1].endswith("..."))


if __name__ == "__main__":
    unittest.main(verbosity=2)
