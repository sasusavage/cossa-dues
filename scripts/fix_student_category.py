"""Correct a student's category (fresher vs continuing) — either before they
pay, or on a payment already logged with the wrong one.

Always adds/updates a `dues.manual_overrides` row for the student, so the
next time they check (or anyone looks them up) they're found as continuing
without needing this fix again. If they already have a successful payment
on file, also relabels it so reports stop counting them under the wrong
category. It never changes the amount on file — that's real money already
collected/recorded; only the category tag.

Also makes sure the student is in `dues.student_roster` — a student can be
correctly tagged in `dues.payments` via this script yet still be invisible
to population/register reports if they were never seeded into the roster
(e.g. missing from both `users` and the last faculty register import).

    # Student hasn't paid yet, just isn't in the voting-system `users` table
    # as continuing (so /pay would've called them a fresher):
    python scripts/fix_student_category.py \\
        --student-id 225IT02000000 --full-name "Jane Doe" --category continuing

    # Already paid, but got logged as a fresher by mistake:
    python scripts/fix_student_category.py \\
        --student-id 225IT02000000 --full-name "Jane Doe" --category continuing \\
        --note "Confirmed continuing student, missing from users table"
"""

import argparse
import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

CONTINUING_AMOUNT = float(os.environ.get("DUES_AMOUNT_CONTINUING", "50"))
FRESHER_AMOUNT = float(os.environ.get("DUES_AMOUNT_FRESHER", "100"))
TSHIRT_AMOUNT = float(os.environ.get("TSHIRT_AMOUNT", "55"))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--student-id", required=True)
    parser.add_argument("--full-name", required=True, help="name as it should be recorded going forward")
    parser.add_argument("--category", choices=["continuing", "fresher"], required=True,
                         help="the correct category")
    parser.add_argument("--note", default=None, help="why this student needed a manual override")
    args = parser.parse_args()

    student_id = args.student_id.strip()
    full_name = args.full_name.strip()
    sid_upper = student_id.upper()
    department = "CS" if "CS" in sid_upper else ("IT" if "IT" in sid_upper else None)

    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=30) as conn:
        if department:
            in_roster = conn.execute(
                "SELECT 1 FROM dues.student_roster WHERE UPPER(student_id) = %s", (sid_upper,),
            ).fetchone()
            if not in_roster:
                conn.execute(
                    "INSERT INTO dues.student_roster (student_id, full_name, department, source) "
                    "VALUES (%s,%s,%s,'manual_fix') ON CONFLICT (student_id) DO NOTHING",
                    (student_id, full_name, department),
                )
                print(f"Added {full_name} ({student_id}) to the student roster — they were missing from it.")
        else:
            print(f"NOTE: couldn't tell CS from IT in {student_id} — not added to the roster; add by hand if needed.")

        if args.category == "continuing":
            override = conn.execute(
                """
                INSERT INTO dues.manual_overrides (student_id, full_name, note)
                VALUES (%s, %s, %s)
                ON CONFLICT (UPPER(student_id)) DO UPDATE
                    SET full_name = EXCLUDED.full_name, note = EXCLUDED.note
                RETURNING id
                """,
                (student_id, full_name, args.note),
            ).fetchone()
            print(f"Manual override in place (id {override['id']}): {full_name} ({student_id}) -> continuing.")
        else:
            deleted = conn.execute(
                "DELETE FROM dues.manual_overrides WHERE UPPER(student_id) = %s RETURNING id",
                (sid_upper,),
            ).fetchall()
            if deleted:
                print(f"Removed {len(deleted)} manual override row(s) for {student_id}.")
            else:
                print(f"No manual override existed for {student_id} (nothing to remove).")

        payment = conn.execute(
            "SELECT reference, match_type, amount, tshirt, status FROM dues.payments "
            "WHERE UPPER(student_id) = %s AND status = 'successful'",
            (sid_upper,),
        ).fetchone()

        if not payment:
            print(f"{full_name} ({student_id}) has no successful payment yet — "
                  f"they'll be correctly categorised as {args.category} next time they check/pay.")
            return

        new_match_type = "continuing_override" if args.category == "continuing" else "fresher"
        if payment["match_type"] == new_match_type:
            print(f"Payment {payment['reference']} is already tagged {new_match_type} — nothing to change.")
            return

        conn.execute(
            "UPDATE dues.payments SET match_type = %s, updated_at = now() WHERE reference = %s",
            (new_match_type, payment["reference"]),
        )
        print(f"Relabelled payment {payment['reference']}: {payment['match_type']} -> {new_match_type}.")

        base = CONTINUING_AMOUNT if args.category == "continuing" else FRESHER_AMOUNT
        expected = base + (TSHIRT_AMOUNT if (args.category == "continuing" and payment["tshirt"]) else 0)
        paid = float(payment["amount"])
        if abs(paid - expected) > 0.01:
            print(f"NOTE: they paid GHS {paid:.2f}, which doesn't match the GHS {expected:.2f} a "
                  f"{args.category} {'with' if payment['tshirt'] else 'without'} a t-shirt would owe. "
                  f"Amount on file left unchanged — square up any difference with them directly.")


if __name__ == "__main__":
    main()
