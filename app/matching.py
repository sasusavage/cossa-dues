import re
from dataclasses import dataclass
from typing import Optional

USER_FIELDS = "id, student_id, surname, firstname, othernames, username, department, program"


def normalize_name(name: str) -> set:
    name = name.upper()
    name = re.sub(r"[^A-Z\s]", " ", name)
    return {w for w in name.split() if w}


def _db_name_words(row: dict) -> set:
    # Most rows have surname/firstname/othernames split out, but a batch of
    # accounts only ever got a full name in `username` — fall back to that
    # rather than treating them as nameless (they're real continuing
    # students, just missing the split fields).
    parts = " ".join(p for p in [row.get("surname"), row.get("firstname"), row.get("othernames")] if p)
    words = normalize_name(parts)
    if not words and row.get("username"):
        words = normalize_name(row["username"])
    return words


FRESHER_ID_PREFIX = "227"  # this year's intake; every other prefix is a continuing student


@dataclass
class MatchResult:
    kind: str  # "continuing_exact" | "continuing_name_only" | "continuing_override" | "continuing_by_id" | "fresher" | "ambiguous"
    user: Optional[dict] = None


def find_match(conn, full_name: str, student_id: str) -> MatchResult:
    """
    Looks the student up in the existing (shared, read-only) `users` table.

    - Exact match on student_id, and the submitted name contains every word
      of the school's name on file -> continuing_exact.
    - No id match, but exactly one user's name is fully contained in the
      submitted name -> continuing_name_only (the diploma-to-top-up case,
      where the student's ID changed but they're the same person).
    - More than one name-only candidate -> ambiguous; routed to the manual
      issue form rather than guessing which record is theirs.
    - Not found in `users` at all, but an admin has vouched for this
      student_id in dues.manual_overrides -> continuing_override.
    - Still no match, but the student ID's year prefix isn't this year's
      intake (not FRESHER_ID_PREFIX) -> continuing_by_id. Every intake
      year except the current one is a continuing student, regardless of
      whether they ever made it into `users`.
    - No match at all, and the ID is this year's intake -> fresher.
    """
    sid = student_id.strip().upper()
    input_words = normalize_name(full_name)

    row = conn.execute(
        f"SELECT {USER_FIELDS} FROM users WHERE UPPER(student_id) = %s", (sid,)
    ).fetchone()

    if row:
        db_words = _db_name_words(row)
        if db_words and db_words.issubset(input_words):
            return MatchResult("continuing_exact", row)

    rows = conn.execute(f"SELECT {USER_FIELDS} FROM users").fetchall()
    candidates = [r for r in rows if _db_name_words(r) and _db_name_words(r).issubset(input_words)]

    if len(candidates) == 1:
        return MatchResult("continuing_name_only", candidates[0])
    if len(candidates) > 1:
        return MatchResult("ambiguous")

    override = conn.execute(
        "SELECT full_name FROM dues.manual_overrides WHERE UPPER(student_id) = %s", (sid,)
    ).fetchone()
    if override:
        override_words = normalize_name(override["full_name"])
        if override_words and override_words.issubset(input_words):
            return MatchResult("continuing_override", {"id": None, "department": None, "program": None})

    if not sid.startswith(FRESHER_ID_PREFIX):
        return MatchResult("continuing_by_id")

    return MatchResult("fresher")
