"""NEXORAA WhatsApp customer-service bot: WhatsApp Cloud API webhook + Gemini."""
import hashlib
import hmac
import html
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
    from flask import redirect, session, url_for
except ImportError:  # minimal fakes in the offline message-flow tests
    session = {}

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


def save_message(phone, role, content):
    q("INSERT INTO messages (phone, role, content, ts) VALUES (?,?,?,?)",
      (phone, role, content, time.time()))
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


def send_whatsapp(to, text):
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text",
               "text": {"body": text[:4000]}}
    try:
        r = requests.post(_graph_url("messages"), json=payload, timeout=20,
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"})
        if r.status_code >= 300:
            log.error("WhatsApp send failed (%s): %s", r.status_code, r.text)
            return False
        return True
    except requests.RequestException as e:
        log.error("WhatsApp send error: %s", e)
        return False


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
*{box-sizing:border-box}body{font-family:system-ui,Arial,sans-serif;margin:0;
background:#f4f6f5;color:#17211c}header{background:#0b5d3b;color:#fff;
padding:14px 18px;display:flex;flex-wrap:wrap;gap:10px;align-items:center;
justify-content:space-between}header a{color:#fff;text-decoration:none;
font-weight:600}nav a{margin-left:14px;font-weight:400}
main{max-width:960px;margin:0 auto;padding:16px}
.card{background:#fff;border:1px solid #dde5e0;border-radius:12px;
padding:14px 16px;margin:0 0 12px}.paused{border:2px solid #c62828;
background:#fff5f5}.badge{display:inline-block;padding:2px 9px;border-radius:99px;
background:#e3efe8;color:#0b5d3b;font-size:12px;font-weight:600;margin-right:6px}
.badge.red{background:#c62828;color:#fff}.badge.grey{background:#eceff1;color:#455a52}
.muted{color:#5f7268;font-size:13px}.snippet{color:#33463c;margin-top:6px;
overflow-wrap:anywhere}button,.btn{background:#0b5d3b;color:#fff;border:0;
border-radius:8px;padding:9px 16px;font-size:15px;cursor:pointer;
text-decoration:none;display:inline-block}button.danger{background:#c62828}
button.ghost{background:#eceff1;color:#17211c}input,select,textarea{width:100%;
padding:10px;border:1px solid #c9d4cd;border-radius:8px;font-size:15px;
margin:6px 0 12px;background:#fff}textarea{font-family:ui-monospace,monospace;
font-size:13px;line-height:1.45}.counts{display:flex;flex-wrap:wrap;gap:8px}
.count{background:#fff;border:1px solid #dde5e0;border-radius:12px;
padding:10px 14px;min-width:130px}.count b{font-size:22px;display:block}
.msg{max-width:82%;padding:9px 12px;border-radius:14px;margin:8px 0;
overflow-wrap:anywhere;white-space:pre-wrap}.msg.user{background:#e3efe8;
margin-right:auto}.msg.assistant{background:#eef2ff;margin-left:auto}
.msg .muted{display:block;margin-top:4px}.row{display:flex;flex-wrap:wrap;
gap:8px;align-items:center}.error{background:#fdecea;border:1px solid #f2b8b5;
padding:10px 14px;border-radius:10px}.ok{background:#e6f4ec;border:1px solid
#9fd3b4;padding:10px 14px;border-radius:10px}
"""


def _page(title, body, logged_in=True):
    nav = ""
    if logged_in:
        nav = ('<nav><a href="/dashboard">Customers</a>'
               '<a href="/dashboard/prompt">Bot instructions</a>'
               '<form method="post" action="/dashboard/logout" '
               'style="display:inline"><input type="hidden" name="_csrf" '
               f'value="{_csrf_token()}">'
               '<button class="ghost" type="submit">Log out</button>'
               '</form></nav>')
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{html.escape(title)} - NEXORAA dashboard</title>"
            f"<style>{_DASH_CSS}</style></head><body>"
            f"<header><a href=\"/dashboard\">NEXORAA dashboard</a>{nav}</header>"
            f"<main>{body}</main></body></html>")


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
    body = ("<div class='card' style='max-width:420px;margin:40px auto'>"
            "<h2>Log in</h2>"
            + (f"<p class='error'>{html.escape(error)}</p>" if error else "")
            + "<form method='post' action='/dashboard/login'>"
            f"<input type='hidden' name='_csrf' value='{_csrf_token()}'>"
            "<label>Dashboard password"
            "<input type='password' name='password' autocomplete='current-password' "
            "required></label>"
            "<button type='submit'>Log in</button></form></div>")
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
    _backfill_customers()
    stats = dashboard_stats()
    service_filter = request.args.get("service", "")
    country_filter = request.args.get("country", "")
    status_filter = request.args.get("status", "")
    paused_filter = request.args.get("paused", "")
    sort = request.args.get("sort", "recent")
    search = re.sub(r"\D", "", request.args.get("q", ""))
    counts = {tag: 0 for tag in SERVICE_TAGS}
    for tag, n in q("SELECT service_tag, COUNT(*) FROM customers "
                    "GROUP BY service_tag", fetch=True):
        counts[tag if tag in counts else "Unknown"] += n
    paused_phones = {r[0] for r in q(
        "SELECT phone FROM paused WHERE until>?", (time.time(),), fetch=True)}
    attention = needs_attention_rows()

    order = {"recent": "c.last_seen DESC", "oldest": "c.last_seen ASC",
             "messages": "msg_count DESC, c.last_seen DESC"}.get(
                 sort, "c.last_seen DESC")
    rows = q(
        "SELECT c.phone, c.service_tag, c.country, c.last_seen, "
        "COALESCE(c.status,'New'), "
        "(SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone), "
        "(SELECT content FROM messages m WHERE m.phone=c.phone "
        " ORDER BY m.id DESC LIMIT 1) AS snippet, "
        "(SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone) AS msg_count "
        f"FROM customers c ORDER BY {order}", fetch=True)
    cards = []
    shown = 0
    for phone, tag, country, last_seen, status, _n, snippet, msg_count in rows:
        tag = tag if tag in SERVICE_TAGS else "Unknown"
        if service_filter and tag != service_filter:
            continue
        if country_filter and (country or "") != country_filter:
            continue
        if status_filter and status != status_filter:
            continue
        paused = phone in paused_phones
        if paused_filter == "paused" and not paused:
            continue
        if paused_filter == "active" and paused:
            continue
        if search and search not in phone:
            continue
        shown += 1
        cards.append(
            f"<div class='card{' paused' if paused else ''}'>"
            f"<a href='/dashboard/customer/{phone}'><b>+{html.escape(phone)}</b></a> "
            f"<span class='badge'>{html.escape(tag)}</span>"
            f"<span class='badge grey'>{html.escape(status)}</span>"
            + (f"<span class='badge grey'>{html.escape(country)}</span>"
               if country else "")
            + ("<span class='badge red'>Needs human - bot paused</span>"
               if paused else "")
            + f"<div class='snippet'>{html.escape((snippet or '')[:160])}</div>"
            f"<div class='muted'>Last message: {_fmt_ts(last_seen)} - "
            f"{msg_count} messages</div></div>")

    def options(values, current, all_label):
        return (f"<option value=''>{all_label}</option>" + "".join(
            f"<option{' selected' if current == v else ''}>{html.escape(v)}</option>"
            for v in values))

    max_day = max([d["messages"] for d in stats["days"]] + [1])
    day_rows = "".join(
        f"<tr><td>{d['date'].strftime('%d %b')}</td>"
        f"<td>{d['new_customers']}</td><td>{d['messages']}</td>"
        f"<td style='width:45%'><div style='background:#0b5d3b;height:12px;"
        f"border-radius:4px;width:{int(100 * d['messages'] / max_day)}%'>"
        "</div></td></tr>"
        for d in stats["days"])
    country_line = ", ".join(f"{html.escape(c)}: {n}"
                             for c, n in stats["countries"]) or "not known yet"
    status_line = ", ".join(f"{s}: {stats['statuses'][s]}"
                            for s in CUSTOMER_STATUSES)
    bot_off = bot_globally_paused()
    csrf = _csrf_token()
    health = (
        "<div class='card'><h3>Bot status</h3>"
        + ("<p><span class='badge red'>BOT IS OFF</span> Messages are being "
           "recorded but the bot is not replying. A human must reply on "
           "WhatsApp.</p>" if bot_off else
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
        "<h2>Overview</h2><div class='counts'>"
        f"<div class='count'><b>{stats['customers_today']}</b>New customers today</div>"
        f"<div class='count'><b>{stats['customers_7d']}</b>New customers (7 days)</div>"
        f"<div class='count'><b>{stats['customers_total']}</b>Total customers</div>"
        f"<div class='count'><b>{stats['messages_today']}</b>Customer messages today</div>"
        f"<div class='count'><b>{stats['handoffs_today']}</b>Handoffs today</div>"
        f"<div class='count'><b>{stats['paused_now']}</b>Paused now</div>"
        "</div>"
        + health
        + f"<p><a class='btn' href='/dashboard/attention'>Needs attention "
          f"({len(attention)})</a> "
          "<a class='btn' href='/dashboard/export.csv'>Download CSV</a></p>"
        "<div class='card'><h3>Inquiries by service</h3><div class='counts'>"
        + "".join(f"<div class='count'><b>{counts[tag]}</b>{html.escape(tag)}</div>"
                  for tag in SERVICE_TAGS)
        + f"</div><p class='muted'>By country: {country_line}</p>"
          f"<p class='muted'>Lead status: {status_line}</p></div>"
        "<div class='card'><h3>Last 14 days</h3>"
        "<table style='width:100%;border-collapse:collapse'>"
        "<tr><th align='left'>Day</th><th align='left'>New customers</th>"
        "<th align='left'>Messages</th><th></th></tr>"
        + day_rows + "</table></div>"
        "<h2>Customers</h2>"
        "<form method='get' action='/dashboard' class='card'>"
        f"<select name='service'>{options(SERVICE_TAGS, service_filter, 'All services')}</select>"
        f"<select name='country'>{options([c for c, _ in stats['countries']], country_filter, 'All countries')}</select>"
        f"<select name='status'>{options(CUSTOMER_STATUSES, status_filter, 'All statuses')}</select>"
        "<select name='paused'>"
        f"<option value=''>Paused + active</option>"
        f"<option value='paused'{' selected' if paused_filter == 'paused' else ''}>Only paused / handoff</option>"
        f"<option value='active'{' selected' if paused_filter == 'active' else ''}>Only bot active</option>"
        "</select>"
        "<select name='sort'>"
        f"<option value='recent'{' selected' if sort == 'recent' else ''}>Most recent first</option>"
        f"<option value='oldest'{' selected' if sort == 'oldest' else ''}>Oldest first</option>"
        f"<option value='messages'{' selected' if sort == 'messages' else ''}>Most messages first</option>"
        "</select>"
        f"<input name='q' placeholder='Search phone number' "
        f"value='{html.escape(request.args.get('q', ''))}'>"
        "<button type='submit'>Filter</button></form>"
        + ("".join(cards) if cards else
           "<div class='card'>No customers match. When someone messages the "
           "WhatsApp bot, they will appear here.</div>")
        + f"<p class='muted'>Showing {shown} customer(s). Tags are automatic "
          "from what the customer wrote; open a customer to correct a tag, "
          "set lead status, or add notes.</p>")
    return _page("Customers", body)


@app.route("/dashboard/attention", methods=["GET"])
@dashboard_login_required
def dashboard_attention():
    _backfill_customers()
    rows = needs_attention_rows()
    cards = "".join(
        f"<div class='card paused'>"
        f"<a href='/dashboard/customer/{r['phone']}'><b>+{html.escape(r['phone'])}</b></a> "
        f"<span class='badge'>{html.escape(r['tag'])}</span>"
        f"<span class='badge grey'>{html.escape(r['status'])}</span>"
        + (f"<span class='badge grey'>{html.escape(r['country'])}</span>"
           if r["country"] else "")
        + "".join(f"<span class='badge red'>{html.escape(reason)}</span>"
                  for reason in r["reasons"])
        + f"<div class='snippet'>{html.escape(r['snippet'][:160])}</div>"
          f"<div class='muted'>Last message: {_fmt_ts(r['last_seen'])}</div></div>"
        for r in rows)
    body = ("<h2>Needs attention</h2>"
            "<p class='muted'>Paused/handoff customers and anyone whose last "
            "message got no bot reply (including people who wrote while "
            "paused).</p>"
            + (cards or "<div class='card'>All clear. Nobody is waiting.</div>"))
    return _page("Needs attention", body)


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
        return _page("Not found", "<div class='card'>Customer not found.</div>"), 404
    refresh_customer_tag(phone)
    row = q("SELECT service_tag, country, tag_locked, "
            "COALESCE(status,'New'), COALESCE(notes,'') "
            "FROM customers WHERE phone=?", (phone,), fetch=True)
    tag, country, locked, status, notes = (
        row[0] if row else ("Unknown", "", 0, "New", ""))
    paused_rows = q("SELECT until FROM paused WHERE phone=?", (phone,), fetch=True)
    paused_until = paused_rows[0][0] if paused_rows and paused_rows[0][0] > time.time() else 0
    msgs = q("SELECT role, content, ts FROM messages WHERE phone=? ORDER BY id",
             (phone,), fetch=True)
    bubbles = "".join(
        f"<div class='msg {'user' if role == 'user' else 'assistant'}'>"
        f"{html.escape(content)}"
        f"<span class='muted'>{'Customer' if role == 'user' else 'Bot'} - "
        f"{_fmt_ts(ts)}</span></div>"
        for role, content, ts in msgs)
    csrf = _csrf_token()
    if paused_until:
        pause_block = (
            f"<p><span class='badge red'>Needs human - bot paused</span> "
            f"<span class='muted'>until {_fmt_ts(paused_until)}</span></p>"
            f"<form method='post' action='/dashboard/customer/{phone}/resume'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<button type='submit'>Resume bot for this customer</button></form>")
    else:
        pause_block = (
            "<p><span class='badge'>Bot is active</span></p>"
            f"<form method='post' action='/dashboard/customer/{phone}/pause'>"
            f"<input type='hidden' name='_csrf' value='{csrf}'>"
            "<label>Pause bot for (hours)"
            "<input type='number' name='hours' value='24' min='1' max='720'></label>"
            "<button class='danger' type='submit'>Pause bot (human takes over)"
            "</button></form>")
    tag_options = "".join(
        f"<option{' selected' if tag == t else ''}>{html.escape(t)}</option>"
        for t in SERVICE_TAGS)
    body = (
        f"<p><a href='/dashboard'>&larr; All customers</a></p>"
        f"<div class='card{' paused' if paused_until else ''}'>"
        f"<h2>+{html.escape(phone)}</h2>"
        f"<p><span class='badge'>{html.escape(tag or 'Unknown')}</span>"
        + (f"<span class='badge grey'>{html.escape(country)}</span>" if country else "")
        + f" <a href='https://wa.me/{phone}' target='_blank' rel='noopener'>"
          "Open in WhatsApp</a></p>"
        + pause_block
        + "<hr><h3>Correct the tag</h3>"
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
        + "</form><hr><h3>Lead status and notes</h3>"
        f"<form method='post' action='/dashboard/customer/{phone}/status'>"
        f"<input type='hidden' name='_csrf' value='{csrf}'>"
        "<label>Status<select name='status'>"
        + "".join(f"<option{' selected' if status == s else ''}>"
                  f"{html.escape(s)}</option>" for s in CUSTOMER_STATUSES)
        + "</select></label>"
        f"<label>Notes<textarea name='notes' rows='3' "
        f"placeholder='e.g. Wants to start next week, asked about profit'>"
        f"{html.escape(notes)}</textarea></label>"
        "<button type='submit'>Save status and notes</button></form>"
        f"</div><div class='card'><h3>Conversation</h3>{bubbles}</div>")
    return _page(f"+{phone}", body)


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
        f"<div class='row' style='justify-content:space-between;"
        f"border-top:1px solid #dde5e0;padding:8px 0'>"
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
        "</form></div>")
    return _page("Bot instructions", body)


@app.route("/dashboard/prompt", methods=["POST"])
@dashboard_login_required
def dashboard_prompt_save():
    if not _csrf_ok():
        return redirect("/dashboard/prompt")
    text = request.form.get("prompt", "")
    if not text.strip() or len(text) > 60000:
        return _page("Bot instructions",
                     "<div class='card'><p class='error'>Instructions cannot "
                     "be empty (and must be under 60,000 characters). "
                     "Nothing was saved.</p>"
                     "<p><a href='/dashboard/prompt'>Back</a></p></div>"), 400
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
