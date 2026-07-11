"""ERP login layer (module 1 of the CDC monitor).

Thin wrapper around the `iitkgp-erp-login` package (proffapt, PyPI) that
returns an authenticated ``requests.Session`` ready for CDC fetches.

Credentials come exclusively from environment variables (a local ``.env``
file is loaded if present). The wrapped package handles the full login
dance: sessionToken -> security question -> OTP -> ssoToken. OTP is
auto-read from Gmail via the Gmail API when ``token.json`` (readonly-mail
OAuth token) is available; otherwise, when run interactively, you are
prompted to type the OTP.

Facts verified against iitkgp-erp-login v2.4.6 source:
  * ERPCREDS is consumed via attribute access, so any object with
    ROLL_NUMBER / PASSWORD / SECURITY_QUESTIONS_ANSWERS works.
  * SECURITY_QUESTIONS_ANSWERS is indexed with the exact question text
    returned by the ERP, hence the mapping-with-fallback below.
  * credentials.json / token.json / SESSION_STORAGE_FILE are all resolved
    relative to the directory of THIS file (the package inspects the call
    stack), i.e. the repo root — keep those files here, not in $PWD.
  * A cached live session (SESSION_STORAGE_FILE) short-circuits the whole
    login, so no OTP mail is generated on most scheduled runs.

CLI smoke test:  python erp_session.py --check-login
"""

import argparse
import base64
import json
import logging
import os
import re
import sys
import time

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is a convenience, not a hard dependency
    pass

import iitkgp_erp_login.erp as erp
from iitkgp_erp_login.erp import ErpLoginError

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_JSON_PATH = os.path.join(BASE_DIR, "credentials.json")
TOKEN_JSON_PATH = os.path.join(BASE_DIR, "token.json")

# Cached session tokens; written next to this file by the login package.
SESSION_STORAGE_FILE = ".erp_session"

# ERP SSO sign-out. Hitting this invalidates the server-side session so an
# automated run never leaves a live login behind after it is done fetching.
LOGOUT_URL = "https://erp.iitkgp.ac.in/SSOAdministration/logout.htm"

# OTP mail as sent by the ERP; iitkgp-erp-login searches this exact subject.
OTP_MAIL_SUBJECT = "OTP for Sign In in ERP Portal of IIT Kharagpur"
# in:anywhere makes Gmail search spam/trash too (upstream misses spam).
OTP_MAIL_QUERY = f'subject:"{OTP_MAIL_SUBJECT}" in:anywhere'
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

# Browser-like headers, same shape mftp uses; the ERP rejects bare clients.
HEADERS = {
    "timeout": "20",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
}


class ConfigError(Exception):
    """Missing or malformed environment configuration."""


class SecurityAnswers(dict):
    """Question-text -> answer mapping with an optional catch-all answer."""

    def __init__(self, mapping, fallback=None):
        super().__init__(mapping or {})
        self.fallback = fallback

    def __missing__(self, question):
        if self.fallback:
            return self.fallback
        raise ConfigError(
            f"ERP asked a security question not present in ERP_SECURITY_ANSWERS: "
            f"{question!r}. Add it to the JSON map (exact text) or set "
            f"ERP_SECURITY_ANSWER as a catch-all."
        )


class ErpCreds:
    """Attribute-style credentials object in the shape erp.login() expects."""

    def __init__(self, roll_number, password, security_answers):
        self.ROLL_NUMBER = roll_number
        self.PASSWORD = password
        self.SECURITY_QUESTIONS_ANSWERS = security_answers


def build_creds(env=None):
    """Assemble ErpCreds from environment variables."""
    env = os.environ if env is None else env

    roll = env.get("ERP_ROLL_NUMBER", "").strip()
    password = env.get("ERP_PASSWORD", "")
    missing = [
        name
        for name, value in (("ERP_ROLL_NUMBER", roll), ("ERP_PASSWORD", password))
        if not value
    ]
    if missing:
        raise ConfigError(f"Missing required environment variables: {', '.join(missing)}")

    raw_answers = env.get("ERP_SECURITY_ANSWERS", "").strip()
    fallback = env.get("ERP_SECURITY_ANSWER", "").strip() or None
    mapping = {}
    if raw_answers:
        try:
            mapping = json.loads(raw_answers)
        except json.JSONDecodeError as e:
            raise ConfigError(f"ERP_SECURITY_ANSWERS is not valid JSON: {e}") from e
        if not isinstance(mapping, dict):
            raise ConfigError("ERP_SECURITY_ANSWERS must be a JSON object (question -> answer)")
    if not mapping and not fallback:
        raise ConfigError(
            "Set ERP_SECURITY_ANSWERS (JSON map of question -> answer) "
            "and/or ERP_SECURITY_ANSWER (catch-all answer)"
        )

    return ErpCreds(roll, password, SecurityAnswers(mapping, fallback))


