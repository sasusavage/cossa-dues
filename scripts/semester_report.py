"""End-of-semester report for the department supervisor: student population,
who has paid (and who hasn't) broken down by level and gender, collections,
expenses and the balance on hand — with charts.

Gender isn't stored anywhere in the system (not in the shared `users` table,
not in our own roster) — it's inferred from first names using common Ghanaian
naming conventions (day-names, Nii/Naa honorifics, common given names). Names
with no reliable marker are reported as "Unspecified" rather than guessed.
Level is inferred from the student ID's year prefix (227 = Level 100, down to
224-and-older = Level 400+), per the same rule the dues app itself uses to
tell freshers from continuing students.

    python scripts/semester_report.py --out ~/Desktop/COSSA_Semester_Report.pdf
"""

import argparse
import os
import re
import sys
from decimal import Decimal
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app.matching import normalize_name  # noqa: E402
from scripts.audit_report import (  # noqa: E402
    BAND, BLUE, GREEN, AMBER, RED, GRID, LOGO, TITLE, SUBTITLE, H2, NOTE, CELL, FOOTER,
    header_cell, table, ghs, EXTRA_EXPENSES,
)

CHART_COLORS = {"F": "#c0392b", "M": "#0f4c81", "U": "#9aa5b1"}
GENDER_LABELS = {"F": "Girls", "M": "Boys", "U": "Unspecified"}

DAY_FEMALE = {"AMA", "AKOSUA", "ABENA", "AKUA", "YAA", "AFUA", "AFIA", "ADWOA", "ADJOA", "ESI", "AKOSSIWA"}
DAY_MALE = {
    "KWASI", "KWESI", "KWADWO", "KWABENA", "KWAKU", "KWEKU", "YAW", "KOFI", "KWAME", "KOJO",
    "KOBBY", "KOBINA", "KOBBINA", "EKOW", "EKO", "KOMLA", "KODJO", "KODZO", "KWABLA", "KWABLAN",
    "KUUKU", "AKWASI", "KOBLAH", "KWADZO",
}
PREFIX_FEMALE = {"NAA", "MAA", "OHENEWAA", "ADJEIWAA", "BOATEMAA", "OFORIWAA", "SEKYIWAA", "OBENEWAH"}
PREFIX_MALE = {"NII", "PAPA", "PAA"}
FEMALE_NAMES = {
    "PRISCILLA", "FLORENCE", "JOSEPHINE", "RHODA", "ERICA", "LOUISA", "DIONNE", "FAUSTINA", "RICHEL", "RACHEL",
    "RACHAEL", "JASMINE", "MAAME", "CATHERINE", "GEORGINA", "ANNIE", "ISABELLA", "PRINCESS", "GABRIELA",
    "GABRIELLA", "ESTHER", "DANIELLA", "SABINA", "OLIVIA", "ROBERTA", "BEATRICE", "DORIS", "JANET", "KRISTLE",
    "DEBORAH", "CHARLOTTE", "AMARACHI", "STEPHANIE", "GLORIA", "ABISHAG", "EMMANUELLA", "TRACY", "JOY",
    "ERNESTINA", "LORENA", "RITA", "AUGUSTINA", "JESSICA", "MELISSA", "VANESSA", "KAREN", "AYISHA", "AISHA",
    "FELICITY", "NGOZI", "SARAH", "ABIGAIL", "PATIENCE", "AMBER", "HAMDALATU", "RHONDA", "REBECCA", "JUSTINA",
    "XAVIERA", "CHANTELLE", "CHANTEL", "JAYDA", "OWUSUA", "PAMELA",
}
MALE_NAMES = {
    "GABRIEL", "JOSEPH", "ISAAC", "ISAIAH", "SAMUEL", "COLLINS", "ZADOK", "SAMPSON", "SAMSON", "FRANK", "DERRICK",
    "NATHANIEL", "DANIEL", "ELVIS", "JOSHUA", "SEAN", "KELVIN", "BENJAMIN", "EMMANUEL", "DESMOND", "JACOB",
    "ERNEST", "ALBERT", "AARON", "ANDREW", "ANDREWS", "RICHARD", "EDWARD", "REGINALD", "GLENN", "STEPHEN",
    "EUGENE", "FRANCIS", "ALFRED", "ABRAHAM", "KENNETH", "ALAN", "CLIFFORD", "JOHN", "CALEB", "SETH", "ALVIN",
    "DAVID", "BRUNO", "ELISHA", "HERMINGWAY", "MARCEL", "PASCAL", "ISRAEL", "THOMAS", "MOSES", "PAUL", "JERRY",
    "MARVIN", "GEOFFREY", "ERIC", "PRINCE", "CHARLES", "GUSTAV", "EZEKIEL", "BENEDICT", "REUBEN", "PHILIP",
    "ANTHONY", "VICTOR", "SHADRACK", "JOEL", "GODWIN", "ELIEZER", "MELCHIZEDEK", "QUAYSON", "NATHAN", "GODFREY",
    "RAPHAEL", "JEREMIAH", "ELTON", "MICHAEL", "DOUGLAS", "OLIVER", "REINHARD", "ROGER", "CHRISTIAN", "GIDEON",
    "SOLOMON", "CLINTON", "UZOMA", "WISDOM", "KEITH", "JEFF", "RODNEY", "FESTUS", "JONATHAN", "GODBLESS", "BABA",
    "BRIGHT", "ELIJAH", "FREDERICK", "PHILEMON", "ALEXANDER", "LAWRENCE", "EBENEZER", "FIDELIS", "ABEDNEGO",
    "HANIF", "GILBERT", "NEHEMIAH", "NEHEMIA", "ADAMA", "WARRIS", "ROMEO", "MALIK", "ABDUL", "CHIDUBEM",
    "NICODEMUS", "BRYAN", "RONALD", "AHMED", "NESTA", "LARRY", "JASON", "FELIX", "CHRIS", "SPENCER", "HAMMOND",
    "JAMAL", "ENOCH", "EPHRAIM", "BRIAN", "JESSE", "ABEEB", "OLANREWAJU", "IKE",
}


