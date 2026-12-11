import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.errors import UniqueViolation

load_dotenv()

from . import db, matching, payments_client, sms_client, telegram_client  # noqa: E402

log = logging.getLogger("cossa_dues")

APP_DIR = Path(__file__).parent
MIGRATIONS_DIR = APP_DIR.parent / "migrations"
MIGRATION_FILES = [
    "001_dues_schema.sql", "002_receipt_links_and_webhook_log.sql",
    "003_manual_overrides.sql", "004_expenses.sql", "005_tshirt_option.sql",
    "006_payment_channel.sql", "007_tshirt_collection.sql",
]

CONTINUING_MATCH_KINDS = ("continuing_exact", "continuing_name_only", "continuing_override", "continuing_by_id")

CONTINUING_AMOUNT = float(os.environ.get("DUES_AMOUNT_CONTINUING", "50"))
FRESHER_AMOUNT = float(os.environ.get("DUES_AMOUNT_FRESHER", "100"))
TSHIRT_AMOUNT = float(os.environ.get("TSHIRT_AMOUNT", "55"))
VP_PHONE = os.environ.get("VP_PHONE", "+233 53 796 8305")
APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")

# Excludes 0/O/1/l/I so a code read out or texted never gets misread.
SHORT_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz"


def generate_short_code(length: int = 7) -> str:
    return "".join(secrets.choice(SHORT_CODE_ALPHABET) for _ in range(length))


app = FastAPI(title="COSSA Dues Portal")
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


def mask_phone(phone: str | None) -> str:
    """Anyone who knows a student's name and ID is sent to that student's
    receipt by /pay, so the receipt shows only enough of the number for the
    student to recognise it."""
    digits = (phone or "").strip()
    if len(digits) <= 6:
        return "your phone"
    return digits[:3] + "*" * (len(digits) - 6) + digits[-3:]


templates.env.filters["mask_phone"] = mask_phone


@app.on_event("startup")
def run_migrations():
    with db.pool.connection() as conn:
        for filename in MIGRATION_FILES:
            conn.execute((MIGRATIONS_DIR / filename).read_text())
        conn.execute("DELETE FROM dues.pending_checks WHERE created_at < now() - interval '1 day'")


@app.get("/healthz")
def healthz():
    return {"ok": True}


def sanitize_ref_part(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s)[:20] or "na"


def category_label(match_kind: str) -> str:
    return "Continuing Student" if match_kind in CONTINUING_MATCH_KINDS else "New / Fresher Student"


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.post("/check", response_class=HTMLResponse)
def check(
    request: Request,
    full_name: str = Form(...),
    student_id: str = Form(...),
    phone_number: str = Form(...),
    email: str = Form(""),
):
    full_name = full_name.strip()
    student_id = student_id.strip()
    phone_number = phone_number.strip()
    email = email.strip()

    if not full_name or not student_id or not phone_number or not email:
        return templates.TemplateResponse(
            "index.html",
            {"request": request, "error": "Full name, student ID, phone number and email are all required."},
        )

    with db.pool.connection() as conn:
        result = matching.find_match(conn, full_name, student_id)

    if result.kind == "ambiguous":
        return templates.TemplateResponse(
            "index.html",
            {
                "request": request,
                "error": "We found more than one matching record and can't be sure which is yours. "
                "Please use the issue form instead so we can check it by hand.",
                "full_name": full_name,
                "student_id": student_id,
                "phone_number": phone_number,
                "email": email or "",
            },
        )

    amount = CONTINUING_AMOUNT if result.kind in CONTINUING_MATCH_KINDS else FRESHER_AMOUNT
    user = result.user

    token = uuid.uuid4().hex
    with db.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO dues.pending_checks
                (token, full_name, student_id, phone_number, email, match_type,
                 matched_user_id, department, program, amount)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                token, full_name, student_id, phone_number, email, result.kind,
                user["id"] if user else None,
                user["department"] if user else None,
                user["program"] if user else None,
                amount,
            ),
        )

    return templates.TemplateResponse(
        "confirm.html",
        {
            "request": request,
            "token": token,
            "category_label": category_label(result.kind),
            "amount": amount,
            "full_name": full_name,
            "can_tshirt": result.kind in CONTINUING_MATCH_KINDS,
            "tshirt_amount": TSHIRT_AMOUNT,
        },
    )


