"""NEXORAA WhatsApp customer-service bot: WhatsApp Cloud API webhook + Gemini."""
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, request

try:  # real Flask (production / dashboard tests)
    from flask import jsonify, redirect, session, url_for
except ImportError:  # minimal fakes in the offline message-flow tests
    session = {}

    def jsonify(payload=None, **kwargs):
        body = payload if payload is not None else kwargs
        return (json.dumps(body), 200,
                {"Content-Type": "application/json"})

    def redirect(location, code=302):
        return ("Redirect to " + str(location), code)

    def url_for(endpoint, **values):
        return "/" + endpoint.replace("_", "/")

load_dotenv()
from brain import get_reply, transcribe  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nexora")

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
APP_SECRET = os.getenv("APP_SECRET", "")
GRAPH_VERSION = os.getenv("GRAPH_VERSION", "v23.0")
OWNER_WHATSAPP = re.sub(r"\D", "", os.getenv("OWNER_WHATSAPP", ""))
# Pre-approved WhatsApp template used for handoff alerts. A template is the
# only reliable way to alert the owner outside WhatsApp's 24-hour window.
# Create/approve a template with this name in WhatsApp Manager (see SETUP.md).
HANDOFF_TEMPLATE_NAME = os.getenv("HANDOFF_TEMPLATE_NAME", "nexoraa_handoff_alert").strip()
HANDOFF_TEMPLATE_LANGUAGE = os.getenv("HANDOFF_TEMPLATE_LANGUAGE", "en").strip() or "en"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
DB_PATH = os.getenv("DB_PATH", "nexora.db")
HANDOFF_PAUSE_HOURS = float(os.getenv("HANDOFF_PAUSE_HOURS", "3"))
# While a customer is paused (a human is handling them), a new message from
# them re-alerts the owner at most once per this many minutes, so an urgent
# "I want to pay now" is not silently swallowed but alerts cannot spam.
PAUSED_REALERT_MINUTES = float(os.getenv("PAUSED_REALERT_MINUTES", "30"))
HISTORY_LIMIT = 12
# A manual reply from the dashboard pauses the bot for this customer
# this long (same as the quick Pause button), so human and bot never
# reply over each other. Resume any time from the dashboard.
MANUAL_REPLY_PAUSE_HOURS = 24
MANUAL_REPLY_MAX_CHARS = 4096

FALLBACK = ("Sorry, I'm having a technical problem right now. "
            "The NEXORAA team will get back to you shortly.")
NON_TEXT_REPLY = ("Sorry, I can only read text and voice messages right now. "
                  "Please type your question and I'll be happy to help.")
VOICE_FAIL_REPLY = ("Sorry, I couldn't understand that voice message. Please send it again or type your question.\n"
                    "Maaf kijiye, voice message samajh nahi aaya. Dobara bhejein ya likh kar bata dein.")
MAX_AUDIO_BYTES = 5 * 1024 * 1024  # roughly several minutes of voice note

app = Flask(__name__)
# Dashboard login sessions. The secret comes from DASHBOARD_SECRET_KEY if
# set, otherwise it is derived from the dashboard password (so changing the
# password also logs everyone out). It is never the password itself.
_dashboard_secret = os.getenv("DASHBOARD_SECRET_KEY", "").strip()
if not _dashboard_secret and os.getenv("DASHBOARD_PASSWORD"):
    _dashboard_secret = hashlib.sha256(
        ("nexoraa-dashboard:" + os.environ["DASHBOARD_PASSWORD"]).encode()
    ).hexdigest()
app.secret_key = _dashboard_secret or secrets.token_hex(32)
try:
    app.config.update(SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=timedelta(days=7))
except Exception:
    pass  # fake Flask in offline tests has no config


# ---------------------------------------------------------------- storage
def q(sql, params=(), fetch=False):
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        cur = conn.execute(sql, params)
        rows = cur.fetchall() if fetch else None
        conn.commit()
        return rows
    finally:
        conn.close()


def init_db():
    q("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
      "phone TEXT, role TEXT, content TEXT, ts REAL)")
    q("CREATE TABLE IF NOT EXISTS seen (msg_id TEXT PRIMARY KEY, ts REAL)")
    q("CREATE TABLE IF NOT EXISTS paused (phone TEXT PRIMARY KEY, until REAL)")
    q("CREATE TABLE IF NOT EXISTS alerts (phone TEXT PRIMARY KEY, last_ts REAL)")
    # Dashboard: editable settings (the bot prompt lives here once seeded)
    # and one row per customer with their service tag + country.
    q("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, "
      "updated_ts REAL)")
    q("CREATE TABLE IF NOT EXISTS customers (phone TEXT PRIMARY KEY, "
      "service_tag TEXT, country TEXT, tag_locked INTEGER DEFAULT 0, "
      "first_seen REAL, last_seen REAL)")
    # Lead pipeline + notes (added later; migrate older databases).
    cols = {r[1] for r in q("PRAGMA table_info(customers)", fetch=True)}
    if "status" not in cols:
        q("ALTER TABLE customers ADD COLUMN status TEXT DEFAULT 'New'")
    if "notes" not in cols:
        q("ALTER TABLE customers ADD COLUMN notes TEXT DEFAULT ''")
    # Manual (human) replies from the dashboard: who sent each message.
    # Older rows have no source; role tells customer vs bot for those.
    msg_cols = {r[1] for r in q("PRAGMA table_info(messages)", fetch=True)}
    if "source" not in msg_cols:
        q("ALTER TABLE messages ADD COLUMN source TEXT DEFAULT ''")
    q("CREATE TABLE IF NOT EXISTS handoff_events (id INTEGER PRIMARY KEY "
      "AUTOINCREMENT, phone TEXT, ts REAL)")
    q("CREATE TABLE IF NOT EXISTS prompt_history (id INTEGER PRIMARY KEY "
      "AUTOINCREMENT, prompt TEXT, ts REAL)")
    _seed_prompt()
    _backfill_customers()


def get_setting(key):
    rows = q("SELECT value FROM settings WHERE key=?", (key,), fetch=True)
    return rows[0][0] if rows else None


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings (key, value, updated_ts) VALUES (?,?,?)",
      (key, value, time.time()))


def default_prompt_text():
    try:
        return (Path(__file__).parent / "system_prompt.txt").read_text(encoding="utf-8")
    except OSError:
        return ""


def _seed_prompt():
    """First run: copy system_prompt.txt into the DB so the dashboard can
    edit it. Later edits in the dashboard win over the file; the dashboard
    'Reset to default' button re-copies the file."""
    try:
        if not (get_setting("system_prompt") or "").strip():
            text = default_prompt_text()
            if text.strip():
                set_setting("system_prompt", text)
    except Exception:
        log.exception("Could not seed system prompt into DB")


def load_history(phone):
    rows = q("SELECT role, content FROM messages WHERE phone=? ORDER BY id DESC LIMIT ?",
             (phone, HISTORY_LIMIT), fetch=True)
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def save_message(phone, role, content, source=None):
    # source: 'customer' | 'bot' | 'manual' (human reply from dashboard).
    # Manual replies keep role='assistant' so the bot's history includes
    # what the human already told the customer.
    if source is None:
        source = "customer" if role == "user" else "bot"
    q("INSERT INTO messages (phone, role, content, ts, source) "
      "VALUES (?,?,?,?,?)", (phone, role, content, time.time(), source))
    if role == "user":
        try:
            refresh_customer_tag(phone)
        except Exception:
            log.exception("Customer tagging failed for %s", phone)


# ------------------------------------------------- customer tagging
# Lightweight, explainable keyword tagging: no extra AI call per message.
# The tag is recomputed from ALL of the customer's own messages, so it
# sharpens as the conversation grows. A tag set by hand in the dashboard
# (tag_locked=1) is never overwritten automatically.
SERVICE_TAGS = ["International account handling", "Pakistan account handling",
                 "Mentorship", "MC011", "MC999", "Unknown"]
CUSTOMER_STATUSES = ["New", "Interested", "Handoff", "Converted", "Lost"]


def bot_globally_paused():
    """Dashboard on/off switch: when on, the bot records messages but
    sends no replies (a human is handling WhatsApp manually)."""
    try:
        return get_setting("bot_paused") == "1"
    except Exception:
        return False


def record_handoff(phone):
    q("INSERT INTO handoff_events (phone, ts) VALUES (?,?)",
      (phone, time.time()))
    refresh_customer_tag(phone)
    # Move the lead to Handoff, unless Asad already closed it.
    q("UPDATE customers SET status='Handoff' WHERE phone=? "
      "AND COALESCE(status,'New') NOT IN ('Converted','Lost')", (phone,))


def record_prompt_version(text):
    """Keep the last 10 prompt versions so a bad edit can be undone."""
    if not (text or "").strip():
        return
    rows = q("SELECT prompt FROM prompt_history ORDER BY id DESC LIMIT 1",
             fetch=True)
    if rows and rows[0][0] == text:
        return
    q("INSERT INTO prompt_history (prompt, ts) VALUES (?,?)",
      (text, time.time()))
    q("DELETE FROM prompt_history WHERE id NOT IN "
      "(SELECT id FROM prompt_history ORDER BY id DESC LIMIT 10)")

_COUNTRY_PATTERNS = [
    ("Pakistan", r"\bpakistan(i)?\b"),
    ("United Kingdom", r"\b(uk|united kingdom|england|britain|london)\b"),
    ("United States", r"\b(usa|united states|america|u\.s\.a?\.?)\b"),
    ("Canada", r"\bcanada\b"),
    ("Australia", r"\baustralia\b"),
    ("UAE", r"\b(uae|dubai|abu dhabi|emirates)\b"),
    ("Saudi Arabia", r"\b(saudi|riyadh|jeddah)\b"),
    ("India", r"\bindia(n)?\b"),
    ("Germany", r"\bgermany\b"),
    ("France", r"\bfrance\b"),
    ("Italy", r"\bitaly\b"),
    ("Spain", r"\bspain\b"),
    ("Netherlands", r"\b(netherlands|holland)\b"),
    ("Ireland", r"\bireland\b"),
]


def _count(pattern, text):
    return len(re.findall(pattern, text))


def classify_customer(texts):
    """texts: the customer's own messages. Returns (service_tag, country).

    Country comes only from what the customer actually wrote (e.g. "I live
    in the UK"), never guessed from the phone number.
    """
    text = " \n ".join(texts or []).lower()
    if not text.strip():
        return "Unknown", ""

    country = ""
    best = 0
    for name, pattern in _COUNTRY_PATTERNS:
        hits = _count(pattern, text)
        if hits > best:
            best, country = hits, name

    scores = {tag: 0 for tag in SERVICE_TAGS}
    # Specific services first: these words are unambiguous.
    scores["MC011"] += 5 * _count(r"\bmc\s?0?11\b", text)
    scores["MC999"] += 5 * _count(r"\bmc\s?999\b", text)
    if _count(r"\b(reinstate|reinstatement|suspend(ed)?|restricted account|"
              r"account (is )?(banned|blocked|closed))\b", text):
        # Reinstatement talk without a code: weak signal for both.
        scores["MC011"] += 1
        scores["MC999"] += 1
    scores["Mentorship"] += 3 * _count(
        r"\b(mentorship|mentor|course|classes|class|training|seekhna|"
        r"learn(ing)? ebay|multan|batch|enroll|admission)\b", text)
    # Account handling: split by where the customer lives / which account.
    account_talk = _count(
        r"\b(account handling|handle my account|manage my account|"
        r"account manage|dropshipping|wholesale|investment|invest|"
        r"profit shar\w*|seller account)\b", text)
    if account_talk:
        if country == "Pakistan" or _count(r"\bpakistani account\b", text):
            scores["Pakistan account handling"] += 3 * account_talk
        elif country or _count(r"\b(international|abroad|outside pakistan|"
                               r"foreign)\b", text):
            scores["International account handling"] += 3 * account_talk
        else:
            # Account talk but country unknown yet: leave Unknown until
            # the customer says where they live (the bot asks first).
            scores["International account handling"] += account_talk
            scores["Pakistan account handling"] += account_talk
    scores["Pakistan account handling"] += 3 * _count(r"\bpakistani account\b", text)
    scores["International account handling"] += 3 * _count(
        r"\b(international account|us account|usa account|uk account|"
        r"american account|british account)\b", text)

    tag = max(SERVICE_TAGS[:-1], key=lambda t: scores[t])
    if scores[tag] <= 0:
        tag = "Unknown"
    elif (scores["International account handling"]
          == scores["Pakistan account handling"] == scores[tag]
          and not country):
        tag = "Unknown"  # tied account talk, country still unknown
    return tag, country


def refresh_customer_tag(phone):
    rows = q("SELECT content, ts FROM messages WHERE phone=? AND role='user' "
             "ORDER BY id", (phone,), fetch=True)
    texts = [r[0] for r in rows]
    first_seen = rows[0][1] if rows else time.time()
    last_seen = rows[-1][1] if rows else time.time()
    existing = q("SELECT service_tag, country, tag_locked FROM customers "
                 "WHERE phone=?", (phone,), fetch=True)
    if existing and existing[0][2]:  # manual tag: only refresh last_seen
        q("UPDATE customers SET last_seen=? WHERE phone=?", (last_seen, phone))
        return
    tag, country = classify_customer(texts)
    # Upsert that preserves dashboard-owned fields (status, notes).
    q("INSERT INTO customers "
      "(phone, service_tag, country, tag_locked, first_seen, last_seen) "
      "VALUES (?,?,?,0,?,?) "
      "ON CONFLICT(phone) DO UPDATE SET service_tag=excluded.service_tag, "
      "country=excluded.country, first_seen=excluded.first_seen, "
      "last_seen=excluded.last_seen",
      (phone, tag, country, first_seen, last_seen))


