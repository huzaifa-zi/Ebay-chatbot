# NEXORA WhatsApp bot: setup guide

Everything is built. Only the WhatsApp connection is left.

## What is in this folder

| File | Purpose |
|---|---|
| `system_prompt.txt` | The bot's instructions and all NEXORA service info. Edit this to change what the bot says. |
| `brain.py` | Sends the chat to Gemini (or Claude) and gets the reply. |
| `app.py` | The WhatsApp webhook: receives messages, replies, remembers chats, alerts Asad on handoff. |
| `chat_test.py` | Chat with the bot in your terminal, no WhatsApp needed. |
| `test_questions.md` | 38 questions to test the bot. |
| `.env.example` | Template for your secret settings. |

---

## PART A: What you can do today (no Meta account needed)

### A1. Get a free Gemini API key (instead of Anthropic)
1. Go to **aistudio.google.com** and log in with any Google account.
2. Click **Get API key**, then **Create API key**, and copy it. Save it somewhere safe. Never share it in a chat.
3. Free tier: no payment card is needed. It has lower usage limits, which is fine for testing.

**Important:** on Google's free tier, the messages you send may be used by Google to improve its products. For real customers (who send personal details), switch your Google project to the **paid tier** (billing enabled in AI Studio) before going live. On the paid tier Google does not use your data that way, and the cost per reply is still tiny.

To switch to Claude later, just put an `ANTHROPIC_API_KEY` in `.env` and set `AI_PROVIDER=claude`. No code changes needed.

### A2. Test the bot on your computer
1. Install Python 3.10 or newer from python.org if you don't have it.
2. Open a terminal in this folder and run:
   ```
   pip install -r requirements.txt
   copy .env.example .env        (Mac/Linux: cp .env.example .env)
   ```
3. Open the `.env` file and paste your key after `GEMINI_API_KEY=`.
   Also fill in `WEBSITE_LINK=` and `CONTACT_DETAILS=` if you have them.
4. Run: `python chat_test.py`
   If you get a "model not found" error, open aistudio.google.com, pick a current **Flash** model in the model picker, and put its exact name after `GEMINI_MODEL=` in `.env`.
5. Go through `test_questions.md`. Send me anything that looks wrong and I'll fix the prompt.

### A3. Put the bot online (so tomorrow you only paste a URL into Meta)
1. Create a free account on **github.com**, create a **private** repository, and upload all the files in this folder. Do NOT upload `.env`; the `.gitignore` already protects it.
2. Create an account on **railway.app** (or render.com), click **New Project > Deploy from GitHub repo**, and pick your repository. It detects the `Procfile` automatically.
3. In the service's **Variables** (or Environment) tab, add: `GEMINI_API_KEY`, `GEMINI_MODEL`, `WEBSITE_LINK`, `CONTACT_DETAILS`, and `VERIFY_TOKEN` (make up a long random text, e.g. `nexora-verify-84721-xk`).
4. Generate a public domain in the service settings. You'll get something like `https://nexora-bot.up.railway.app`.
5. Open that address in a browser. You should see: **NEXORA bot is running**.

Your webhook URL for Meta will be: `https://YOUR-DOMAIN/webhook`

Free plans on some hosts "sleep" after inactivity, which delays replies. For a real business use a paid plan (about USD 5 per month).
Chat memory is stored in a small database file. On many hosts this resets when the server restarts. That only means the bot forgets older conversations. For permanent memory, add a "volume" in the host settings and set `DB_PATH=/data/nexora.db`.

---

## PART B: Tomorrow with Asad (the WhatsApp connection)

### B1. Ask Asad for these things
- [ ] Login to the **Meta Business account** (business.facebook.com) or permission to create one
- [ ] A **phone number for the bot** that is NOT currently registered on a normal WhatsApp account (or use the "coexistence" option if Meta offers it for his Business app number)
- [ ] The business documents Meta may ask for to verify the business
- [ ] His **personal WhatsApp number** for handoff alerts (with country code, no + sign, e.g. 923001234567)
- [ ] The final **website link** and **contact details**

### B2. Meta setup (I'll guide you screen by screen; send me screenshots if stuck)
1. Go to **developers.facebook.com**, log in, click **My Apps > Create App**, choose type **Business**.
2. Add the **WhatsApp** product to the app.
3. In **WhatsApp > API Setup**, add and verify the bot's phone number. Copy the **Phone number ID**.
4. Create a permanent token: in Business Settings go to **Users > System users**, add a system user, give it your app and the permissions `whatsapp_business_messaging` and `whatsapp_business_management`, then **Generate token** (set it to never expire). Copy it.
5. Go to **App settings > Basic** and copy the **App secret**.

### B3. Give the bot its keys
Add these in your hosting service's Variables tab and let it redeploy:
```
WHATSAPP_TOKEN    = (token from B2.4)
PHONE_NUMBER_ID   = (from B2.3)
APP_SECRET        = (from B2.5)
OWNER_WHATSAPP    = (Asad's number, digits only)
```

### B4. Connect the webhook
1. In **WhatsApp > Configuration > Webhook**, click **Edit**.
2. Callback URL: `https://YOUR-DOMAIN/webhook`. Verify token: the same `VERIFY_TOKEN` you set. Click **Verify and save**.
3. Under **Webhook fields**, click **Subscribe** next to **messages**.

### B5. Test
1. Send "Hi" from your own phone to the bot number. It should reply within a few seconds.
2. Ask a question that triggers a handoff (e.g. "I want to pay"). Asad should get an alert.
3. Test sending a voice note or photo. The bot asks for text.

### B6. Handoff alerts: one important thing
WhatsApp only lets the bot message Asad freely if Asad has messaged the bot number in the last 24 hours. If he hasn't, the alert will not arrive. Two fixes:
- **Easiest:** set up the optional **Telegram alert** (create a bot with @BotFather, put `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in Variables). Alerts then always arrive, instantly.
- Or have Asad send "hi" to the bot number each morning.

After a handoff, the bot stays silent for that customer for 3 hours (change with `HANDOFF_PAUSE_HOURS`) so Asad can reply himself. Asad can message the bot number `resume 923001234567` to turn the bot back on for that customer sooner, or `pause 923001234567` to silence it.

### B7. Going public
While your app is in "development mode", only people added as testers can message the bot. Before launch, complete **Business verification** and switch the app to **Live** mode in the Meta dashboard. Allow a day or two for verification.

---

## Keeping the bot good
- Read real conversations weekly and tell me where the bot answered badly. I'll update `system_prompt.txt`.
- To change a price or policy, edit `system_prompt.txt` and redeploy.
