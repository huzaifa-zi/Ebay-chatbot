"""Tests for the admin dashboard in app.py + prompt-from-DB in brain.py.

Run:  python test_dashboard.py
Needs Flask installed (pip install flask requests python-dotenv);
WhatsApp and Gemini are fakes, so no network or keys are used.
"""
import os
import re
import sys
import tempfile
import types
import unittest

os.environ["OWNER_WHATSAPP"] = "923009999999"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["DASHBOARD_PASSWORD"] = "test-dashboard-password"
os.environ["AI_PROVIDER"] = "gemini"

try:
    import flask  # noqa: F401
except ImportError:
    raise unittest.SkipTest("Flask not installed: pip install flask")

# Fake WhatsApp HTTP + dotenv so importing app never touches the network/.env
requests_fake = types.ModuleType("requests")
requests_fake.post = lambda *a, **k: types.SimpleNamespace(status_code=200, text="")
requests_fake.get = lambda *a, **k: types.SimpleNamespace(status_code=200, text="")
requests_fake.RequestException = Exception
sys.modules["requests"] = requests_fake
dotenv_fake = types.ModuleType("dotenv")
dotenv_fake.load_dotenv = lambda *a, **k: None
sys.modules["dotenv"] = dotenv_fake

import app  # noqa: E402
import brain  # noqa: E402

CUSTOMER_UK = "447700900123"
CUSTOMER_PK = "923001234567"
CUSTOMER_MC = "923009876543"