def _backfill_customers():
    """Tag customers who messaged before the dashboard existed."""
    try:
        phones = q("SELECT DISTINCT phone FROM messages WHERE phone NOT IN "
                   "(SELECT phone FROM customers)", fetch=True)
        for (phone,) in phones:
            if phone:
                refresh_customer_tag(phone)
    except Exception:
        log.exception("Customer backfill failed")


init_db()


def is_paused(phone):
    rows = q("SELECT until FROM paused WHERE phone=?", (phone,), fetch=True)
    return bool(rows) and rows[0][0] > time.time()


def pause(phone, hours):
    q("INSERT OR REPLACE INTO paused (phone, until) VALUES (?,?)",
      (phone, time.time() + hours * 3600))


def resume(phone):
    q("DELETE FROM paused WHERE phone=?", (phone,))


def last_alert_ts(phone):
    rows = q("SELECT last_ts FROM alerts WHERE phone=?", (phone,), fetch=True)
    return rows[0][0] if rows else 0


def record_alert(phone):
    q("INSERT OR REPLACE INTO alerts (phone, last_ts) VALUES (?,?)",
      (phone, time.time()))


# ---------------------------------------------------------------- WhatsApp
def _graph_url(path):
    return f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/{path}"


def send_whatsapp_detailed(to, text):
    """Send a WhatsApp text. Returns (True, "") or (False, plain error)
    so the dashboard can tell the human exactly why a reply failed."""
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        return False, ("WhatsApp is not connected yet (WHATSAPP_TOKEN / "
                       "PHONE_NUMBER_ID missing), so the message was not sent.")
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text",
               "text": {"body": text[:4000]}}
    try:
        r = requests.post(_graph_url("messages"), json=payload, timeout=20,
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"})
        if r.status_code >= 300:
            log.error("WhatsApp send failed (%s): %s", r.status_code, r.text)
            detail = ""
            try:
                err = (r.json() or {}).get("error") or {}
                if err.get("code") == 131047:
                    detail = ("WhatsApp refused it: more than 24 hours since "
                              "the customer last wrote, so only an approved "
                              "template can be sent now.")
                elif err.get("message"):
                    detail = f"WhatsApp refused it: {err['message']}"
            except Exception:
                pass
            return False, detail or f"WhatsApp send failed (HTTP {r.status_code})."
        return True, ""
    except requests.RequestException as e:
        log.error("WhatsApp send error: %s", e)
        return False, "Could not reach WhatsApp (network error). Try again."


def send_whatsapp(to, text):
    return send_whatsapp_detailed(to, text)[0]


def _template_param(text, limit=250):
    """Make text safe for a WhatsApp template variable.

    Meta rejects template parameters containing newlines, tabs, or long runs
    of spaces, so collapse all whitespace and keep each variable short.
    """
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) > limit:
        clean = clean[: limit - 3].rstrip() + "..."
    return clean or "-"


def send_whatsapp_template(to, template_name, language, params):
    """Send a pre-approved WhatsApp template message. Returns True on success."""
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": _template_param(p)} for p in params
                    ],
                }
            ],
        },
    }
    try:
        r = requests.post(_graph_url("messages"), json=payload, timeout=20,
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"})
        if r.status_code >= 300:
            log.error("WhatsApp template send failed (%s): %s", r.status_code, r.text)
            return False
        return True
    except requests.RequestException as e:
        log.error("WhatsApp template send error: %s", e)
        return False


def fetch_media(media_id):
    """Download a voice note from WhatsApp. Returns (bytes, mime_type)."""
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    info = requests.get(f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}",
                        headers=headers, timeout=20)
    info.raise_for_status()
    meta = info.json()
    if int(meta.get("file_size") or 0) > MAX_AUDIO_BYTES:
        raise ValueError("voice note too large")
    r = requests.get(meta["url"], headers=headers, timeout=30)
    r.raise_for_status()
    if len(r.content) > MAX_AUDIO_BYTES:
        raise ValueError("voice note too large")
    return r.content, meta.get("mime_type") or "audio/ogg"


def voice_to_text(audio):
    """Voice note -> transcript, or None if it could not be understood."""
    try:
        data, mime = fetch_media(audio["id"])
        text = (transcribe(data, mime) or "").strip()
    except Exception:
        log.exception("Voice note failed")
        return None
    if not text or "[UNCLEAR]" in text.upper():
        return None
    return text


def mark_read(msg_id):
    try:
        requests.post(_graph_url("messages"), timeout=10,
                      headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                      json={"messaging_product": "whatsapp", "status": "read",
                            "message_id": msg_id})
    except requests.RequestException:
        pass


def notify_team(customer, last_msg, bot_reply):
    text = (f"NEXORAA bot needs a human\n"
            f"Customer: +{customer}\nchat: https://wa.me/{customer}\n\n"
            f"Customer said: {last_msg[:300]}\nBot replied: {bot_reply[:300]}\n\n"
            f"The bot is paused for this customer for {HANDOFF_PAUSE_HOURS:g}h. "
            f"Reply 'resume {customer}' here to turn it back on sooner.")
    if OWNER_WHATSAPP:
        # First choice: the pre-approved template. Unlike a normal text, a
        # template can reach the owner even if they have not messaged the bot
        # number in the last 24 hours. The template body must have 5 variables
        # in this order (see SETUP.md):
        #   {{1}} customer number, {{2}} customer message, {{3}} bot reply,
        #   {{4}} pause hours, {{5}} customer number again (for 'resume').
        sent = False
        if HANDOFF_TEMPLATE_NAME:
            sent = send_whatsapp_template(
                OWNER_WHATSAPP,
                HANDOFF_TEMPLATE_NAME,
                HANDOFF_TEMPLATE_LANGUAGE,
                [customer, last_msg, bot_reply,
                 f"{HANDOFF_PAUSE_HOURS:g}", customer],
            )
        if not sent:
            # Fallback: a normal text. WhatsApp only allows this if the owner
            # messaged the bot number within the last 24h (see SETUP.md).
            log.warning("Template handoff alert not sent; trying normal text")
            send_whatsapp(OWNER_WHATSAPP, text)
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                          json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=10)
        except requests.RequestException as e:
            log.error("Telegram notify failed: %s", e)
    record_alert(customer)
    log.info("HANDOFF for %s", customer)


# ---------------------------------------------------------------- logic
OWNER_HELP = ("Assalam-o-Alaikum! This number is set as the NEXORAA bot owner, "
              "so the bot will not treat you as a customer.\n"
              "Commands you can send here:\n"
              "resume 923001234567  (turn the bot back on for a customer)\n"
              "pause 923001234567  (silence the bot for a customer)\n"
              "To test the bot like a customer, message it from a different number.")

# One lock per customer: rapid consecutive messages from the same person are
# handled in order (no out-of-order or duplicated replies), while different
# customers still run in parallel.
_sender_locks = {}
_sender_locks_guard = threading.Lock()


def _sender_lock(phone):
    with _sender_locks_guard:
        return _sender_locks.setdefault(phone, threading.Lock())


def handle_owner_command(text):
    """Owner can send 'resume 923001234567' or 'pause 923001234567'."""
    m = re.match(r"^(resume|pause)\s+\+?(\d{8,15})\s*$", text.strip(), re.I)
    if not m:
        return False
    action, number = m.group(1).lower(), m.group(2)
    if action == "resume":
        resume(number)
        send_whatsapp(OWNER_WHATSAPP, f"Bot resumed for +{number}.")
    else:
        pause(number, 24 * 30)
        send_whatsapp(OWNER_WHATSAPP, f"Bot paused for +{number}. Send 'resume {number}' to re-enable.")
    return True


def handle_message(msg):
    sender = re.sub(r"\D", "", msg.get("from", ""))
    if not msg.get("id") or not sender:
        return
    with _sender_lock(sender):
        _handle_message_locked(msg, sender)


def _handle_message_locked(msg, sender):
    msg_id = msg.get("id")
    try:  # Meta can deliver the same message twice; ignore repeats
        q("INSERT INTO seen (msg_id, ts) VALUES (?,?)", (msg_id, time.time()))
    except sqlite3.IntegrityError:
        return

    mark_read(msg_id)
    mtype = msg.get("type")
    text = msg.get("text", {}).get("body", "").strip() if mtype == "text" else ""

    if OWNER_WHATSAPP and sender == OWNER_WHATSAPP:
        # The owner is never a customer: only commands, otherwise explain.
        # (Otherwise the bot would send Asad a sales pitch and could even
        # trigger a handoff alert about his own message.)
        if not (text and handle_owner_command(text)):
            send_whatsapp(OWNER_WHATSAPP, OWNER_HELP)
        return
    if bot_globally_paused():
        # Dashboard switch is OFF: record everything, reply to nobody.
        # The webhook still answers Meta normally, so nothing breaks;
        # a human replies from WhatsApp directly.
        if text:
            save_message(sender, "user", text)
        elif mtype == "audio":
            save_message(sender, "user", "[Voice message, not transcribed]")
        return
    if is_paused(sender):  # a human is handling this customer
        if text:
            save_message(sender, "user", text)
        elif mtype == "audio":
            save_message(sender, "user", "[Voice message, not transcribed]")
        # Do not swallow it silently: re-alert the owner, throttled, so a
        # customer who writes again while paused is not missed. The bot
        # itself stays silent; only the owner is notified.
        if time.time() - last_alert_ts(sender) >= PAUSED_REALERT_MINUTES * 60:
            notify_team(sender, text or "[Voice message]",
                        "(Bot is paused for this customer; they wrote again.)")
        return

    if mtype == "audio":
        spoken = voice_to_text(msg.get("audio", {}))
        if spoken is None:
            send_whatsapp(sender, VOICE_FAIL_REPLY)
            return
        text = f"[Voice message] {spoken}"
    elif not text:
        send_whatsapp(sender, NON_TEXT_REPLY)
        return

    history = load_history(sender)
    try:
        reply, handoff = get_reply(history, text)
        if not reply:
            raise ValueError("empty reply")
    except Exception:
        log.exception("AI call failed")
        reply, handoff = FALLBACK, True

    save_message(sender, "user", text)
    save_message(sender, "assistant", reply)
    send_whatsapp(sender, reply)

    if handoff:
        if HANDOFF_PAUSE_HOURS > 0:
            pause(sender, HANDOFF_PAUSE_HOURS)
        record_handoff(sender)
        notify_team(sender, text, reply)


def process_payload(payload):
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for msg in change.get("value", {}).get("messages", []) or []:
                try:
                    handle_message(msg)
                except Exception:
                    log.exception("Error handling message")


def valid_signature(raw, header):
    if not APP_SECRET:
        log.warning("APP_SECRET not set: webhook signatures are NOT being checked")
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


# ---------------------------------------------------------------- routes
@app.get("/")
def health():
    return "NEXORAA bot is running", 200


@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":  # Meta's one-time verification handshake
        if (request.args.get("hub.mode") == "subscribe" and VERIFY_TOKEN
                and request.args.get("hub.verify_token") == VERIFY_TOKEN):
            return request.args.get("hub.challenge", ""), 200
        return "Forbidden", 403

    raw = request.get_data()
    if not valid_signature(raw, request.headers.get("X-Hub-Signature-256")):
        return "Invalid signature", 403
    payload = request.get_json(silent=True) or {}
    # Answer Meta immediately; do the slow work (AI reply) in the background.
    threading.Thread(target=process_payload, args=(payload,), daemon=True).start()
    return "OK", 200


# ---------------------------------------------------------------- dashboard
# Admin dashboard in the same Flask app, so one Railway deploy serves the
# bot and the dashboard:  https://YOUR-DOMAIN/dashboard
# Protected by the DASHBOARD_PASSWORD variable. If that variable is not
# set, the dashboard is disabled completely (never open by default).

def _dashboard_password():
    return os.getenv("DASHBOARD_PASSWORD", "")


def _csrf_token():
    token = session.get("_csrf")
    if not token:
        token = secrets.token_hex(16)
        session["_csrf"] = token
    return token


def _csrf_ok():
    sent = request.form.get("_csrf", "")
    return bool(sent) and hmac.compare_digest(sent, session.get("_csrf", ""))


def _pkt_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Karachi")
    except Exception:
        return timezone(timedelta(hours=5))  # PKT is UTC+5, no DST


def _fmt_ts(ts):
    if not ts:
        return "-"
    return (datetime.fromtimestamp(ts, _pkt_tz())
            .strftime("%d %b %Y, %I:%M %p ") + "PKT")


def dashboard_stats(now=None):
    """Overview numbers for the dashboard home page (Pakistan time)."""
    now = now or time.time()
    tz = _pkt_tz()
    today = datetime.fromtimestamp(now, tz).date()
    day_start = datetime(today.year, today.month, today.day, tzinfo=tz).timestamp()
    week_start = day_start - 6 * 86400

    def one(sql, params=()):
        rows = q(sql, params, fetch=True)
        return rows[0][0] if rows and rows[0][0] is not None else 0

    stats = {
        "customers_today": one("SELECT COUNT(*) FROM customers WHERE first_seen>=?",
                               (day_start,)),
        "customers_7d": one("SELECT COUNT(*) FROM customers WHERE first_seen>=?",
                            (week_start,)),
        "customers_total": one("SELECT COUNT(*) FROM customers"),
        "messages_today": one("SELECT COUNT(*) FROM messages WHERE role='user' "
                              "AND ts>=?", (day_start,)),
        "handoffs_today": one("SELECT COUNT(*) FROM handoff_events WHERE ts>=?",
                              (day_start,)),
        "last_message_ts": one("SELECT MAX(ts) FROM messages"),
        "paused_now": one("SELECT COUNT(*) FROM paused WHERE until>?", (now,)),
    }
    # Last 14 days: new customers + customer messages per day.
    days = []
    first_seen = [r[0] for r in q("SELECT first_seen FROM customers", fetch=True)]
    msg_ts = [r[0] for r in q("SELECT ts FROM messages WHERE role='user'",
                               fetch=True)]
    for offset in range(13, -1, -1):
        date = today - timedelta(days=offset)
        days.append({
            "date": date,
            "new_customers": sum(
                1 for ts in first_seen
                if ts and datetime.fromtimestamp(ts, tz).date() == date),
            "messages": sum(
                1 for ts in msg_ts
                if ts and datetime.fromtimestamp(ts, tz).date() == date),
        })
    stats["days"] = days
    stats["countries"] = q(
        "SELECT country, COUNT(*) FROM customers WHERE country<>'' "
        "GROUP BY country ORDER BY COUNT(*) DESC", fetch=True)
    stats["statuses"] = {s: 0 for s in CUSTOMER_STATUSES}
    for status, n in q("SELECT COALESCE(status,'New'), COUNT(*) FROM customers "
                       "GROUP BY status", fetch=True):
        if status in stats["statuses"]:
            stats["statuses"][status] = n
    return stats