def classify_gender(full_name: str) -> str:
    words = set(re.sub(r"[^A-Za-z\s]", " ", full_name.upper()).split())
    female_hit = bool(words & (DAY_FEMALE | PREFIX_FEMALE | FEMALE_NAMES))
    male_hit = bool(words & (DAY_MALE | PREFIX_MALE | MALE_NAMES))
    if female_hit and not male_hit:
        return "F"
    if male_hit and not female_hit:
        return "M"
    return "U"


def level_of(student_id: str) -> str:
    prefix = student_id.strip().upper()[:3]
    return {"227": "Level 100", "226": "Level 200", "225": "Level 300"}.get(prefix, "Level 400+")


LEVEL_ORDER = ["Level 100", "Level 200", "Level 300", "Level 400+"]


def fetch(conn):
    roster = conn.execute("SELECT student_id, full_name, department FROM dues.student_roster").fetchall()
    payments = conn.execute(
        "SELECT full_name, student_id, match_type, amount, paid_at, channel, tshirt "
        "FROM dues.payments WHERE status = 'successful'"
    ).fetchall()
    expenses = conn.execute("SELECT spent_at, paid_to, reason, amount FROM dues.expenses ORDER BY spent_at").fetchall()
    return roster, payments, expenses


def match_payment(student, payments_by_id, payments_by_name):
    p = payments_by_id.get(student["student_id"].upper())
    if p:
        return p
    key = frozenset(normalize_name(student["full_name"]))
    if not key:
        return None
    for words, p in payments_by_name:
        if words and (words.issubset(key) or key.issubset(words)):
            return p
    return None


def bar_chart(path, categories, series, colors_by_key, title, ylabel):
    fig, ax = plt.subplots(figsize=(6.4, 3.2), dpi=180)
    x = range(len(categories))
    bottom = [0] * len(categories)
    for key, values in series.items():
        ax.bar(x, values, bottom=bottom, label=GENDER_LABELS.get(key, key), color=colors_by_key[key], width=0.6)
        bottom = [b + v for b, v in zip(bottom, values)]
    ax.set_xticks(list(x))
    ax.set_xticklabels(categories)
    ax.set_title(title, fontsize=11, color="#0f4c81")
    ax.set_ylabel(ylabel, fontsize=9)
    ax.legend(fontsize=8, frameon=False)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def pie_chart(path, labels, values, colors_list, title):
    fig, ax = plt.subplots(figsize=(4.6, 4.0), dpi=180)
    ax.pie(values, labels=labels, autopct="%1.0f%%", colors=colors_list,
           textprops={"fontsize": 8}, wedgeprops={"edgecolor": "white", "linewidth": 1})
    ax.set_title(title, fontsize=11, color="#0f4c81")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def cumulative_chart(path, payments):
    dated = sorted((p["paid_at"].date() for p in payments if p["paid_at"]))
    if not dated:
        return False
    from collections import Counter
    daily = Counter(dated)
    days = sorted(daily)
    running = []
    total = 0
    for d in days:
        total += daily[d]
        running.append(total)
    fig, ax = plt.subplots(figsize=(6.6, 3.0), dpi=180)
    ax.plot(days, running, color="#0f4c81", linewidth=2)
    ax.fill_between(days, running, color="#0f4c81", alpha=0.12)
    ax.set_title("Cumulative payments received this semester", fontsize=11, color="#0f4c81")
    ax.set_ylabel("Students paid (cumulative)", fontsize=9)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return True


