"""The 'brain': turns a customer message + chat history into a reply.
Works with Google Gemini or Anthropic Claude. Used by both the WhatsApp
webhook (app.py) and the local tester (chat_test.py).

Which one is used:
  - AI_PROVIDER=gemini or AI_PROVIDER=claude in .env forces a choice.
  - Otherwise: Gemini if GEMINI_API_KEY is set, else Claude if ANTHROPIC_API_KEY is set.
"""
import os
import sqlite3
from pathlib import Path

HANDOFF_TAG = "[HANDOFF]"
_clients = {}


def provider() -> str:
    forced = os.getenv("AI_PROVIDER", "").strip().lower()
    if forced in ("gemini", "claude"):
        return forced
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return "gemini"
    if os.getenv("ANTHROPIC_API_KEY"):
        return "claude"
    raise RuntimeError("No AI key found. Set GEMINI_API_KEY (or ANTHROPIC_API_KEY) in .env")


def _prompt_from_db():
    """Dashboard-edited prompt stored in SQLite, or None.

    The admin dashboard saves prompt edits into the settings table of the
    same database the bot uses (DB_PATH), so a Save there applies to the
    very next reply with no redeploy. Any problem (no DB yet, no table,
    empty value) returns None and the caller falls back to the file.
    """
    db_path = os.getenv("DB_PATH", "nexora.db")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='system_prompt'").fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if row and row[0] and row[0].strip():
        return row[0]
    return None


def load_system_prompt() -> str:
    text = _prompt_from_db()
    if text is None:
        text = (Path(__file__).parent / "system_prompt.txt").read_text(encoding="utf-8")

    site = os.getenv("WEBSITE_LINK", "").strip()
    if site:
        website = f"The website link is: {site}"
    else:
        website = ("The website link is not available yet: tell the customer the "
                   "team will share the enrollment link shortly, and add [HANDOFF].")

    contact = os.getenv("CONTACT_DETAILS", "").strip()
    if contact:
        contact_line = f"Contact details for the team (share if asked): {contact}"
    else:
        contact_line = ("If the customer asks for contact details, say the team "
                        "will reach out to them here, and add [HANDOFF].")

    return (text.replace("{{WEBSITE_INSTRUCTION}}", website)
                .replace("{{CONTACT_INSTRUCTION}}", contact_line))


def _normalize(messages):
    """Models need messages that start with 'user' and alternate roles.
    Merge consecutive same-role messages and drop a leading assistant message."""
    out = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n" + m["content"]
        else:
            out.append({"role": m["role"], "content": m["content"]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


# ------------------------------------------------------------------ Gemini
def _gemini_reply(system_prompt, messages) -> str:
    from google import genai
    from google.genai import types

    if "gemini" not in _clients:
        _clients["gemini"] = genai.Client()  # reads GEMINI_API_KEY from the environment
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")

    contents = [
        types.Content(role="user" if m["role"] == "user" else "model",
                      parts=[types.Part(text=m["content"])])
        for m in messages
    ]
    resp = _clients["gemini"].models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.4,
            # Generous limit: on "thinking" models, thinking tokens count toward
            # this limit, and a small value can produce an empty reply.
            max_output_tokens=2000,
        ),
    )
    return resp.text or ""


# ------------------------------------------------------------------ Claude
def _claude_reply(system_prompt, messages) -> str:
    from anthropic import Anthropic

    if "claude" not in _clients:
        _clients["claude"] = Anthropic()  # reads ANTHROPIC_API_KEY from the environment
    resp = _clients["claude"].messages.create(
        model=os.getenv("CLAUDE_MODEL", "claude-haiku-5-5"),
        max_tokens=500,
        system=system_prompt,
        messages=messages,
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


# ------------------------------------------------------------------ voice notes
TRANSCRIBE_PROMPT = (
    "This is a WhatsApp voice message sent to a customer-service line. Transcribe exactly what the "
    "speaker says. The speaker may use Urdu, Punjabi, Hindi or English, or a mix. If the speaker uses "
    "Urdu, Hindi or Punjabi, write it in Roman Urdu (Latin letters). Otherwise write in the language "
    "spoken. Output ONLY the transcript, with no comments. If there is no clear speech, output exactly "
    "[UNCLEAR]."
)


def transcribe(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    """Turn a voice note into text using Gemini (needs GEMINI_API_KEY, whichever
    provider answers the chat). Returns the transcript, or '' if nothing was heard."""
    from google import genai
    from google.genai import types

    if "gemini" not in _clients:
        _clients["gemini"] = genai.Client()
    mime = (mime_type or "audio/ogg").split(";")[0].strip() or "audio/ogg"
    resp = _clients["gemini"].models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
        contents=[types.Part.from_bytes(data=audio_bytes, mime_type=mime), TRANSCRIBE_PROMPT],
        config=types.GenerateContentConfig(temperature=0, max_output_tokens=2000),
    )
    return (resp.text or "").strip()


# ------------------------------------------------------------------ public
def get_reply(history, user_text):
    """history: list of {"role": "user"|"assistant", "content": str}.
    Returns (reply_text, needs_handoff)."""
    messages = _normalize(list(history) + [{"role": "user", "content": user_text}])
    system_prompt = load_system_prompt()
    if provider() == "gemini":
        text = _gemini_reply(system_prompt, messages)
    else:
        text = _claude_reply(system_prompt, messages)
    handoff = HANDOFF_TAG in text
    clean = text.replace(HANDOFF_TAG, "").strip()
    return clean, handoff
