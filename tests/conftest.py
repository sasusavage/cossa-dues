"""Test setup: a throwaway local Postgres, and no real network calls.

Point TEST_DATABASE_URL at an EMPTY database you don't care about, e.g.

    createdb dues_test
    TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/dues_test pytest

Every test starts from a clean `dues` schema and a fake `users` table. The
payment, SMS and Telegram clients are replaced with recorders, so nothing is
ever charged or sent.
"""
import os

import pytest

URL = os.environ.get("TEST_DATABASE_URL")
if not URL:
    pytest.skip("set TEST_DATABASE_URL to an empty throwaway database to run these tests", allow_module_level=True)

os.environ["DATABASE_URL"] = URL
os.environ["APP_BASE_URL"] = "http://testserver"
os.environ["SASUSYNC_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ.setdefault("SASUSYNC_API_KEY", "test-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("TELEGRAM_CHAT_ID", "test")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main, payments_client, sms_client, telegram_client  # noqa: E402

USERS_DDL = """
CREATE TABLE users (
    id SERIAL PRIMARY KEY,
    student_id VARCHAR(30),
    surname VARCHAR(100),
    firstname VARCHAR(100),
    othernames VARCHAR(100),
    username VARCHAR(200),
    department VARCHAR(200),
    program VARCHAR(200)
)
"""


@pytest.fixture(autouse=True)
def clean_db():
    with db.pool.connection() as conn:
        conn.execute("DROP SCHEMA IF EXISTS dues CASCADE")
        conn.execute("DROP TABLE IF EXISTS users")
        conn.execute(USERS_DDL)
        conn.execute(
            "INSERT INTO users (student_id, surname, firstname, othernames, department, program) VALUES "
            "('220CS01000001', 'Mensah', 'Kwame', NULL, 'Computing', 'BSc CS')"
        )
    yield


class Recorder:
    def __init__(self):
        self.sms = []
        self.telegram = []
        self.created = []
        self.live = {}  # reference -> what get_payment returns


@pytest.fixture
def fakes(monkeypatch):
    rec = Recorder()

    def create_payment(reference, amount, email, redirect_url, metadata):
        rec.created.append({"reference": reference, "amount": amount})
        return {"checkout_url": f"https://pay.example/{reference}"}

    def get_payment(reference):
        return rec.live.get(reference, {"status": "pending"})

    monkeypatch.setattr(payments_client, "create_payment", create_payment)
    monkeypatch.setattr(payments_client, "get_payment", get_payment)
    monkeypatch.setattr(sms_client, "send_sms", lambda phone, message: rec.sms.append((phone, message)) or {})
    monkeypatch.setattr(telegram_client, "send_telegram", lambda text: rec.telegram.append(text) or {})
    return rec


@pytest.fixture
def client(fakes):
    with TestClient(main.app) as c:  # runs the startup migrations
        yield c
