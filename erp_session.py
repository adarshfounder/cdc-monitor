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
import json
import logging
import os
import sys

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is a convenience, not a hard dependency
    pass

import iitkgp_erp_login.erp as erp
from iitkgp_erp_login.erp import ErpLoginError

log = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_JSON_PATH = os.path.join(BASE_DIR, "credentials.json")
TOKEN_JSON_PATH = os.path.join(BASE_DIR, "token.json")

# Cached session tokens; written next to this file by the login package.
SESSION_STORAGE_FILE = ".erp_session"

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
            log.info("Wrote %s from $%s", filename, var)


def _otp_mode():
    """Decide how the OTP will be obtained.

    Returns the OTP_CHECK_INTERVAL argument for erp.login(): a poll interval
    (seconds) for Gmail auto-retrieval, or None for an interactive prompt.
    """
    if os.path.exists(TOKEN_JSON_PATH) or os.path.exists(CREDENTIALS_JSON_PATH):
        return float(os.environ.get("OTP_CHECK_INTERVAL", "2"))
    if sys.stdin.isatty():
        log.warning(
            "No token.json/credentials.json found — you will be prompted "
            "to type the OTP manually if a fresh login is needed."
        )
        return None
    raise ConfigError(
        "No Gmail token.json/credentials.json available and not running "
        "interactively: a fresh login would have no way to obtain the OTP. "
        "Set GMAIL_TOKEN_JSON or place token.json in the repo root."
    )


def get_session():
    """Log in and return (session, sso_token).

    Raises ErpLoginError / ConfigError on failure. Reuses a cached live
    session when possible, so this is cheap on repeated runs.
    """
    materialize_gmail_files()
    creds = build_creds()
    otp_interval = _otp_mode()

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


def main(argv=None):
    parser = argparse.ArgumentParser(description="ERP login layer for the CDC monitor")
    parser.add_argument(
        "--check-login",
        action="store_true",
        help="attempt a full ERP login and report success/failure",
    )
    args = parser.parse_args(argv)

    if not args.check_login:
        parser.print_help()
        return 2

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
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