def needs_attention_rows():
    """Paused/handoff customers + anyone whose last message got no reply."""
    now = time.time()
    rows = q(
        "SELECT c.phone, c.service_tag, c.country, COALESCE(c.status,'New'), "
        "c.last_seen, "
        "(SELECT role FROM messages m WHERE m.phone=c.phone "
        " ORDER BY m.id DESC LIMIT 1), "
        "(SELECT content FROM messages m WHERE m.phone=c.phone "
        " ORDER BY m.id DESC LIMIT 1), "
        "(SELECT until FROM paused p WHERE p.phone=c.phone) "
        "FROM customers c ORDER BY c.last_seen DESC", fetch=True)
    out = []
    for phone, tag, country, status, last_seen, last_role, snippet, until in rows:
        reasons = []
        if until and until > now:
            reasons.append("Bot paused - human handling")
        if status == "Handoff":
            reasons.append("Marked Handoff")
        if last_role == "user":
            reasons.append("Last message has no bot reply")
        if reasons:
            out.append({"phone": phone, "tag": tag or "Unknown",
                        "country": country or "", "status": status,
                        "last_seen": last_seen, "snippet": snippet or "",
                        "reasons": reasons})
    return out


_DASH_CSS = """
:root{--bg:#0b0e0c;--panel:#10140f;--surface:#121613;--surface2:#171c19;
--line:#242b26;--line-soft:#1b211c;--line2:#2e3831;--text:#f2f4ef;
--muted:#9aa79c;--faint:#6e7d70;--accent:#c6f24e;--accent-ink:#16210a;
--danger:#ff7a6b;--amber:#e8b34b;--radius:14px}
*{box-sizing:border-box}
html,body{height:100%}
body{font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
margin:0;background:var(--bg);color:var(--text);line-height:1.55;font-size:15px;
-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.5;z-index:0;
background-image:linear-gradient(rgba(255,255,255,.016) 1px,transparent 1px),
linear-gradient(90deg,rgba(255,255,255,.016) 1px,transparent 1px);
background-size:72px 72px}
::selection{background:var(--accent);color:var(--accent-ink)}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#2c362e;border-radius:99px}
::-webkit-scrollbar-thumb:hover{background:#3d4a3f}
a{color:var(--text);text-decoration:none;transition:color .15s}
a:hover{color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:6px}

/* ---------- app shell: rail | chat list | pane ---------- */
.shell{position:relative;z-index:1;display:flex;height:100vh;height:100dvh;overflow:hidden}
.rail{width:68px;flex:0 0 68px;background:var(--panel);border-right:1px solid var(--line);
display:flex;flex-direction:column;align-items:center;padding:16px 0 12px;gap:2px;overflow-y:auto}
.rail .orb{width:38px;height:38px;border-radius:11px;background:var(--accent);
color:var(--accent-ink);font-weight:900;font-size:19px;display:grid;place-items:center;
transform:rotate(-4deg);margin-bottom:18px;box-shadow:3px 3px 0 rgba(198,242,78,.18);flex:0 0 auto}
.rail a,.rail button.rail-btn{width:46px;height:46px;border-radius:13px;display:grid;
place-items:center;position:relative;color:var(--muted);background:transparent;
border:0;cursor:pointer;padding:0;min-height:46px;flex:0 0 auto}
.rail a svg,.rail button.rail-btn svg{width:21px;height:21px}
.rail a:hover,.rail button.rail-btn:hover{background:var(--surface2);color:var(--text);transform:none}
.rail a.active{background:var(--surface2);color:var(--accent)}
.rail a.active::before{content:"";position:absolute;left:-11px;top:12px;bottom:12px;
width:3px;border-radius:3px;background:var(--accent)}
.rail .tip{font-size:8.5px;letter-spacing:.05em;text-transform:uppercase;
color:var(--faint);margin:1px 0 7px;white-space:nowrap;font-weight:650}
.rail .spacer{flex:1;min-height:10px}
.rail form{margin:0;display:flex;flex-direction:column;align-items:center}
.rail .bot-off-btn{color:var(--danger)}
.nav-badge{position:absolute;top:4px;right:3px;min-width:18px;height:18px;padding:0 5px;
border-radius:99px;background:var(--danger);color:#2a0f0b;font-size:11px;font-weight:850;
display:grid;place-items:center}
.nav-badge[hidden]{display:none}

/* ---------- chat list column ---------- */
.list-col{width:372px;flex:0 0 372px;background:rgba(16,20,15,.94);
border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0;min-width:0}
.list-head{padding:20px 20px 13px;border-bottom:1px solid var(--line-soft)}
.list-head .kicker{color:var(--accent);font-size:10.5px;font-weight:800;
letter-spacing:.18em;text-transform:uppercase;margin:0 0 5px}
.list-head .row{display:flex;align-items:center;justify-content:space-between;gap:10px}
.list-head h1{font-size:24px;font-weight:800;letter-spacing:-.02em;margin:0}
.search-form{margin:13px 0 0;position:relative}
.search-form input{margin:0;padding:10px 13px 10px 36px;border-radius:11px;font-size:13.5px}
.search-form svg{position:absolute;left:12px;top:50%;transform:translateY(-50%);
width:15px;height:15px;color:var(--faint);pointer-events:none}
.chips{display:flex;gap:6px;margin-top:11px;flex-wrap:wrap}
.chip{font-size:11.5px;font-weight:650;padding:4px 11px;border-radius:999px;
border:1px solid var(--line2);color:var(--muted);background:transparent}
.chip:hover{color:var(--text);border-color:#3d4a3f}
.chip.on{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.more-filters{margin-top:10px}
.more-filters summary{cursor:pointer;color:var(--faint);font-size:12px;font-weight:700;
letter-spacing:.06em;text-transform:uppercase;list-style:none}
.more-filters summary::-webkit-details-marker{display:none}
.more-filters summary:hover{color:var(--accent)}
.more-filters form{display:grid;grid-template-columns:1fr 1fr;gap:0 10px;margin-top:10px}
.more-filters select{margin:0 0 10px;padding:9px 10px;font-size:13px}
.more-filters .row{grid-column:1/-1}
.rows{flex:1;overflow-y:auto;min-height:0}
.chat-row{display:flex;gap:12px;padding:13px 20px;border-bottom:1px solid var(--line-soft);
position:relative;align-items:flex-start;color:var(--text)}
.chat-row:hover{background:rgba(255,255,255,.025);color:var(--text)}
.chat-row.selected{background:var(--surface2)}
.chat-row.selected::before{content:"";position:absolute;left:0;top:0;bottom:0;
width:3px;background:var(--accent)}
.chat-row.has-new{background:rgba(198,242,78,.05)}
.chat-row.flash{animation:cardflash 1.6s ease-out}
@keyframes cardflash{0%{background:rgba(198,242,78,.22)}100%{background:rgba(198,242,78,.05)}}
.avatar{width:42px;height:42px;border-radius:50%;flex:0 0 42px;display:grid;
place-items:center;font-weight:800;font-size:13px;color:#10140f;
background:hsl(var(--hue,90) 55% 72%);border:2px solid rgba(255,255,255,.12)}
.chat-main{flex:1;min-width:0}
.chat-top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.chat-top .phone{font-weight:700;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chat-top .time{font-size:11px;color:var(--faint);white-space:nowrap;font-variant-numeric:tabular-nums}
.chat-row.has-new .time{color:var(--accent);font-weight:750}
.preview{color:var(--muted);font-size:12.8px;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;margin-top:1px}
.meta{display:flex;gap:5px;margin-top:7px;align-items:center;flex-wrap:wrap}
.unread-dot{width:10px;height:10px;border-radius:99px;background:var(--accent);
flex:0 0 auto;margin-left:auto;box-shadow:0 0 0 4px rgba(198,242,78,.16)}
.list-foot{border-top:1px solid var(--line);padding:11px 20px 13px;background:var(--panel)}
.list-foot .stats{display:flex}
.list-foot .stat{flex:1;min-width:0}
.list-foot .stat+.stat{border-left:1px solid var(--line-soft);padding-left:13px}
.list-foot .n{font-size:17px;font-weight:800;font-variant-numeric:tabular-nums;letter-spacing:-.01em}
.list-foot .n em{font-style:normal;color:var(--accent)}
.micro{font-size:10px;letter-spacing:.13em;text-transform:uppercase;color:var(--faint);font-weight:700}
.list-foot .shown{margin-top:8px;color:var(--faint);font-size:11.5px}

/* ---------- badges / pills ---------- */
.badge{display:inline-flex;align-items:center;gap:6px;padding:2.5px 9px;border-radius:99px;
font-size:10.5px;font-weight:750;letter-spacing:.04em;text-transform:uppercase;
border:1px solid var(--line2);background:transparent;color:#c9d4c9;white-space:nowrap;line-height:1.35}
.badge.tag-international{color:#8fd0e8;border-color:rgba(143,208,232,.4)}
.badge.tag-pakistan{color:#9fe3b1;border-color:rgba(159,227,177,.4)}
.badge.tag-mentorship{color:#d3b8f0;border-color:rgba(211,184,240,.4)}
.badge.tag-mc011{color:#f0cd8a;border-color:rgba(240,205,138,.45)}
.badge.tag-mc999{color:#f2a9c4;border-color:rgba(242,169,196,.4)}
.badge.tag-unknown,.badge.grey{color:var(--muted)}
.badge.status-new{color:#8fd0e8}
.badge.status-interested{color:var(--accent);border-color:rgba(198,242,78,.45)}
.badge.status-handoff{color:#ffb0a4;border-color:rgba(255,122,107,.5)}
.badge.status-converted{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
.badge.status-lost{color:var(--faint)}
.badge.red{background:rgba(255,122,107,.14);color:#ffb0a4;border-color:rgba(255,122,107,.5)}

/* ---------- right pane ---------- */
.pane{flex:1;min-width:0;display:flex;flex-direction:column;background:rgba(11,14,12,.86);position:relative}
.pane-scroll{flex:1;overflow-y:auto;min-height:0}
.pane-inner{max-width:920px;margin:0 auto;padding:34px 30px 64px}
.pane-topbar{display:flex;justify-content:flex-end;padding:14px 22px 0}
h2{font-size:28px;font-weight:800;letter-spacing:-.025em;margin:26px 0 14px}
h2:first-child{margin-top:0}
h3{font-size:13px;font-weight:800;letter-spacing:.14em;text-transform:uppercase;
color:var(--muted);margin:2px 0 14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
padding:22px 24px;margin:0 0 14px}
.card.paused{border-color:rgba(255,122,107,.55);box-shadow:inset 3px 0 0 var(--danger)}
.customer-card{transition:border-color .15s,background .15s}
.customer-card:hover{border-color:var(--line2);background:var(--surface2)}
.cust-head{display:flex;align-items:center;gap:13px;flex-wrap:wrap}
.phone{font-size:16px;font-weight:750;color:var(--text)}
.phone:hover{color:var(--accent)}
.muted{color:var(--muted);font-size:13.5px}
.snippet{color:#d9e0d6;margin:10px 0 5px;overflow-wrap:anywhere;max-width:72ch}
.hero{margin:2px 0 26px;max-width:640px}
.hero .kicker{color:var(--accent);font-size:11px;font-weight:800;letter-spacing:.3em;
text-transform:uppercase;margin:0 0 12px}
.hero h2{font-size:42px;line-height:1.05;margin:0 0 12px;letter-spacing:-.035em}
.hero p{margin:0;color:var(--muted);font-size:16px;max-width:52ch}
.counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));
border-top:1px solid var(--line);border-bottom:1px solid var(--line);margin:0 0 20px}
.count{padding:18px 16px 16px;border-left:1px solid var(--line)}
.count:first-child{border-left:0;padding-left:2px}
.count b{display:block;font-size:34px;line-height:1;font-weight:850;letter-spacing:-.035em;
font-variant-numeric:tabular-nums}
.count span{display:block;margin-top:8px;color:var(--faint);font-size:10.5px;font-weight:750;
letter-spacing:.12em;text-transform:uppercase;line-height:1.45}
.card .counts{border:0;margin:0}
.card .count{padding:6px 14px}
.card .count b{font-size:26px}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 18px}
.bot-off-banner{display:flex;gap:13px;align-items:center;border-radius:var(--radius);
padding:15px 19px;margin:0 0 16px;font-weight:700;color:#ffe3de;background:#241312;
border:1px solid rgba(255,122,107,.55)}
.pulse{width:11px;height:11px;border-radius:99px;background:var(--danger);flex:0 0 auto;
animation:pulse 1.7s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(255,122,107,.5)}
70%{box-shadow:0 0 0 11px rgba(255,122,107,0)}100%{box-shadow:0 0 0 0 rgba(255,122,107,0)}}
.chart{display:flex;align-items:flex-end;gap:7px;height:168px;padding:16px 2px 0;
border-bottom:1px solid var(--line2)}
.bar-col{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;
height:100%;gap:7px;min-width:0}
.bar-val{font-size:11px;font-weight:800;color:var(--muted);font-variant-numeric:tabular-nums}
.bar{width:100%;max-width:34px;border-radius:5px 5px 0 0;min-height:3px;background:#39463b}
.bar-col:last-child .bar{background:var(--accent)}
.bar-col:hover .bar{background:#5a6d5d}
.bar-col:last-child:hover .bar{background:#d4ff63}
.bar-day{font-size:10px;color:var(--faint);white-space:nowrap;transform:rotate(-38deg);
transform-origin:center;height:27px}
.chart-legend{display:flex;gap:18px;flex-wrap:wrap;color:var(--faint);font-size:12.5px;margin-top:10px}
.empty{padding:38px 22px;text-align:center;color:var(--muted)}
.empty b{display:block;color:var(--text);font-size:16px;margin-bottom:6px}
.pane .empty{border:1px dashed var(--line2);border-radius:var(--radius);margin-bottom:14px}

/* ---------- conversation ---------- */
.pane-head{display:flex;align-items:center;gap:13px;padding:13px 22px;
border-bottom:1px solid var(--line);background:rgba(16,20,15,.94);flex-wrap:wrap}
.pane-head .avatar{width:40px;height:40px;flex-basis:40px}
.pane-head h2{font-size:16.5px;margin:0;letter-spacing:-.01em}
.pane-head .sub{font-size:12px;color:var(--muted);margin-top:1px}
.pane-head .head-actions{margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.back-btn{display:none;font-weight:750;color:var(--accent);font-size:15px;padding:6px 4px}
.controls{border-bottom:1px solid var(--line);background:rgba(16,20,15,.6)}
.controls summary{cursor:pointer;padding:11px 22px;color:var(--muted);font-size:12.5px;
font-weight:750;letter-spacing:.07em;text-transform:uppercase;list-style:none}
.controls summary::-webkit-details-marker{display:none}
.controls summary:hover{color:var(--accent)}
.controls-body{padding:6px 22px 20px;display:grid;
grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:8px 30px;max-height:46vh;overflow-y:auto}
.controls-body h3{margin-top:14px}
.thread{flex:1;overflow-y:auto;min-height:0;padding:24px 7% 18px;display:flex;flex-direction:column}
.msg{max-width:68%;padding:11px 15px;border-radius:16px;margin:0 0 12px;
overflow-wrap:anywhere;white-space:pre-wrap;line-height:1.55;font-size:14.5px;clear:both}
.msg.user{background:#1b211c;border:1px solid var(--line-soft);
border-bottom-left-radius:5px;align-self:flex-start}
.msg.assistant{background:#1d2a14;border:1px solid rgba(198,242,78,.28);
border-bottom-right-radius:5px;align-self:flex-end;color:#eef6df}
.msg .muted{display:block;margin-top:7px;font-size:10.5px;letter-spacing:.05em;
text-transform:uppercase;color:var(--faint)}
.msg.assistant .muted{color:#93a87e}
.msg.manual{background:#2a2410;border:1px solid rgba(230,201,78,.45);
border-bottom-right-radius:5px;align-self:flex-end;color:#fdf6dd}
.msg.manual .muted{color:#c9b678}
.msg.flash{animation:msgflash 1.6s ease-out}
@keyframes msgflash{0%{box-shadow:0 0 0 3px rgba(198,242,78,.55)}
100%{box-shadow:0 0 0 0 rgba(198,242,78,0)}}
.composer{border-top:1px solid var(--line);padding:13px 22px 15px;
background:rgba(16,20,15,.94);display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.composer .box{flex:1;min-width:200px;border:1px solid var(--line);border-radius:13px;
padding:11px 15px;color:var(--faint);font-size:13.5px;background:var(--surface)}
.composer .hint{font-size:12px;color:var(--muted)}
.composer .hint b{color:var(--text)}
.composer form{display:flex;gap:10px;flex:1;align-items:flex-end;min-width:220px}
.composer textarea{flex:1;margin:0;min-height:44px;max-height:130px;resize:vertical;
font-family:inherit;font-size:14.5px;border-radius:13px}
.composer .send-btn{min-height:44px;white-space:nowrap}
.composer .send-btn[disabled]{opacity:.55;cursor:wait;transform:none}
.composer-note{flex-basis:100%;font-size:12.5px;color:var(--muted)}
.composer-note .error,.composer-note .ok{margin:0;padding:9px 13px}
.rail button.rail-btn.muted-sound{color:var(--faint);opacity:.65}
.new-msgs-pill{position:absolute;left:50%;bottom:86px;transform:translateX(-50%);
z-index:60;box-shadow:0 14px 34px rgba(0,0,0,.5)}
.new-msgs-pill[hidden]{display:none}

/* ---------- forms / buttons ---------- */
button,.btn{appearance:none;cursor:pointer;display:inline-flex;align-items:center;
justify-content:center;gap:8px;padding:10px 19px;border-radius:99px;font-size:14px;
font-weight:750;color:var(--accent-ink);background:var(--accent);border:1px solid var(--accent);
min-height:42px;text-decoration:none;font-family:inherit;
transition:transform .15s,background .15s,color .15s,border-color .15s}
button:hover,.btn:hover{background:#d4ff63;color:var(--accent-ink);transform:translateY(-1px)}
button:active,.btn:active{transform:translateY(0) scale(.98)}
button.danger{background:transparent;color:#ffb0a4;border-color:rgba(255,122,107,.55)}
button.danger:hover{background:rgba(255,122,107,.14);color:#ffc4ba}
.btn.ghost,button.ghost{background:transparent;color:#d9e0d6;border-color:var(--line2)}
.btn.ghost:hover,button.ghost:hover{background:var(--surface2);color:var(--text)}
.btn.small,button.small{padding:7px 14px;min-height:36px;font-size:13px}
label{display:block;font-weight:650;font-size:13.5px;color:#c9d4c9}
input,select,textarea{width:100%;padding:11px 13px;margin:7px 0 13px;border-radius:11px;
border:1px solid var(--line2);background:#0e120f;color:var(--text);font-size:14.5px;
outline:none;font-family:inherit;transition:border-color .15s,box-shadow .15s}
input::placeholder,textarea::placeholder{color:#5f6f61}
input:focus,select:focus,textarea:focus{border-color:var(--accent);
box-shadow:0 0 0 3px rgba(198,242,78,.18)}
select option{background:#141a16;color:var(--text)}
textarea{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
font-size:13px;line-height:1.6;resize:vertical}
.row{display:flex;flex-wrap:wrap;gap:9px;align-items:center}
.error{background:rgba(255,122,107,.1);border:1px solid rgba(255,122,107,.45);
color:#ffc4ba;padding:12px 16px;border-radius:11px}
.ok{background:rgba(198,242,78,.1);border:1px solid rgba(198,242,78,.4);
color:#dff5ae;padding:12px 16px;border-radius:11px}
hr{border:0;border-top:1px solid var(--line);margin:20px 0}
.version-row{display:flex;justify-content:space-between;gap:14px;align-items:center;
border-top:1px solid var(--line);padding:13px 0}
.live-indicator{display:inline-flex;align-items:center;gap:7px;padding:5px 11px;
border:1px solid rgba(198,242,78,.4);border-radius:99px;color:var(--accent);
font-size:11px;font-weight:800;letter-spacing:.13em;text-transform:uppercase;white-space:nowrap}
.live-dot{width:8px;height:8px;border-radius:99px;background:var(--accent);
animation:livepulse 1.8s infinite}
@keyframes livepulse{0%{box-shadow:0 0 0 0 rgba(198,242,78,.45)}
70%{box-shadow:0 0 0 8px rgba(198,242,78,0)}100%{box-shadow:0 0 0 0 rgba(198,242,78,0)}}
.live-updated{color:var(--faint);font-size:10.5px;font-weight:600;
letter-spacing:.02em;text-transform:none}

/* ---------- login / disabled ---------- */
.center-main{position:relative;z-index:1;max-width:640px;margin:0 auto;padding:38px 22px 64px}
.top-logo{display:flex;align-items:center;gap:12px;font-weight:800;letter-spacing:.22em;
font-size:15px;padding:20px 26px;position:relative;z-index:1}
.top-logo .orb{width:32px;height:32px;border-radius:9px;display:grid;place-items:center;
background:var(--accent);color:var(--accent-ink);font-size:16px;font-weight:900;
letter-spacing:0;transform:rotate(-4deg)}
.top-logo small{display:block;font-size:9px;letter-spacing:.34em;color:var(--faint);margin-top:2px}
.login-wrap{min-height:calc(100vh - 190px);display:grid;place-items:center}
.login-card{width:100%;max-width:440px;padding:40px 38px;border-radius:20px;
background:var(--surface);border:1px solid var(--line2);
box-shadow:24px 24px 0 rgba(198,242,78,.07)}
.login-card .orb{width:52px;height:52px;border-radius:14px;margin-bottom:22px;
background:var(--accent);display:grid;place-items:center;font-size:24px;font-weight:900;
color:var(--accent-ink);transform:rotate(-4deg)}
.login-card h2{margin:0 0 8px;font-size:30px}
.login-card button{width:100%;margin-top:4px}

/* ---------- mobile: WhatsApp-like ---------- */
@media(max-width:900px){
  .rail{width:56px;flex-basis:56px}
  .rail .tip{display:none}
  .rail a,.rail button.rail-btn{width:42px;height:42px;min-height:42px}
  .list-col{width:auto;flex:1;border-right:0}
  body.page-chats .pane{display:none}
  body.page-customer .list-col{display:none}
  .back-btn{display:inline-flex}
  .pane-inner{padding:24px 18px 48px}
  .hero h2{font-size:32px}
  .msg{max-width:88%}
  .thread{padding:18px 16px 14px}
  .count b{font-size:27px}
  .chart{gap:3px;height:148px}
  .bar-day{font-size:9px}
  .login-card{padding:32px 24px;box-shadow:14px 14px 0 rgba(198,242,78,.07)}
  .card{padding:18px}
}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""


_TAG_CLASSES = {
    "International account handling": "tag-international",
    "Pakistan account handling": "tag-pakistan",
    "Mentorship": "tag-mentorship",
    "MC011": "tag-mc011",
    "MC999": "tag-mc999",
    "Unknown": "tag-unknown",
}


def _tag_badge(tag):
    tag = tag if tag in SERVICE_TAGS else "Unknown"
    return (f"<span class='badge {_TAG_CLASSES[tag]}'>"
            f"{html.escape(tag)}</span>")


def _status_badge(status):
    cls = "status-" + re.sub(r"[^a-z]", "", (status or "New").lower())
    return (f"<span class='badge {cls}'>"
            f"{html.escape(status or 'New')}</span>")


# Live updating: small vanilla-JS pollers (no external assets). The global
# helper keeps the "Live" indicator + needs-attention nav badge fresh on
# every dashboard page; page scripts below poll their own JSON endpoints.
# All customer content is inserted with textContent, never innerHTML.
_LIVE_JS = """
<script>
(function () {
  var lastOk = Date.now();
  function ago() {
    var s = Math.max(0, Math.round((Date.now() - lastOk) / 1000));
    var el = document.getElementById('live-updated');
    if (el) el.textContent = s < 3 ? 'updated just now'
                                   : 'updated ' + s + 's ago';
  }

  // ---- sound notifications (WebAudio, no audio file) ----
  // Soft two-note chime for a new customer message; a slightly higher
  // three-note chime when someone newly needs a human. Mute is
  // remembered in localStorage. Browsers block audio before the first
  // click/keypress, so the context is created lazily on interaction
  // and every failure is swallowed - never an error, never a beep on
  // page load (baselines are set from the first poll).
  var soundMuted = false;
  try { soundMuted = localStorage.getItem('nexoraa-sound-muted') === '1'; }
  catch (e) {}
  var audioCtx = null, lastChime = 0, lastChimeKind = '';
  function ensureAudio() {
    if (audioCtx) {
      if (audioCtx.state === 'suspended') audioCtx.resume();
      return audioCtx;
    }
    try {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (AC) audioCtx = new AC();
    } catch (e) { audioCtx = null; }
    return audioCtx;
  }
  document.addEventListener('pointerdown', ensureAudio);
  document.addEventListener('keydown', ensureAudio);
  function tone(freq, at, dur, gain) {
    var osc = audioCtx.createOscillator(), g = audioCtx.createGain();
    osc.type = 'sine'; osc.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, at);
    g.gain.exponentialRampToValueAtTime(gain, at + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, at + dur);
    osc.connect(g); g.connect(audioCtx.destination);
    osc.start(at); osc.stop(at + dur + 0.05);
  }
  function chime(kind) {
    if (soundMuted) return;
    var now = Date.now();
    // Throttle bursts; a handoff may still cut through a message chime.
    if (now - lastChime < 2500 &&
        !(kind === 'handoff' && lastChimeKind === 'message' &&
          now - lastChime > 700)) return;
    if (!ensureAudio() || audioCtx.state !== 'running') return;
    lastChime = now; lastChimeKind = kind;
    var t = audioCtx.currentTime + 0.02;
    if (kind === 'handoff') {
      tone(880, t, 0.32, 0.16); tone(1174.66, t + 0.13, 0.32, 0.16);
      tone(1567.98, t + 0.26, 0.42, 0.15);
    } else {
      tone(659.25, t, 0.3, 0.12); tone(987.77, t + 0.12, 0.38, 0.11);
    }
  }
  function paintSoundToggle() {
    var b = document.getElementById('sound-toggle');
    if (!b) return;
    b.classList.toggle('muted-sound', soundMuted);
    b.setAttribute('aria-pressed', soundMuted ? 'true' : 'false');
    b.title = soundMuted ? 'Sound off - click to unmute notifications'
                         : 'Sound on - click to mute notifications';
    var tip = document.getElementById('sound-tip');
    if (tip) tip.textContent = soundMuted ? 'Muted' : 'Sound';
  }
  document.addEventListener('DOMContentLoaded', function () {
    paintSoundToggle();
    var b = document.getElementById('sound-toggle');
    if (b) b.addEventListener('click', function () {
      soundMuted = !soundMuted;
      try {
        localStorage.setItem('nexoraa-sound-muted', soundMuted ? '1' : '0');
      } catch (e) {}
      paintSoundToggle();
      if (!soundMuted) { lastChime = 0; chime('message'); }  // confirm
    });
  });
  var attentionBaseline = null, customerMsgBaseline = null;
  window.NexoraLive = {
    chime: chime,
    markUpdated: function () { lastOk = Date.now(); ago(); },
    setAttention: function (n) {
      if (attentionBaseline !== null && n > attentionBaseline)
        chime('handoff');
      attentionBaseline = n;
      var b = document.getElementById('attention-badge');
      if (b) { b.textContent = n; b.hidden = !n; }
      var btn = document.getElementById('attention-count');
      if (btn) btn.textContent = n;
    },
    fetchJson: function (url) {
      return fetch(url, {credentials: 'same-origin',
                         headers: {'Accept': 'application/json'}})
        .then(function (r) {
          if (r.status === 401) {
            window.location.href = '/dashboard/login';
            throw new Error('login required');
          }
          if (!r.ok) throw new Error('http ' + r.status);
          return r.json();
        });
    },
    // Poll fn(data) every ms; pauses while the tab is hidden and
    // refreshes immediately when the user comes back to it.
    poll: function (urlFn, ms, fn) {
      var timer = null, busy = false;
      function schedule() {
        clearTimeout(timer);
        timer = setTimeout(run, ms);
      }
      function run() {
        if (document.hidden || busy) { schedule(); return; }
        busy = true;
        window.NexoraLive.fetchJson(urlFn()).then(function (d) {
          window.NexoraLive.markUpdated();
          if (typeof d.attention_count === 'number')
            window.NexoraLive.setAttention(d.attention_count);
          fn(d);
        }).catch(function () { /* keep polling; next tick retries */ })
          .then(function () { busy = false; schedule(); });
      }
      document.addEventListener('visibilitychange', function () {
        if (!document.hidden) { clearTimeout(timer); run(); }
      });
      schedule();
    }
  };
  setInterval(ago, 1000);
  ago();
  window.NexoraLive.poll(function () { return '/dashboard/api/status'; },
                         10000, function (d) {
    if (typeof d.latest_customer_msg_id === 'number') {
      if (customerMsgBaseline !== null &&
          d.latest_customer_msg_id > customerMsgBaseline)
        chime('message');
      customerMsgBaseline = Math.max(customerMsgBaseline || 0,
                                     d.latest_customer_msg_id);
    }
  });
})();
</script>
"""

_OVERVIEW_JS = """
<script>
(function () {
  var list = document.getElementById('customer-list');
  if (!list) return;
  var selected = list.getAttribute('data-selected') || '';
  var seen = {}, unread = {}, lastSig = '';
  Array.prototype.forEach.call(list.querySelectorAll('[data-phone]'),
    function (card) {
      seen[card.getAttribute('data-phone')] =
        parseInt(card.getAttribute('data-last-msg-id') || '0', 10);
    });
  var TAG_CLASS = {
    'International account handling': 'tag-international',
    'Pakistan account handling': 'tag-pakistan',
    'Mentorship': 'tag-mentorship',
    'MC011': 'tag-mc011',
    'MC999': 'tag-mc999',
    'Unknown': 'tag-unknown'
  };
  var TAG_SHORT = {
    'International account handling': 'International',
    'Pakistan account handling': 'Pakistan'
  };
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function badge(cls, text, title) {
    var b = el('span', 'badge ' + cls, text);
    if (title) b.title = title;
    return b;
  }
  function relTime(ts) {
    if (!ts) return '';
    var s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return 'now';
    if (s < 3600) return Math.floor(s / 60) + 'm';
    if (s < 86400) return Math.floor(s / 3600) + 'h';
    if (s < 172800) return 'Yesterday';
    return Math.floor(s / 86400) + 'd';
  }
  function row(c) {
    var root = el('a', 'chat-row' + (c.phone === selected ? ' selected' : '')
                  + (unread[c.phone] ? ' has-new' : ''));
    root.href = '/dashboard/customer/' + c.phone;
    root.setAttribute('data-phone', c.phone);
    root.setAttribute('data-last-msg-id', c.last_msg_id);
    var avatar = el('span', 'avatar', c.phone.slice(-2));
    avatar.style.setProperty('--hue', c.hue);
    root.appendChild(avatar);
    var main = el('span', 'chat-main');
    var top = el('span', 'chat-top');
    top.appendChild(el('span', 'phone', '+' + c.phone));
    var time = el('span', 'time', relTime(c.last_seen));
    time.title = c.last_seen_label;
    top.appendChild(time);
    main.appendChild(top);
    main.appendChild(el('span', 'preview', c.snippet || ''));
    var meta = el('span', 'meta');
    meta.appendChild(badge(TAG_CLASS[c.tag] || 'tag-unknown',
                           TAG_SHORT[c.tag] || c.tag, c.tag));
    meta.appendChild(badge('status-' +
      c.status.toLowerCase().replace(/[^a-z]/g, ''), c.status));
    if (c.country) meta.appendChild(badge('grey', c.country));
    if (c.paused)
      meta.appendChild(badge('red', 'Paused', 'Needs human - bot paused'));
    if (unread[c.phone]) {
      var dot = el('span', 'unread-dot');
      dot.title = 'New messages since you last looked';
      meta.appendChild(dot);
    }
    main.appendChild(meta);
    root.appendChild(main);
    return root;
  }
  function render(customers) {
    list.textContent = '';
    if (!customers.length) {
      var empty = el('div', 'empty');
      empty.appendChild(el('b', null, 'Nobody here yet'));
      empty.appendChild(document.createTextNode(
        "When someone messages the WhatsApp bot, they'll show up here " +
        'with their service tag. Try clearing the filters if you were ' +
        'expecting someone.'));
      list.appendChild(empty);
      return;
    }
    customers.forEach(function (c) { list.appendChild(row(c)); });
  }
  // Keep whatever filters/search/sort the page was loaded with. On a
  // customer page there are none, so the full list stays live there too.
  var params = new URLSearchParams(window.location.search);
  var url = '/dashboard/api/customers' +
    (params.toString() ? '?' + params.toString() : '');
  window.NexoraLive.poll(function () { return url; }, 5000, function (d) {
    var fresh = {};
    d.customers.forEach(function (c) {
      if (c.phone !== selected &&
          (!(c.phone in seen) || c.last_msg_id > seen[c.phone])) {
        if (!unread[c.phone]) fresh[c.phone] = true;
        unread[c.phone] = true;
      }
      seen[c.phone] = Math.max(seen[c.phone] || 0, c.last_msg_id);
    });
    var sig = JSON.stringify(d.customers) + '|' +
      Object.keys(unread).sort().join(',');
    if (sig === lastSig) return;  // nothing changed: leave the DOM alone
    lastSig = sig;
    render(d.customers);
    if (Object.keys(fresh).length) window.NexoraLive.chime('message');
    Object.keys(fresh).forEach(function (phone) {
      var rowEl = list.querySelector('[data-phone="' + phone + '"]');
      if (rowEl) rowEl.classList.add('flash');
    });
    var shown = document.getElementById('shown-count');
    if (shown) shown.textContent = d.shown;
  });
  list.addEventListener('click', function (e) {
    var rowEl = e.target.closest ? e.target.closest('[data-phone]') : null;
    if (rowEl) delete unread[rowEl.getAttribute('data-phone')];
  });
})();
</script>
"""

_CONVERSATION_JS = """
<script>
(function () {
  var box = document.getElementById('conversation');
  if (!box) return;
  var pill = document.getElementById('new-msgs-pill');
  var lastId = parseInt(box.getAttribute('data-last-msg-id') || '0', 10);
  function nearBottom() {
    return box.scrollHeight - box.scrollTop - box.clientHeight < 220;
  }
  function toBottom(smooth) {
    box.scrollTo({top: box.scrollHeight,
                  behavior: smooth ? 'smooth' : 'auto'});
    if (pill) pill.hidden = true;
  }
  toBottom(false);  // open at the latest message, like WhatsApp
  if (pill) pill.addEventListener('click', function () { toBottom(true); });
  box.addEventListener('scroll', function () {
    if (pill && nearBottom()) pill.hidden = true;
  }, {passive: true});
  // Only the thread is touched, so the tag/status/notes controls are
  // never disturbed while someone is typing.
  window.NexoraLive.poll(function () {
    return '/dashboard/api/customer/__PHONE__/messages?after=' + lastId;
  }, 4000, function (d) {
    if (!d.messages.length) return;
    if (d.messages.some(function (m) { return m.role === 'user' &&
        m.id > lastId; })) window.NexoraLive.chime('message');
    var stick = nearBottom();
    d.messages.forEach(function (m) {
      if (m.id <= lastId) return;
      lastId = m.id;
      var div = document.createElement('div');
      div.className = 'msg flash ' + (m.role === 'user' ? 'user'
        : m.source === 'manual' ? 'manual' : 'assistant');
      div.setAttribute('data-msg-id', m.id);
      div.appendChild(document.createTextNode(m.content));
      var meta = document.createElement('span');
      meta.className = 'muted';
      meta.textContent = (m.role === 'user' ? 'Customer'
        : m.source === 'manual' ? 'You (manual)' : 'Bot') +
        ' - ' + m.time_label;
      div.appendChild(meta);
      box.appendChild(div);
    });
    box.setAttribute('data-last-msg-id', lastId);
    if (stick) toBottom(true);
    else if (pill) pill.hidden = false;
  });

  // ---- manual reply composer ----
  var form = document.getElementById('reply-form');
  var text = document.getElementById('reply-text');
  var sendBtn = document.getElementById('reply-send');
  var note = document.getElementById('composer-note');
  function showNote(cls, msg) {
    if (!note) return;
    note.textContent = '';
    var p = document.createElement('p');
    p.className = cls; p.textContent = msg;
    note.appendChild(p);
  }
  if (form && text) {
    text.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        if (form.requestSubmit) form.requestSubmit();
        else form.dispatchEvent(new Event('submit', {cancelable: true}));
      }
    });
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var msg = text.value.trim();
      if (!msg) { showNote('error', 'Type a message first.'); return; }
      sendBtn.disabled = true; sendBtn.textContent = 'Sending...';
      fetch(form.action, {
        method: 'POST', credentials: 'same-origin',
        headers: {'Accept': 'application/json',
                  'X-Requested-With': 'fetch',
                  'Content-Type': 'application/x-www-form-urlencoded'},
        body: new URLSearchParams(new FormData(form)).toString()
      }).then(function (r) {
        return r.json().catch(function () { return {}; })
          .then(function (d) { return {status: r.status, d: d}; });
      }).then(function (res) {
        if (res.d && res.d.ok && res.d.message) {
          var m = res.d.message;
          if (m.id > lastId) {
            lastId = m.id;
            box.setAttribute('data-last-msg-id', lastId);
            var div = document.createElement('div');
            div.className = 'msg manual flash';
            div.setAttribute('data-msg-id', m.id);
            div.appendChild(document.createTextNode(m.content));
            var meta = document.createElement('span');
            meta.className = 'muted';
            meta.textContent = 'You (manual) - ' + m.time_label;
            div.appendChild(meta);
            box.appendChild(div);
            toBottom(true);
          }
          text.value = '';
          showNote('ok', 'Reply sent. Bot is paused for this customer ' +
            'for 24 hours - use Resume bot above when it should take ' +
            'over again.');
        } else {
          showNote('error', (res.d && res.d.error) ||
            'Could not send (HTTP ' + res.status + '). Nothing was sent.');
        }
      }).catch(function () {
        showNote('error', 'Network error - the reply was not sent. ' +
          'Check your connection and try again.');
      }).then(function () {
        sendBtn.disabled = false; sendBtn.textContent = 'Send';
        text.focus();
      });
    });
  }
})();
</script>
"""



_TAG_SHORT = {"International account handling": "International",
              "Pakistan account handling": "Pakistan"}

_RAIL_ICONS = {
    "chats": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
              '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 '
              '8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 '
              '8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 '
              '8 8v.5z"/></svg>'),
    "overview": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                 'stroke-width="1.8" stroke-linecap="round">'
                 '<rect x="3" y="3" width="7" height="9" rx="1.5"/>'
                 '<rect x="14" y="3" width="7" height="5" rx="1.5"/>'
                 '<rect x="14" y="12" width="7" height="9" rx="1.5"/>'
                 '<rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>'),
    "attention": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                  'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
                  '<path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/>'
                  '<path d="M13.7 21a2 2 0 0 1-3.4 0"/></svg>'),
    "prompt": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
               'stroke-width="1.8" stroke-linecap="round">'
               '<line x1="4" y1="6" x2="20" y2="6"/>'
               '<circle cx="9" cy="6" r="2.2" fill="#10140f"/>'
               '<line x1="4" y1="12" x2="20" y2="12"/>'
               '<circle cx="15" cy="12" r="2.2" fill="#10140f"/>'
               '<line x1="4" y1="18" x2="20" y2="18"/>'
               '<circle cx="7" cy="18" r="2.2" fill="#10140f"/></svg>'),
    "export": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
               'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
               '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
               '<polyline points="7 10 12 15 17 10"/>'
               '<line x1="12" y1="15" x2="12" y2="3"/></svg>'),
    "power": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
              '<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/>'
              '<line x1="12" y1="2" x2="12" y2="12"/></svg>'),
    "logout": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
               'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
               '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/>'
               '<polyline points="16 17 21 12 16 7"/>'
               '<line x1="21" y1="12" x2="9" y2="12"/></svg>'),
    "sound": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
              '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" '
              'fill="currentColor" stroke="none"/>'
              '<path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>'
              '<path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>'),
    "search": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
               'stroke-width="2" stroke-linecap="round">'
               '<circle cx="11" cy="11" r="7"/>'
               '<line x1="21" y1="21" x2="16.5" y2="16.5"/></svg>'),
}


def _live_indicator_html():
    return ('<span class="live-indicator" id="live-indicator">'
            '<span class="live-dot"></span>Live'
            '<span class="live-updated" id="live-updated"></span></span>')


def _rail_html(active):
    """Slim icon rail: Chats / Overview / Needs attention / Bot
    instructions / Export, then bot on-off + logout at the bottom."""
    try:
        attention_count = len(needs_attention_rows())
    except Exception:
        attention_count = 0
    badge = (f'<span class="nav-badge" id="attention-badge"'
             f'{" hidden" if not attention_count else ""}>'
             f'{attention_count}</span>')
    csrf = _csrf_token()
    bot_off = bot_globally_paused()

    def item(key, href, label, tip, extra=""):
        cls = " class='active'" if active == key else ""
        return (f"<a{cls} href='{href}' title='{label}' "
                f"aria-label='{label}'>{_RAIL_ICONS[key]}{extra}</a>"
                f"<div class='tip'>{tip}</div>")

    return (
        "<nav class='rail' aria-label='Dashboard'>"
        "<a class='orb' href='/dashboard' title='NEXORAA dashboard' "
        "aria-label='NEXORAA dashboard' style='width:38px;height:38px'>N</a>"
        + item("chats", "/dashboard", "Chats", "Chats")
        + item("overview", "/dashboard#overview", "Overview and stats",
               "Overview")
        + item("attention", "/dashboard/attention", "Needs attention",
               "Attention", badge)
        + item("prompt", "/dashboard/prompt", "Bot instructions",
               "Bot script")
        + item("export", "/dashboard/export.csv", "Export CSV", "Export")
        + "<div class='spacer'></div>"
        "<button type='button' class='rail-btn' id='sound-toggle' "
        "aria-pressed='false' title='Sound on - click to mute "
        f"notifications' aria-label='Toggle notification sound'>"
        f"{_RAIL_ICONS['sound']}</button>"
        "<div class='tip' id='sound-tip'>Sound</div>"
        "<form method='post' action='/dashboard/bot-toggle'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        f"<button type='submit' class='rail-btn"
        f"{' bot-off-btn' if bot_off else ''}' "
        f"title='{'Turn bot ON' if bot_off else 'Turn bot OFF (record only, no replies)'}' "
        f"aria-label='{'Turn bot ON' if bot_off else 'Turn bot OFF'}'>"
        f"{_RAIL_ICONS['power']}</button>"
        f"<div class='tip'>{'Bot off' if bot_off else 'Bot on'}</div></form>"
        "<form method='post' action='/dashboard/logout'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<button type='submit' class='rail-btn' title='Log out' "
        f"aria-label='Log out'>{_RAIL_ICONS['logout']}</button>"
        "<div class='tip'>Logout</div></form></nav>")


def _rel_time(ts):
    if not ts:
        return ""
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    if secs < 172800:
        return "Yesterday"
    return f"{secs // 86400}d"


def _chat_row_html(c, selected_phone=""):
    phone = c["phone"]
    selected = " selected" if phone == selected_phone else ""
    return (
        f"<a class='chat-row{selected}' href='/dashboard/customer/{phone}'"
        f" data-phone='{html.escape(phone)}'"
        f" data-last-msg-id='{c['last_msg_id']}'>"
        f"<span class='avatar' style='--hue:{c['hue']}'>"
        f"{html.escape(phone[-2:])}</span>"
        "<span class='chat-main'><span class='chat-top'>"
        f"<span class='phone'>+{html.escape(phone)}</span>"
        f"<span class='time' title='{html.escape(c['last_seen_label'])}'>"
        f"{_rel_time(c['last_seen'])}</span></span>"
        f"<span class='preview'>{html.escape(c['snippet'])}</span>"
        "<span class='meta'>"
        f"<span class='badge {_TAG_CLASSES[c['tag']]}' "
        f"title='{html.escape(c['tag'])}'>"
        f"{html.escape(_TAG_SHORT.get(c['tag'], c['tag']))}</span>"
        + _status_badge(c["status"])
        + (f"<span class='badge grey'>{html.escape(c['country'])}</span>"
           if c["country"] else "")
        + ("<span class='badge red' title='Needs human - bot paused'>"
           "Paused</span>" if c["paused"] else "")
        + "</span></span></a>")


def _qs(params):
    from urllib.parse import urlencode
    clean = {k: v for k, v in params.items() if v}
    return ("?" + urlencode(clean)) if clean else ""


def _chat_list_html(rows, stats, filters, selected_phone=""):
    """Chat list column: search, service chips, more filters, live rows,
    mini stats footer. filters keys: service/country/status/paused/sort/q."""
    countries = [c for c, _ in stats["countries"]]

    def options(values, current, all_label):
        return (f"<option value=''>{all_label}</option>" + "".join(
            f"<option{' selected' if current == v else ''}>"
            f"{html.escape(v)}</option>" for v in values))

    def hidden(except_key):
        return "".join(
            f"<input type='hidden' name='{k}' value='{html.escape(v)}'>"
            for k, v in filters.items() if k != except_key and v)

    chips = []
    for label, value in [("All", "")] + [
            (_TAG_SHORT.get(t, t), t) for t in SERVICE_TAGS]:
        params = dict(filters, service=value)
        on = " on" if filters.get("service", "") == value else ""
        chips.append(f"<a class='chip{on}' href='/dashboard{_qs(params)}'>"
                     f"{html.escape(label)}</a>")
    rows_html = "".join(_chat_row_html(c, selected_phone) for c in rows)
    if not rows_html:
        rows_html = ("<div class='empty'><b>Nobody here yet</b>"
                     "When someone messages the WhatsApp bot, they'll show "
                     "up here with their service tag. Try clearing the "
                     "filters if you were expecting someone.</div>")
    return (
        "<section class='list-col' aria-label='Chats'>"
        "<div class='list-head'><p class='kicker'>NEXORAA - WhatsApp bot</p>"
        "<div class='row'><h1>Chats</h1>" + _live_indicator_html() + "</div>"
        "<form method='get' action='/dashboard' class='search-form'>"
        + _RAIL_ICONS["search"] + hidden("q")
        + f"<input name='q' placeholder='Search phone number' "
          f"value='{html.escape(filters.get('q', ''))}' "
          "aria-label='Search phone number'></form>"
        "<div class='chips'>" + "".join(chips) + "</div>"
        "<details class='more-filters'><summary>More filters</summary>"
        "<form method='get' action='/dashboard'>"
        f"<input type='hidden' name='service' "
        f"value='{html.escape(filters.get('service', ''))}'>"
        f"<input type='hidden' name='q' "
        f"value='{html.escape(filters.get('q', ''))}'>"
        f"<select name='country' aria-label='Country'>"
        f"{options(countries, filters.get('country', ''), 'All countries')}</select>"
        f"<select name='status' aria-label='Lead status'>"
        f"{options(CUSTOMER_STATUSES, filters.get('status', ''), 'All statuses')}</select>"
        "<select name='paused' aria-label='Paused or active'>"
        "<option value=''>Paused + active</option>"
        f"<option value='paused'{' selected' if filters.get('paused') == 'paused' else ''}>Only paused / handoff</option>"
        f"<option value='active'{' selected' if filters.get('paused') == 'active' else ''}>Only bot active</option>"
        "</select>"
        "<select name='sort' aria-label='Sort'>"
        f"<option value='recent'{' selected' if filters.get('sort', 'recent') == 'recent' else ''}>Most recent first</option>"
        f"<option value='oldest'{' selected' if filters.get('sort') == 'oldest' else ''}>Oldest first</option>"
        f"<option value='messages'{' selected' if filters.get('sort') == 'messages' else ''}>Most messages first</option>"
        "</select>"
        "<div class='row'><button class='small' type='submit'>Filter</button>"
        "<a class='btn ghost small' href='/dashboard'>Clear</a></div>"
        "</form></details></div>"
        f"<div class='rows' id='customer-list' "
        f"data-selected='{html.escape(selected_phone)}'>"
        + rows_html + "</div>"
        "<div class='list-foot'><div class='stats'>"
        f"<div class='stat'><div class='n'><em>{stats['customers_today']}</em></div>"
        "<div class='micro'>New today</div></div>"
        f"<div class='stat'><div class='n'>{stats['messages_today']}</div>"
        "<div class='micro'>Messages</div></div>"
        f"<div class='stat'><div class='n'>{stats['handoffs_today']}</div>"
        "<div class='micro'>Handoffs</div></div>"
        f"<div class='stat'><div class='n'>{stats['customers_total']}</div>"
        "<div class='micro'>Total leads</div></div></div>"
        f"<div class='shown'>Showing <span id='shown-count'>{len(rows)}</span> "
        "chat(s) - updates live, a lime dot means new messages.</div>"
        "</div></section>")


def _page(title, body, logged_in=True, active="", list_html="",
          body_class=""):
    head = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"color-scheme\" content=\"dark\">"
            f"<title>{html.escape(title)} - NEXORAA dashboard</title>"
            f"<style>{_DASH_CSS}</style></head>")
    if not logged_in:
        return (head + "<body>"
                "<div class='top-logo'><span class='orb'>N</span>"
                "<span>NEXORAA<small>ADMIN</small></span></div>"
                f"<main class='center-main'>{body}</main></body></html>")
    # Live helper first: page scripts in the body use NexoraLive.
    topbar = ("" if list_html else
              "<div class='pane-topbar'>" + _live_indicator_html() + "</div>")
    return (head + f"<body class='{body_class}'>" + _LIVE_JS
            + "<div class='shell'>" + _rail_html(active) + list_html
            + f"<main class='pane'>{topbar}{body}</main>"
            + "</div></body></html>")


def dashboard_login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _dashboard_password():
            return _page("Dashboard disabled",
                         "<div class='card'><h2>Dashboard is disabled</h2>"
                         "<p>Set the <b>DASHBOARD_PASSWORD</b> variable in "
                         "Railway (Variables tab) and redeploy to turn it on. "
                         "Until then nobody can open this page.</p></div>",
                         logged_in=False), 503
        if not session.get("dashboard_logged_in"):
            return redirect("/dashboard/login")
        return fn(*args, **kwargs)
    return wrapper


def _api_login_required(fn):
    """Same session check as the pages, but JSON errors for fetch()."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _dashboard_password():
            return jsonify({"error": "dashboard disabled"}), 503
        if not session.get("dashboard_logged_in"):
            return jsonify({"error": "login required"}), 401
        return fn(*args, **kwargs)
    return wrapper


