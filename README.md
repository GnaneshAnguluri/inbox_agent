# Agentware — Gmail & Google Calendar AI Assistant

AI-powered email and calendar assistant using Google OAuth 2.0, Gemini LLM, and an approval-gated action executor.

## 1. Python Environment Setup

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate
```

## 2. Dependency Installation

```bash
pip install -r requirements.txt
```

## 3. Environment Variables (`.env`)

Copy `.env.example` to `.env` and fill in your Gemini API key:

```bash
# Windows PowerShell:
Copy-Item .env.example .env
# macOS/Linux:
# cp .env.example .env
```

Edit `.env` and set `GEMINI_API_KEY`:

```env
APP_NAME=Agentware
ENV=development
LOG_LEVEL=INFO
TIMEZONE=Asia/Kolkata
GOOGLE_CREDENTIALS_PATH=credentials/credentials.json
GOOGLE_TOKEN_PATH=credentials/token.json
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.8-flash
GEMINI_API_KEY=your_gemini_api_key_here
```

## 4. Google OAuth Credentials Setup

1. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project.
2. Enable both the **Gmail API** and **Google Calendar API** under **APIs & Services → Library**.
3. Configure the **OAuth consent screen**:
   - Add scopes `https://www.googleapis.com/auth/gmail.modify` and `https://www.googleapis.com/auth/calendar.events`.
   - Under **Test users**, add the Google account(s) that will sign in (required while the app is in Testing mode).
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**, choose **Desktop app**, and download the JSON file.
5. Save the downloaded file to:
   ```text
   credentials/credentials.json
   ```

> **Note for sharing with a friend:** If you share your `credentials/credentials.json`, add your friend's Gmail address under **OAuth consent screen → Test users** in your Google Cloud Console, or have them create their own Google Cloud project. Never share `credentials/token.json` or `.env`.
>
> **Security:** `credentials/*.json` and `.env` are excluded from Git via `.gitignore`. Never commit credentials, API keys, or token files.

## 5. How to Authenticate & Run

On the first run, a browser window will open for Google OAuth consent. After granting access, the token is saved locally to `credentials/token.json` and reused/refreshed automatically on subsequent runs.

### Analyze Emails (Demo / Batch)

```bash
# Analyze the latest email (default demo)
python -m app.main

# Analyze a specific 1-based email index
python -m app.main --email-index 1

# Process the latest N unseen emails in batch mode
python -m app.main --batch 5

# Reprocess already-seen emails in batch mode
python -m app.main --batch 5 --reprocess
```

### Watch Inbox Continuously

```bash
# Poll Gmail every 30 seconds and queue proposed actions for approval
python -m app.main --watch --interval 30

# Autonomous mode: automatically approve and execute policy-valid actions
python -m app.main --watch --auto
```

### Manage Pending Action Approvals

```bash
# List pending actions
python -m app.main --approvals

# Approve and execute an action by ID
python -m app.main --approve <action_id>

# Reject an action by ID
python -m app.main --reject <action_id>
```

## 6. Running Tests

Unit tests (mocked, no live Google API calls):

```bash
python -m pytest -v
```

## 7. Common Errors & Fixes

- **`OAuth credentials file not found`**: Ensure your downloaded OAuth client JSON is saved at `credentials/credentials.json`.
- **`Error 403: access_denied` (App not verified / Test user)**: Add your Google account under **OAuth consent screen → Test users** in Google Cloud Console.
- **`RefreshError` / `invalid_grant`**: Your token was revoked or expired. Delete `credentials/token.json` and re-run `python -m app.main` to re-authenticate.
- **`insufficientPermissions`**: Ensure both `https://www.googleapis.com/auth/gmail.modify` and `https://www.googleapis.com/auth/calendar.events` are enabled in your OAuth consent screen.
- **LLM / Gemini API errors**: Verify `GEMINI_API_KEY` is set in `.env` and `LLM_MODEL` is valid.
