"""PHASE 8 TESTS - guarded apply with a durable ledger. All writes go to a FAKE writer
(in-memory grid); no Google Sheets call is made. Live writes are not tested here."""
import copy
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from insta_sync.errors import SheetsError
from insta_web import applier as ap
from insta_web import models as m
from insta_web import planner as pl
from insta_web.app import create_app
from insta_web.settings import Settings
from insta_web.sheet_writer import SheetsWriter, a1
from test_planner import NOW, grids, plan, world  # noqa: F401  (fixture reused: realistic plan data)

WRITES_ON = SimpleNamespace(sheets_write_enabled=True)
WRITES_OFF = SimpleNamespace(sheets_write_enabled=False)


def col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


class FakeWriter:
    """In-memory sheet. Hooks simulate edits, failures and lost writes."""

    def __init__(self):
        self.values, self.formulas = (copy.deepcopy(g) for g in grids())
        self.reads, self.writes = [], []
        self.before_read = None          # callable(self) once, before the first read
        self.fail_write = None           # SheetsError to raise on write
        self.lose_writes = False         # write "succeeds" but nothing changes
        self.fail_read_after_write = None

    def _cell(self, cell):
        mt = re.fullmatch(r"([A-Z]+)(\d+)", cell)
        return int(mt.group(2)) - 1, col_index(mt.group(1))

    def _get(self, grid, r, c):
        return grid[r][c] if r < len(grid) and c < len(grid[r]) else None

    def read_cells(self, tab, cells):
        if self.before_read:
            hook, self.before_read = self.before_read, None
            hook(self)
        if self.writes and self.fail_read_after_write:
            err, self.fail_read_after_write = self.fail_read_after_write, None
            raise err
        self.reads.append(list(cells))
        out = {}
        for c in cells:
            r, k = self._cell(c)
            v, f = self._get(self.values, r, k), self._get(self.formulas, r, k)
            out[c] = (None if v == "" else v, f if isinstance(f, str) and f.startswith("=") else None)
        return out

    def write_cells(self, tab, updates):
        if self.fail_write:
            err, self.fail_write = self.fail_write, None
            raise err
        self.writes.append(dict(updates))
        if self.lose_writes:
            return
        for c, v in updates.items():
            r, k = self._cell(c)
            self.values[r][k] = v
            self.formulas[r][k] = v

    def set(self, cell, value, formula=None):
        r, k = self._cell(cell)
        self.values[r][k] = value
        self.formulas[r][k] = formula or value


def make_test_copy(w, approved=True, **extra):
    with w["sf"]() as db:
        src = db.get(m.SheetSource, w["ids"]["source"])
        src.is_test_copy, src.protected = True, False
        if approved:  # writes need the sheet's own approval (same rule as automatic sync)
            src.sync_mode, src.write_approved_fingerprint = "write", src.header_fingerprint
        for k, v in extra.items():
            setattr(src, k, v)
        db.commit()


def proposals(w, plan_id):
    with w["sf"]() as db:
        return {f"{i.column_letter}{i.row_number}": i.proposed_value for i in db.scalars(
            select(m.WritePlanItem).where(m.WritePlanItem.plan_id == plan_id, m.WritePlanItem.decision == pl.PROPOSE))}


def run_apply(w, plan_id, writer, settings=WRITES_ON, expected=None):
    with w["sf"]() as db:
        p = db.get(m.WritePlan, plan_id)
        exp = p.counts["propose"] if expected is None else expected
        run = ap.apply_plan(db, None, p, writer, settings, expected_proposals=exp)
        return run, {e.cell: e.status for e in ap.ledger(db, run.id)}


@pytest.fixture
def ready(world):
    make_test_copy(world)
    p, _ = plan(world)
    return world, p.id, proposals(world, p.id)


# ------------------------------------------------------------------ gates
def test_blocked_unless_writes_enabled_test_copy_fresh_and_reviewed(world):
    p, _ = plan(world)
    w = FakeWriter()
    with pytest.raises(ap.ApplyBlocked, match="writes are disabled"):          # default off
        run_apply(world, p.id, w, WRITES_OFF)
    with pytest.raises(ap.ApplyBlocked, match="Writes are not allowed"):        # writes not allowed
        run_apply(world, p.id, w)
    make_test_copy(world)
    with pytest.raises(ap.ApplyBlocked, match="does not match"):                # reviewed count differs
        run_apply(world, p.id, w, expected=999)
    with world["sf"]() as db:
        db.get(m.WritePlan, p.id).created_at = NOW - timedelta(days=30)
        db.commit()
    with pytest.raises(ap.ApplyBlocked, match="older than 24 hours"):
        run_apply(world, p.id, w)
    assert w.reads == [] and w.writes == []                                     # nothing touched


