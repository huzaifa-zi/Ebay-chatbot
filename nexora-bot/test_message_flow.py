"""Tests for message flow in app.py: owner guard, paused re-alert, ordering.

Run:  python test_message_flow.py
No WhatsApp, Gemini, or Flask install is needed: outside services are fakes.
"""
import os
import sys
import tempfile
import threading
import time
import types
import unittest

os.environ["OWNER_WHATSAPP"] = "923009999999"
os.environ["WHATSAPP_TOKEN"] = "test-token"
os.environ["PHONE_NUMBER_ID"] = "123456"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")

sent = []  # fake HTTP posts: (url, json)


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {}


def fake_post(url, json=None, headers=None, timeout=None):
    sent.append((url, json))
    return FakeResponse()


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
brain_fake.get_reply = lambda history, text: (f"reply to: {text}", False)
brain_fake.transcribe = lambda data, mime: ""
sys.modules["brain"] = brain_fake

import app  # noqa: E402

OWNER = "923009999999"
CUSTOMER = "923001234567"
_counter = [0]


def text_msg(sender, body):
    _counter[0] += 1
    return {"id": f"wamid.{_counter[0]}", "from": sender, "type": "text",
            "text": {"body": body}}


def texts_to(number):
    return [j["text"]["body"] for _, j in sent
            if j and j.get("to") == number and j.get("type") == "text"]


def templates_to(number):
    return [j for _, j in sent
            if j and j.get("to") == number and j.get("type") == "template"]


class MessageFlowTests(unittest.TestCase):
    def setUp(self):
        sent.clear()
        app.resume(CUSTOMER)
        app.q("DELETE FROM alerts")
        app.q("DELETE FROM messages")

    def test_owner_normal_message_gets_help_not_sales_pitch(self):
        app.handle_message(text_msg(OWNER, "Hi, what services do you offer?"))
        replies = texts_to(OWNER)
        self.assertEqual(len(replies), 1)
        self.assertIn("resume", replies[0])
        self.assertNotIn("reply to:", replies[0])
        # Owner chat must not pollute customer history.
        self.assertEqual(app.load_history(OWNER), [])

    def test_owner_resume_command_still_works(self):
        app.pause(CUSTOMER, 3)
        app.handle_message(text_msg(OWNER, f"resume {CUSTOMER}"))
        self.assertFalse(app.is_paused(CUSTOMER))
        self.assertIn("resumed", texts_to(OWNER)[0])

    def test_paused_customer_realerts_owner_once_then_throttles(self):
        app.pause(CUSTOMER, 3)
        # Simulate the original handoff alert 31 minutes ago.
        app.q("INSERT OR REPLACE INTO alerts (phone, last_ts) VALUES (?,?)",
              (CUSTOMER, time.time() - 31 * 60))
        app.handle_message(text_msg(CUSTOMER, "I want to pay now"))
        # Bot stays silent to the customer, owner gets one template alert.
        self.assertEqual(texts_to(CUSTOMER), [])
        self.assertEqual(len(templates_to(OWNER)), 1)
        # A second message right after must not spam another alert.
        app.handle_message(text_msg(CUSTOMER, "hello??"))
        self.assertEqual(len(templates_to(OWNER)), 1)
        # Both messages are still saved for when the bot resumes.
        saved = [m["content"] for m in app.load_history(CUSTOMER)]
        self.assertEqual(saved, ["I want to pay now", "hello??"])

    def test_paused_customer_no_realert_within_throttle_window(self):
        app.pause(CUSTOMER, 3)
        app.record_alert(CUSTOMER)  # alert just sent
        app.handle_message(text_msg(CUSTOMER, "any update?"))
        self.assertEqual(templates_to(OWNER), [])
        self.assertEqual(texts_to(CUSTOMER), [])

    def test_rapid_messages_from_same_customer_stay_in_order(self):
        order = []

        def slow_reply(history, text):
            time.sleep(0.05)
            order.append(text)
            return (f"reply to: {text}", False)

        original = app.get_reply
        app.get_reply = slow_reply
        try:
            threads = [threading.Thread(
                target=app.handle_message,
                args=(text_msg(CUSTOMER, f"msg{i}"),)) for i in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            app.get_reply = original
        self.assertEqual(sorted(order), [f"msg{i}" for i in range(5)])
        # History alternates user/assistant with no interleaving.
        roles = [m["role"] for m in app.load_history(CUSTOMER)]
        self.assertEqual(roles, ["user", "assistant"] * 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
