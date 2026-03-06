# Web Authentication Agent

Browser-based authentication helper that pulls credentials from 1Password instead of `.env` files.

## Prerequisites

- Python 3.9+
- [1Password CLI (`op`)](https://1password.com/downloads/command-line/) — installed and signed in
- Google Chrome installed locally

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

Make sure you're signed into the 1Password CLI:

```bash
op signin
# or enable biometric unlock: op account add --signin
```

## Usage

1. **Create a site profile** by copying the template:

```bash
cp sites/_template.yaml sites/mysite.yaml
```

2. **Edit the profile** — set the URLs and point `credentials.op_item` to your 1Password item:

```yaml
credentials:
  op_item: "My Okta Login"      # name or ID from `op item list`
  username_field: "username"      # field label in 1Password
  password_field: "password"      # field label in 1Password
```

3. **Run the login flow:**

```bash
python3 auth.py mysite start        # enter email/username
python3 auth.py mysite password     # submit password from 1Password
python3 auth.py mysite code 123456  # submit MFA code
python3 auth.py mysite push         # full flow with push MFA
python3 auth.py mysite validate     # check if session is valid
```

## Finding your 1Password item

```bash
# List all items
op item list

# Search for a specific item
op item list | grep -i okta

# See fields available on an item
op item get "My Login" --format json | jq '.fields[] | {label, type}'
```

## How it differs from the original

| Feature | Original (`work/auth.py`) | This version |
|---|---|---|
| Credential source | `.env` file | 1Password CLI (`op`) |
| Config key | `email_env: OKTA_EMAIL` | `op_item: "My Okta Login"` |
| TOTP support | Manual entry | `op item get <item> --otp` |
| Non-secret config | `.env` | `.env` (still supported for URLs like `OKTA_ORG`) |

Everything else — site profiles, session management, browser automation, anti-detection, SSO support — works identically.

---

## LLM Prompt Instructions

The section below is a system prompt for AI assistants (Cursor, ChatGPT, Claude, etc.) to use this tool effectively. Copy it into your rules or system instructions.

<details>
<summary><strong>Click to expand LLM system prompt</strong></summary>

```
You have access to Web Authentication Agent (auth.py) and all resources with in the work repository.

This tool automates browser-based login flows for multiple websites using
headless Chromium. It persists session state between invocations, so each
CLI call is one step in the login process.

────────────────────────────────────────────────────────────────────────────
AVAILABLE COMMANDS
────────────────────────────────────────────────────────────────────────────

  python3 auth.py sites                        # list site profiles
  python3 auth.py <site> start                 # begin login (email step)
  python3 auth.py <site> code <CODE>           # submit verification code
  python3 auth.py <site> password              # submit password (from .env)
  python3 auth.py <site> push                  # select push MFA, wait
  python3 auth.py <site> status                # check page state + cookies
  python3 auth.py <site> explore <URL>         # navigate to URL with session
  python3 auth.py <site> api <URL>             # curl URL with session cookies
  python3 auth.py <site> validate              # verify session is valid
  python3 auth.py <site> cleanup               # delete all session files
  python3 auth.py <site> screenshot            # open latest screenshot
  python3 auth.py <site> browser [URL]         # open visible Chrome with session


────────────────────────────────────────────────────────────────────────────
HOW TO AUTHENTICATE
────────────────────────────────────────────────────────────────────────────

1. Run `python3 auth.py <site> start` to begin the login flow.
   - The tool navigates to the login page, detects the first step,
     fills in the email (and password if it's a combined form), and submits.
   - Read the output — it tells you what the next step is.

2. If the next step requires a verification code, ask the user for it,
   then run: `python3 auth.py <site> code <CODE>`

3. If the next step requires a password (separate page), run:
   `python3 auth.py <site> password`

4. If the site uses push MFA (e.g. Okta Verify), run:
   `python3 auth.py <site> push`
   - Tell the user to approve the push notification on their phone.

5. After authentication, verify with:
   `python3 auth.py <site> validate`

6. To browse the authenticated site, use:
   `python3 auth.py <site> explore <URL>` (headless, prints page text)
   `python3 auth.py <site> browser`        (opens visible Chrome)

────────────────────────────────────────────────────────────────────────────
READING OUTPUT
────────────────────────────────────────────────────────────────────────────

- Every command prints its actions, the current URL, and the detected step.
- After each step, it tells you what to do next, e.g.:
    [*] Next: python3 auth.py okta code <CODE>
- Screenshots are saved to session/<site>/screenshots/ with timestamps.
  You can read them to see the current page state.
- Logs are written to session/<site>/logs/ for debugging.

────────────────────────────────────────────────────────────────────────────
SESSION DATA LOCATIONS
────────────────────────────────────────────────────────────────────────────

All session data lives under: session/<site>/
  session/<site>/browser_state.json      # Playwright state (resume sessions)
  session/<site>/session_cookies.json    # All cookies as JSON
  session/<site>/tmp/cookie_header.txt   # Cookie: header for curl
  session/<site>/tmp/current.png         # Latest screenshot
  session/<site>/tmp/verify_url.txt      # Current step URL
  session/<site>/tmp/flow_state.json     # Intercepted tokens
  session/<site>/screenshots/            # Timestamped screenshots
  session/<site>/logs/                   # Action logs

────────────────────────────────────────────────────────────────────────────
CREDENTIALS
────────────────────────────────────────────────────────────────────────────

Credentials are in 1password CLI. NEVER print or log raw passwords.

────────────────────────────────────────────────────────────────────────────
SITE PROFILES
────────────────────────────────────────────────────────────────────────────

Site profiles live in sites/<site>.yaml and define:
  - urls: login, app, api, dashboard
  - credentials: which .env vars to use
  - flow: ordered login steps with detection rules and selectors
  - validation: URL patterns to check session validity

Step types: email, email_password, password, code, select, wait
Steps can have `pre_click` for dialog transitions (e.g. Wix modals).

────────────────────────────────────────────────────────────────────────────
TEMPORARY DIRECTORY
────────────────────────────────────────────────────────────────────────────

When you need to create temporary files, scripts, code snippets, or any
other artifacts during an authentication session, ALWAYS place them in:

  session/<site>/tmp/

For example, if you are working with the "okta" site and need to write a
helper script, save it to: session/okta/tmp/my_script.py

This keeps all generated artifacts scoped to the active site session and
ensures they are cleaned up when the user runs `cleanup`. NEVER write
temporary files to the project root or any other location.

────────────────────────────────────────────────────────────────────────────
SCRIPTS DIRECTORY
────────────────────────────────────────────────────────────────────────────

All created scripts, code snippets, during the session, ALWAYS place them in:

  scripts/<site>/

For example, if you are working with the "okta" site and need to write a
helper script, save it to: session/okta/my_script.py

This keeps all generated artifacts scoped to the active site session.

────────────────────────────────────────────────────────────────────────────
TIPS
────────────────────────────────────────────────────────────────────────────

- Always read the command output carefully — it tells you the next step.
- If something looks wrong, read the latest screenshot:
    session/<site>/screenshots/  (newest file)
    session/<site>/tmp/current.png
- If a session is stale or broken, run cleanup and start over:
    python3 auth.py <site> cleanup
    python3 auth.py <site> start
- The `browser` command opens a real Chrome window — useful for the user
  to interact with the authenticated site manually.
- The `api` command runs curl with session cookies — useful for hitting
  API endpoints directly.
- When exploring pages, `explore` gives you page text in the output;
  screenshots give you the visual state.
```

</details>

### Using the prompt

**Cursor:** Add the prompt content above to your project rules (`.cursor/rules`) or paste it into the system prompt for your AI assistant.

**Other LLMs:** Include the prompt in your system instructions or as a preamble message. The AI will then know how to drive the authentication flow, read screenshots, and use the session for further tasks.


# Web Tasks Agent

## Overview

For any task that requires generating a Python script, first review the scripts/<site>/ directory for existing scripts that can serve as a reference. If an existing script can be improved or extended to accomplish the task, update it accordingly. If the task is entirely different and no suitable script exists, create a new script.