def test_blocked_when_mapping_changed_after_preview(ready):
    world, pid, _ = ready
    make_test_copy(world, header_fingerprint="different", status="mapped")
    w = FakeWriter()
    with pytest.raises(ap.ApplyBlocked, match="different header/mapping"):
        run_apply(world, pid, w)
    assert w.writes == []


# ------------------------------------------------------------------ happy path, idempotency
def test_apply_writes_only_proposed_blank_cells_and_verifies(ready):
    world, pid, props = ready
    w = FakeWriter()
    before = copy.deepcopy(w.values)
    run, led = run_apply(world, pid, w)
    assert run.status == "completed" and set(led.values()) == {"verified"}
    assert w.writes == [{c: int(v) for c, v in props.items()}]                 # one batch, numbers (RAW)
    changed = {(r, c) for r, row in enumerate(w.values) for c, v in enumerate(row) if before[r][c] != v}
    assert {f"{chr(65 + c)}{r + 1}" for r, c in changed} == set(props)          # nothing else changed
    for cell in ("C7", "D7", "E7", "C8"):                                       # 0, NA, text, same value kept
        r, k = w._cell(cell)
        assert w.values[r][k] == before[r][k]


def test_reapply_is_a_no_op(ready):
    world, pid, _ = ready
    w = FakeWriter()
    run_apply(world, pid, w)
    run2, led2 = run_apply(world, pid, w)
    assert run2.status == "no_op" and led2 == {} and len(w.writes) == 1
    with world["sf"]() as db:
        assert db.get(m.WritePlan, pid).status == "applied"


# ------------------------------------------------------------------ re-read before write
def test_cells_edited_since_preview_are_never_overwritten(ready):
    world, pid, props = ready
    assert {"C2", "C6", "D8", "E8", "D9"} <= set(props)       # proposals on rows 2, 6, 8, 9
    w = FakeWriter()

    def edit(fw):
        fw.set("C2", "typed by a person")                                    # manual edit (row 2)
        fw.set("C6", 999, formula="=SUM(A1:A2)")                             # formula appeared (row 6)
        fw.set("B8", "https://www.instagram.com/p/SOMEOTHER1/")              # row 8 now a different post
    w.before_read = edit
    run, led = run_apply(world, pid, w)
    assert led["C2"] == "skipped_not_blank" and led["C6"] == "skipped_formula"
    assert led["D8"] == led["E8"] == "skipped_row_changed"                  # whole row protected
    assert led["D2"] == "verified" and led["D9"] == "verified"              # untouched cells still applied
    written = set().union(*[set(x) for x in w.writes])
    assert not written & {"C2", "C6", "D8", "E8"}
    r, k = w._cell("C2")
    assert w.values[r][k] == "typed by a person"


def test_header_change_blocks_whole_apply(ready):
    world, pid, _ = ready
    w = FakeWriter()
    w.before_read = lambda fw: fw.set("C1", "Views (lifetime)")
    run, led = run_apply(world, pid, w)
    assert run.status == "blocked" and "Header changed in C1" in run.error_summary and w.writes == []
    with world["sf"]() as db:
        assert db.get(m.SheetSource, world["ids"]["source"]).status == "drifted"


def test_value_already_present_is_not_rewritten(ready):
    world, pid, props = ready
    cell, val = sorted(props.items())[0]
    w = FakeWriter()
    w.before_read = lambda fw: fw.set(cell, int(val))
    run, led = run_apply(world, pid, w)
    assert led[cell] == "already_present" and cell not in w.writes[0]


# ------------------------------------------------------------------ failures and safe retries
def test_write_failure_then_safe_retry(ready):
    world, pid, props = ready
    w = FakeWriter()
    w.fail_write = SheetsError("Google rate limit: quota", status=429, kind="rate_limit")
    run, led = run_apply(world, pid, w)
    assert run.status == "failed" and set(led.values()) == {"failed"} and w.writes == []
    run2, led2 = run_apply(world, pid, w)
    assert run2.status == "completed" and set(led2.values()) == {"verified"} and len(w.writes) == 1


def test_interrupted_after_write_resumes_without_rewriting(ready):
    world, pid, props = ready
    w = FakeWriter()
    w.fail_read_after_write = SheetsError("network", kind="network")
    run, led = run_apply(world, pid, w)
    assert run.status == "partial" and set(led.values()) == {"written"} and len(w.writes) == 1
    run2, led2 = run_apply(world, pid, w)                     # re-read finds our values already there
    assert set(led2.values()) == {"already_present"} and len(w.writes) == 1 and run2.status == "completed"


