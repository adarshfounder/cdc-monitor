import base64
import json

import pytest

import erp_session
from erp_session import (
    ConfigError,
    SecurityAnswers,
    _extract_otp,
    build_creds,
    materialize_gmail_files,
)


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode()


BASE_ENV = {
    "ERP_ROLL_NUMBER": "24XX12345",
    "ERP_PASSWORD": "hunter2",
    "ERP_SECURITY_ANSWERS": json.dumps({"Q1?": "a1", "Q2?": "a2"}),
}


def test_build_creds_happy_path():
    creds = build_creds(BASE_ENV)
    assert creds.ROLL_NUMBER == "24XX12345"
    assert creds.PASSWORD == "hunter2"
    assert creds.SECURITY_QUESTIONS_ANSWERS["Q1?"] == "a1"


def test_build_creds_missing_vars():
    with pytest.raises(ConfigError, match="ERP_ROLL_NUMBER"):
        build_creds({"ERP_PASSWORD": "x", "ERP_SECURITY_ANSWER": "y"})
    with pytest.raises(ConfigError, match="ERP_PASSWORD"):
        build_creds({"ERP_ROLL_NUMBER": "x", "ERP_SECURITY_ANSWER": "y"})


def test_build_creds_requires_some_answer():
    env = {"ERP_ROLL_NUMBER": "x", "ERP_PASSWORD": "y"}
    with pytest.raises(ConfigError, match="ERP_SECURITY_ANSWERS"):
        build_creds(env)


def test_build_creds_rejects_bad_json():
    env = dict(BASE_ENV, ERP_SECURITY_ANSWERS="{not json")
    with pytest.raises(ConfigError, match="not valid JSON"):
        build_creds(env)
    env = dict(BASE_ENV, ERP_SECURITY_ANSWERS='["a", "list"]')
    with pytest.raises(ConfigError, match="JSON object"):
        build_creds(env)


def test_security_answers_fallback():
    answers = SecurityAnswers({"Q1?": "a1"}, fallback="common")
    assert answers["Q1?"] == "a1"
    assert answers["Unseen question?"] == "common"

    strict = SecurityAnswers({"Q1?": "a1"})
    with pytest.raises(ConfigError, match="Unseen question"):
        strict["Unseen question?"]


def test_materialize_gmail_files(tmp_path):
    env = {"GMAIL_TOKEN_JSON": '{"tok": 1}', "GMAIL_CREDENTIALS_JSON": ""}
    materialize_gmail_files(env, base_dir=str(tmp_path))
    assert (tmp_path / "token.json").read_text() == '{"tok": 1}'
    assert not (tmp_path / "credentials.json").exists()

    # existing files are never overwritten
    materialize_gmail_files({"GMAIL_TOKEN_JSON": '{"tok": 2}'}, base_dir=str(tmp_path))
    assert (tmp_path / "token.json").read_text() == '{"tok": 1}'


def test_extract_otp_simple_body():
    payload = {"body": {"data": b64("Your OTP for ERP login is 482913 valid for 10 minutes")}}
    assert _extract_otp(payload) == "482913"


def test_extract_otp_multipart():
    # Multipart mail: top-level body empty, OTP inside a nested text part —
    # the case upstream getOTP silently returns None for.
    payload = {
        "body": {},
        "parts": [
            {"mimeType": "text/plain", "body": {"data": b64("Dear user,")}},
            {
                "mimeType": "multipart/alternative",
                "body": {},
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": b64("OTP: 771204")}},
                ],
            },
        ],
    }
    assert _extract_otp(payload) == "771204"


def test_extract_otp_with_punctuation_falls_back_to_regex():
    payload = {"body": {"data": b64("Your OTP is 655321. Do not share it.")}}
    assert _extract_otp(payload) == "655321"


def test_extract_otp_prefers_six_digit_run():
    # A year in the text must not win over the actual 6-digit OTP.
    payload = {"body": {"data": b64("ERP Portal 2026: your OTP is 482913, valid 10 minutes")}}
    assert _extract_otp(payload) == "482913"


def test_extract_otp_none_when_absent():
    assert _extract_otp({"body": {"data": b64("no numbers here")}}) is None
    assert _extract_otp({}) is None


class _FakeSession:
    def __init__(self):
        self.got = []
        self.closed = False

    def get(self, url, headers=None):
        self.got.append(url)

    def close(self):
        self.closed = True


def test_logout_confirms_and_closes(monkeypatch, tmp_path):
    # A cache file exists; logout should hit the endpoint, confirm via
    # session_alive, close the session, and delete the cache.
    cache = tmp_path / erp_session.SESSION_STORAGE_FILE
    cache.write_text("stale")
    monkeypatch.setattr(erp_session, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(erp_session.erp, "session_alive", lambda s: False)

    session = _FakeSession()
    assert erp_session.logout(session) is True
    assert erp_session.LOGOUT_URL in session.got
    assert session.closed
    assert not cache.exists()


def test_logout_never_raises(monkeypatch, tmp_path):
    # A network error during logout must not propagate, and the session is
    # still closed.
    monkeypatch.setattr(erp_session, "BASE_DIR", str(tmp_path))

    session = _FakeSession()

    def boom(url, headers=None):
        raise RuntimeError("network down")

    session.get = boom
    assert erp_session.logout(session) is False
    assert session.closed