def materialize_gmail_files(env=None, base_dir=None):
    """Write credentials.json / token.json from env vars if given (CI path).

    Locally you keep the real files in the repo root instead; existing files
    are never overwritten.
    """
    env = os.environ if env is None else env
    base_dir = base_dir or BASE_DIR
    for var, filename in (
        ("GMAIL_CREDENTIALS_JSON", "credentials.json"),
        ("GMAIL_TOKEN_JSON", "token.json"),
    ):
        content = env.get(var, "").strip()
        path = os.path.join(base_dir, filename)
        if content and not os.path.exists(path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(content)
            logger.info("Wrote %s from $%s", filename, var)


def _otp_mode():
    """Decide how the OTP will be obtained.

    Returns the OTP_CHECK_INTERVAL argument for erp.login(): a poll interval
    (seconds) for Gmail auto-retrieval, or None for an interactive prompt.
    """
    if os.path.exists(TOKEN_JSON_PATH) or os.path.exists(CREDENTIALS_JSON_PATH):
        return float(os.environ.get("OTP_CHECK_INTERVAL", "2"))
    if sys.stdin.isatty():
        logger.warning(
            "No token.json/credentials.json found — you will be prompted "
            "to type the OTP manually if a fresh login is needed."
        )
        return None
    raise ConfigError(
        "No Gmail token.json/credentials.json available and not running "
        "interactively: a fresh login would have no way to obtain the OTP. "
        "Set GMAIL_TOKEN_JSON or place token.json in the repo root."
    )


def _gmail_creds():
    """Gmail API credentials from token.json (headless-safe).

    Unlike the package's generate_token(), this never falls into the
    interactive browser flow on CI: with no usable token it fails fast with
    a clear message instead of hanging forever.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not os.path.exists(TOKEN_JSON_PATH):
        if os.path.exists(CREDENTIALS_JSON_PATH) and sys.stdin.isatty():
            # Local first-time setup: run the package's interactive flow.
            from iitkgp_erp_login.utils import generate_token

            return generate_token()
        raise ErpLoginError(
            "token.json not found — set GMAIL_TOKEN_JSON or generate it "
            "locally (README step 2.6)"
        )

    creds = Credentials.from_authorized_user_file(TOKEN_JSON_PATH, GMAIL_SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            raise ErpLoginError(
                "token.json is invalid and cannot be refreshed — regenerate "
                "it (did the OAuth app stay in 'Testing' status past 7 days?)"
            )
    return creds


def _gmail_service():
    from googleapiclient.discovery import build

    return build("gmail", "v1", credentials=_gmail_creds())


def _gmail_address(service):
    return service.users().getProfile(userId="me").execute().get("emailAddress", "?")


def _otp_mail_ids(service):
    res = service.users().messages().list(
        userId="me", q=OTP_MAIL_QUERY, maxResults=5
    ).execute()
    return [m["id"] for m in res.get("messages") or []]


def _payload_texts(payload):
    """All decoded text bodies in a Gmail message payload, multipart included."""
    texts = []
    data = (payload.get("body") or {}).get("data")
    if data:
        texts.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="replace"))
    for part in payload.get("parts") or []:
        texts.extend(_payload_texts(part))
    return texts


def _extract_otp(payload):
    """Pull the OTP out of a Gmail message payload, or None.

    Upstream only reads payload.body.data (missing on multipart mail) and
    takes the last whitespace-delimited all-digit token — which grabs the
    '10' from 'valid for 10 minutes'. This handles multipart and prefers
    a 6-digit run (ERP OTP length), falling back to any 4-8 digit run.
    """
    texts = _payload_texts(payload)
    for pattern in (r"\b\d{6}\b", r"\b\d{4,8}\b"):
        for text in texts:
            runs = re.findall(pattern, text)
            if runs:
                return runs[-1]
    return None


def _gmail_otp(OTP_CHECK_INTERVAL, headers, session, login_details, log=False):
    """Drop-in replacement for iitkgp_erp_login.read_mail.getOTP.

    Improvements over upstream: logs WHICH mailbox is being polled (the
    usual failure is a token for the wrong account), searches spam too,
    handles multipart mail bodies, and times out after OTP_TIMEOUT seconds
    (default 300) instead of 600 so failure alerts arrive sooner.
    """
    service = _gmail_service()
    mailbox = _gmail_address(service)
    timeout = float(os.environ.get("OTP_TIMEOUT", "300"))

    baseline = set(_otp_mail_ids(service))
    erp.request_otp(headers=headers, session=session, login_details=login_details, log=log)
    logger.info("Waiting for the OTP mail in %s (timeout %.0fs)", mailbox, timeout)

    deadline = time.time() + timeout
    last_note = time.time()
    while True:
        new_ids = [i for i in _otp_mail_ids(service) if i not in baseline]
        if new_ids:
            mail = service.users().messages().get(userId="me", id=new_ids[0]).execute()
            otp = _extract_otp(mail.get("payload") or {})
            if otp:
                return otp
            raise ErpLoginError("OTP mail arrived but no OTP found in its body")
        if time.time() > deadline:
            raise ErpLoginError(
                f"Timed out after {timeout:.0f}s waiting for the OTP mail in "
                f"{mailbox} (searched spam too). ERP reported the OTP as sent "
                f"— if it goes to a different address, regenerate token.json "
                f"for THAT account and update GMAIL_TOKEN_JSON."
            )
        if time.time() - last_note >= 30:
            logger.info("Still waiting for the OTP mail in %s ...", mailbox)
            last_note = time.time()
        time.sleep(OTP_CHECK_INTERVAL)


def check_gmail():
    """Diagnostic: which mailbox does token.json read, and does it see OTP mail?"""
    materialize_gmail_files()
    service = _gmail_service()
    mailbox = _gmail_address(service)
    print(f"token.json belongs to: {mailbox}")

    ids = _otp_mail_ids(service)
    if not ids:
        print("No ERP OTP mails found in this mailbox (spam included).")
        print(
            "If your ERP OTPs arrive at a different address, regenerate "
            "token.json while logged into THAT Google account and update "
            "the GMAIL_TOKEN_JSON secret."
        )
        return 1

    print(f"Found {len(ids)} recent ERP OTP mail(s):")
    for mail_id in ids:
        meta = service.users().messages().get(
            userId="me", id=mail_id, format="metadata",
            metadataHeaders=["Date", "Subject"],
        ).execute()
        headers = {h["name"]: h["value"] for h in meta["payload"].get("headers", [])}
        print(f"  {headers.get('Date', '?')} — {headers.get('Subject', '?')}")
    print("This mailbox looks correct.")
    return 0


def get_session():
    """Log in and return (session, sso_token).

    Raises ErpLoginError / ConfigError on failure. Reuses a cached live
    session when possible, so this is cheap on repeated runs.
    """
    materialize_gmail_files()
    creds = build_creds()
    otp_interval = _otp_mode()

    if otp_interval is not None:
        # erp.login resolves read_mail.getOTP at call time, so replacing the
        # module attribute swaps in our diagnosable OTP reader (see _gmail_otp).
        import iitkgp_erp_login.read_mail as read_mail

        read_mail.getOTP = _gmail_otp

    session = requests.Session()
    _session_token, sso_token = erp.login(
        HEADERS,
        session,
        ERPCREDS=creds,
        OTP_CHECK_INTERVAL=otp_interval,
        LOGGING=True,
        SESSION_STORAGE_FILE=SESSION_STORAGE_FILE,
    )
    return session, sso_token


def _clear_session_cache():
    """Delete the cached session file so a now-invalid session isn't reused.

    After logout the cached ssoToken is dead; leaving it would make the next
    run try (and fail) to reuse it before falling back to a fresh login.
    """
    path = os.path.join(BASE_DIR, SESSION_STORAGE_FILE)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Could not remove session cache %s: %s", path, e)


def logout(session, headers=None):
    """Best-effort ERP logout after a run.

    Invalidates the server-side session, closes the HTTP session, and drops
    the local session cache. Never raises: a failed logout must not turn an
    otherwise-successful run into a failure. Returns True when the session is
    confirmed signed out.
    """
    headers = HEADERS if headers is None else headers
    logged_out = False
    try:
        session.get(LOGOUT_URL, headers=headers)
        # welcome.jsp is served only when NOT logged in — use it to confirm.
        logged_out = not erp.session_alive(session)
        if logged_out:
            logger.info("Logged out of ERP")
        else:
            logger.warning("ERP logout request sent but session still appears alive")
    except Exception as e:
        logger.warning("ERP logout failed (ignored): %s", e)
    finally:
        session.close()
        _clear_session_cache()
    return logged_out


def main(argv=None):
    parser = argparse.ArgumentParser(description="ERP login layer for the CDC monitor")
    parser.add_argument(
        "--check-login",
        action="store_true",
        help="attempt a full ERP login and report success/failure",
    )
    parser.add_argument(
        "--check-gmail",
        action="store_true",
        help="show which mailbox token.json reads and whether it sees ERP OTP mails",
    )
    args = parser.parse_args(argv)

    if not (args.check_login or args.check_gmail):
        parser.print_help()
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.check_gmail:
        try:
            return check_gmail()
        except Exception as e:
            print(f"GMAIL CHECK FAILED: {e}")
            return 1

    try:
        session, sso_token = get_session()
    except (ErpLoginError, ConfigError) as e:
        print(f"LOGIN FAILED: {e}")
        return 1

    alive = erp.session_alive(session)
    print(
        f"LOGIN OK — ssoToken acquired ({sso_token[:8]}…), "
        f"session alive: {alive}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