def _customer_rows(service_filter="", country_filter="", status_filter="",
                   paused_filter="", sort="recent", search=""):
    """Customer list rows for the overview page and its live JSON feed,
    so both always agree on filtering, order and badges."""
    paused_phones = {r[0] for r in q(
        "SELECT phone FROM paused WHERE until>?", (time.time(),), fetch=True)}
    order = {"recent": "c.last_seen DESC", "oldest": "c.last_seen ASC",
             "messages": "msg_count DESC, c.last_seen DESC"}.get(
                 sort, "c.last_seen DESC")
    rows = q(
        "SELECT c.phone, c.service_tag, c.country, c.last_seen, "
        "COALESCE(c.status,'New'), "
        "(SELECT content FROM messages m WHERE m.phone=c.phone "
        " ORDER BY m.id DESC LIMIT 1) AS snippet, "
        "(SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone) AS msg_count, "
        "(SELECT MAX(id) FROM messages m WHERE m.phone=c.phone) AS last_msg_id "
        f"FROM customers c ORDER BY {order}", fetch=True)
    out = []
    for phone, tag, country, last_seen, status, snippet, msg_count, \
            last_msg_id in rows:
        tag = tag if tag in SERVICE_TAGS else "Unknown"
        paused = phone in paused_phones
        if service_filter and tag != service_filter:
            continue
        if country_filter and (country or "") != country_filter:
            continue
        if status_filter and status != status_filter:
            continue
        if paused_filter == "paused" and not paused:
            continue
        if paused_filter == "active" and paused:
            continue
        if search and search not in phone:
            continue
        out.append({
            "phone": phone, "tag": tag, "country": country or "",
            "status": status, "paused": paused,
            "snippet": (snippet or "")[:160], "msg_count": msg_count,
            "last_seen": last_seen, "last_seen_label": _fmt_ts(last_seen),
            "last_msg_id": last_msg_id or 0,
            "hue": sum(map(int, phone)) * 37 % 360,
        })
    return out


