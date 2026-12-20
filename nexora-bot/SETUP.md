# NEXORAA WhatsApp bot: setup guide

Everything is built. Only the WhatsApp connection is left.

## What is in this folder

| File | Purpose |
|---|---|
| `system_prompt.txt` | The bot's instructions and all NEXORAA service info. Edit this to change what the bot says. |
| `brain.py` | Sends the chat to Gemini (or Claude) and gets the reply. |
| `app.py` | The WhatsApp webhook + admin dashboard (`/dashboard`): receives messages, replies, remembers chats, tags customers, alerts Asad on handoff. |
| `chat_test.py` | Chat with the bot in your terminal, no WhatsApp needed. |
| `test_questions.md` | 50 questions to test the bot. |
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
4. Generate a public domain in the service settings. You'll get something like `https://nexoraa-bot.up.railway.app`.
5. Open that address in a browser. You should see: **NEXORAA bot is running**.

Your webhook URL for Meta will be: `https://YOUR-DOMAIN/webhook`

Free plans on some hosts "sleep" after inactivity, which delays replies. For a real business use a paid plan (about USD 5 per month).

### A4. Dashboard + permanent storage (volume) — do this before real customers
The bot has a built-in **admin dashboard** at `https://YOUR-DOMAIN/dashboard`. It shows every customer chat, tags each customer by service (International / Pakistan account handling, Mentorship, MC011, MC999) and country, highlights handoff/paused customers, shows daily stats, and lets you edit the bot's instructions (prices, services, tone) with a Save button — the change applies to the next reply, with **no code change and no redeploy**. The customer list and each conversation **update live** (WhatsApp-style layout: icon rail on the left, chat list beside it, conversation/overview on the right; watch the pulsing **LIVE** pill above the chat list): new customers and messages appear on their own within a few seconds, with a lime dot on chats that have new messages — no need to refresh the page. You can also **reply yourself** from any chat (type in the box at the bottom, Enter to send): the message goes out on WhatsApp as the business number, shows in the history marked "You (manual)", and the bot **pauses for that customer for 24 hours** so you and the bot never reply over each other (Resume bot any time). If WhatsApp is not connected yet, or more than 24 hours passed since the customer last wrote (WhatsApp's rule — then only an approved template can be sent), the dashboard shows the error and nothing is sent or paused. New customer messages and new handoffs play a **soft chime** while the dashboard is open; mute/unmute with the speaker button in the left rail (the browser may need one click on the page before sound can play).

Two things must be set up in Railway for it:

1. **Dashboard password.** In the service's **Variables** tab add `DASHBOARD_PASSWORD` with a strong password only you and Asad know. Never send it in chat. If this variable is missing, the dashboard stays completely disabled — it is never open without a password.
2. **A Railway Volume (permanent storage).** Chat history, customer tags, lead status/notes, and your dashboard prompt edits all live in one small database file. Without a volume, Railway wipes that file on every redeploy/restart and everything is lost. To fix:
   - In Railway, open your service > **Settings > Volumes** (or right-click the service canvas > **Add Volume**) and attach a volume with mount path **`/data`**.
   - In **Variables**, add `DB_PATH` = `/data/nexora.db`.
   - Redeploy. From then on the database sits on the volume and survives redeploys.

Then open `https://YOUR-DOMAIN/dashboard`, log in with the password, and check the **Bot status** card says the bot is ON. The same page has a bot ON/OFF switch: OFF means messages are still recorded in the dashboard but the bot sends no replies (a human replies on WhatsApp manually).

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
HANDOFF_TEMPLATE_NAME     = nexoraa_handoff_alert
HANDOFF_TEMPLATE_LANGUAGE = en
```

### B4. Connect the webhook
1. In **WhatsApp > Configuration > Webhook**, click **Edit**.
2. Callback URL: `https://YOUR-DOMAIN/webhook`. Verify token: the same `VERIFY_TOKEN` you set. Click **Verify and save**.
3. Under **Webhook fields**, click **Subscribe** next to **messages**.

### B5. Test
1. Send "Hi" from your own phone to the bot number. It should reply within a few seconds.
2. Ask a question that triggers a handoff (e.g. "I want to pay"). Asad should get an alert.
3. Test sending a voice note or photo. The bot asks for text.

### B6. Handoff alerts: create the WhatsApp template (important)
WhatsApp only lets the bot send Asad a normal text if Asad has messaged the bot number in the last 24 hours. A **pre-approved template message** can reach him any time, so the bot sends the handoff alert as a template first. (Telegram is blocked in Pakistan, so do not rely on the optional Telegram alert.)

Create the template once, in Meta Business Suite / WhatsApp Manager:
1. Go to **WhatsApp Manager > Message templates > Create template**.
2. Category: **Utility**. Name: `nexoraa_handoff_alert`. Language: **English** (`en`).
3. Body text — copy exactly, including the 5 numbered variables:
   ```
   Assalam-o-Alaikum, NEXORAA bot needs a human for customer +{{1}}. Customer said: {{2}} Bot replied: {{3}} The bot is paused for {{4}} hours. Please reply to the customer on WhatsApp. To turn the bot back on sooner, message the bot number: resume {{5}}
   ```
4. When Meta asks for example values, use: `923001234567`, `I want to pay`, `I will connect you with the team.`, `3`, `923001234567`.
5. Submit and wait for approval (often minutes, sometimes longer). The name and language must match `HANDOFF_TEMPLATE_NAME` and `HANDOFF_TEMPLATE_LANGUAGE` in your Variables.
6. Test: trigger a handoff (e.g. send "I want to pay" to the bot) and check Asad receives the template alert.

If the template is missing or not approved yet, the bot falls back to a normal text, which only arrives inside the 24-hour window — so finish this step before launch. Each template alert costs a small WhatsApp fee (about $0.015 for a Pakistani number).

After a handoff, the bot stays silent for that customer for 3 hours (change with `HANDOFF_PAUSE_HOURS`) so Asad can reply himself. Asad can message the bot number `resume 923001234567` to turn the bot back on for that customer sooner, or `pause 923001234567` to silence it. If the customer writes again while paused, the bot stays silent but re-alerts Asad at most once every 30 minutes (change with `PAUSED_REALERT_MINUTES`), so urgent messages are not missed. Asad's own number is never treated as a customer: any non-command message from him gets the command help text, so test the bot from a different number.

### B7. Going public
While your app is in "development mode", only people added as testers can message the bot. Before launch, complete **Business verification** and switch the app to **Live** mode in the Meta dashboard. Allow a day or two for verification.

---

## Keeping the bot good
- Read real conversations in the **dashboard** (`/dashboard`) weekly: check the "Needs attention" list, daily stats, and which service gets the most inquiries.
- To change a price, service detail, or the bot's tone, open **Bot instructions** in the dashboard, edit, and press **Save** — it applies to the next reply, no redeploy. The last 10 versions are kept there with one-click restore, and "Reset to default" goes back to `system_prompt.txt`.
- Note: once the dashboard is in use, its saved instructions win over `system_prompt.txt`. Editing the file and redeploying will NOT change the live bot until you press "Reset to default" in the dashboard.
- Correct a customer's service tag/country, set lead status (New / Interested / Handoff / Converted / Lost), and add notes from the customer's dashboard page. Download the customer list any time with **Download CSV**.
