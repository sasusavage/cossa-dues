"""Telegram is sent with parse_mode=HTML. Anything a student typed has to be
escaped, or a stray '<' or '&' makes Telegram reject the whole message
(HTTP 400) and the notice is silently lost."""
import hashlib
import hmac
import json

from tests.test_payments import _start_payment


def test_issue_report_text_is_escaped(client, fakes):
    r = client.post("/issue", data={
        "full_name": "Ama <Serwaa> & Co", "student_id": "227CS01000009", "phone_number": "0240000000",
        "email": "", "category": "fresher", "reason": "Charged 100 but I'm <continuing> & paid before",
    })
    assert r.status_code == 200
    text = fakes.telegram[-1]
    assert "Ama &lt;Serwaa&gt; &amp; Co" in text
    assert "&lt;continuing&gt; &amp; paid" in text
    assert "<Serwaa>" not in text and "<continuing>" not in text


def test_paid_notice_escapes_the_name(client, fakes):
    ref = _start_payment(client, fakes, name="Kwame Mensah <the> & Co")
    raw = json.dumps({"event": "payment.succeeded", "data": {"reference": ref}}).encode()
    sig = hmac.new(b"test-webhook-secret", raw, hashlib.sha256).hexdigest()
    client.post("/webhooks/sasusync/payment", content=raw, headers={"X-Webhook-Signature": sig})
    text = fakes.telegram[-1]
    assert "Kwame Mensah &lt;the&gt; &amp; Co" in text
    assert text.startswith("✅ <b>Dues paid</b>")