@app.route("/dashboard/api/status", methods=["GET"])
@_api_login_required
def dashboard_api_status():
    latest = q("SELECT COALESCE(MAX(id),0) FROM messages WHERE role='user'",
               fetch=True)
    return jsonify({
        "attention_count": len(needs_attention_rows()),
        "bot_paused": bot_globally_paused(),
        "latest_customer_msg_id": latest[0][0] if latest else 0,
        "server_time": time.time(),
    })


@app.route("/dashboard/api/customers", methods=["GET"])
@_api_login_required
def dashboard_api_customers():
    _backfill_customers()
    customers = _customer_rows(
        service_filter=request.args.get("service", ""),
        country_filter=request.args.get("country", ""),
        status_filter=request.args.get("status", ""),
        paused_filter=request.args.get("paused", ""),
        sort=request.args.get("sort", "recent"),
        search=re.sub(r"\D", "", request.args.get("q", "")))
    return jsonify({
        "customers": customers,
        "shown": len(customers),
        "attention_count": len(needs_attention_rows()),
        "bot_paused": bot_globally_paused(),
        "server_time": time.time(),
    })


@app.route("/dashboard/api/customer/<phone>/messages", methods=["GET"])
@_api_login_required
def dashboard_api_customer_messages(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return jsonify({"error": "customer not found"}), 404
    try:
        after = max(0, int(request.args.get("after", "0")))
    except ValueError:
        after = 0
    rows = q("SELECT id, role, content, ts, COALESCE(source,'') FROM messages "
             "WHERE phone=? AND id>? ORDER BY id", (phone, after),
             fetch=True)
    row = q("SELECT service_tag, country, COALESCE(status,'New') "
            "FROM customers WHERE phone=?", (phone,), fetch=True)
    tag, country, status = row[0] if row else ("Unknown", "", "New")
    return jsonify({
        "phone": phone,
        "tag": tag if tag in SERVICE_TAGS else "Unknown",
        "country": country or "", "status": status,
        "paused": is_paused(phone),
        "messages": [{"id": mid, "role": role, "content": content,
                      "source": source or ("customer" if role == "user"
                                           else "bot"),
                      "ts": ts, "time_label": _fmt_ts(ts)}
                     for mid, role, content, ts, source in rows],
        "last_id": rows[-1][0] if rows else after,
        "attention_count": len(needs_attention_rows()),
        "server_time": time.time(),
    })


@app.route("/dashboard/login", methods=["GET", "POST"])
def dashboard_login():
    if not _dashboard_password():
        return _page("Dashboard disabled",
                     "<div class='card'><h2>Dashboard is disabled</h2>"
                     "<p>Set the <b>DASHBOARD_PASSWORD</b> variable in "
                     "Railway (Variables tab) and redeploy to turn it on.</p>"
                     "</div>", logged_in=False), 503
    error = ""
    if request.method == "POST":
        if not _csrf_ok():
            error = "Please try again."
        elif hmac.compare_digest(request.form.get("password", ""),
                                 _dashboard_password()):
            session.clear()
            session["dashboard_logged_in"] = True
            session.permanent = True
            return redirect("/dashboard")
        else:
            error = "Wrong password."
    body = ("<div class='login-wrap'><div class='card login-card'>"
            "<div class='orb'>N</div><h2>Welcome back</h2>"
            "<p class='muted'>One password, and the whole bot is yours to steer.</p>"
            + (f"<p class='error'>{html.escape(error)}</p>" if error else "")
            + "<form method='post' action='/dashboard/login'>"
            f"<input type='hidden' name='_csrf' value='{_csrf_token()}'>"
            "<label>Dashboard password"
            "<input type='password' name='password' autocomplete='current-password' "
            "required></label>"
            "<button type='submit'>Log in</button></form></div></div>")
    return _page("Log in", body, logged_in=False)


@app.route("/dashboard/logout", methods=["POST"])
@dashboard_login_required
def dashboard_logout():
    if _csrf_ok():
        session.clear()
    return redirect("/dashboard/login")


@app.route("/dashboard", methods=["GET"])
@dashboard_login_required
def dashboard_home():
    """Chats view: chat list column + overview/stats in the right pane."""
    _backfill_customers()
    stats = dashboard_stats()
    filters = {
        "service": request.args.get("service", ""),
        "country": request.args.get("country", ""),
        "status": request.args.get("status", ""),
        "paused": request.args.get("paused", ""),
        "sort": request.args.get("sort", "recent"),
        "q": request.args.get("q", ""),
    }
    search = re.sub(r"\D", "", filters["q"])
    counts = {tag: 0 for tag in SERVICE_TAGS}
    for tag, n in q("SELECT service_tag, COUNT(*) FROM customers "
                    "GROUP BY service_tag", fetch=True):
        counts[tag if tag in counts else "Unknown"] += n
    attention = needs_attention_rows()
    rows = _customer_rows(filters["service"], filters["country"],
                          filters["status"], filters["paused"],
                          filters["sort"], search)
    max_day = max([d["messages"] for d in stats["days"]] + [1])
    day_rows = "".join(
        f"<div class='bar-col' title='{d['date'].strftime('%d %b')}: "
        f"{d['messages']} messages, {d['new_customers']} new customers'>"
        f"<span class='bar-val'>{d['messages']}</span>"
        f"<div class='bar' style='height:{max(3, int(104 * d['messages'] / max_day))}px'></div>"
        f"<span class='bar-day'>{d['date'].strftime('%d %b')}</span></div>"
        for d in stats["days"])
    country_line = ", ".join(f"{html.escape(c)}: {n}"
                             for c, n in stats["countries"]) or "not known yet"
    status_line = ", ".join(f"{st}: {stats['statuses'][st]}"
                            for st in CUSTOMER_STATUSES)
    bot_off = bot_globally_paused()
    csrf = _csrf_token()
    health = (
        ("<div class='bot-off-banner'><span class='pulse'></span>"
         "<span>BOT IS OFF - messages are being recorded but the bot is "
         "not replying. A human must reply on WhatsApp.</span></div>"
         if bot_off else "")
        + "<div class='card'><h3>Bot status</h3>"
        + ("<p><span class='badge red'>BOT IS OFF</span></p>" if bot_off else
           "<p><span class='badge'>Bot is ON</span> Replying normally.</p>")
        + f"<p class='muted'>Last message: {_fmt_ts(stats['last_message_ts'])}"
          f" - Total conversations: {stats['customers_total']}</p>"
        "<form method='post' action='/dashboard/bot-toggle'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        + ("<button type='submit'>Turn bot ON</button>" if bot_off else
           "<button class='danger' type='submit'>Turn bot OFF "
           "(record only, no replies)</button>")
        + "</form></div>")
    body = (
        "<div class='pane-scroll'><div class='pane-inner' id='overview'>"
        "<div class='hero'><p class='kicker'>NEXORAA - WhatsApp bot</p>"
        "<h2>Who's talking, and what they need.</h2>"
        "<p>Every customer who messages the bot lands in the chat list, "
        "tagged by service. Pick a chat to read it live. Anything that "
        "needs a human is flagged, nothing slips through quietly.</p></div>"
        "<div class='counts'>"
        f"<div class='count'><b>{stats['customers_today']}</b><span>New customers today</span></div>"
        f"<div class='count'><b>{stats['customers_7d']}</b><span>New customers (7 days)</span></div>"
        f"<div class='count'><b>{stats['customers_total']}</b><span>Total customers</span></div>"
        f"<div class='count'><b>{stats['messages_today']}</b><span>Customer messages today</span></div>"
        f"<div class='count'><b>{stats['handoffs_today']}</b><span>Handoffs today</span></div>"
        f"<div class='count'><b>{stats['paused_now']}</b><span>Paused now</span></div>"
        "</div>"
        + health
        + "<div class='actions'><a class='btn' href='/dashboard/attention'>"
          "Needs attention (<span id='attention-count'>"
          f"{len(attention)}</span>)</a> "
          "<a class='btn ghost' href='/dashboard/export.csv'>Download CSV</a></div>"
        "<div class='card'><h3>Inquiries by service</h3><div class='counts'>"
        + "".join(f"<div class='count'><b>{counts[tag]}</b>"
                  f"<span>{html.escape(tag)}</span></div>"
                  for tag in SERVICE_TAGS)
        + f"</div><p class='muted'>By country: {country_line}</p>"
          f"<p class='muted'>Lead status: {status_line}</p></div>"
        "<div class='card'><h3>Last 14 days</h3>"
        "<p class='muted'>Customer messages per day - hover or tap a bar "
        "for new customers too.</p><div class='chart'>"
        + day_rows + "</div><div class='chart-legend'>"
        "<span>Bar = customer messages</span>"
        f"<span>New customers (14 days): "
        f"{sum(d['new_customers'] for d in stats['days'])}</span></div></div>"
        "<p class='muted'>The chat list updates live - a lime dot means "
        "new messages since you last looked. Tags are automatic from what "
        "the customer wrote; open a chat to correct a tag, set lead "
        "status, or add notes.</p>"
        "</div></div>" + _OVERVIEW_JS)
    return _page("Customers", body, active="chats",
                 list_html=_chat_list_html(rows, stats, filters),
                 body_class="page-chats")