def expense_pie(path, expenses):
    totals = {}
    for e in expenses:
        key = e["paid_to"]
        totals[key] = totals.get(key, Decimal("0")) + Decimal(e["amount"])
    labels = list(totals.keys())
    values = [float(v) for v in totals.values()]
    palette = ["#0f4c81", "#1e7b34", "#b7791f", "#c0392b", "#6c5ce7", "#00897b", "#d35400", "#8e44ad"]
    colors_list = [palette[i % len(palette)] for i in range(len(labels))]
    pie_chart(path, labels, values, colors_list, "Expenses by recipient")


def build(roster, payments, expenses, out_path: Path, chart_dir: Path) -> dict:
    for r in roster:
        r["gender"] = classify_gender(r["full_name"])
        r["level"] = level_of(r["student_id"])

    payments_by_id = {p["student_id"].upper(): p for p in payments}
    payments_by_name = [(frozenset(normalize_name(p["full_name"])), p) for p in payments]

    paid_rows, unpaid_rows = [], []
    for s in roster:
        p = match_payment(s, payments_by_id, payments_by_name)
        if p:
            paid_rows.append({**s, "payment": p})
        else:
            unpaid_rows.append(s)

    expenses = sorted(list(expenses) + EXTRA_EXPENSES, key=lambda e: e["spent_at"])
    collected = sum((Decimal(p["amount"]) for p in payments), Decimal("0"))
    spent = sum((Decimal(e["amount"]) for e in expenses), Decimal("0"))
    net = collected - spent

    # Population by level & gender
    from collections import defaultdict
    pop_by_level = {lvl: {"F": 0, "M": 0, "U": 0} for lvl in LEVEL_ORDER}
    for r in roster:
        pop_by_level[r["level"]][r["gender"]] += 1

    paid_by_level = {lvl: {"F": 0, "M": 0, "U": 0} for lvl in LEVEL_ORDER}
    for r in paid_rows:
        paid_by_level[r["level"]][r["gender"]] += 1

    gender_totals = {"F": 0, "M": 0, "U": 0}
    gender_paid_totals = {"F": 0, "M": 0, "U": 0}
    for r in roster:
        gender_totals[r["gender"]] += 1
    for r in paid_rows:
        gender_paid_totals[r["gender"]] += 1

    category_counts = defaultdict(int)
    category_amounts = defaultdict(lambda: Decimal("0"))
    for p in payments:
        category_counts[p["match_type"]] += 1
        category_amounts[p["match_type"]] += Decimal(p["amount"])

    # --- charts ---
    chart_dir.mkdir(parents=True, exist_ok=True)
    pop_chart = chart_dir / "population.png"
    bar_chart(
        pop_chart, LEVEL_ORDER,
        {g: [pop_by_level[lvl][g] for lvl in LEVEL_ORDER] for g in ["M", "F", "U"]},
        CHART_COLORS, "Student population by level and gender", "Students",
    )

    paid_chart = chart_dir / "paid_vs_unpaid.png"
    pie_chart(
        paid_chart, [f"Paid ({len(paid_rows)})", f"Not yet paid ({len(unpaid_rows)})"],
        [len(paid_rows), len(unpaid_rows)], ["#1e7b34", "#c0392b"], "Paid vs. not yet paid",
    )

    gender_paid_chart = chart_dir / "gender_paid.png"
    fig, ax = plt.subplots(figsize=(6.4, 3.2), dpi=180)
    cats = ["Girls", "Boys", "Unspecified"]
    paid_vals = [gender_paid_totals["F"], gender_paid_totals["M"], gender_paid_totals["U"]]
    rest_vals = [gender_totals[g] - gender_paid_totals[g] for g in ["F", "M", "U"]]
    x = range(len(cats))
    ax.bar(x, paid_vals, label="Paid", color="#1e7b34", width=0.6)
    ax.bar(x, rest_vals, bottom=paid_vals, label="Not yet paid", color="#d8dee6", width=0.6)
    ax.set_xticks(list(x))
    ax.set_xticklabels(cats)
    ax.set_title("Paid vs. not yet paid, by gender", fontsize=11, color="#0f4c81")
    ax.set_ylabel("Students", fontsize=9)
    ax.legend(fontsize=8, frameon=False)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.tight_layout()
    fig.savefig(gender_paid_chart)
    plt.close(fig)

    cum_chart = chart_dir / "cumulative.png"
    has_cum = cumulative_chart(cum_chart, payments)

    exp_chart = chart_dir / "expenses.png"
    has_exp_chart = len(expenses) > 0
    if has_exp_chart:
        expense_pie(exp_chart, expenses)

    # --- PDF ---
    story = []
    width = A4[0] - 36 * mm

    logo = Image(str(LOGO), width=20 * mm, height=20 * mm)
    title_block = [Paragraph("COSSA Departmental Dues", TITLE), Paragraph("End-of-Semester Report", TITLE)]
    head = Table([[logo, title_block]], colWidths=[24 * mm, width - 24 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(head)
    from datetime import datetime
    story.append(Paragraph(
        "Computing Science Students' Association · Valley View University<br/>"
        f"Prepared for the Departmental Supervisor · Generated {datetime.now():%A, %d %B %Y}",
        SUBTITLE,
    ))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(
        "This semester's departmental dues activity: who we have, who has paid, what was spent, and where "
        "things stand. Gender is inferred from first names (not stored anywhere in the system) using common "
        "Ghanaian naming conventions; names with no reliable marker are reported as “Unspecified” "
        "rather than guessed. Level is inferred from each student ID's year prefix.",
        NOTE,
    ))
    story.append(Spacer(1, 4 * mm))

    story.append(Paragraph("1. Executive Summary", H2))
    summary = [
        [Paragraph("Total CS/IT students (Accra campus)", CELL), str(len(roster))],
        [Paragraph("Students who have paid", CELL), f"{len(paid_rows)} ({len(paid_rows) * 100 // len(roster)}%)"],
        [Paragraph("Students not yet paid", CELL), str(len(unpaid_rows))],
        [Paragraph("Collected (confirmed paid)", CELL),
         Paragraph(f'<font color="{GREEN.hexval()}"><b>{ghs(collected)}</b></font>', CELL)],
        [Paragraph("Expenses", CELL), ghs(spent)],
        [Paragraph("<b>Balance on hand</b>", CELL), Paragraph(f"<b>{ghs(net)}</b>", CELL)],
    ]
    story.append(table(summary, [width * 0.6, width * 0.4], header=False))
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph("2. Student Population", H2))
    story.append(Paragraph(
        f"{len(roster)} students across four levels. Girls: {gender_totals['F']}, Boys: {gender_totals['M']}, "
        f"Unspecified: {gender_totals['U']}.", CELL,
    ))
    story.append(Spacer(1, 2 * mm))
    story.append(Image(str(pop_chart), width=width, height=width * 3.2 / 6.4))
    story.append(Spacer(1, 2 * mm))
    pop_rows = [[header_cell(h) for h in ("Level", "Girls", "Boys", "Unspecified", "Total")]]
    for lvl in LEVEL_ORDER:
        c = pop_by_level[lvl]
        pop_rows.append([lvl, str(c["F"]), str(c["M"]), str(c["U"]), str(sum(c.values()))])
    pop_rows.append([
        Paragraph("<b>Total</b>", CELL), str(gender_totals["F"]), str(gender_totals["M"]),
        str(gender_totals["U"]), Paragraph(f"<b>{len(roster)}</b>", CELL),
    ])
    story.append(table(pop_rows, [width * 0.4, width * 0.15, width * 0.15, width * 0.15, width * 0.15],
                        right_cols=(1, 2, 3, 4)))
    story.append(PageBreak())

    story.append(Paragraph("3. Who Has Paid", H2))
    story.append(Image(str(paid_chart), width=width * 0.55, height=width * 0.55 * 4.0 / 4.6))
    story.append(Spacer(1, 3 * mm))
    story.append(Image(str(gender_paid_chart), width=width, height=width * 3.2 / 6.4))
    story.append(Spacer(1, 2 * mm))
    paid_rows_table = [[header_cell(h) for h in ("Level", "Girls paid", "Boys paid", "Unspecified paid", "Total paid")]]
    for lvl in LEVEL_ORDER:
        c = paid_by_level[lvl]
        paid_rows_table.append([lvl, str(c["F"]), str(c["M"]), str(c["U"]), str(sum(c.values()))])
    paid_rows_table.append([
        Paragraph("<b>Total</b>", CELL), str(gender_paid_totals["F"]), str(gender_paid_totals["M"]),
        str(gender_paid_totals["U"]), Paragraph(f"<b>{len(paid_rows)}</b>", CELL),
    ])
    story.append(table(paid_rows_table, [width * 0.4, width * 0.15, width * 0.15, width * 0.15, width * 0.15],
                        right_cols=(1, 2, 3, 4)))
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph("4. Collections by Category", H2))
    cat_rows = [[header_cell(h) for h in ("Category", "Count", "Amount (GHS)")]]
    from scripts.audit_report import CATEGORY_LABELS
    for key, count in sorted(category_counts.items(), key=lambda kv: -category_amounts[kv[0]]):
        cat_rows.append([CATEGORY_LABELS.get(key, key), str(count), f"{category_amounts[key]:,.2f}"])
    cat_rows.append([
        Paragraph("<b>Total</b>", CELL), str(sum(category_counts.values())),
        Paragraph(f"<b>{collected:,.2f}</b>", CELL),
    ])
    story.append(table(cat_rows, [width * 0.5, width * 0.2, width * 0.3], right_cols=(1, 2)))
    if has_cum:
        story.append(Spacer(1, 4 * mm))
        story.append(Image(str(cum_chart), width=width, height=width * 3.0 / 6.6))
    story.append(PageBreak())

    story.append(Paragraph("5. Expenses", H2))
    if has_exp_chart:
        story.append(Image(str(exp_chart), width=width * 0.55, height=width * 0.55 * 4.0 / 4.6))
        story.append(Spacer(1, 3 * mm))
    exp_rows = [[header_cell(h) for h in ("Date", "Paid to", "Reason", "Amount")]]
    for e in expenses:
        exp_rows.append([f"{e['spent_at']:%d %b %Y}", e["paid_to"], e["reason"], ghs(e["amount"])])
    exp_rows.append(["", "", Paragraph("<b>Total</b>", CELL), Paragraph(f"<b>{ghs(spent)}</b>", CELL)])
    story.append(table(exp_rows, [width * 0.15, width * 0.25, width * 0.4, width * 0.2], right_cols=(3,)))
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph("6. Account Summary", H2))
    final_summary = [
        [Paragraph("Collected (confirmed paid)", CELL),
         Paragraph(f'<font color="{GREEN.hexval()}"><b>{ghs(collected)}</b></font>', CELL)],
        [Paragraph("Expenses", CELL), ghs(spent)],
        [Paragraph("<b>Balance on hand</b>", CELL), Paragraph(f"<b>{ghs(net)}</b>", CELL)],
    ]
    story.append(table(final_summary, [width * 0.6, width * 0.4], header=False))

    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph("Powered by SasuSync.com in partnership with COSSA.", FOOTER))

    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
        title="COSSA End-of-Semester Report", author="COSSA",
    )
    doc.build(story)

    return {
        "total": len(roster), "paid": len(paid_rows), "unpaid": len(unpaid_rows),
        "collected": collected, "spent": spent, "net": net,
        "girls": gender_totals["F"], "boys": gender_totals["M"], "unspecified": gender_totals["U"],
        "girls_paid": gender_paid_totals["F"], "boys_paid": gender_paid_totals["M"],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=30) as conn:
        roster, payments, expenses = fetch(conn)

    chart_dir = Path(ROOT) / ".semester_report_charts"
    totals = build(roster, payments, expenses, Path(args.out).expanduser(), chart_dir)

    print(f"Wrote {args.out}")
    print(f"Total students: {totals['total']} | Paid: {totals['paid']} | Unpaid: {totals['unpaid']}")
    print(f"Girls: {totals['girls']} (paid {totals['girls_paid']}) | Boys: {totals['boys']} (paid {totals['boys_paid']})")
    print(f"Collected: {ghs(totals['collected'])}  Expenses: {ghs(totals['spent'])}  Balance: {ghs(totals['net'])}")


if __name__ == "__main__":
    main()
