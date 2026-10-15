"""The shipped test-tracker template (docs/templates/tracker_test_template.csv) must inspect
exactly like the real Tracker: post link in Q, the three 7-day fields in S/T/U, and the formula
(V) and manual (W-Y) columns protected. Its rows are labelled TEST and carry no client data."""
import csv
from pathlib import Path

from insta_web import sheet_inspect as si

TEMPLATE = Path(__file__).resolve().parents[2] / "docs" / "templates" / "tracker_test_template.csv"


def load():
    rows = list(csv.reader(TEMPLATE.open(encoding="utf-8", newline="")))
    # Sheets evaluates the V formula; with blank T/U the value grid holds an error string.
    values = [[("#DIV/0!" if str(v).startswith("=") else v) for v in r] for r in rows]
    return rows, values


def test_template_maps_like_the_real_tracker():
    formulas, values = load()
    ins = si.inspect_values(values, formulas)
    cols = {c["letter"]: c for c in ins["columns"]}
    assert ins["header_row"] == 1
    assert cols["Q"]["proposed_field"] == "live_link" and cols["Q"]["confidence"] >= 0.8
    for letter, field in (("S", "views_7d"), ("T", "reach_7d"), ("U", "engagement_7d")):
        assert cols[letter]["proposed_field"] == field and cols[letter]["confidence"] >= 0.8
        assert cols[letter]["age"] == "7d" and not cols[letter]["formula_column"]
    assert cols["V"]["formula_column"] and cols["V"]["protected_reason"]
    for letter in "WXY":
        assert cols[letter]["protected_reason"]
    assert cols["B"]["proposed_field"] == "brand"


def test_template_rows_are_labelled_test_data_without_links_or_metrics():
    formulas, _ = load()
    for r, row in enumerate(formulas[1:], start=2):
        assert row[0] == "TEST" and row[1] == "Pinecap Test" and "TEST ROW" in row[26]
        assert row[16] == ""                                  # real Reel links are pasted by a person
        assert row[18] == row[19] == row[20] == ""            # 7-day cells reserved for genuine captures
        assert row[21] == f"=(U{r}/T{r})*100"                 # same formula as the real Tracker
        assert "instagram.com" not in ",".join(row)