@app.route("/dashboard/attention", methods=["GET"])
@dashboard_login_required
def dashboard_attention():
    _backfill_customers()
    rows = needs_attention_rows()
    cards = "".join(
        f"<div class='card customer-card paused'>"
        "<div class='cust-head'>"
        f"<span class='avatar' style='--hue:{sum(map(int, r['phone'])) * 37 % 360}'>"
        f"{html.escape(r['phone'][-2:])}</span>"
        f"<a class='phone' href='/dashboard/customer/{r['phone']}'>+{html.escape(r['phone'])}</a> "
        + _tag_badge(r['tag']) + _status_badge(r['status'])
        + (f"<span class='badge grey'>{html.escape(r['country'])}</span>"
           if r["country"] else "")
        + "".join(f"<span class='badge red'>{html.escape(reason)}</span>"
                  for reason in r["reasons"])
        + "</div>"
        + f"<div class='snippet'>{html.escape(r['snippet'][:160])}</div>"
          f"<div class='muted'>Last message: {_fmt_ts(r['last_seen'])}</div></div>"
        for r in rows)
    body = ("<div class='pane-scroll'><div class='pane-inner'>"
            "<h2>Needs attention</h2>"
            "<p class='muted'>Paused/handoff customers and anyone whose last "
            "message got no bot reply (including people who wrote while "
            "paused).</p>"
            + (cards or "<div class='empty'><b>All clear</b>"
               "Nobody is waiting on a human right now. Nice.</div>")
            + "</div></div>")
    return _page("Needs attention", body, active="attention")