@app.post("/pay")
def pay(request: Request, token: str = Form(...), tshirt: str = Form("")):
    with db.pool.connection() as conn:
        chk = conn.execute("SELECT * FROM dues.pending_checks WHERE token = %s", (token,)).fetchone()

        if not chk or chk["created_at"] < datetime.utcnow() - timedelta(hours=1):
            return templates.TemplateResponse(
                "index.html", {"request": request, "error": "That check has expired — please try again."}
            )

        # A fresher's GHS 100 already includes a t-shirt — no add-on or extra charge for
        # them. Continuing students only get one if they tick the add-on, which does cost extra.
        is_fresher = chk["match_type"] not in CONTINUING_MATCH_KINDS
        tshirt_addon = bool(tshirt) and not is_fresher
        wants_tshirt = is_fresher or tshirt_addon  # eligible for a shirt, regardless of who pays extra for it
        amount = float(chk["amount"]) + (TSHIRT_AMOUNT if tshirt_addon else 0)

        if chk["matched_user_id"]:
            identity_clause = "matched_user_id = %s"
            identity_val = chk["matched_user_id"]
        else:
            identity_clause = "matched_user_id IS NULL AND UPPER(student_id) = %s"
            identity_val = chk["student_id"].upper()

        existing_paid = conn.execute(
            f"SELECT * FROM dues.payments WHERE status = 'successful' AND {identity_clause} "
            "ORDER BY id DESC LIMIT 1",
            (identity_val,),
        ).fetchone()
        if existing_paid:
            return RedirectResponse(f"/receipt/{existing_paid['reference']}", status_code=303)

        reusable = conn.execute(
            f"SELECT * FROM dues.payments WHERE status = 'pending' "
            f"AND created_at > now() - interval '2 hours' AND {identity_clause} "
            "AND amount = %s AND tshirt = %s ORDER BY id DESC LIMIT 1",
            (identity_val, amount, wants_tshirt),
        ).fetchone()

        if reusable:
            checkout_url = reusable["checkout_url"]
        else:
            reference = f"cossadues-{sanitize_ref_part(chk['student_id'])}-{uuid.uuid4().hex[:8]}"
            resp = payments_client.create_payment(
                reference=reference,
                amount=amount,
                email=chk["email"],
                redirect_url=f"{APP_BASE_URL}/receipt/{reference}",
                metadata={
                    "student_id": chk["student_id"],
                    "full_name": chk["full_name"],
                    "match_type": chk["match_type"],
                    "tshirt": wants_tshirt,
                },
            )
            checkout_url = resp["checkout_url"]

            for _ in range(5):
                short_code = generate_short_code()
                try:
                    conn.execute(
                        """
                        INSERT INTO dues.payments
                            (reference, full_name, student_id, matched_user_id, match_type,
                             department, program, phone_number, email, amount, status,
                             checkout_url, short_code, tshirt)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s)
                        """,
                        (
                            reference, chk["full_name"], chk["student_id"], chk["matched_user_id"],
                            chk["match_type"], chk["department"], chk["program"], chk["phone_number"],
                            chk["email"], amount, checkout_url, short_code, wants_tshirt,
                        ),
                    )
                    break
                except UniqueViolation:
                    continue
            else:
                raise HTTPException(500, "Could not allocate a receipt code, please try again")

    return RedirectResponse(checkout_url, status_code=303)