def csrf_from(html_text):
    return re.search(r"name=[\"']_csrf[\"']\s+value=[\"']([^\"']+)[\"']",
                     html_text).group(1)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        app.q("DELETE FROM messages")
        app.q("DELETE FROM customers")
        app.q("DELETE FROM paused")

    def login(self, password="test-dashboard-password"):
        page = self.client.get("/dashboard/login").get_data(as_text=True)
        return self.client.post("/dashboard/login", data={
            "_csrf": csrf_from(page), "password": password})

    def csrf(self, path="/dashboard"):
        return csrf_from(self.client.get(path).get_data(as_text=True))

    # ------------------------------------------------------------ auth
    def test_dashboard_requires_login(self):
        resp = self.client.get("/dashboard")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/dashboard/login", resp.headers["Location"])
        resp = self.client.get("/dashboard/prompt")
        self.assertEqual(resp.status_code, 302)

    def test_wrong_password_rejected(self):
        resp = self.login("wrong-password")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Wrong password", resp.get_data(as_text=True))
        self.assertEqual(self.client.get("/dashboard").status_code, 302)

    def test_dashboard_disabled_without_password(self):
        saved = os.environ.pop("DASHBOARD_PASSWORD")
        try:
            resp = self.client.get("/dashboard")
            self.assertEqual(resp.status_code, 503)
            self.assertIn("disabled", resp.get_data(as_text=True))
            self.assertEqual(self.client.get("/dashboard/login").status_code, 503)
        finally:
            os.environ["DASHBOARD_PASSWORD"] = saved

    def test_login_and_logout(self):
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.client.post("/dashboard/logout", data={"_csrf": self.csrf()})
        self.assertEqual(self.client.get("/dashboard").status_code, 302)

    # ------------------------------------------------------------ tags
    def test_classify_services_and_country(self):
        tag, country = app.classify_customer(
            ["Assalam o alaikum, I live in the UK. I want account handling, "
             "how much investment?"])
        self.assertEqual(tag, "International account handling")
        self.assertEqual(country, "United Kingdom")

        tag, country = app.classify_customer(
            ["Main Pakistan se hun, mera seller account hai, "
             "account handling ki details dein"])
        self.assertEqual(tag, "Pakistan account handling")
        self.assertEqual(country, "Pakistan")

        self.assertEqual(app.classify_customer(
            ["Mentorship course ki fee kya hai? Multan class kab hai?"])[0],
            "Mentorship")
        self.assertEqual(app.classify_customer(
            ["Mera account MC011 par band ho gaya, reinstate ho sakta hai?"])[0],
            "MC011")
        self.assertEqual(app.classify_customer(
            ["MC999 restriction lagi hai account par"])[0], "MC999")
        self.assertEqual(app.classify_customer(["Hi"])[0], "Unknown")

    def test_customer_list_tags_counts_and_paused_highlight(self):
        app.save_message(CUSTOMER_UK, "user",
                         "I live in London, UK. Account handling details?")
        app.save_message(CUSTOMER_UK, "assistant", "Welcome! ...")
        app.save_message(CUSTOMER_PK, "user",
                         "Pakistan se hun, mentorship course ki fee?")
        app.save_message(CUSTOMER_MC, "user", "MC011 reinstatement chahiye")
        app.pause(CUSTOMER_MC, 3)
        self.login()
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("International account handling", page)
        self.assertIn("United Kingdom", page)
        self.assertIn("Mentorship", page)
        self.assertIn("MC011", page)
        self.assertIn("Needs human - bot paused", page)
        # Filter by service
        page = self.client.get(
            "/dashboard?service=MC011").get_data(as_text=True)
        self.assertIn(CUSTOMER_MC, page)
        self.assertNotIn(CUSTOMER_UK, page)

    def test_customer_page_shows_conversation(self):
        app.save_message(CUSTOMER_PK, "user", "Assalam o alaikum, price kya hai?")
        app.save_message(CUSTOMER_PK, "assistant", "Walaikum assalam!")
        self.login()
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        self.assertIn("price kya hai", page)
        self.assertIn("Walaikum assalam", page)
        self.assertEqual(self.client.get(
            "/dashboard/customer/123").status_code, 404)

    def test_manual_tag_override_sticks(self):
        app.save_message(CUSTOMER_PK, "user", "Hi, details please")
        self.login()
        self.client.post(f"/dashboard/customer/{CUSTOMER_PK}/tag", data={
            "_csrf": self.csrf(f"/dashboard/customer/{CUSTOMER_PK}"),
            "service_tag": "Mentorship", "country": "Pakistan"})
        # A later automatic refresh must not overwrite the manual tag.
        app.save_message(CUSTOMER_PK, "user", "MC999 bhi poochna tha")
        row = app.q("SELECT service_tag, country FROM customers WHERE phone=?",
                    (CUSTOMER_PK,), fetch=True)[0]
        self.assertEqual(row, ("Mentorship", "Pakistan"))

    # ------------------------------------------------------------ pause/resume
    def test_pause_and_resume_from_dashboard(self):
        app.save_message(CUSTOMER_PK, "user", "Hi")
        self.login()
        self.client.post(f"/dashboard/customer/{CUSTOMER_PK}/pause", data={
            "_csrf": self.csrf(f"/dashboard/customer/{CUSTOMER_PK}"),
            "hours": "5"})
        self.assertTrue(app.is_paused(CUSTOMER_PK))
        self.client.post(f"/dashboard/customer/{CUSTOMER_PK}/resume", data={
            "_csrf": self.csrf(f"/dashboard/customer/{CUSTOMER_PK}")})
        self.assertFalse(app.is_paused(CUSTOMER_PK))

    def test_post_without_csrf_does_nothing(self):
        app.save_message(CUSTOMER_PK, "user", "Hi")
        self.login()
        self.client.post(f"/dashboard/customer/{CUSTOMER_PK}/pause",
                         data={"hours": "5"})
        self.assertFalse(app.is_paused(CUSTOMER_PK))

    # ------------------------------------------------------------ prompt edit
    def test_prompt_seeded_from_file(self):
        self.assertIn("NEXORAA", app.get_setting("system_prompt"))

    def test_prompt_edit_saves_and_brain_uses_it(self):
        self.login()
        new_prompt = ("You are the NEXORAA test bot. Mentorship fee is "
                      "PKR 45,000 online. {{WEBSITE_INSTRUCTION}} "
                      "{{CONTACT_INSTRUCTION}}")
        resp = self.client.post("/dashboard/prompt", data={
            "_csrf": self.csrf("/dashboard/prompt"), "prompt": new_prompt})
        self.assertEqual(resp.status_code, 302)
        loaded = brain.load_system_prompt()
        self.assertIn("PKR 45,000 online", loaded)
        self.assertNotIn("{{WEBSITE_INSTRUCTION}}", loaded)  # substituted
        # And get_reply really sends the edited prompt to the model.
        captured = {}
        original = brain._gemini_reply
        brain._gemini_reply = lambda prompt, msgs: (
            captured.update(prompt=prompt) or "ok")
        try:
            reply, handoff = brain.get_reply([], "fee?")
        finally:
            brain._gemini_reply = original
        self.assertEqual(reply, "ok")
        self.assertIn("PKR 45,000 online", captured["prompt"])

    def test_prompt_reset_to_default(self):
        app.set_setting("system_prompt", "temporary edit")
        self.login()
        self.client.post("/dashboard/prompt/reset",
                         data={"_csrf": self.csrf("/dashboard/prompt")})
        self.assertEqual(app.get_setting("system_prompt"),
                         app.default_prompt_text())
        self.assertIn("NEXORAA", brain.load_system_prompt())

    def test_empty_prompt_rejected(self):
        before = app.get_setting("system_prompt")
        self.login()
        resp = self.client.post("/dashboard/prompt", data={
            "_csrf": self.csrf("/dashboard/prompt"), "prompt": "   "})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app.get_setting("system_prompt"), before)


class DashboardExtraTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        app.q("DELETE FROM messages")
        app.q("DELETE FROM customers")
        app.q("DELETE FROM paused")
        app.q("DELETE FROM handoff_events")
        app.q("DELETE FROM prompt_history")
        app.set_setting("bot_paused", "0")
        app.set_setting("system_prompt", app.default_prompt_text())

    def login(self):
        page = self.client.get("/dashboard/login").get_data(as_text=True)
        return self.client.post("/dashboard/login", data={
            "_csrf": csrf_from(page),
            "password": "test-dashboard-password"})

    def csrf(self, path="/dashboard"):
        return csrf_from(self.client.get(path).get_data(as_text=True))

    def test_stats_counts(self):
        app.save_message(CUSTOMER_UK, "user", "I live in the UK, account handling?")
        app.save_message(CUSTOMER_PK, "user", "Pakistan se hun, course fee?")
        app.record_handoff(CUSTOMER_UK)
        stats = app.dashboard_stats()
        self.assertEqual(stats["customers_today"], 2)
        self.assertEqual(stats["customers_7d"], 2)
        self.assertEqual(stats["customers_total"], 2)
        self.assertEqual(stats["messages_today"], 2)
        self.assertEqual(stats["handoffs_today"], 1)
        self.assertEqual(len(stats["days"]), 14)
        self.assertEqual(stats["days"][-1]["new_customers"], 2)
        self.assertEqual(stats["days"][-1]["messages"], 2)
        self.assertIn(("United Kingdom", 1), stats["countries"])
        # Handoff moved the lead status automatically.
        self.assertEqual(stats["statuses"]["Handoff"], 1)
        self.login()
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("New customers today", page)
        self.assertIn("Last 14 days", page)
        self.assertIn("Bot is ON", page)

    def test_status_and_notes_save_and_survive_new_messages(self):
        app.save_message(CUSTOMER_PK, "user", "Hi, details please")
        self.login()
        self.client.post(f"/dashboard/customer/{CUSTOMER_PK}/status", data={
            "_csrf": self.csrf(f"/dashboard/customer/{CUSTOMER_PK}"),
            "status": "Interested", "notes": "Wants to start next week"})
        app.save_message(CUSTOMER_PK, "user", "MC999 ka bhi bata dein")
        row = app.q("SELECT status, notes FROM customers WHERE phone=?",
                    (CUSTOMER_PK,), fetch=True)[0]
        self.assertEqual(row, ("Interested", "Wants to start next week"))
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        self.assertIn("Wants to start next week", page)
        # Filter by status on the home page.
        page = self.client.get(
            "/dashboard?status=Interested").get_data(as_text=True)
        self.assertIn(CUSTOMER_PK, page)
        page = self.client.get(
            "/dashboard?status=Converted").get_data(as_text=True)
        self.assertNotIn(CUSTOMER_PK, page)

    def test_csv_export_requires_login_and_has_rows(self):
        app.save_message(CUSTOMER_UK, "user", "I live in London, UK. MC011 help")
        resp = self.client.get("/dashboard/export.csv")
        self.assertEqual(resp.status_code, 302)  # to login
        self.login()
        resp = self.client.get("/dashboard/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        body = resp.get_data(as_text=True)
        self.assertIn("phone,country,service_tag,status", body)
        self.assertIn(CUSTOMER_UK, body)
        self.assertIn("United Kingdom", body)
        self.assertIn("MC011", body)

    def test_prompt_history_restore(self):
        self.login()
        self.client.post("/dashboard/prompt", data={
            "_csrf": self.csrf("/dashboard/prompt"),
            "prompt": "Version two prompt {{WEBSITE_INSTRUCTION}}"})
        self.client.post("/dashboard/prompt", data={
            "_csrf": self.csrf("/dashboard/prompt"),
            "prompt": "Version three prompt"})
        page = self.client.get("/dashboard/prompt").get_data(as_text=True)
        self.assertIn("Previous versions", page)
        self.assertIn("Version two prompt", page)
        vid = app.q("SELECT id FROM prompt_history WHERE prompt LIKE "
                    "'Version two%'", fetch=True)[0][0]
        self.client.post(f"/dashboard/prompt/restore/{vid}",
                         data={"_csrf": self.csrf("/dashboard/prompt")})
        self.assertIn("Version two prompt", app.get_setting("system_prompt"))
        self.assertIn("Version two prompt", brain.load_system_prompt())

    def test_global_pause_records_but_does_not_reply(self):
        self.login()
        self.client.post("/dashboard/bot-toggle",
                         data={"_csrf": self.csrf()})
        self.assertTrue(app.bot_globally_paused())
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("BOT IS OFF", page)
        replies = []
        original = app.get_reply
        app.get_reply = lambda h, t: replies.append(t) or ("reply", False)
        try:
            app.handle_message({"id": "wamid.global1", "from": CUSTOMER_PK,
                                "type": "text",
                                "text": {"body": "Hi, course fee?"}})
        finally:
            app.get_reply = original
        self.assertEqual(replies, [])  # AI never called
        saved = [m["content"] for m in app.load_history(CUSTOMER_PK)]
        self.assertEqual(saved, ["Hi, course fee?"])  # but recorded
        # Turn it back on.
        self.client.post("/dashboard/bot-toggle",
                         data={"_csrf": self.csrf()})
        self.assertFalse(app.bot_globally_paused())

    def test_needs_attention_view(self):
        app.save_message(CUSTOMER_PK, "user", "I want to pay now")
        app.pause(CUSTOMER_PK, 3)
        app.save_message(CUSTOMER_UK, "user", "Hello?")
        app.save_message(CUSTOMER_UK, "assistant", "Hi! How can I help?")
        rows = app.needs_attention_rows()
        phones = [r["phone"] for r in rows]
        self.assertIn(CUSTOMER_PK, phones)
        self.assertNotIn(CUSTOMER_UK, phones)
        self.login()
        page = self.client.get("/dashboard/attention").get_data(as_text=True)
        self.assertIn(CUSTOMER_PK, page)
        self.assertIn("Bot paused", page)


class DashboardLiveTests(unittest.TestCase):
    """Live polling endpoints + the JS hooks on the pages."""

    def setUp(self):
        self.client = app.app.test_client()
        app.q("DELETE FROM messages")
        app.q("DELETE FROM customers")
        app.q("DELETE FROM paused")
        app.q("DELETE FROM handoff_events")
        app.set_setting("bot_paused", "0")

    def login(self):
        page = self.client.get("/dashboard/login").get_data(as_text=True)
        return self.client.post("/dashboard/login", data={
            "_csrf": csrf_from(page),
            "password": "test-dashboard-password"})

    def test_api_requires_login(self):
        for path in ("/dashboard/api/customers", "/dashboard/api/status",
                     f"/dashboard/api/customer/{CUSTOMER_PK}/messages"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 401, path)
            self.assertIn("application/json", resp.headers["Content-Type"])

    def test_api_disabled_without_password(self):
        saved = os.environ.pop("DASHBOARD_PASSWORD")
        try:
            self.assertEqual(
                self.client.get("/dashboard/api/customers").status_code, 503)
        finally:
            os.environ["DASHBOARD_PASSWORD"] = saved

    def test_api_customers_returns_rows_and_filters(self):
        app.save_message(CUSTOMER_UK, "user",
                         "I live in London, UK. Account handling details?")
        app.save_message(CUSTOMER_UK, "assistant", "Welcome!")
        app.save_message(CUSTOMER_MC, "user", "MC011 reinstatement chahiye")
        app.pause(CUSTOMER_MC, 3)
        self.login()
        data = self.client.get("/dashboard/api/customers").get_json()
        self.assertEqual(data["shown"], 2)
        by_phone = {c["phone"]: c for c in data["customers"]}
        uk = by_phone[CUSTOMER_UK]
        self.assertEqual(uk["tag"], "International account handling")
        self.assertEqual(uk["country"], "United Kingdom")
        self.assertEqual(uk["snippet"], "Welcome!")
        self.assertEqual(uk["msg_count"], 2)
        self.assertFalse(uk["paused"])
        self.assertGreater(uk["last_msg_id"], 0)
        self.assertIn("last_seen_label", uk)
        mc = by_phone[CUSTOMER_MC]
        self.assertEqual(mc["tag"], "MC011")
        self.assertTrue(mc["paused"])
        # Paused customer with no reply needs attention.
        self.assertEqual(data["attention_count"], 1)
        # Filters behave like the page filters.
        data = self.client.get(
            "/dashboard/api/customers?service=MC011").get_json()
        self.assertEqual([c["phone"] for c in data["customers"]],
                         [CUSTOMER_MC])
        data = self.client.get(
            "/dashboard/api/customers?paused=active").get_json()
        self.assertEqual([c["phone"] for c in data["customers"]],
                         [CUSTOMER_UK])
        data = self.client.get(
            f"/dashboard/api/customers?q={CUSTOMER_UK[-4:]}").get_json()
        self.assertEqual([c["phone"] for c in data["customers"]],
                         [CUSTOMER_UK])
        data = self.client.get(
            "/dashboard/api/customers?status=Converted").get_json()
        self.assertEqual(data["customers"], [])
        self.assertEqual(data["shown"], 0)

    def test_api_messages_after_cursor(self):
        app.save_message(CUSTOMER_PK, "user", "Assalam o alaikum")
        app.save_message(CUSTOMER_PK, "assistant", "Walaikum assalam!")
        self.login()
        url = f"/dashboard/api/customer/{CUSTOMER_PK}/messages"
        data = self.client.get(url).get_json()
        self.assertEqual([m["content"] for m in data["messages"]],
                         ["Assalam o alaikum", "Walaikum assalam!"])
        self.assertEqual(data["messages"][0]["role"], "user")
        self.assertIn("time_label", data["messages"][0])
        last_id = data["last_id"]
        self.assertEqual(last_id, data["messages"][-1]["id"])
        # Nothing new since the cursor...
        data = self.client.get(f"{url}?after={last_id}").get_json()
        self.assertEqual(data["messages"], [])
        self.assertEqual(data["last_id"], last_id)
        # ...then a new message shows up on the next poll.
        app.save_message(CUSTOMER_PK, "user", "Price kya hai?")
        data = self.client.get(f"{url}?after={last_id}").get_json()
        self.assertEqual([m["content"] for m in data["messages"]],
                         ["Price kya hai?"])
        self.assertGreater(data["last_id"], last_id)
        # Bad cursor and unknown customer are handled, not crashes.
        data = self.client.get(f"{url}?after=banana").get_json()
        self.assertEqual(len(data["messages"]), 3)
        self.assertEqual(self.client.get(
            "/dashboard/api/customer/12345678/messages").status_code, 404)

    def test_api_status_attention_count(self):
        app.save_message(CUSTOMER_PK, "user", "I want to pay now")
        app.pause(CUSTOMER_PK, 3)
        self.login()
        data = self.client.get("/dashboard/api/status").get_json()
        self.assertEqual(data["attention_count"], 1)
        self.assertFalse(data["bot_paused"])

    def test_pages_have_live_hooks_and_no_innerhtml(self):
        app.save_message(CUSTOMER_PK, "user",
                         "<script>alert(1)</script> price?")
        self.login()
        home = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("live-indicator", home)
        self.assertIn("attention-badge", home)
        self.assertIn("id='customer-list'", home)
        self.assertIn(f"data-phone='{CUSTOMER_PK}'", home)
        self.assertIn("/dashboard/api/customers", home)
        # The NexoraLive helper must be defined before page scripts run.
        self.assertLess(home.index("window.NexoraLive"),
                        home.index("id='customer-list'"))
        # Customer HTML is escaped on the page and the JS renders with
        # textContent only, so a crafted message cannot inject markup.
        self.assertNotIn("<script>alert(1)</script> price?", home)
        self.assertNotIn("innerHTML", home)
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        self.assertIn("id='conversation'", page)
        self.assertIn("data-last-msg-id", page)
        self.assertIn("new-msgs-pill", page)
        self.assertIn(f"/dashboard/api/customer/{CUSTOMER_PK}/messages",
                      page)
        self.assertNotIn("innerHTML", page)


class DashboardSidebarTests(unittest.TestCase):
    """Sidebar shell: icon rail + chat list column + right pane."""

    def setUp(self):
        self.client = app.app.test_client()
        app.q("DELETE FROM messages")
        app.q("DELETE FROM customers")
        app.q("DELETE FROM paused")
        app.set_setting("bot_paused", "0")

    def login(self):
        page = self.client.get("/dashboard/login").get_data(as_text=True)
        return self.client.post("/dashboard/login", data={
            "_csrf": csrf_from(page),
            "password": "test-dashboard-password"})

    def test_home_is_sidebar_shell_with_overview_pane(self):
        app.save_message(CUSTOMER_UK, "user",
                         "I live in London, UK. Account handling details?")
        self.login()
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("class='rail'", page)
        self.assertIn("aria-label='Chats'", page)
        self.assertIn("aria-label='Needs attention'", page)
        self.assertIn("aria-label='Bot instructions'", page)
        self.assertIn("href='/dashboard/export.csv'", page)
        self.assertIn("action='/dashboard/bot-toggle'", page)
        self.assertIn("action='/dashboard/logout'", page)
        # Chat list column with search + service chips + live rows.
        self.assertIn("class='list-col'", page)
        self.assertIn("name='q'", page)
        self.assertIn("class='chip on'", page)
        self.assertIn("service=MC011", page)
        self.assertIn("class='chat-row'", page)
        self.assertIn("id='shown-count'", page)
        # Overview/stats live in the right pane.
        self.assertIn("id='overview'", page)
        self.assertIn("New customers today", page)
        self.assertIn("Inquiries by service", page)

    def test_customer_page_keeps_list_and_controls(self):
        app.save_message(CUSTOMER_PK, "user", "Mentorship fee kya hai?")
        app.save_message(CUSTOMER_UK, "user", "I live in the UK, details?")
        self.login()
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        # Same list column, this chat selected, other chats still listed.
        self.assertIn("class='list-col'", page)
        self.assertIn("chat-row selected", page)
        self.assertIn(f"data-selected='{CUSTOMER_PK}'", page)
        self.assertIn(CUSTOMER_UK, page)
        # Pane header + every control still present.
        self.assertIn("class='pane-head'", page)
        self.assertIn("class='back-btn'", page)
        self.assertIn(f"action='/dashboard/customer/{CUSTOMER_PK}/pause'",
                      page)
        self.assertIn(f"action='/dashboard/customer/{CUSTOMER_PK}/tag'",
                      page)
        self.assertIn(f"action='/dashboard/customer/{CUSTOMER_PK}/status'",
                      page)
        self.assertIn("name='notes'", page)
        self.assertIn("class='thread' id='conversation'", page)
        # Both live pollers run on this page.
        self.assertIn("/dashboard/api/customers", page)
        self.assertIn(f"/dashboard/api/customer/{CUSTOMER_PK}/messages",
                      page)

    def test_attention_and_prompt_in_shell(self):
        app.save_message(CUSTOMER_PK, "user", "I want to pay now")
        app.pause(CUSTOMER_PK, 3)
        self.login()
        page = self.client.get("/dashboard/attention").get_data(as_text=True)
        self.assertIn("class='rail'", page)
        self.assertIn("live-indicator", page)
        self.assertIn(CUSTOMER_PK, page)
        page = self.client.get("/dashboard/prompt").get_data(as_text=True)
        self.assertIn("class='rail'", page)
        self.assertIn("name='prompt'", page)



class ManualReplyAndSoundTests(unittest.TestCase):
    """Manual reply from dashboard + sound notification hooks."""

    def setUp(self):
        self.client = app.app.test_client()
        app.q("DELETE FROM messages")
        app.q("DELETE FROM customers")
        app.q("DELETE FROM paused")
        app.set_setting("bot_paused", "0")
        app.save_message(CUSTOMER_PK, "user", "Price kya hai?")
        self.sent = []
        self._orig_send = app.send_whatsapp_detailed
        app.send_whatsapp_detailed = lambda to, text: (
            self.sent.append((to, text)) or (True, ""))

    def tearDown(self):
        app.send_whatsapp_detailed = self._orig_send

    def login(self):
        page = self.client.get("/dashboard/login").get_data(as_text=True)
        return self.client.post("/dashboard/login", data={
            "_csrf": csrf_from(page),
            "password": "test-dashboard-password"})

    def csrf(self):
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        return csrf_from(page)

    def reply(self, message, csrf=True, as_json=True):
        data = {"message": message}
        if csrf:
            data["_csrf"] = self.csrf()
        headers = {"Accept": "application/json"} if as_json else {}
        return self.client.post(
            f"/dashboard/customer/{CUSTOMER_PK}/reply",
            data=data, headers=headers)

    def test_manual_reply_sends_stores_manual_and_pauses(self):
        self.login()
        resp = self.reply("Assalam o alaikum, main Asad ki team se hun.")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["message"]["source"], "manual")
        self.assertEqual(self.sent, [(CUSTOMER_PK,
                         "Assalam o alaikum, main Asad ki team se hun.")])
        rows = app.q("SELECT role, source FROM messages WHERE phone=? "
                     "ORDER BY id", (CUSTOMER_PK,), fetch=True)
        self.assertEqual(rows[-1], ("assistant", "manual"))
        self.assertTrue(app.is_paused(CUSTOMER_PK))
        # Visible, distinct, in history + live API.
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        self.assertIn("msg manual", page)
        self.assertIn("You (manual)", page)
        api = self.client.get(
            f"/dashboard/api/customer/{CUSTOMER_PK}/messages?after=0"
        ).get_json()
        self.assertEqual(api["messages"][-1]["source"], "manual")
        self.assertTrue(api["paused"])

    def test_manual_reply_extends_existing_pause(self):
        import time as _time
        app.pause(CUSTOMER_PK, 100)  # longer than the 24h default
        before = app.q("SELECT until FROM paused WHERE phone=?",
                       (CUSTOMER_PK,), fetch=True)[0][0]
        self.login()
        self.assertTrue(self.reply("hello").get_json()["ok"])
        after = app.q("SELECT until FROM paused WHERE phone=?",
                      (CUSTOMER_PK,), fetch=True)[0][0]
        self.assertGreaterEqual(after, before)
        self.assertGreater(after, _time.time() + 90 * 3600)

    def test_manual_reply_failure_stores_nothing_and_no_pause(self):
        app.send_whatsapp_detailed = lambda to, text: (
            False, "WhatsApp is not connected yet, so the message was "
                   "not sent.")
        self.login()
        resp = self.reply("hello?")
        self.assertEqual(resp.status_code, 502)
        self.assertFalse(resp.get_json()["ok"])
        self.assertIn("not connected", resp.get_json()["error"])
        rows = app.q("SELECT COUNT(*) FROM messages WHERE phone=?",
                     (CUSTOMER_PK,), fetch=True)
        self.assertEqual(rows[0][0], 1)  # only the customer's message
        self.assertFalse(app.is_paused(CUSTOMER_PK))

    def test_manual_reply_empty_and_too_long_rejected(self):
        self.login()
        self.assertEqual(self.reply("   ").status_code, 400)
        self.assertEqual(self.reply("x" * 5000).status_code, 400)
        self.assertEqual(self.sent, [])
        self.assertFalse(app.is_paused(CUSTOMER_PK))

    def test_manual_reply_requires_login_and_csrf(self):
        resp = self.client.post(
            f"/dashboard/customer/{CUSTOMER_PK}/reply",
            data={"message": "hi"}, headers={"Accept": "application/json"})
        self.assertIn(resp.status_code, (302, 401))
        self.login()
        resp = self.reply("hi", csrf=False)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.sent, [])
        self.assertFalse(app.is_paused(CUSTOMER_PK))

    def test_manual_reply_non_js_fallback_redirects(self):
        self.login()
        resp = self.reply("form wala jawab", as_json=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("sent=1", resp.headers["Location"])

    def test_composer_and_sound_hooks_present(self):
        self.login()
        page = self.client.get(
            f"/dashboard/customer/{CUSTOMER_PK}").get_data(as_text=True)
        self.assertIn("id='reply-form'", page)
        self.assertIn("id='reply-text'", page)
        self.assertIn(f"action='/dashboard/customer/{CUSTOMER_PK}/reply'",
                      page)
        self.assertIn("id='sound-toggle'", page)
        self.assertIn("nexoraa-sound-muted", page)
        self.assertIn("AudioContext", page)
        self.assertIn("chime('handoff')", page)
        self.assertIn("chime('message')", page)
        self.assertNotIn("innerHTML", page)
        home = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("id='sound-toggle'", home)
        status = self.client.get("/dashboard/api/status").get_json()
        self.assertIn("latest_customer_msg_id", status)
        self.assertGreater(status["latest_customer_msg_id"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