def test_read_back_mismatch_is_reported(ready):
    world, pid, _ = ready
    w = FakeWriter()
    w.lose_writes = True
    run, led = run_apply(world, pid, w)
    assert run.status == "partial" and set(led.values()) == {"verify_failed"}


def test_ledger_is_durable_before_the_write_call(ready):
    world, pid, props = ready
    w = FakeWriter()
    seen = {}

    def write_cells(tab, updates):
        with world["sf"]() as db:                                 # separate session: committed rows only
            seen.update({e.cell: e.status for e in db.scalars(select(m.WriteLedgerEntry))})
        raise SheetsError("boom", kind="api")
    w.write_cells = write_cells
    run_apply(world, pid, w)
    assert seen and set(seen) == set(props) and set(seen.values()) == {"planned"}


# ------------------------------------------------------------------ real writer request shape (fake HTTP)
def test_sheets_writer_requests_are_raw_and_cell_scoped():
    class Sess:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kw):
            self.calls.append((method, url, kw))

            class R:
                status_code, content = 200, b"{}"

                def json(self):
                    return {"valueRanges": [{"values": [[5]]}]}
            return R()
    s = Sess()
    w = SheetsWriter("unused", "SID1234567890abcdefgh", session=s)
    w.write_cells("Bob's Tracker", {"S12": 2173})
    w.read_cells("Bob's Tracker", ["S12"])
    method, url, kw = s.calls[0]
    assert method == "POST" and url.endswith("/values:batchUpdate")
    assert kw["json"] == {"valueInputOption": "RAW", "data": [{"range": "'Bob''s Tracker'!S12", "values": [[2173]]}]}
    assert {c[0] for c in s.calls[1:]} == {"GET"} and all(c[1].endswith("values:batchGet") for c in s.calls[1:])
    assert a1("Tracker", "A1") == "'Tracker'!A1"


# ------------------------------------------------------------------ web
def csrf_of(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(c, email, role):
    c.post("/dev/login", data={"email": email, "role": role, "csrf_token": csrf_of(c.get("/dev/login").text)})
    return csrf_of(c.get("/").text)


def app_for(world, writes, writer):
    url = world["app"].state.settings.database_url
    s = Settings(app_env="development", dev_login_enabled=True, database_url=url, session_secret="s" * 40,
                 sheets_write_enabled=writes)
    return create_app(s, session_factory=world["sf"], sheets_reader_factory=lambda sid: world["reader"],
                      sheets_writer_factory=lambda sid: writer)


def test_web_apply_disabled_by_default_and_guarded(ready):
    world, pid, props = ready
    writer = FakeWriter()
    c = TestClient(app_for(world, False, writer))
    csrf = login(c, "admin@x.com", "ADMIN")
    page = c.get(f"/plans/{pid}").text
    assert "Apply is blocked" in page and "SHEETS_WRITE_ENABLED is off" in page and "Apply 6 cell" not in page
    r = c.post(f"/plans/{pid}/apply", data={"csrf_token": csrf, "expected_proposals": len(props), "reviewed": "1"})
    assert "Apply blocked" in r.text and writer.writes == []

    on = TestClient(app_for(world, True, writer))
    csrf = login(on, "admin@x.com", "ADMIN")
    assert f"Apply {len(props)} cell(s)" in on.get(f"/plans/{pid}").text
    r = on.post(f"/plans/{pid}/apply", data={"csrf_token": csrf, "expected_proposals": len(props)})
    assert "Tick the box" in r.text and writer.writes == []                        # review checkbox required
    r = on.post(f"/plans/{pid}/apply", data={"csrf_token": csrf, "expected_proposals": len(props), "reviewed": "1"},
                follow_redirects=False)
    assert r.headers["location"].startswith("/applies/")
    page = on.get(r.headers["location"]).text
    assert "completed" in page and "verified" in page and len(writer.writes) == 1

    other = TestClient(app_for(world, True, writer))
    csrf_o = login(other, "creator@x.com", "CREATOR")
    assert other.get(r.headers["location"]).status_code == 404
    assert other.post(f"/plans/{pid}/apply", data={"csrf_token": csrf_o, "expected_proposals": len(props),
                                                   "reviewed": "1"}).status_code == 404


def test_unapproved_test_copy_is_never_written(world):
    """Being a test copy is not enough: without the sheet's write approval nothing is applied."""
    p, _ = plan(world)
    make_test_copy(world, approved=False)
    w = FakeWriter()
    with pytest.raises(ap.ApplyBlocked, match="not approved for writes"):
        run_apply(world, p.id, w)
    assert w.reads == [] and w.writes == []
