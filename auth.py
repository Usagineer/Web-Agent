#!/usr/bin/env python3
"""
Generic authenticated session helper — works with any website.
Credentials are pulled from 1Password via the `op` CLI.

Site-specific behaviour is defined in YAML profiles under sites/.
The engine detects which login step the page is showing and acts accordingly.

Usage:
  python3 auth.py <site> start                     # Begin login flow (enter email/username)
  python3 auth.py <site> code <CODE>               # Submit a verification code (email/TOTP/SMS)
  python3 auth.py <site> password                   # Submit password (reads from 1Password)
  python3 auth.py <site> push                       # Select push notification MFA and wait for approval
  python3 auth.py <site> status                     # Check current page state
  python3 auth.py <site> explore <URL>              # Navigate to URL with auth session
  python3 auth.py <site> api <URL>                  # Fetch API URL with auth cookies, print JSON
  python3 auth.py <site> validate                   # Validate session is working
  python3 auth.py <site> cleanup                    # Remove all session files
  python3 auth.py <site> screenshot                 # View the latest screenshot
  python3 auth.py <site> browser [URL]              # Open visible Chrome with auth session
  python3 auth.py sites                             # List available site profiles

Examples:
  python3 auth.py okta start
  python3 auth.py okta password
  python3 auth.py okta code 123456

Session data is stored in session/<site-name>/ alongside this script.
  session/<site>/              — persistent state (browser_state, cookies)
  session/<site>/tmp/          — temporary / intermediate files
  session/<site>/screenshots/  — timestamped screenshots
  session/<site>/logs/         — action logs

Credentials are read from 1Password. Each site profile specifies a 1Password
item name (or ID) and the field names for username/password via:
  credentials:
    op_item: "My Login Item"       # 1Password item name or ID
    op_vault: "Personal"           # (optional) vault to search in
    username_field: "username"     # 1Password field label (default: "username")
    password_field: "password"     # 1Password field label (default: "password")
"""

import asyncio
import json
import logging
import sys
import os
import shutil
import subprocess
from datetime import datetime
from urllib.parse import urlparse

import yaml
from playwright.async_api import async_playwright

# ── Paths ────────────────────────────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SITES_DIR = os.path.join(SCRIPT_DIR, "sites")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ── 1Password credential loader ─────────────────────────────────────────────

_op_cache = {}


def op_get_field(item, field, vault=None, account=None):
    """Fetch a single field from a 1Password item via the `op` CLI.

    Results are cached for the lifetime of the process so repeated lookups
    for the same item+field don't shell out multiple times.
    """
    cache_key = (item, field, vault, account)
    if cache_key in _op_cache:
        return _op_cache[cache_key]

    cmd = ["op", "item", "get", item, "--fields", f"label={field}", "--reveal"]
    if vault:
        cmd.extend(["--vault", vault])
    if account:
        cmd.extend(["--account", account])

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        value = result.stdout.strip()
        if result.returncode != 0:
            stderr = result.stderr.strip()
            print(f"[!] 1Password error fetching '{field}' from '{item}': {stderr}")
            value = ""
        _op_cache[cache_key] = value
        return value
    except FileNotFoundError:
        print("[!] 1Password CLI (`op`) not found. Install it from https://1password.com/downloads/command-line/")
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print(f"[!] Timed out fetching '{field}' from 1Password item '{item}'.")
        print(f"[*] Make sure 1Password is unlocked and approve the biometric prompt.")
        return ""


def op_get_totp(item, vault=None, account=None):
    """Fetch the current TOTP code for a 1Password item."""
    cmd = ["op", "item", "get", item, "--otp"]
    if vault:
        cmd.extend(["--vault", vault])
    if account:
        cmd.extend(["--account", account])

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        value = result.stdout.strip()
        if result.returncode != 0:
            return ""
        return value
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


# ── .env loader (for non-credential config like OKTA_ORG) ───────────────────


def load_env_file():
    """Load variables from .env file (used for non-secret config only)."""
    env_path = os.path.join(SCRIPT_DIR, ".env")
    env_vars = {}
    if not os.path.exists(env_path):
        return env_vars
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                env_vars[key.strip()] = value.strip()
    return env_vars


_env = load_env_file()


def env(key, default=""):
    """Get a value from .env, falling back to os.environ, then default."""
    return _env.get(key, os.environ.get(key, default))


# ── Site profile loader ──────────────────────────────────────────────────────


def resolve_vars(obj, variables):
    """Recursively resolve {VAR} placeholders in strings."""
    if isinstance(obj, str):
        for k, v in variables.items():
            obj = obj.replace(f"{{{k}}}", str(v))
        return obj
    elif isinstance(obj, list):
        return [resolve_vars(item, variables) for item in obj]
    elif isinstance(obj, dict):
        return {k: resolve_vars(v, variables) for k, v in obj.items()}
    return obj


def list_sites():
    """List available site profiles."""
    sites = []
    if not os.path.exists(SITES_DIR):
        return sites
    for fname in sorted(os.listdir(SITES_DIR)):
        if fname.endswith(".yaml") and not fname.startswith("_"):
            sites.append(fname.replace(".yaml", ""))
    return sites


def load_site(site_name):
    """Load and resolve a site profile."""
    path = os.path.join(SITES_DIR, f"{site_name}.yaml")
    if not os.path.exists(path):
        print(f"[!] Site profile not found: {path}")
        print(f"[*] Available sites: {', '.join(list_sites()) or '(none)'}")
        sys.exit(1)

    with open(path) as f:
        profile = yaml.safe_load(f)

    variables = dict(_env)
    okta_org = env("OKTA_ORG", "")
    if okta_org:
        variables["OKTA_ORG"] = okta_org
        domain = okta_org.replace("https://", "").replace("http://", "")
        variables["OKTA_DOMAIN"] = domain

    profile = resolve_vars(profile, variables)

    if "urls" in profile:
        for k, v in profile["urls"].items():
            variables[f"urls.{k}"] = v

    profile = resolve_vars(profile, variables)
    return profile


# ── Session paths ────────────────────────────────────────────────────────────


class SessionPaths:
    """Manage session file paths for a site."""

    def __init__(self, site_name):
        self.dir = os.path.join(SCRIPT_DIR, "session", site_name)
        self.tmp_dir = os.path.join(self.dir, "tmp")
        self.screenshots_dir = os.path.join(self.dir, "screenshots")
        self.logs_dir = os.path.join(self.dir, "logs")
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        os.makedirs(self.screenshots_dir, exist_ok=True)
        os.makedirs(self.logs_dir, exist_ok=True)
        self.state = os.path.join(self.dir, "browser_state.json")
        self.cookies = os.path.join(self.dir, "session_cookies.json")
        self.cookie_header = os.path.join(self.tmp_dir, "cookie_header.txt")
        self.screenshot = os.path.join(self.tmp_dir, "current.png")
        self.verify_url = os.path.join(self.tmp_dir, "verify_url.txt")
        self.token_data = os.path.join(self.tmp_dir, "token_data.json")
        self.access_token = os.path.join(self.tmp_dir, "access_token.txt")
        self.localstorage = os.path.join(self.tmp_dir, "localstorage.json")
        self.flow_state = os.path.join(self.tmp_dir, "flow_state.json")

    def new_screenshot_path(self, label="screenshot"):
        """Return a timestamped path in session/<site>/screenshots/."""
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return os.path.join(self.screenshots_dir, f"{ts}_{label}.png")


# ── Logging ──────────────────────────────────────────────────────────────────

_logger = None


def setup_logger(paths, site_name):
    """Configure file logging to session/logs/."""
    global _logger
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(paths.logs_dir, f"{ts}_{site_name}.log")
    _logger = logging.getLogger("auth")
    _logger.setLevel(logging.DEBUG)
    if not _logger.handlers:
        fh = logging.FileHandler(log_file)
        fh.setLevel(logging.DEBUG)
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        fh.setFormatter(fmt)
        _logger.addHandler(fh)
    return _logger


def log(msg, level="info"):
    """Log a message if the logger is initialised."""
    if _logger:
        getattr(_logger, level, _logger.info)(msg)