@app.route("/dashboard/export.csv", methods=["GET"])
@dashboard_login_required
def dashboard_export_csv():
    import csv
    import io
    _backfill_customers()
    rows = q(
        "SELECT c.phone, c.country, c.service_tag, COALESCE(c.status,'New'), "
        "c.first_seen, c.last_seen, "
        "(SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone) "
        "FROM customers c ORDER BY c.last_seen DESC", fetch=True)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["phone", "country", "service_tag", "status",
                     "first_seen_pkt", "last_seen_pkt", "message_count"])
    for phone, country, tag, status, first, last, n in rows:
        writer.writerow([phone, country or "", tag or "Unknown", status,
                         _fmt_ts(first), _fmt_ts(last), n])
    return (buf.getvalue(), 200,
            {"Content-Type": "text/csv; charset=utf-8",
             "Content-Disposition":
                 "attachment; filename=nexoraa-customers.csv"})


@app.route("/dashboard/bot-toggle", methods=["POST"])
@dashboard_login_required
def dashboard_bot_toggle():
    if _csrf_ok():
        set_setting("bot_paused", "0" if bot_globally_paused() else "1")
        log.info("Dashboard: bot globally %s",
                 "paused" if bot_globally_paused() else "resumed")
    return redirect("/dashboard")


def _customer_or_404(phone):
    phone = re.sub(r"\D", "", phone or "")
    if not (8 <= len(phone) <= 15):
        return None
    rows = q("SELECT phone FROM messages WHERE phone=? LIMIT 1",
             (phone,), fetch=True)
    return phone if rows else None


