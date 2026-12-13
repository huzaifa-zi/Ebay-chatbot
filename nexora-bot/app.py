"""NEXORA WhatsApp customer-service bot: WhatsApp Cloud API webhook + Claude."""
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import threading
import time

import requests
from dotenv import load_dotenv
from flask import Flask, request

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
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
DB_PATH = os.getenv("DB_PATH", "nexora.db")
HANDOFF_PAUSE_HOURS = float(os.getenv("HANDOFF_PAUSE_HOURS", "3"))
HISTORY_LIMIT = 12

FALLBACK = ("Sorry, I'm having a technical problem right now. "
            "The NEXORA team will get back to you shortly.")
NON_TEXT_REPLY = ("Sorry, I can only read text and voice messages right now. "
                  "Please type your question and I'll be happy to help.")
VOICE_FAIL_REPLY = ("Sorry, I couldn't understand that voice message. Please send it again or type your question.\n"
                    "Maaf kijiye, voice message samajh nahi aaya. Dobara bhejein ya likh kar bata dein.")
MAX_AUDIO_BYTES = 5 * 1024 * 1024  # roughly several minutes of voice note

app = Flask(__name__)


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


init_db()


def load_history(phone):
    rows = q("SELECT role, content FROM messages WHERE phone=? ORDER BY id DESC LIMIT ?",
             (phone, HISTORY_LIMIT), fetch=True)
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def save_message(phone, role, content):
    q("INSERT INTO messages (phone, role, content, ts) VALUES (?,?,?,?)",
      (phone, role, content, time.time()))


def is_paused(phone):
    rows = q("SELECT until FROM paused WHERE phone=?", (phone,), fetch=True)
    return bool(rows) and rows[0][0] > time.time()


def pause(phone, hours):
    q("INSERT OR REPLACE INTO paused (phone, until) VALUES (?,?)",
      (phone, time.time() + hours * 3600))


def resume(phone):
    q("DELETE FROM paused WHERE phone=?", (phone,))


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
    text = (f"NEXORA bot needs a human\n"
            f"Customer: +{customer}\nchat: https://wa.me/{customer}\n\n"
            f"Customer said: {last_msg[:300]}\nBot replied: {bot_reply[:300]}\n\n"
            f"The bot is paused for this customer for {HANDOFF_PAUSE_HOURS:g}h. "
            f"Reply 'resume {customer}' here to turn it back on sooner.")
    if OWNER_WHATSAPP:
        # Note: WhatsApp only allows this if the owner messaged the bot number
        # within the last 24h (see SETUP.md).
        send_whatsapp(OWNER_WHATSAPP, text)
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                          json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=10)
        except requests.RequestException as e:
            log.error("Telegram notify failed: %s", e)
    log.info("HANDOFF for %s", customer)


# ---------------------------------------------------------------- logic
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
    msg_id = msg.get("id")
    sender = re.sub(r"\D", "", msg.get("from", ""))
    if not msg_id or not sender:
        return
    try:  # Meta can deliver the same message twice; ignore repeats
        q("INSERT INTO seen (msg_id, ts) VALUES (?,?)", (msg_id, time.time()))
    except sqlite3.IntegrityError:
        return

    mark_read(msg_id)
    mtype = msg.get("type")
    text = msg.get("text", {}).get("body", "").strip() if mtype == "text" else ""

    if sender == OWNER_WHATSAPP and text and handle_owner_command(text):
        return
    if is_paused(sender):  # a human is handling this customer
        if text:
            save_message(sender, "user", text)
        elif mtype == "audio":
            save_message(sender, "user", "[Voice message, not transcribed]")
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
    return "NEXORA bot is running", 200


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
    # Answer Meta immediately; do the slow work (Claude) in the background.
    threading.Thread(target=process_payload, args=(payload,), daemon=True).start()
    return "OK", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