# ── Auth Engine ──────────────────────────────────────────────────────────────


class AuthEngine:
    """Generic authentication engine driven by site profiles.

    Credentials are fetched from 1Password instead of .env files.
    """

    def __init__(self, profile):
        self.profile = profile
        self.site_name = profile["name"]
        self.paths = SessionPaths(self.site_name)
        self.urls = profile.get("urls", {})
        self.cookie_domains = set(profile.get("cookie_domains", []))
        self.flow = profile.get("flow", [])
        self.validation = profile.get("validation", {})
        self.credentials = profile.get("credentials", {})
        self._intercepted_data = {}
        self._cred_cache = {}

    def print_config(self):
        """Print current configuration."""
        print(f"[*] Site        : {self.site_name}")
        print(f"[*] Description : {self.profile.get('description', '')}")
        print(f"[*] Login URL   : {self.urls.get('login', '?')}")
        print(f"[*] App URL     : {self.urls.get('app', '?')}")
        op_item = self.credentials.get("op_item", "(not set)")
        print(f"[*] 1P Item     : {op_item}")
        print(f"[*] Session dir : {self.paths.dir}")

    def get_credential(self, cred_type):
        """Fetch a credential from 1Password.

        cred_type is "email"/"username" or "password". The site profile maps
        these to 1Password field labels via credentials.username_field and
        credentials.password_field.
        """
        if cred_type in self._cred_cache:
            return self._cred_cache[cred_type]

        op_item = self.credentials.get("op_item", "")
        op_vault = self.credentials.get("op_vault", None)
        op_account = self.credentials.get("op_account", None)

        if not op_item:
            key = self.credentials.get(f"{cred_type}_env", cred_type.upper())
            return env(key, "")

        if cred_type in ("email", "username"):
            field = self.credentials.get("username_field", "username")
        elif cred_type == "password":
            field = self.credentials.get("password_field", "password")
        elif cred_type == "totp":
            value = op_get_totp(op_item, vault=op_vault, account=op_account)
            self._cred_cache[cred_type] = value
            return value
        else:
            field = self.credentials.get(f"{cred_type}_field", cred_type)

        value = op_get_field(op_item, field, vault=op_vault, account=op_account)
        self._cred_cache[cred_type] = value
        return value

    def build_cookie_header(self, cookies):
        """Build a Cookie header string scoped to configured domains."""
        if not self.cookie_domains:
            return "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        parts = []
        for c in cookies:
            if c.get("domain", "") in self.cookie_domains:
                parts.append(f"{c['name']}={c['value']}")
        return "; ".join(parts)

    async def save_state(self, context, page, label="state"):
        """Save browser state for resumption."""
        await context.storage_state(path=self.paths.state)
        cookies = await context.cookies()
        with open(self.paths.cookies, "w") as f:
            json.dump(cookies, f, indent=2)
        cookie_header = self.build_cookie_header(cookies)
        with open(self.paths.cookie_header, "w") as f:
            f.write(cookie_header)
        await page.screenshot(path=self.paths.screenshot)
        ts_path = self.paths.new_screenshot_path(label)
        shutil.copy2(self.paths.screenshot, ts_path)
        print(f"[+] State saved  → {self.paths.state}")
        print(f"[+] Screenshot   → {ts_path}")
        print(f"[+] Cookies      : {len(cookies)}")
        print(f"[+] Cookie hdr   → {self.paths.cookie_header} ({len(cookie_header)} chars)")
        log(f"State saved: cookies={len(cookies)}, screenshot={ts_path}, url={page.url}")

    async def create_context(self, p, resume=False, merge_sso=False):
        """Create browser context, optionally resuming from saved state."""
        browser = await p.chromium.launch(
            headless=True,
            channel="chrome",
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
        )
        kwargs = {
            "user_agent": USER_AGENT,
            "viewport": {"width": 1280, "height": 720},
        }

        state_to_load = None
        if resume and os.path.exists(self.paths.state):
            state_to_load = self.paths.state
        elif merge_sso:
            sso_provider = self.profile.get("sso", {}).get("provider", "")
            if sso_provider:
                sso_state = os.path.join(SCRIPT_DIR, "session", sso_provider, "browser_state.json")
                if os.path.exists(sso_state):
                    state_to_load = sso_state
                    print(f"[*] Loading SSO session from {sso_provider}")
                    log(f"Merging SSO state from {sso_provider}: {sso_state}")
                else:
                    print(f"[!] No SSO session found for {sso_provider}. Authenticate first:")
                    print(f"    python3 auth.py {sso_provider} push")
                    log(f"SSO state not found: {sso_state}", level="warning")

        if state_to_load:
            kwargs["storage_state"] = state_to_load

        context = await browser.new_context(**kwargs)

        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined,
                configurable: true,
            });
            delete Object.getPrototypeOf(navigator).webdriver;

            const getParameterOrig = WebGLRenderingContext.prototype.getParameter;
            WebGLRenderingContext.prototype.getParameter = function(param) {
                if (param === 0x9245) return 'Google Inc. (Apple)';
                if (param === 0x9246) return 'ANGLE (Apple, Apple M1, OpenGL 4.1)';
                return getParameterOrig.call(this, param);
            };
            if (typeof WebGL2RenderingContext !== 'undefined') {
                const getParam2Orig = WebGL2RenderingContext.prototype.getParameter;
                WebGL2RenderingContext.prototype.getParameter = function(param) {
                    if (param === 0x9245) return 'Google Inc. (Apple)';
                    if (param === 0x9246) return 'ANGLE (Apple, Apple M1, OpenGL 4.1)';
                    return getParam2Orig.call(this, param);
                };
            }

            Object.defineProperty(navigator, 'plugins', {
                get: () => {
                    const plugins = [
                        { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                        { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                        { name: 'Native Client', filename: 'internal-nacl-plugin', description: '' },
                    ];
                    plugins.length = 3;
                    return plugins;
                },
            });

            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) =>
                parameters.name === 'notifications'
                    ? Promise.resolve({ state: Notification.permission })
                    : originalQuery(parameters);

            delete window.__playwright;
            delete window.__pw_manual;

            window.chrome = {
                app: { isInstalled: false, getIsInstalled: () => false, getDetails: () => null },
                runtime: {
                    OnInstalledReason: {},
                    OnRestartRequiredReason: {},
                    PlatformArch: {},
                    PlatformNaclArch: {},
                    PlatformOs: {},
                    RequestUpdateCheckStatus: {},
                    connect: () => {},
                    sendMessage: () => {},
                },
            };
        """)

        async def _patch_cdp_ua(page):
            try:
                cdp = await context.new_cdp_session(page)
                await cdp.send("Network.setUserAgentOverride", {
                    "userAgent": USER_AGENT,
                    "platform": "MacIntel",
                })
            except Exception:
                pass

        context.on("page", lambda page: asyncio.ensure_future(_patch_cdp_ua(page)))

        return browser, context

    async def wait_for_device_challenge(self, page, timeout=15):
        """Wait for Okta Identity Engine device-challenge-poll to resolve."""
        poll_cancel_seen = asyncio.Event()

        async def _on_response(response):
            if "/idp/idx/authenticators/poll/cancel" in response.url:
                poll_cancel_seen.set()
            if "/idp/idx/introspect" in response.url or "/idp/idx/identify" in response.url:
                try:
                    body = await response.json()
                    rems = body.get("remediation", {}).get("value", [])
                    for rem in rems:
                        if rem.get("name") == "identify":
                            poll_cancel_seen.set()
                except Exception:
                    pass

        page.on("response", _on_response)
        try:
            await asyncio.wait_for(poll_cancel_seen.wait(), timeout=timeout)
            log("Device challenge resolved (poll/cancel or identify seen)")
        except asyncio.TimeoutError:
            log("Device challenge timeout — proceeding anyway")
        await asyncio.sleep(1)

    def save_flow_state(self, data):
        """Persist flow state (intercepted tokens, current step, etc.)."""
        existing = {}
        if os.path.exists(self.paths.flow_state):
            with open(self.paths.flow_state) as f:
                existing = json.load(f)
        existing.update(data)
        with open(self.paths.flow_state, "w") as f:
            json.dump(existing, f, indent=2)

    def load_flow_state(self):
        """Load persisted flow state."""
        if os.path.exists(self.paths.flow_state):
            with open(self.paths.flow_state) as f:
                return json.load(f)
        return {}

    # ── Page Detection ───────────────────────────────────────────────────

    async def detect_step(self, page):
        """Detect which flow step the current page corresponds to."""
        url = page.url.lower()
        body_text = ""
        try:
            body_text = (await page.inner_text("body")).lower()
        except Exception:
            pass

        candidates = []
        for step in self.flow:
            detect = step.get("detect", {})
            score = 0

            url_patterns = detect.get("url_contains", [])
            if url_patterns:
                if any(p.lower() in url for p in url_patterns):
                    score += 1
                else:
                    continue

            sel_patterns = detect.get("selectors", [])
            if sel_patterns:
                found_sel = False
                for sel in sel_patterns:
                    try:
                        el = await page.query_selector(sel)
                        if el:
                            found_sel = True
                            break
                    except Exception:
                        pass
                if found_sel:
                    score += 1
                else:
                    continue

            text_patterns = detect.get("page_text_contains", [])
            if text_patterns:
                if any(t.lower() in body_text for t in text_patterns):
                    score += 2
                else:
                    score -= 1

            if score > 0:
                candidates.append((score, step))

        if not candidates:
            return None

        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    # ── Step Executors ───────────────────────────────────────────────────

    async def enter_code(self, page, code, step):
        """Enter a code using digit boxes or a single input field."""
        code_sel = step.get("code_inputs", 'input[maxlength="1"]')
        inputs = await page.query_selector_all(code_sel)
        if inputs and len(inputs) >= len(code):
            print(f"[*] Found {len(inputs)} code boxes, entering {len(code)} digits...")
            for i, char in enumerate(code):
                await inputs[i].fill(char)
            await asyncio.sleep(0.5)
            return True

        input_sel = step.get("input_selector", "")
        if input_sel:
            for sel in input_sel.split(","):
                sel = sel.strip()
                try:
                    el = await page.query_selector(sel)
                    if el:
                        await el.fill(code)
                        print(f"[*] Entered code in {sel}")
                        return True
                except Exception:
                    pass

        print("[*] Typing code via keyboard...")
        first = await page.query_selector(code_sel)
        if first:
            await first.click()
        await page.keyboard.type(code, delay=80)
        return True

    async def click_submit(self, page, step):
        """Click the submit/verify button for a step."""
        for sel_key in ["submit_selector", "submit_fallback"]:
            sel = step.get(sel_key, "")
            if not sel:
                continue
            for s in sel.split(","):
                s = s.strip()
                try:
                    btn = await page.query_selector(s)
                    if btn and await btn.is_visible():
                        print(f"[*] Clicking {s}")
                        await btn.click()
                        return True
                except Exception:
                    pass

        print("[*] No button found, pressing Enter")
        await page.keyboard.press("Enter")
        return True

    async def setup_interceptors(self, page, step):
        """Set up response interceptors defined in the step."""
        intercepts = step.get("intercept_responses", [])
        if not intercepts:
            return

        async def on_response(response):
            for intercept in intercepts:
                pattern = intercept.get("pattern", "")
                if pattern and pattern in response.url:
                    try:
                        body = await response.text()
                        data = json.loads(body)
                        extract_key = intercept.get("extract", "")
                        extracted = data.get(extract_key, data) if extract_key else data
                        save_key = intercept.get("save_as", "intercepted")
                        self._intercepted_data[save_key] = extracted
                        self.save_flow_state({save_key: extracted})
                        print(f"[*] Intercepted {pattern}: saved as '{save_key}'")
                    except Exception:
                        pass

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

    # ── Commands ─────────────────────────────────────────────────────────

    async def cmd_start(self):
        """Begin the login flow: navigate to login URL and execute the first step."""
        self.print_config()
        print()
        log(f"CMD start: site={self.site_name}")

        login_url = self.urls.get("login", "")
        if not login_url:
            print("[!] No login URL configured in site profile.")
            log("No login URL configured", level="error")
            return

        if os.path.exists(self.paths.flow_state):
            os.remove(self.paths.flow_state)
            print("[*] Cleared previous flow state.")

        has_sso = bool(self.profile.get("sso", {}).get("provider", ""))

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=False, merge_sso=has_sso)
            page = await context.new_page()

            print(f"[*] Navigating to {login_url}")
            log(f"Navigating to {login_url}")
            await page.goto(login_url, wait_until="domcontentloaded", timeout=30000)

            if "okta" in login_url.lower():
                print("[*] Waiting for Okta device challenge to resolve...")
                await self.wait_for_device_challenge(page)

            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            print(f"[*] Title: {await page.title()}")
            print(f"[*] URL  : {page.url}")
            log(f"Loaded: title={await page.title()}, url={page.url}")

            step = await self.detect_step(page)
            for _attempt in range(5):
                if not step:
                    break
                print(f"[*] Detected step: {step['id']} — {step.get('description', '')}")
                log(f"Detected step: {step['id']} — {step.get('description', '')}")
                await self.setup_interceptors(page, step)

                pre_click_sel = step.get("pre_click", "")
                if pre_click_sel:
                    clicked_pre = False
                    for sel in pre_click_sel.split(","):
                        sel = sel.strip()
                        try:
                            el = await page.query_selector(sel)
                            if el and await el.is_visible():
                                print(f"[*] Pre-click: {sel}")
                                log(f"Pre-click: {sel}")
                                await el.click()
                                await asyncio.sleep(2)
                                clicked_pre = True
                                break
                        except Exception:
                            pass
                    if clicked_pre:
                        step = await self.detect_step(page)
                        continue
                break

            success_patterns = self.validation.get("success_url_contains", [])
            success_excludes = self.validation.get("success_url_excludes", [])
            url_lower = page.url.lower()
            is_success = (
                success_patterns
                and any(pat.lower() in url_lower for pat in success_patterns)
                and not any(pat.lower() in url_lower for pat in success_excludes)
            )
            if is_success:
                print(f"[+] SSO auto-redirected to app: {page.url}")
                log(f"SSO auto-redirect success: {page.url}")
                step = None

            elif step and step["type"] in ("email", "email_password"):
                email_val = self.get_credential("email")
                if not email_val:
                    print("[!] No username/email found in 1Password. Check op_item and username_field in site profile.")
                    log("No email configured", level="error")
                    await self.save_state(context, page, label="start_no_email")
                    await browser.close()
                    return

                input_sel = step.get("input_selector", 'input[type="email"]')
                for sel in input_sel.split(","):
                    sel = sel.strip()
                    try:
                        el = await page.query_selector(sel)
                        if el:
                            await el.fill(email_val)
                            print(f"[*] Entered email: {email_val}")
                            break
                    except Exception:
                        pass

                if step["type"] == "email_password":
                    pw_val = self.get_credential("password")
                    if pw_val:
                        pw_sel = step.get("password_selector", 'input[type="password"]')
                        for sel in pw_sel.split(","):
                            sel = sel.strip()
                            try:
                                el = await page.query_selector(sel)
                                if el:
                                    await el.fill(pw_val)
                                    print(f"[*] Entered password")
                                    log("Entered password in combined form")
                                    break
                            except Exception:
                                pass
                    else:
                        print("[!] No password found in 1Password.")
                        log("No password configured for email_password step", level="error")

                await self.click_submit(page, step)
                await asyncio.sleep(3)
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass

            elif step and step["type"] == "input":
                value_env = step.get("value_env", "")
                value = env(value_env) if value_env else ""
                input_sel = step.get("selector", 'input[type="text"]')
                if value:
                    for sel in input_sel.split(","):
                        sel = sel.strip()
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                await el.fill(value)
                                print(f"[*] Entered value in {sel}")
                                log(f"Input step: filled {sel}")
                                break
                        except Exception:
                            pass
                    await self.click_submit(page, step)
                    await asyncio.sleep(5)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=20000)
                    except Exception:
                        pass
                    for _wait in range(10):
                        await asyncio.sleep(2)
                        if success_patterns and any(pat.lower() in page.url.lower() for pat in success_patterns):
                            print(f"[+] SSO redirect completed: {page.url}")
                            break
                else:
                    print(f"[!] No value for input step (env: {value_env})")

            elif step and step["type"] == "sso_redirect":
                print(f"[*] Waiting for SSO redirect chain...")
                for _wait in range(15):
                    await asyncio.sleep(2)
                    if success_patterns and any(pat.lower() in page.url.lower() for pat in success_patterns):
                        print(f"[+] SSO redirect completed: {page.url}")
                        break
                else:
                    print(f"[*] SSO redirect did not reach app. Current: {page.url}")

            elif step:
                print(f"[*] First step is '{step['type']}', not email. Saving state.")
            else:
                print("[*] Could not detect login step. Saving state for manual inspection.")
                log("Could not detect login step")

            print(f"[*] After submit URL: {page.url}")
            log(f"After submit URL: {page.url}")

            with open(self.paths.verify_url, "w") as f:
                f.write(page.url)

            await self.save_state(context, page, label="start")

            next_step = await self.detect_step(page)

            # Auto-drive through click and password steps in the same session
            for _auto in range(10):
                if not next_step:
                    break

                if next_step["type"] == "click":
                    print(f"\n[*] Auto-click step: {next_step['id']} — {next_step.get('description', '')}")
                    log(f"Auto-click step: {next_step['id']}")
                    clicked = False
                    prev_url = page.url

                    # Prefer click_text (uses Playwright's get_by_text for reliability)
                    click_text = next_step.get("click_text", "")
                    if click_text:
                        try:
                            locator = page.get_by_text(click_text, exact=False)
                            if await locator.count() > 0:
                                await locator.first.click()
                                print(f"[*] Clicked text: '{click_text}'")
                                clicked = True
                        except Exception:
                            pass

                    # Fall back to CSS selector
                    if not clicked:
                        click_sel = next_step.get("click_selector", "")
                        for sel in click_sel.split(","):
                            sel = sel.strip()
                            if not sel:
                                continue
                            try:
                                el = await page.query_selector(sel)
                                if el and await el.is_visible():
                                    await el.click()
                                    print(f"[*] Clicked {sel}")
                                    clicked = True
                                    break
                            except Exception:
                                pass

                    if not clicked:
                        print(f"[!] Could not find element to click for step {next_step['id']}")
                        break

                    # Wait for navigation or page change
                    try:
                        await page.wait_for_url(lambda url: url != prev_url, timeout=10000)
                    except Exception:
                        await asyncio.sleep(3)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                    print(f"[*] URL: {page.url}")
                    await self.save_state(context, page, label=next_step["id"])
                    next_step = await self.detect_step(page)
                    continue

                elif next_step["type"] == "password":
                    print(f"\n[*] Password step detected — filling automatically...")
                    log(f"Auto-filling password step: {next_step['id']}")
                    pw_val = self.get_credential("password")
                    if pw_val:
                        pw_sel = next_step.get("input_selector", 'input[type="password"]')
                        for sel in pw_sel.split(","):
                            sel = sel.strip()
                            try:
                                el = await page.query_selector(sel)
                                if el:
                                    await el.fill(pw_val)
                                    print(f"[*] Entered password")
                                    break
                            except Exception:
                                pass
                        await self.click_submit(page, next_step)
                        await asyncio.sleep(5)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=20000)
                        except Exception:
                            pass
                        print(f"[*] After password URL: {page.url}")
                        log(f"After password URL: {page.url}")
                        await self.save_state(context, page, label="password")
                        next_step = await self.detect_step(page)
                        continue
                    else:
                        print("[!] No password found in 1Password.")
                        break

                elif next_step["type"] == "wait":
                    wait_timeout = next_step.get("wait_timeout", 60)
                    print(f"\n[*] Waiting for approval: {next_step.get('description', '')} ({wait_timeout}s)...")
                    hint = next_step.get("next_hint", "")
                    if hint:
                        print(f"[*] {hint}")
                    log(f"Wait step: {next_step['id']}, timeout={wait_timeout}")
                    approved = False
                    for i in range(wait_timeout // 2):
                        await asyncio.sleep(2)
                        url_lower = page.url.lower()
                        success_excludes = self.validation.get("success_url_excludes", [])
                        if (
                            success_patterns
                            and any(pat.lower() in url_lower for pat in success_patterns)
                            and not any(pat.lower() in url_lower for pat in success_excludes)
                        ):
                            approved = True
                            break
                        # Also detect leaving the challenge domain
                        if "/challenge" not in url_lower and "/signin" not in url_lower:
                            approved = True
                            break
                        if i > 0 and i % 5 == 0:
                            print(f"[*] Still waiting... ({i * 2}s)")
                    if approved:
                        print(f"[+] Approved! URL: {page.url}")
                        log(f"Wait step approved: {page.url}")
                        await asyncio.sleep(3)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=15000)
                        except Exception:
                            pass
                        await self.save_state(context, page, label="approved")
                        next_step = await self.detect_step(page)
                        continue
                    else:
                        print(f"[!] Timeout ({wait_timeout}s). Not approved.")
                        log(f"Wait step timeout: {wait_timeout}s", level="warning")
                        break

                else:
                    break

            if next_step:
                print(f"\n[*] Next step detected: {next_step['id']} — {next_step.get('description', '')}")
                log(f"Next step detected: {next_step['id']} — {next_step.get('description', '')}")
                hint = next_step.get("next_hint", "")
                if next_step["type"] == "code":
                    print(f"[*] {hint or 'Enter the verification code.'}")
                    print(f"[*] Next: python3 auth.py {self.site_name} code <CODE>")
                elif next_step["type"] == "password":
                    print(f"[*] {hint or 'Enter your password.'}")
                    print(f"[*] Next: python3 auth.py {self.site_name} password")
                elif next_step["type"] == "select":
                    print(f"[*] {hint or 'Select an MFA method.'}")
                    options = next_step.get("options", {})
                    if options:
                        print(f"[*] Options: {', '.join(options.keys())}")
                    print(f"[*] Next: python3 auth.py {self.site_name} push")
                    print(f"[*]   or: python3 auth.py {self.site_name} code <CODE>")
                elif next_step["type"] == "wait":
                    print(f"[*] {hint or 'Waiting for external action.'}")
                else:
                    print(f"[*] Next: python3 auth.py {self.site_name} code <VALUE>")
            else:
                step_hint = step.get("next_hint", "") if step else ""
                if step_hint:
                    print(f"\n[*] {step_hint}")
                # Check if we're already logged in
                url_lower = page.url.lower()
                success_excludes = self.validation.get("success_url_excludes", [])
                if (
                    success_patterns
                    and any(pat.lower() in url_lower for pat in success_patterns)
                    and not any(pat.lower() in url_lower for pat in success_excludes)
                ):
                    print(f"\n[+] Authentication successful! Reached: {page.url}")
                else:
                    print(f"[*] Next: python3 auth.py {self.site_name} code <CODE>")

            await browser.close()

    async def cmd_code(self, code):
        """Submit a verification code (email, TOTP, SMS — auto-detected)."""
        self.print_config()
        print()
        log(f"CMD code: site={self.site_name}, code_length={len(code)}")

        flow_state = self.load_flow_state()
        api_step = None
        for fs in self.flow:
            api_cfg = fs.get("api_verify")
            if api_cfg:
                token_key = None
                for intercept in self.flow:
                    for ir in intercept.get("intercept_responses", []):
                        token_key = ir.get("save_as")
                if token_key and token_key in flow_state:
                    api_step = fs
                    break

        if api_step and api_step.get("api_verify"):
            await self._submit_code_via_api(code, api_step, flow_state)
            return

        verify_url = None
        if os.path.exists(self.paths.verify_url):
            with open(self.paths.verify_url) as f:
                verify_url = f.read().strip()

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            target = verify_url or self.urls.get("login", "")
            print(f"[*] Navigating to: {target}")
            log(f"Navigating to: {target}")
            await page.goto(target, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(3)
            print(f"[*] URL: {page.url}")
            log(f"Loaded URL: {page.url}")

            step = await self.detect_step(page)
            if step:
                print(f"[*] Detected step: {step['id']} — {step.get('description', '')}")
                log(f"Detected step: {step['id']}")
                await self.setup_interceptors(page, step)
            else:
                print("[*] Could not detect step — attempting generic code entry.")
                log("Could not detect step, using generic code entry")
                step = {
                    "type": "code",
                    "code_inputs": 'input[maxlength="1"]',
                    "submit_selector": 'button:has-text("Verify"), button[type="submit"]',
                }

            await self.enter_code(page, code, step)
            await asyncio.sleep(1)
            await self.click_submit(page, step)

            await asyncio.sleep(5)
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass

            print(f"[*] After code submit URL: {page.url}")
            log(f"After code submit URL: {page.url}")

            with open(self.paths.verify_url, "w") as f:
                f.write(page.url)

            body = ""
            try:
                body = await page.inner_text("body")
            except Exception:
                pass
            print(f"[*] Page text (first 500):\n{body[:500]}")

            await self.save_state(context, page, label="code")

            next_step = await self.detect_step(page)
            final_url = page.url.lower()

            success_patterns = self.validation.get("success_url_contains", [])
            if success_patterns and any(p.lower() in final_url for p in success_patterns):
                print(f"\n[+] Authentication successful! Reached: {page.url}")
                log(f"Authentication successful: {page.url}")
            elif next_step:
                print(f"\n[*] Next step detected: {next_step['id']} — {next_step.get('description', '')}")
                if next_step["type"] == "code":
                    print(f"[*] {next_step.get('next_hint', 'Enter the next verification code.')}")
                    print(f"[*] Next: python3 auth.py {self.site_name} code <CODE>")
                elif next_step["type"] == "password":
                    print(f"[*] Next: python3 auth.py {self.site_name} password")
                elif next_step["type"] == "select":
                    options = next_step.get("options", {})
                    if options:
                        print(f"[*] Options: {', '.join(options.keys())}")
                    print(f"[*] Next: python3 auth.py {self.site_name} push")
                elif next_step["type"] == "wait":
                    print(f"[*] {next_step.get('next_hint', 'Waiting for external action.')}")
            else:
                failure_patterns = self.validation.get("failure_url_contains", [])
                exclude_patterns = self.validation.get("failure_url_excludes", [])
                is_failure = (
                    failure_patterns
                    and any(p.lower() in final_url for p in failure_patterns)
                    and not any(p.lower() in final_url for p in exclude_patterns)
                )
                if is_failure:
                    print(f"\n[!] May have been redirected to login. Check screenshot.")
                else:
                    print(f"\n[+] Authentication may be complete. Check with: python3 auth.py {self.site_name} validate")

            await browser.close()

    async def _submit_code_via_api(self, code, step, flow_state):
        """Submit a verification code via direct API call."""
        api_cfg = step["api_verify"]
        api_url = self.urls.get("api", "")
        endpoint = api_cfg.get("endpoint", "")
        full_url = f"{api_url}{endpoint}"

        payload_template = api_cfg.get("payload_template", {})
        payload_str = json.dumps(payload_template)

        payload_str = payload_str.replace("{code}", code)
        for key, val in flow_state.items():
            if isinstance(val, dict):
                for field, fval in val.items():
                    payload_str = payload_str.replace(f"{{{key}.{field}}}", str(fval))

        payload = json.loads(payload_str)

        if not os.path.exists(self.paths.cookies):
            print("[!] No cookies saved. Run the email_code step first.")
            return

        with open(self.paths.cookies) as f:
            cookies = json.load(f)
        cookie_str = "; ".join(f'{c["name"]}={c["value"]}' for c in cookies)

        print(f"[*] Submitting code via API: {full_url}")
        log(f"Submitting code via API: {full_url}")
        token_data = flow_state.get("sms_token", {})
        if token_data.get("tokenId"):
            print(f"[*] Token ID: {token_data['tokenId']}")

        result = subprocess.run(
            ["curl", "-s", "-w", "\n%{http_code}", "-X", "POST",
             full_url,
             "-H", f"Cookie: {cookie_str}",
             "-H", "Content-Type: application/vnd.api+json",
             "-H", "Accept: application/json",
             "-d", json.dumps(payload)],
            capture_output=True, text=True, timeout=15
        )
        lines = result.stdout.rsplit("\n", 1)
        resp_body = lines[0] if len(lines) > 1 else result.stdout
        status = lines[1].strip() if len(lines) > 1 else "?"
        print(f"[*] API response: HTTP {status}")
        print(f"[*] Body: {resp_body[:500]}")

        if status.startswith("4") or status.startswith("5"):
            print(f"[!] Verification failed (HTTP {status})")
            log(f"API verification failed: HTTP {status}", level="error")
            try:
                err = json.loads(resp_body)
                detail = err.get("errors", [{}])[0].get("detail", "")
                meta = err.get("errors", [{}])[0].get("meta", {})
                if detail:
                    print(f"[!] Detail: {detail}")
                if meta:
                    print(f"[!] Meta: {json.dumps(meta)}")
            except Exception:
                pass
            return

        try:
            resp_data = json.loads(resp_body)
            access_token = resp_data.get("accessToken", "")
            if access_token:
                print("[+] Authentication successful!")
                log("API authentication successful, access token received")
                with open(self.paths.access_token, "w") as f:
                    f.write(access_token)
                print(f"[+] Access token saved → {self.paths.access_token}")
            print(f"[+] Response: {json.dumps(resp_data, indent=2)[:800]}")
        except Exception:
            pass

        flow_state.pop("sms_token", None)
        with open(self.paths.flow_state, "w") as f:
            json.dump(flow_state, f, indent=2)

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()
            app_url = self.urls.get("app", "")
            print(f"[*] Navigating to {app_url} to verify session...")
            await page.goto(app_url, wait_until="networkidle", timeout=30000)
            print(f"[*] URL: {page.url}")
            await self.save_state(context, page, label="api_verify")

            final_url = page.url.lower()
            success_patterns = self.validation.get("success_url_contains", [])
            if success_patterns and any(pat.lower() in final_url for pat in success_patterns):
                print(f"\n[+] Session valid! Reached: {page.url}")
                log(f"API verify session valid: {page.url}")
            else:
                body = ""
                try:
                    body = await page.inner_text("body")
                except Exception:
                    pass
                print(f"[*] Page text (first 500):\n{body[:500]}")

            await browser.close()

    async def cmd_password(self, password=None):
        """Submit a password (always read from 1Password, never from CLI args)."""
        self.print_config()
        print()
        log(f"CMD password: site={self.site_name}")

        password = self.get_credential("password")
        if not password:
            print("[!] No password found in 1Password. Check op_item and password_field in site profile.")
            log("No password found in 1Password", level="error")
            return

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            target = self.urls.get("login", self.urls.get("app", ""))
            print(f"[*] Navigating to: {target}")
            await page.goto(target, wait_until="domcontentloaded", timeout=30000)

            if "okta" in target.lower():
                print("[*] Waiting for Okta device challenge to resolve...")
                await self.wait_for_device_challenge(page)

            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            print(f"[*] URL: {page.url}")

            pw_field = await page.query_selector('input[type="password"]')
            if not pw_field:
                detected = await self.detect_step(page)
                if detected and detected.get("type") == "email":
                    print(f"[*] Landed on username page — re-entering email to advance...")
                    email_val = self.get_credential("email")
                    input_sel = detected.get("input_selector", 'input[type="email"]')
                    for sel in input_sel.split(","):
                        sel = sel.strip()
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                await el.fill(email_val)
                                print(f"[*] Entered email: {email_val}")
                                break
                        except Exception:
                            pass
                    await self.click_submit(page, detected)
                    await asyncio.sleep(3)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                    # Wait for password field to appear after email submission
                    try:
                        await page.wait_for_selector('input[type="password"]', timeout=10000)
                        print(f"[*] Password field appeared")
                    except Exception:
                        pass
                    print(f"[*] After email submit URL: {page.url}")

            password_selectors = [
                'input[type="password"]',
                'input[name="credentials.passcode"]',
            ]
            for flow_step in self.flow:
                if flow_step.get("type") == "password":
                    step_sel = flow_step.get("input_selector", "")
                    for s in step_sel.split(","):
                        s = s.strip()
                        if s and s not in password_selectors:
                            password_selectors.append(s)

            filled = False
            for sel in password_selectors:
                try:
                    el = await page.query_selector(sel)
                    if el:
                        await el.fill(password)
                        print(f"[*] Entered password in {sel}")
                        filled = True
                        break
                except Exception:
                    pass

            if not filled:
                print("[!] Could not find password field on the current page.")
                log("Could not find password field", level="error")
                await self.save_state(context, page, label="password_no_field")
                await browser.close()
                return

            step = None
            for flow_step in self.flow:
                if flow_step.get("type") == "password":
                    step = flow_step
                    break
            submit_sel = step.get("submit_selector", 'button[type="submit"]') if step else 'input[type="submit"], button[type="submit"]'
            for sel in submit_sel.split(","):
                sel = sel.strip()
                try:
                    btn = await page.query_selector(sel)
                    if btn:
                        await btn.click()
                        print(f"[*] Clicked submit")
                        break
                except Exception:
                    pass

            await asyncio.sleep(5)
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass

            print(f"[*] After password URL: {page.url}")
            log(f"After password URL: {page.url}")

            with open(self.paths.verify_url, "w") as f:
                f.write(page.url)

            await self.save_state(context, page, label="password")

            next_step = await self.detect_step(page)
            if next_step:
                print(f"\n[*] Next step: {next_step['id']} — {next_step.get('description', '')}")
                if next_step["type"] == "code":
                    print(f"[*] Next: python3 auth.py {self.site_name} code <CODE>")
                elif next_step["type"] == "select":
                    options = next_step.get("options", {})
                    if options:
                        print(f"[*] Options: {', '.join(options.keys())}")
                    print(f"[*] Next: python3 auth.py {self.site_name} push")
                    print(f"[*]   or: python3 auth.py {self.site_name} code <CODE>")
                elif next_step["type"] == "wait":
                    print(f"[*] {next_step.get('next_hint', 'Waiting for external action.')}")
            else:
                print(f"[*] Check status: python3 auth.py {self.site_name} validate")

            await browser.close()

    async def cmd_push(self):
        """Select push notification MFA and wait for approval."""
        self.print_config()
        print()
        log(f"CMD push: site={self.site_name}")

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=False)
            page = await context.new_page()

            login_url = self.urls.get("login", "")
            print(f"[*] Navigating to: {login_url}")
            await page.goto(login_url, wait_until="domcontentloaded", timeout=30000)

            if "okta" in login_url.lower():
                print("[*] Waiting for Okta device challenge to resolve...")
                await self.wait_for_device_challenge(page)
            else:
                await asyncio.sleep(3)

            email_val = self.get_credential("email")
            for _attempt in range(5):
                step = await self.detect_step(page)
                if not step:
                    break

                if step["type"] in ("email", "input"):
                    input_sel = step.get("input_selector", step.get("selector", 'input[type="text"]'))
                    value = email_val
                    if step["type"] == "input":
                        value_env = step.get("value_env", "")
                        value = env(value_env) if value_env else email_val
                    for sel in input_sel.split(","):
                        sel = sel.strip()
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                await el.fill(value)
                                print(f"[*] Entered email: {value}")
                                break
                        except Exception:
                            pass
                    await self.click_submit(page, step)
                    await asyncio.sleep(3)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                    continue

                elif step["type"] == "password":
                    break

                elif step["type"] in ("select", "wait"):
                    break

                else:
                    break

            pw_field = await page.query_selector('input[type="password"]')
            if pw_field:
                password_val = self.get_credential("password")
                if password_val:
                    await pw_field.fill(password_val)
                    print("[*] Entered password")
                    step = await self.detect_step(page)
                    submit = step.get("submit_selector", 'input[type="submit"], button[type="submit"]') if step else 'input[type="submit"], button[type="submit"]'
                    await self.click_submit(page, {"submit_selector": submit})
                    await asyncio.sleep(5)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass

            print(f"[*] URL: {page.url}")

            push_clicked = False
            for flow_step in self.flow:
                if flow_step.get("type") == "select":
                    options = flow_step.get("options", {})
                    push_sel = options.get("push", "")
                    if push_sel:
                        try:
                            el = await page.query_selector(push_sel)
                            if el:
                                await el.click()
                                push_clicked = True
                                print("[*] Clicked push notification option")
                                break
                        except Exception:
                            pass

            if not push_clicked:
                try:
                    alt_link = await page.query_selector('a:has-text("Verify with something else"), a:has-text("verify with something else")')
                    if alt_link:
                        await alt_link.click()
                        print("[*] Clicked 'Verify with something else' to reach MFA selection")
                        await asyncio.sleep(3)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=10000)
                        except Exception:
                            pass
                        for flow_step in self.flow:
                            if flow_step.get("type") == "select":
                                options = flow_step.get("options", {})
                                push_sel = options.get("push", "")
                                if push_sel:
                                    try:
                                        el = await page.query_selector(push_sel)
                                        if el:
                                            await el.click()
                                            push_clicked = True
                                            print("[*] Clicked push notification option")
                                            break
                                    except Exception:
                                        pass
                        if not push_clicked:
                            try:
                                el = await page.query_selector('[data-se="okta_verify-push"] a, [data-se="okta_verify-push"]')
                                if el:
                                    await el.click()
                                    push_clicked = True
                                    print("[*] Clicked push option via data-se selector")
                            except Exception:
                                pass
                except Exception:
                    pass

            if not push_clicked:
                try:
                    links = await page.query_selector_all("a")
                    select_links = []
                    for link in links:
                        text = await link.inner_text()
                        if "select" in text.lower().strip():
                            select_links.append(link)
                    if len(select_links) >= 2:
                        await select_links[1].click()
                        push_clicked = True
                        print("[*] Clicked 2nd Select link (push)")
                except Exception:
                    pass

            if not push_clicked:
                print("[!] Could not find push notification option.")
                log("Could not find push notification option", level="error")
                await self.save_state(context, page, label="push_not_found")
                await browser.close()
                return

            await asyncio.sleep(3)
            await page.screenshot(path=self.paths.screenshot)
            ts_path = self.paths.new_screenshot_path("push_waiting")
            shutil.copy2(self.paths.screenshot, ts_path)
            log(f"Push MFA selected, waiting screenshot: {ts_path}")

            wait_timeout = 60
            for flow_step in self.flow:
                if flow_step.get("type") == "wait" and "push" in flow_step.get("id", ""):
                    wait_timeout = flow_step.get("wait_timeout", 60)
                    break

            print(f"[*] Push notification sent. Waiting for approval ({wait_timeout}s)...")
            print("[*] Check your Okta Verify app and approve the request.")
            approved = False
            for i in range(wait_timeout // 2):
                await asyncio.sleep(2)
                _parsed = urlparse(page.url)
                host_path = (_parsed.netloc + _parsed.path).lower()
                success_patterns = self.validation.get("success_url_contains", [])
                if success_patterns and any(pat.lower() in host_path for pat in success_patterns):
                    approved = True
                    break
                on_okta = "okta.com" in host_path
                if not on_okta:
                    approved = True
                    break
                if i > 0 and i % 5 == 0:
                    print(f"[*] Still waiting... ({i * 2}s)")

            if approved:
                print(f"[+] Push approved! URL: {page.url}")
                log(f"Push approved: {page.url}")

                success_patterns = self.validation.get("success_url_contains", [])
                parsed = urlparse(page.url)
                host_path_check = (parsed.netloc + parsed.path).lower()
                at_app = success_patterns and any(pat.lower() in host_path_check for pat in success_patterns)
                if not at_app:
                    print(f"[*] Waiting for redirect chain to complete...")
                    for _redir in range(15):
                        await asyncio.sleep(2)
                        p2 = urlparse(page.url)
                        hp2 = (p2.netloc + p2.path).lower()
                        if success_patterns and any(pat.lower() in hp2 for pat in success_patterns):
                            at_app = True
                            print(f"[+] Redirect chain completed: {page.url}")
                            log(f"Post-push redirect completed: {page.url}")
                            break
                        if _redir > 0 and _redir % 3 == 0:
                            print(f"[*] Current URL: {page.url}")
                    if not at_app:
                        dashboard_url = self.urls.get("dashboard", self.urls.get("app", ""))
                        if dashboard_url:
                            try:
                                print(f"[*] Navigating to dashboard: {dashboard_url}")
                                await page.goto(dashboard_url, wait_until="domcontentloaded", timeout=30000)
                                await asyncio.sleep(5)
                                try:
                                    await page.wait_for_load_state("networkidle", timeout=10000)
                                except Exception:
                                    pass
                                print(f"[+] Navigated to: {page.url}")
                                log(f"Post-push navigate to dashboard: {page.url}")
                            except Exception as e:
                                print(f"[*] Post-push navigation: {e}")
                                log(f"Post-push navigation error: {e}", level="warning")
            else:
                print(f"[!] Timeout ({wait_timeout}s). Push was not approved.")
                log(f"Push timeout after {wait_timeout}s", level="warning")

            with open(self.paths.verify_url, "w") as f:
                f.write(page.url)
            await self.save_state(context, page, label="push")
            await browser.close()

    async def cmd_status(self):
        """Check current session state."""
        self.print_config()
        print()
        log(f"CMD status: site={self.site_name}")

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            app_url = self.urls.get("app", "")
            await page.goto(app_url, wait_until="networkidle", timeout=30000)
            print(f"[*] URL: {page.url}")
            log(f"Status check URL: {page.url}")
            await page.screenshot(path=self.paths.screenshot)
            ts_path = self.paths.new_screenshot_path("status")
            shutil.copy2(self.paths.screenshot, ts_path)
            print(f"[*] Screenshot: {ts_path}")

            cookies = await context.cookies()
            print(f"[*] Cookies: {len(cookies)}")
            auth_keywords = ["token", "session", "auth", "sso", "jwt", "csrf", "access"]
            for c in cookies:
                if any(k in c["name"].lower() for k in auth_keywords):
                    v = c["value"]
                    print(f"    {c['name']}: {v[:60]}{'...' if len(v) > 60 else ''} ({c['domain']})")

            try:
                storage = await page.evaluate("""() => {
                    const items = {};
                    for (let i = 0; i < localStorage.length; i++) {
                        const key = localStorage.key(i);
                        items[key] = localStorage.getItem(key);
                    }
                    return items;
                }""")
                print(f"[*] localStorage: {len(storage)} keys")
                for k, v in storage.items():
                    print(f"    {k}: {str(v)[:80]}{'...' if len(str(v)) > 80 else ''}")
                with open(self.paths.localstorage, "w") as f:
                    json.dump(storage, f, indent=2)
            except Exception as e:
                print(f"[!] localStorage error: {e}")

            body = ""
            try:
                body = await page.inner_text("body")
            except Exception:
                pass
            print(f"\n[*] Page text (first 500):\n{body[:500]}")

            step = await self.detect_step(page)
            if step:
                print(f"\n[*] Page appears to be on step: {step['id']} — {step.get('description', '')}")

            await self.save_state(context, page, label="status")
            await browser.close()

    async def cmd_explore(self, url):
        """Navigate to a URL with the authenticated session."""
        self.print_config()
        print()
        log(f"CMD explore: site={self.site_name}, url={url}")

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            print(f"[*] Navigating to {url}")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(5)
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            print(f"[*] Final URL: {page.url}")
            log(f"Explore final URL: {page.url}")
            await page.screenshot(path=self.paths.screenshot)
            ts_path = self.paths.new_screenshot_path("explore")
            shutil.copy2(self.paths.screenshot, ts_path)
            print(f"[*] Screenshot: {ts_path}")

            body = ""
            try:
                body = await page.inner_text("body")
            except Exception:
                pass
            page_text_path = os.path.join(self.paths.tmp_dir, "page_text.txt")
            with open(page_text_path, "w") as f:
                f.write(body)
            print(f"[+] Full page text → {page_text_path} ({len(body)} bytes)")
            print(f"[*] Page text (first 1000):\n{body[:1000]}")

            await self.save_state(context, page, label="explore")
            await browser.close()

    async def cmd_explore_scroll(self, url, max_scrolls=50, scroll_pause=2):
        """Navigate to a URL with auth session and scroll to load all lazy content."""
        self.print_config()
        print()
        log(f"CMD explore_scroll: site={self.site_name}, url={url}")

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            print(f"[*] Navigating to {url}")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(5)
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            print(f"[*] Final URL: {page.url}")
            log(f"Explore-scroll final URL: {page.url}")

            prev_height = 0
            for i in range(max_scrolls):
                cur_height = await page.evaluate("document.body.scrollHeight")
                if cur_height == prev_height:
                    print(f"[*] Scroll complete after {i+1} iterations (height={cur_height})")
                    break
                prev_height = cur_height
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(scroll_pause)
                if (i + 1) % 10 == 0:
                    print(f"[*] Scrolled {i+1} times, height={cur_height}")
            else:
                print(f"[*] Reached max scrolls ({max_scrolls})")

            await asyncio.sleep(2)

            await page.screenshot(path=self.paths.screenshot, full_page=True)
            ts_path = self.paths.new_screenshot_path("explore_scroll")
            shutil.copy2(self.paths.screenshot, ts_path)
            print(f"[*] Screenshot: {ts_path}")

            body = ""
            try:
                body = await page.inner_text("body")
            except Exception:
                pass
            page_text_path = os.path.join(self.paths.tmp_dir, "page_text.txt")
            with open(page_text_path, "w") as f:
                f.write(body)
            print(f"[+] Full page text → {page_text_path} ({len(body)} bytes)")
            print(f"[*] Page text (first 1000):\n{body[:1000]}")

            await self.save_state(context, page, label="explore_scroll")
            await browser.close()

    async def cmd_api(self, url):
        """Fetch an API URL using saved session cookies."""
        self.print_config()
        print()
        log(f"CMD api: site={self.site_name}, url={url}")

        if not os.path.exists(self.paths.cookies):
            print("[!] No cookies saved. Run 'start' and authenticate first.")
            return

        with open(self.paths.cookies) as f:
            cookies = json.load(f)

        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)

        result = subprocess.run(
            ["curl", "-s", "-H", f"Cookie: {cookie_str}",
             "-H", "Accept: application/json", url],
            capture_output=True, text=True, timeout=15
        )
        print(f"[*] GET {url}")
        log(f"API GET {url}")
        api_resp_path = os.path.join(self.paths.tmp_dir, "api_response.json")
        with open(api_resp_path, "w") as f:
            f.write(result.stdout)
        print(f"[+] Full response → {api_resp_path} ({len(result.stdout)} bytes)")
        try:
            data = json.loads(result.stdout)
            print(json.dumps(data, indent=2)[:3000])
            log(f"API response: JSON ({len(result.stdout)} bytes)")
        except Exception:
            print(result.stdout[:2000])
            log(f"API response: non-JSON ({len(result.stdout)} bytes)")

    async def cmd_validate(self):
        """Validate the current session is working."""
        self.print_config()
        print()
        log(f"CMD validate: site={self.site_name}")

        has_state = os.path.exists(self.paths.state)
        has_cookies = os.path.exists(self.paths.cookies)
        print(f"[*] State file  : {'EXISTS' if has_state else 'MISSING'} — {self.paths.state}")
        print(f"[*] Cookie file : {'EXISTS' if has_cookies else 'MISSING'} — {self.paths.cookies}")

        if not has_state:
            print(f"[!] No session state found. Run: python3 auth.py {self.site_name} start")
            return

        async with async_playwright() as p:
            browser, context = await self.create_context(p, resume=True)
            page = await context.new_page()

            validate_url = self.validation.get("navigate_to", self.urls.get("dashboard", self.urls.get("app", "")))
            print(f"\n[*] Navigating to {validate_url} ...")
            await page.goto(validate_url, wait_until="networkidle", timeout=30000)
            final_url = page.url
            print(f"[*] Final URL: {final_url}")

            final_lower = final_url.lower()
            success_patterns = self.validation.get("success_url_contains", [])
            failure_patterns = self.validation.get("failure_url_contains", [])
            exclude_patterns = self.validation.get("failure_url_excludes", [])

            is_success = success_patterns and any(p.lower() in final_lower for p in success_patterns)
            is_failure = (
                failure_patterns
                and any(p.lower() in final_lower for p in failure_patterns)
                and not any(p.lower() in final_lower for p in exclude_patterns)
            )

            if is_success:
                print("[+] SESSION VALID — reached expected page.")
                log(f"Session valid: {final_url}")
            elif is_failure:
                print("[!] SESSION INVALID — redirected to login page.")
                print(f"[!] Re-run: python3 auth.py {self.site_name} start")
                log(f"Session invalid: redirected to {final_url}", level="warning")
                await browser.close()
                return
            else:
                print("[?] Could not determine session validity. Check screenshot.")

            cookies = await context.cookies()
            auth_cookies = [c for c in cookies if any(
                k in c["name"].lower()
                for k in ["token", "session", "auth", "sso", "jwt", "csrf", "access"]
            )]
            print(f"[+] Auth cookies: {len(auth_cookies)}")
            for c in auth_cookies:
                v = c["value"]
                print(f"    {c['name']}: {v[:40]}... ({c['domain']})")

            await page.screenshot(path=self.paths.screenshot)
            ts_path = self.paths.new_screenshot_path("validate")
            shutil.copy2(self.paths.screenshot, ts_path)
            await self.save_state(context, page, label="validate")
            await browser.close()

        if has_cookies:
            with open(self.paths.cookies) as f:
                cookies = json.load(f)
            hdr = self.build_cookie_header(cookies)
            print(f"\n[+] Cookie header length: {len(hdr)} chars")
            if hdr:
                print("[+] API cookies present — can be used with curl.")
            else:
                print("[!] No API-scoped cookies found.")

    def cmd_cleanup(self):
        """Remove all session files for this site."""
        self.print_config()
        print()
        log(f"CMD cleanup: site={self.site_name}")

        if os.path.exists(self.paths.dir):
            count = 0
            for root, dirs, files in os.walk(self.paths.dir, topdown=False):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    os.remove(fpath)
                    print(f"[*] Removed: {fpath}")
                    count += 1
                for dname in dirs:
                    dpath = os.path.join(root, dname)
                    shutil.rmtree(dpath, ignore_errors=True)
            print(f"[+] Cleaned up {count} file(s) from {self.paths.dir}")
            log(f"Cleaned up {count} file(s) from {self.paths.dir}")
        else:
            print(f"[*] Session directory does not exist: {self.paths.dir}")

    async def cmd_browser(self, url=None):
        """Launch a visible browser with the authenticated session."""
        self.print_config()
        print()
        log(f"CMD browser: site={self.site_name}, url={url}")

        if not os.path.exists(self.paths.state):
            print(f"[!] No session state found. Run: python3 auth.py {self.site_name} start")
            return

        target = url or self.urls.get("dashboard", self.urls.get("app", ""))
        print(f"[*] Launching browser → {target}")
        print("[*] Close the browser window when done.\n")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1280, "height": 900},
                storage_state=self.paths.state,
            )
            page = await context.new_page()
            await page.goto(target, wait_until="domcontentloaded", timeout=30000)
            print(f"[*] URL: {page.url}")
            log(f"Browser opened: {page.url}")

            async def _periodic_save():
                while True:
                    await asyncio.sleep(5)
                    try:
                        if page.is_closed():
                            break
                        await self.save_state(context, page, label="browser")
                    except Exception:
                        break

            save_task = asyncio.create_task(_periodic_save())

            try:
                await page.wait_for_event("close", timeout=0)
            except Exception:
                pass

            save_task.cancel()

            try:
                state = await context.storage_state()
                with open(self.paths.state, "w") as f:
                    json.dump(state, f)
                cookies = await context.cookies()
                with open(self.paths.cookies, "w") as f:
                    json.dump(cookies, f, indent=2)
                print(f"[+] Session saved ({len(cookies)} cookies)")
                log(f"Browser session saved: {len(cookies)} cookies")
            except Exception as e:
                log(f"Could not save final state: {e}", level="warning")

            try:
                await browser.close()
            except Exception:
                pass

        print("[*] Browser closed.")
        log("Browser session ended")

    def cmd_screenshot(self):
        """Show path to latest screenshot."""
        screenshots = []
        if os.path.exists(self.paths.screenshots_dir):
            for fname in os.listdir(self.paths.screenshots_dir):
                if fname.endswith(".png"):
                    screenshots.append(os.path.join(self.paths.screenshots_dir, fname))
        if screenshots:
            latest = max(screenshots, key=os.path.getmtime)
            print(f"[*] Latest screenshot: {latest}")
            print(f"[*] All screenshots in: {self.paths.screenshots_dir}")
            subprocess.run(["open", latest])
        elif os.path.exists(self.paths.screenshot):
            print(f"[*] Screenshot: {self.paths.screenshot}")
            subprocess.run(["open", self.paths.screenshot])
        else:
            print("[!] No screenshot found. Run a command first.")


# ── Main ─────────────────────────────────────────────────────────────────────


def print_usage():
    print(__doc__)


def main():
    if len(sys.argv) < 2:
        print_usage()
        sys.exit(1)

    if sys.argv[1] == "sites":
        sites = list_sites()
        if sites:
            print("[*] Available site profiles:")
            for s in sites:
                path = os.path.join(SITES_DIR, f"{s}.yaml")
                with open(path) as f:
                    profile = yaml.safe_load(f)
                desc = profile.get("description", "")
                op_item = profile.get("credentials", {}).get("op_item", "(no 1P item)")
                print(f"    {s:20s} — {desc}  [1P: {op_item}]")
        else:
            print("[!] No site profiles found in sites/")
            print(f"[*] Create one from the template: cp sites/_template.yaml sites/mysite.yaml")
        return

    if len(sys.argv) < 3:
        print_usage()
        sys.exit(1)

    site_name = sys.argv[1]
    cmd = sys.argv[2]

    profile = load_site(site_name)
    engine = AuthEngine(profile)
    setup_logger(engine.paths, site_name)
    safe_args = [a for a in sys.argv[3:]] if cmd not in ("password", "code") else ["***"]
    log(f"=== auth.py {site_name} {cmd} {' '.join(safe_args)} ===")

    if cmd == "start":
        asyncio.run(engine.cmd_start())
    elif cmd == "code" and len(sys.argv) >= 4:
        asyncio.run(engine.cmd_code(sys.argv[3]))
    elif cmd == "password":
        asyncio.run(engine.cmd_password())
    elif cmd == "push":
        asyncio.run(engine.cmd_push())
    elif cmd == "status":
        asyncio.run(engine.cmd_status())
    elif cmd == "explore" and len(sys.argv) >= 4:
        asyncio.run(engine.cmd_explore(sys.argv[3]))
    elif cmd == "explore_scroll" and len(sys.argv) >= 4:
        max_s = int(sys.argv[4]) if len(sys.argv) >= 5 else 50
        asyncio.run(engine.cmd_explore_scroll(sys.argv[3], max_scrolls=max_s))
    elif cmd == "api" and len(sys.argv) >= 4:
        asyncio.run(engine.cmd_api(sys.argv[3]))
    elif cmd == "validate":
        asyncio.run(engine.cmd_validate())
    elif cmd == "cleanup":
        engine.cmd_cleanup()
    elif cmd == "screenshot":
        engine.cmd_screenshot()
    elif cmd == "browser":
        browser_url = sys.argv[3] if len(sys.argv) >= 4 else None
        asyncio.run(engine.cmd_browser(browser_url))
    else:
        print_usage()
        sys.exit(1)


if __name__ == "__main__":
    main()
