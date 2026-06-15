"""
SMS Council - Multi-perspective AI advisor over SMS
Prototype using Africa's Talking + Groq

Flow:
  Phone (SMS, no internet needed)
    -> Mobile network
    -> Africa's Talking gateway
    -> /sms/inbound webhook (this app)
    -> Groq synthesis call
    -> Africa's Talking SMS send
    -> back to phone
"""

import os
import sqlite3
import logging
from datetime import datetime

import requests
from flask import Flask, request
import africastalking

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

AT_USERNAME = os.environ.get("AT_USERNAME", "sandbox")
AT_API_KEY = os.environ.get("AT_API_KEY")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")

# Max characters in a single outbound SMS reply.
# 160 chars = 1 segment (GSM-7). We allow up to 2 segments by default.
MAX_REPLY_CHARS = int(os.environ.get("MAX_REPLY_CHARS", "300"))

DB_PATH = os.environ.get("DB_PATH", "council.db")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sms-council")

# ---------------------------------------------------------------------------
# Africa's Talking init
# ---------------------------------------------------------------------------

africastalking.initialize(AT_USERNAME, AT_API_KEY)
sms = africastalking.SMS

# ---------------------------------------------------------------------------
# Database (SQLite for prototype - swap for Supabase later)
# ---------------------------------------------------------------------------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            direction TEXT NOT NULL,  -- 'in' or 'out'
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def log_message(phone: str, direction: str, body: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO messages (phone, direction, body, created_at) VALUES (?, ?, ?, ?)",
        (phone, direction, body, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def get_recent_history(phone: str, limit: int = 4):
    """Return last few exchanges for this phone number, oldest first."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        "SELECT direction, body FROM messages WHERE phone = ? ORDER BY id DESC LIMIT ?",
        (phone, limit),
    )
    rows = cur.fetchall()
    conn.close()
    return list(reversed(rows))


# ---------------------------------------------------------------------------
# AI synthesis (council-in-a-prompt)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are a multi-perspective advisor reachable by SMS. "
    "For every question, briefly consider three angles: "
    "(1) Practical/how-to, (2) Financial/economic, (3) Local context "
    "(Eswatini, Southern Africa). "
    "Then respond with ONE synthesized answer that blends these views. "
    "STRICT RULES: "
    "- Reply in plain text only, no markdown, no asterisks. "
    "- Maximum 280 characters total, including spaces. "
    "- Be direct and useful. No greetings, no sign-offs. "
    "- If you don't know something local/specific, say so briefly rather than guessing."
)


def get_council_reply(question: str, history) -> str:
    if not GROQ_API_KEY:
        return "Setup error: GROQ_API_KEY not configured on server."

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    # Include short history for continuity (optional, keeps context tight)
    for direction, body in history[-4:]:
        role = "user" if direction == "in" else "assistant"
        messages.append({"role": role, "content": body})

    messages.append({"role": "user", "content": question})

    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={
                "model": GROQ_MODEL,
                "messages": messages,
                "max_tokens": 180,
                "temperature": 0.5,
            },
            timeout=20,
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.exception("Groq call failed")
        return "Sorry, the advisor is busy right now. Please try again shortly."

    # Hard safety cap on reply length
    if len(content) > MAX_REPLY_CHARS:
        content = content[: MAX_REPLY_CHARS - 1].rsplit(" ", 1)[0] + "…"

    return content


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__)
init_db()


@app.route("/", methods=["GET"])
def health():
    return {"status": "ok", "service": "sms-council"}, 200


@app.route("/sms/inbound", methods=["POST"])
def inbound():
    """
    Africa's Talking posts inbound SMS here as form-encoded data.
    Key fields: from, to, text, date, id, linkId
    """
    text = (request.values.get("text") or "").strip()
    sender = (request.values.get("from") or "").strip()

    log.info("Inbound SMS from %s: %s", sender, text)

    if not sender or not text:
        return "OK", 200  # nothing to do, but ack the webhook

    log_message(sender, "in", text)

    history = get_recent_history(sender, limit=4)
    reply = get_council_reply(text, history)

    log_message(sender, "out", reply)

    try:
        sms.send(reply, [sender])
        log.info("Replied to %s: %s", sender, reply)
    except Exception:
        log.exception("Failed to send SMS reply")

    # Africa's Talking just needs a 200 OK; the actual reply is sent via API above
    return "OK", 200


@app.route("/sms/test", methods=["GET"])
def test_query():
    """
    Manual test endpoint (no SMS needed):
    GET /sms/test?q=When+should+I+plant+maize&phone=+26876000000
    Returns the AI reply as JSON without sending any SMS.
    Useful for checking the AI logic works before wiring up AT.
    """
    question = request.args.get("q", "")
    phone = request.args.get("phone", "testuser")

    if not question:
        return {"error": "Provide ?q=your question"}, 400

    history = get_recent_history(phone, limit=4)
    reply = get_council_reply(question, history)

    return {
        "question": question,
        "reply": reply,
        "reply_length": len(reply),
        "estimated_sms_segments": (len(reply) // 160) + 1,
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