@app.route("/dashboard/customer/<phone>", methods=["GET"])
@dashboard_login_required
def dashboard_customer(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return _page("Not found",
                     "<div class='pane-scroll'><div class='pane-inner'>"
                     "<div class='card'>Customer not found.</div>"
                     "</div></div>", active="chats"), 404
    refresh_customer_tag(phone)
    row = q("SELECT service_tag, country, tag_locked, "
            "COALESCE(status,'New'), COALESCE(notes,'') "
            "FROM customers WHERE phone=?", (phone,), fetch=True)
    tag, country, locked, status, notes = (
        row[0] if row else ("Unknown", "", 0, "New", ""))
    paused_rows = q("SELECT until FROM paused WHERE phone=?", (phone,), fetch=True)
    paused_until = paused_rows[0][0] if paused_rows and paused_rows[0][0] > time.time() else 0
    msgs = q("SELECT id, role, content, ts, COALESCE(source,'') "
             "FROM messages WHERE phone=? ORDER BY id", (phone,), fetch=True)
    last_msg_id = msgs[-1][0] if msgs else 0
    def _bubble(mid, role, content, ts, source):
        kind = ("user" if role == "user"
                else "manual" if source == "manual" else "assistant")
        who = {"user": "Customer", "manual": "You (manual)",
               "assistant": "Bot"}[kind]
        return (f"<div class='msg {kind}' data-msg-id='{mid}'>"
                f"{html.escape(content)}"
                f"<span class='muted'>{who} - {_fmt_ts(ts)}</span></div>")
    bubbles = "".join(_bubble(*m) for m in msgs)
    csrf = _csrf_token()
    if paused_until:
        pause_block = (
            f"<p><span class='badge red'>Needs human - bot paused</span> "
            f"<span class='muted'>until {_fmt_ts(paused_until)}</span></p>"
            f"<form method='post' action='/dashboard/customer/{phone}/resume'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<button type='submit'>Resume bot for this customer</button></form>")
        head_action = (
            f"<form method='post' action='/dashboard/customer/{phone}/resume'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<button class='small' type='submit'>Resume bot</button></form>")
    else:
        pause_block = (
            "<p><span class='badge'>Bot is active</span></p>"
            f"<form method='post' action='/dashboard/customer/{phone}/pause'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<label>Pause bot for (hours)"
            "<input type='number' name='hours' value='24' min='1' max='720'></label>"
            "<button class='danger' type='submit'>Pause bot (human takes over)"
            "</button></form>")
        head_action = (
            f"<form method='post' action='/dashboard/customer/{phone}/pause'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<input type='hidden' name='hours' value='24'>"
            "<button class='small' type='submit'>Pause bot</button></form>")
    tag_options = "".join(
        f"<option{' selected' if tag == t else ''}>{html.escape(t)}</option>"
        for t in SERVICE_TAGS)
    hue = sum(map(int, phone)) * 37 % 360
    stats = dashboard_stats()
    list_html = _chat_list_html(_customer_rows(), stats,
                                {"service": "", "country": "", "status": "",
                                 "paused": "", "sort": "recent", "q": ""},
                                selected_phone=phone)
    body = (
        "<div class='pane-head'>"
        "<a class='back-btn' href='/dashboard' aria-label='Back to chats'>"
        "&larr;</a>"
        f"<span class='avatar' style='--hue:{hue}'>"
        f"{html.escape(phone[-2:])}</span>"
        f"<div><h2>+{html.escape(phone)}</h2>"
        f"<div class='sub'>"
        + _tag_badge(tag or 'Unknown') + " " + _status_badge(status)
        + (f" <span class='badge grey'>{html.escape(country)}</span>"
           if country else "")
        + (f" <span class='badge red'>Paused</span>" if paused_until else "")
        + f" {len(msgs)} messages</div></div>"
        "<div class='head-actions'>"
        f"<a class='btn ghost small' href='https://wa.me/{phone}' "
        "target='_blank' rel='noopener'>Open in WhatsApp</a>"
        + head_action + "</div></div>"
        "<details class='controls'><summary>Customer details &amp; controls"
        " - tag, lead status, notes, pause</summary>"
        "<div class='controls-body'><div><h3>Bot for this customer</h3>"
        + pause_block
        + "</div><div><h3>Correct the tag</h3>"
        f"<form method='post' action='/dashboard/customer/{phone}/tag'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        f"<label>Service<select name='service_tag'>{tag_options}</select></label>"
        f"<label>Country<input name='country' value='{html.escape(country or '')}' "
        "placeholder='e.g. United Kingdom'></label>"
        "<div class='row'><button type='submit'>Save tag</button>"
        "<button class='ghost' type='submit' name='auto' value='1'>"
        "Back to automatic</button></div>"
        + ("<p class='muted'>Tag was set by hand; automatic tagging is off "
           "for this customer.</p>" if locked else
           "<p class='muted'>Tag is automatic from the customer's messages.</p>")
        + "</form></div><div><h3>Lead status and notes</h3>"
        f"<form method='post' action='/dashboard/customer/{phone}/status'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<label>Status<select name='status'>"
        + "".join(f"<option{' selected' if status == st else ''}>"
                  f"{html.escape(st)}</option>" for st in CUSTOMER_STATUSES)
        + "</select></label>"
        f"<label>Notes<textarea name='notes' rows='3' "
        f"placeholder='e.g. Wants to start next week, asked about profit'>"
        f"{html.escape(notes)}</textarea></label>"
        "<button type='submit'>Save status and notes</button></form>"
        "</div></div></details>"
        f"<div class='thread' id='conversation' "
        f"data-last-msg-id='{last_msg_id}'>{bubbles}</div>"
        "<div class='composer'>"
        f"<form method='post' id='reply-form' "
        f"action='/dashboard/customer/{phone}/reply'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<textarea name='message' id='reply-text' rows='1' "
        f"maxlength='{MANUAL_REPLY_MAX_CHARS}' "
        "placeholder='Reply yourself as NEXORAA...' "
        "aria-label='Manual reply to this customer'></textarea>"
        "<button type='submit' class='send-btn' id='reply-send'>"
        "Send</button></form>"
        "<div class='composer-note' id='composer-note'>"
        + (f"<p class='error'>{html.escape(request.args['error'])}</p>"
           if request.args.get("error") else
           "<p class='ok'>Reply sent. Bot is paused for this customer "
           f"for {MANUAL_REPLY_PAUSE_HOURS} hours.</p>"
           if request.args.get("sent") else "")
        + ("Bot is paused for this customer - you are handling them. "
           "Use Resume bot above when the bot should take over again."
           if paused_until else
           "Sending a reply pauses the bot for this customer for "
           f"{MANUAL_REPLY_PAUSE_HOURS} hours, so you and the bot never "
           "reply over each other. Enter sends, Shift+Enter for a new line.")
        + "</div></div>"
        "<button type='button' class='new-msgs-pill' id='new-msgs-pill' "
        "hidden>New messages &darr;</button>"
        + _OVERVIEW_JS
        + _CONVERSATION_JS.replace("__PHONE__", phone))
    return _page(f"+{phone}", body, active="chats", list_html=list_html,
                 body_class="page-customer")


@app.route("/dashboard/customer/<phone>/pause", methods=["POST"])
@dashboard_login_required
def dashboard_pause(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    if _csrf_ok():
        try:
            hours = min(720.0, max(1.0, float(request.form.get("hours", "24"))))
        except ValueError:
            hours = 24.0
        pause(phone, hours)
    return redirect(f"/dashboard/customer/{phone}")


@app.route("/dashboard/customer/<phone>/resume", methods=["POST"])
@dashboard_login_required
def dashboard_resume(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    if _csrf_ok():
        resume(phone)
    return redirect(f"/dashboard/customer/{phone}")


@app.route("/dashboard/customer/<phone>/reply", methods=["POST"])
@dashboard_login_required
def dashboard_reply(phone):
    """Manual reply: a human answers from the dashboard. Sends via the
    WhatsApp Cloud API, stores the message marked 'manual', and pauses
    the bot for this customer so the two never reply over each other.
    On any failure nothing is stored and the bot is NOT paused."""
    from urllib.parse import quote
    phone = _customer_or_404(phone)
    wants_json = ("application/json" in (request.headers.get("Accept") or "")
                  or request.headers.get("X-Requested-With") == "fetch")

    def fail(message, status=400):
        if wants_json:
            return jsonify({"ok": False, "error": message}), status
        return redirect(f"/dashboard/customer/{phone}?error={quote(message)}")

    if not phone:
        if wants_json:
            return jsonify({"ok": False, "error": "Customer not found."}), 404
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    if not _csrf_ok():
        return fail("Your session expired - refresh the page and try again.", 403)
    text = (request.form.get("message") or "").strip()
    if not text:
        return fail("Type a message first - empty replies are not sent.")
    if len(text) > MANUAL_REPLY_MAX_CHARS:
        return fail(f"Message is too long (max {MANUAL_REPLY_MAX_CHARS} "
                    "characters).")
    sent, error = send_whatsapp_detailed(phone, text)
    if not sent:
        log.warning("Dashboard manual reply to %s failed: %s", phone, error)
        return fail(error or "WhatsApp send failed.", 502)
    save_message(phone, "assistant", text, source="manual")
    # Pause (or extend) so the bot stays out of this chat.
    rows = q("SELECT until FROM paused WHERE phone=?", (phone,), fetch=True)
    until = max(rows[0][0] if rows else 0,
                time.time() + MANUAL_REPLY_PAUSE_HOURS * 3600)
    q("INSERT OR REPLACE INTO paused (phone, until) VALUES (?,?)",
      (phone, until))
    log.info("Dashboard: manual reply sent to %s, bot paused until %s",
             phone, _fmt_ts(until))
    if wants_json:
        row = q("SELECT id, ts FROM messages WHERE phone=? ORDER BY id DESC "
                "LIMIT 1", (phone,), fetch=True)
        mid, ts = row[0] if row else (0, time.time())
        return jsonify({"ok": True, "paused_until": until,
                        "message": {"id": mid, "role": "assistant",
                                    "source": "manual", "content": text,
                                    "ts": ts, "time_label": _fmt_ts(ts)}})
    return redirect(f"/dashboard/customer/{phone}?sent=1")


@app.route("/dashboard/customer/<phone>/tag", methods=["POST"])
@dashboard_login_required
def dashboard_tag(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    if _csrf_ok():
        if request.form.get("auto"):
            q("UPDATE customers SET tag_locked=0 WHERE phone=?", (phone,))
            refresh_customer_tag(phone)
        else:
            tag = request.form.get("service_tag", "Unknown")
            if tag not in SERVICE_TAGS:
                tag = "Unknown"
            country = request.form.get("country", "").strip()[:60]
            refresh_customer_tag(phone)  # make sure the row exists
            q("UPDATE customers SET service_tag=?, country=?, tag_locked=1 "
              "WHERE phone=?", (tag, country, phone))
    return redirect(f"/dashboard/customer/{phone}")


@app.route("/dashboard/customer/<phone>/status", methods=["POST"])
@dashboard_login_required
def dashboard_status(phone):
    phone = _customer_or_404(phone)
    if not phone:
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    if _csrf_ok():
        status = request.form.get("status", "New")
        if status not in CUSTOMER_STATUSES:
            status = "New"
        notes = request.form.get("notes", "").strip()[:2000]
        refresh_customer_tag(phone)  # make sure the row exists
        q("UPDATE customers SET status=?, notes=? WHERE phone=?",
          (status, notes, phone))
    return redirect(f"/dashboard/customer/{phone}")


def _prompt_history_html(csrf):
    rows = q("SELECT id, prompt, ts FROM prompt_history ORDER BY id DESC",
             fetch=True)
    if not rows:
        return ("<div class='card'><h3>Previous versions</h3>"
                "<p class='muted'>No earlier versions yet. Every Save keeps "
                "the version before it here, so a bad edit can be undone "
                "with one click.</p></div>")
    items = "".join(
        "<div class='version-row'>"
        f"<span>{_fmt_ts(ts)}<br><span class='muted'>"
        f"{html.escape((prompt or '')[:90])}... ({len(prompt or '')} chars)"
        "</span></span>"
        f"<form method='post' action='/dashboard/prompt/restore/{vid}'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<button class='ghost' type='submit'>Restore</button></form></div>"
        for vid, prompt, ts in rows)
    return ("<div class='card'><h3>Previous versions</h3>"
            "<p class='muted'>Last 10 saved versions. Restore puts that "
            "version back as the live instructions.</p>" + items + "</div>")


@app.route("/dashboard/prompt", methods=["GET"])
@dashboard_login_required
def dashboard_prompt():
    current = get_setting("system_prompt") or default_prompt_text()
    rows = q("SELECT updated_ts FROM settings WHERE key='system_prompt'",
             fetch=True)
    updated = _fmt_ts(rows[0][0]) if rows else "-"
    saved = ("<p class='ok'>Saved. The bot uses these instructions from the "
             "next message - no redeploy needed.</p>"
             if request.args.get("saved") else "")
    reset = ("<p class='ok'>Reset to the default instructions from "
             "system_prompt.txt.</p>" if request.args.get("reset") else "")
    csrf = _csrf_token()
    body = (
        "<div class='pane-scroll'><div class='pane-inner'>"
        "<h2>Bot instructions</h2>"
        "<p class='muted'>This is the bot's script: services, prices and tone. "
        "Edit it and press Save - the change applies to new replies "
        "immediately, with no code change and no redeploy. "
        f"Last saved: {updated}.</p>"
        + saved + reset
        + "<div class='card'><form method='post' action='/dashboard/prompt'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        f"<textarea name='prompt' rows='32' required>{html.escape(current)}</textarea>"
        "<p class='muted'>Keep the lines with {{WEBSITE_INSTRUCTION}} and "
        "{{CONTACT_INSTRUCTION}} - the bot fills those in automatically. "
        "Keep [HANDOFF] where it is: that is how the bot calls a human.</p>"
        "<button type='submit'>Save instructions</button></form></div>"
        + _prompt_history_html(csrf)
        + "<div class='card'><h3>Reset</h3><p class='muted'>Throw away dashboard "
        "edits and go back to the original system_prompt.txt.</p>"
        "<form method='post' action='/dashboard/prompt/reset'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<button class='danger' type='submit'>Reset to default</button>"
        "</form></div></div></div>")
    return _page("Bot instructions", body, active="prompt")


@app.route("/dashboard/prompt", methods=["POST"])
@dashboard_login_required
def dashboard_prompt_save():
    if not _csrf_ok():
        return redirect("/dashboard/prompt")
    text = request.form.get("prompt", "")
    if not text.strip() or len(text) > 60000:
        return _page("Bot instructions",
                     "<div class='pane-scroll'><div class='pane-inner'>"
                     "<div class='card'><p class='error'>Instructions cannot "
                     "be empty (and must be under 60,000 characters). "
                     "Nothing was saved.</p>"
                     "<p><a href='/dashboard/prompt'>Back</a></p></div>"
                     "</div></div>", active="prompt"), 400
    record_prompt_version(get_setting("system_prompt") or "")
    set_setting("system_prompt", text)
    log.info("Dashboard: system prompt updated (%d chars)", len(text))
    return redirect("/dashboard/prompt?saved=1")


@app.route("/dashboard/prompt/reset", methods=["POST"])
@dashboard_login_required
def dashboard_prompt_reset():
    if _csrf_ok():
        record_prompt_version(get_setting("system_prompt") or "")
        set_setting("system_prompt", default_prompt_text())
        log.info("Dashboard: system prompt reset to default")
    return redirect("/dashboard/prompt?reset=1")


@app.route("/dashboard/prompt/restore/<int:version_id>", methods=["POST"])
@dashboard_login_required
def dashboard_prompt_restore(version_id):
    if _csrf_ok():
        rows = q("SELECT prompt FROM prompt_history WHERE id=?",
                 (version_id,), fetch=True)
        if rows:
            record_prompt_version(get_setting("system_prompt") or "")
            set_setting("system_prompt", rows[0][0])
            log.info("Dashboard: system prompt restored from history %s",
                     version_id)
    return redirect("/dashboard/prompt?saved=1")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