@app.get("/receipt/{reference}", response_class=HTMLResponse)
def receipt(request: Request, reference: str, background_tasks: BackgroundTasks):
    with db.pool.connection() as conn:
        row = conn.execute("SELECT * FROM dues.payments WHERE reference = %s", (reference,)).fetchone()
        if not row:
            raise HTTPException(404)

        if row["status"] == "pending":
            # The redirect back here can happen before the webhook lands, so
            # proactively ask SasuSync ourselves rather than leaving the
            # student stuck on a stale "pending" page.
            try:
                live = payments_client.get_payment(reference)
            except Exception:
                live = None

            if live and live["status"] == "successful":
                updated = conn.execute(
                    "UPDATE dues.payments SET status = 'successful', paid_at = %s, updated_at = now() "
                    "WHERE reference = %s AND status != 'successful' RETURNING *",
                    (live.get("paid_at"), reference),
                ).fetchone()
                # Whoever flips the row to successful (this page or the
                # webhook) sends the receipt; the other one finds nothing to
                # update, so the SMS still goes out exactly once.
                if updated:
                    background_tasks.add_task(fulfil_payment, updated)
                row = conn.execute("SELECT * FROM dues.payments WHERE reference = %s", (reference,)).fetchone()
            elif live and live["status"] == "failed":
                conn.execute(
                    "UPDATE dues.payments SET status = 'failed', updated_at = now() "
                    "WHERE reference = %s AND status = 'pending'",
                    (reference,),
                )
                row = conn.execute("SELECT * FROM dues.payments WHERE reference = %s", (reference,)).fetchone()

    if row["status"] == "successful":
        return templates.TemplateResponse("receipt.html", {"request": request, "payment": row})
    if row["status"] == "failed":
        return templates.TemplateResponse("failed.html", {"request": request, "payment": row})
    if row["status"] == "voided":
        raise HTTPException(410, "This payment record has been voided")
    return templates.TemplateResponse("pending.html", {"request": request, "payment": row})


def mask_name(name: str | None) -> str:
    """Anyone can type any student ID into /status, so the result shows only
    the first name and the initial of the last, enough for the student to
    recognise it as theirs without handing out full names by ID."""
    words = (name or "").split()
    if not words:
        return "this student"
    if len(words) == 1:
        return words[0]
    return f"{words[0]} {words[-1][0].upper()}."


@app.get("/status", response_class=HTMLResponse)
def status_form(request: Request):
    return templates.TemplateResponse("status.html", {"request": request})


@app.post("/status", response_class=HTMLResponse)
def status_lookup(request: Request, student_id: str = Form(...)):
    sid = student_id.strip().upper()
    if not sid:
        return templates.TemplateResponse(
            "status.html", {"request": request, "error": "Enter your student ID."}
        )

    with db.pool.connection() as conn:
        # Also catch a payment made under a different ID but matched to the
        # school record that holds this one (the diploma-to-top-up case).
        user = conn.execute("SELECT id FROM users WHERE UPPER(student_id) = %s", (sid,)).fetchone()
        paid = conn.execute(
            "SELECT * FROM dues.payments WHERE status = 'successful' "
            "AND (UPPER(student_id) = %s OR (matched_user_id IS NOT NULL AND matched_user_id = %s)) "
            "ORDER BY paid_at DESC NULLS LAST, id DESC LIMIT 1",
            (sid, user["id"] if user else None),
        ).fetchone()
        pending = None
        if not paid:
            pending = conn.execute(
                "SELECT 1 FROM dues.payments WHERE status = 'pending' AND UPPER(student_id) = %s "
                "AND created_at > now() - interval '2 hours' LIMIT 1",
                (sid,),
            ).fetchone()

    return templates.TemplateResponse(
        "status.html",
        {
            "request": request,
            "looked_up": True,
            "student_id": sid,
            "payment": paid,
            "pending": bool(pending),
            "display_name": mask_name(paid["full_name"]) if paid else None,
        },
    )


@app.get("/r/{code}")
def short_receipt_link(code: str):
    # Short, separately-random code (not the reference itself) so the SMS
    # link fits in one 160-char segment regardless of how long the domain is.
    with db.pool.connection() as conn:
        row = conn.execute("SELECT reference FROM dues.payments WHERE short_code = %s", (code,)).fetchone()
    if not row:
        raise HTTPException(404)
    return RedirectResponse(f"/receipt/{row['reference']}", status_code=302)


