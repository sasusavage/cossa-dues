import hashlib
import hmac
import json

from app import db


def _start_payment(client, fakes, name="Kwame Mensah", sid="220CS01000001"):
    r = client.post("/check", data={"full_name": name, "student_id": sid,
                                    "phone_number": "0241234567", "email": "k@example.com"})
    assert r.status_code == 200
    token = r.text.split('name="token" value="')[1].split('"')[0]
    r = client.post("/pay", data={"token": token}, follow_redirects=False)
    assert r.status_code == 303
    return fakes.created[-1]["reference"]


def _status(reference):
    with db.pool.connection() as conn:
        return conn.execute("SELECT * FROM dues.payments WHERE reference = %s", (reference,)).fetchone()


def _webhook(client, payload, secret="test-webhook-secret"):
    raw = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhooks/sasusync/payment", content=raw,
                       headers={"X-Webhook-Signature": sig, "Content-Type": "application/json"})


def test_continuing_student_is_charged_continuing_amount(client, fakes):
    ref = _start_payment(client, fakes)
    assert fakes.created[-1]["amount"] == 50
    assert _status(ref)["status"] == "pending"


def test_signed_webhook_settles_and_sends_one_receipt(client, fakes):
    ref = _start_payment(client, fakes)
    for _ in range(2):  # SasuSync retries; the second delivery must be a no-op
        r = _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
        assert r.json() == {"status": 1}
    assert _status(ref)["status"] == "successful"
    assert len(fakes.sms) == 1
    assert len(fakes.telegram) == 1


def test_forged_webhook_is_ignored(client, fakes):
    ref = _start_payment(client, fakes)
    r = _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}}, secret="wrong")
    assert r.json() == {"status": 0}
    assert _status(ref)["status"] == "pending"
    assert fakes.sms == []


def test_receipt_page_settlement_sends_receipt_once(client, fakes):
    """The student often lands back on /receipt before the webhook does. When
    that page is the one that finds out the payment succeeded, the SMS
    receipt and Telegram notice must still go out, exactly once, and the
    late webhook must not send them again."""
    ref = _start_payment(client, fakes)
    fakes.live[ref] = {"status": "successful", "paid_at": "2026-12-08T10:00:00"}

    r = client.get(f"/receipt/{ref}")
    assert r.status_code == 200 and "Payment confirmed" in r.text
    assert _status(ref)["status"] == "successful"
    assert len(fakes.sms) == 1
    assert len(fakes.telegram) == 1

    client.get(f"/receipt/{ref}")
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
    assert len(fakes.sms) == 1
    assert len(fakes.telegram) == 1


def test_receipt_page_failed_check_never_overwrites_a_success(client, fakes):
    ref = _start_payment(client, fakes)
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
    fakes.live[ref] = {"status": "failed"}
    client.get(f"/receipt/{ref}")
    assert _status(ref)["status"] == "successful"


def test_receipt_masks_the_phone_number(client, fakes):
    ref = _start_payment(client, fakes)
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
    page = client.get(f"/receipt/{ref}").text
    assert "0241234567" not in page
    assert "024****567" in page


def test_someone_else_with_the_same_name_and_id_sees_no_phone(client, fakes):
    ref = _start_payment(client, fakes)
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
    r = client.post("/check", data={"full_name": "Kwame Mensah", "student_id": "220CS01000001",
                                    "phone_number": "0200000000", "email": "x@example.com"})
    token = r.text.split('name="token" value="')[1].split('"')[0]
    page = client.post("/pay", data={"token": token}).text  # follows the redirect to the paid receipt
    assert "Payment confirmed" in page
    assert "0241234567" not in page


def test_status_shows_paid_with_masked_name(client, fakes):
    ref = _start_payment(client, fakes)
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref, "paid_at": "2026-12-08T10:00:00"}})
    r = client.post("/status", data={"student_id": " 220cs01000001 "})
    assert r.status_code == 200
    assert "Your dues are paid" in r.text
    assert "Kwame M." in r.text and "Mensah" not in r.text
    assert "GHS 50.00" in r.text


def test_status_shows_pending_then_not_paid(client, fakes):
    _start_payment(client, fakes)
    r = client.post("/status", data={"student_id": "220CS01000001"})
    assert "Payment being confirmed" in r.text
    r = client.post("/status", data={"student_id": "220CS09999999"})
    assert "No payment found" in r.text


def test_status_finds_payment_made_under_a_new_id(client, fakes):
    """Diploma-to-top-up: paid with a new ID, matched by name to the old
    record. Either ID shows the dues as paid."""
    ref = _start_payment(client, fakes, sid="225CS01000099")
    assert _status(ref)["matched_user_id"] is not None
    _webhook(client, {"event": "payment.succeeded", "data": {"reference": ref}})
    for sid in ("225CS01000099", "220CS01000001"):
        assert "Your dues are paid" in client.post("/status", data={"student_id": sid}).text