def fulfil_payment(payment: dict):
    link = f"{APP_BASE_URL}/r/{payment['short_code']}"
    message = f"COSSA Dues: GHS {float(payment['amount']):.2f} received. Receipt: {link}"
    if payment["tshirt"]:
        message += f" Your t-shirt is ready - contact the VP on {VP_PHONE} to collect it."
    if len(message) > 160:
        log.warning("SMS receipt for %s is %d chars — will bill as 2+ segments", payment["reference"], len(message))
    try:
        sms_client.send_sms(payment["phone_number"], message)
        with db.pool.connection() as conn:
            conn.execute("UPDATE dues.payments SET sms_sent = true WHERE reference = %s", (payment["reference"],))
    except Exception:
        log.exception("Failed to send SMS receipt for %s", payment["reference"])

    try:
        telegram_client.send_telegram(
            "✅ <b>Dues paid</b>\n"
            f"Name: {html.escape(payment['full_name'])}\n"
            f"Student ID: {html.escape(payment['student_id'])}\n"
            f"Category: {payment['match_type']}\n"
            f"Amount: GHS {float(payment['amount']):.2f}\n"
            f"T-shirt: {'yes' if payment['tshirt'] else 'no'}\n"
            f"Phone: {html.escape(payment['phone_number'])}\n"
            f"Ref: {payment['reference']}"
        )
        with db.pool.connection() as conn:
            conn.execute(
                "UPDATE dues.payments SET telegram_notified = true WHERE reference = %s", (payment["reference"],)
            )
    except Exception:
        log.exception("Failed to send Telegram notification for %s", payment["reference"])


@app.post("/webhooks/sasusync/payment")
async def sasusync_webhook(request: Request, background_tasks: BackgroundTasks):
    raw = await request.body()
    secret = os.environ.get("SASUSYNC_WEBHOOK_SECRET", "").strip()
    if not secret:
        # An empty key signs anything anyone cares to compute: a forged
        # "payment.succeeded" would mark dues as paid. Refuse everything.
        log.error("SASUSYNC_WEBHOOK_SECRET is not set - refusing payment webhooks")
        return {"status": 0}
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    signature = request.headers.get("X-Webhook-Signature", "")
    verified = hmac.compare_digest(signature, expected)

    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}
    event = payload.get("event")
    data = payload.get("data", {})
    reference = data.get("reference")

    # Logged regardless of outcome, so a future admin page has the full
    # webhook history to fall back on without any extra instrumentation.
    with db.pool.connection() as conn:
        conn.execute(
            "INSERT INTO dues.webhook_events (event, reference, verified, raw_body) VALUES (%s,%s,%s,%s)",
            (event, reference, verified, raw.decode("utf-8", "replace")),
        )

    if not verified:
        # 200 so SasuSync stops retrying a delivery that will never verify.
        return {"status": 0}
    if not reference:
        return {"status": 0}

    if event == "payment.succeeded":
        with db.pool.connection() as conn:
            updated = conn.execute(
                """
                UPDATE dues.payments
                SET status = 'successful', paid_at = %s, payer_phone = %s, payer_name = %s, updated_at = now()
                WHERE reference = %s AND status != 'successful'
                RETURNING *
                """,
                (data.get("paid_at"), data.get("payer"), data.get("payer_name"), reference),
            ).fetchone()
        if updated:
            background_tasks.add_task(fulfil_payment, updated)
    elif event == "payment.failed":
        with db.pool.connection() as conn:
            conn.execute(
                "UPDATE dues.payments SET status = 'failed', updated_at = now() "
                "WHERE reference = %s AND status = 'pending'",
                (reference,),
            )

    return {"status": 1}


@app.get("/issue", response_class=HTMLResponse)
def issue_form(request: Request):
    return templates.TemplateResponse("issue.html", {"request": request})


@app.post("/issue", response_class=HTMLResponse)
def issue_submit(
    request: Request,
    full_name: str = Form(...),
    student_id: str = Form(...),
    phone_number: str = Form(...),
    email: str = Form(""),
    category: str = Form(...),
    reason: str = Form(...),
):
    full_name = full_name.strip()
    student_id = student_id.strip()
    phone_number = phone_number.strip()
    email = email.strip() or None
    reason = reason.strip()

    with db.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO dues.issue_reports (full_name, student_id, phone_number, email, category, reason)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            (full_name, student_id, phone_number, email, category, reason),
        )

    try:
        telegram_client.send_telegram(
            "⚠️ <b>Dues issue report</b>\n"
            f"Name: {html.escape(full_name)}\n"
            f"Student ID: {html.escape(student_id)}\n"
            f"Phone: {html.escape(phone_number)}\n"
            f"Email: {html.escape(email or '-')}\n"
            f"Category: {html.escape(category)}\n"
            f"Reason: {html.escape(reason)}"
        )
    except Exception:
        log.exception("Failed to send Telegram notification for issue report from %s", student_id)

    return templates.TemplateResponse("issue_thanks.html", {"request": request})
