"""Phase 5/6 services: connect a sheet (read-only), inspect, confirm mapping, scan links.

All Google access goes through a reader created by `reader_factory(spreadsheet_id)`
(SheetsReader with the read-only scope in production; fakes in tests). Nothing here
writes to any spreadsheet.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from insta_sync.errors import SheetsError

from . import links as lk
from . import models as m
from . import sheet_inspect as si
from .db import utcnow


class SourceError(Exception):
    pass


METRIC_FIELDS = {k for k, v in si.FIELDS.items() if v["kind"] == "metric"}   # 7-day fields
LIVE_FIELDS = si.LIVE_FIELDS                                                    # lifetime / change fields
WRITE_FIELDS = METRIC_FIELDS | LIVE_FIELDS
REQUIRED_FIELDS = ("live_link",)
DEFAULT_NEW_WINDOW = "30d"   # new sheets: the "7-day" columns hold the value at 30 days (Dabur practice)
WRITES_NOT_ALLOWED = ("Writes are not allowed for this sheet. A manager must turn on "
                      "\"Allow writes to this sheet\" on its page first.")


def validate_access(reader) -> dict:
    """Read spreadsheet metadata (title + tabs). Raises SheetsError with a clear kind."""
    return reader.metadata()


def create_source(db: Session, user: m.User, client_id: int, spreadsheet_id: str, title: str, tab: str,
                  reader, *, allow_writes: bool = False) -> m.SheetSource:
    """Connect a tab. New sheets are read-only; `allow_writes` exists for tests and scripts
    (the website never sets it: a manager turns writes on later on the sheet's page).
    New sheets fill their "7-day" columns with the value at 30 days (changeable per sheet) and
    write milestone values automatically once writes are allowed and approved."""
    if db.scalar(select(m.SheetSource).where(m.SheetSource.spreadsheet_id == spreadsheet_id,
                                             m.SheetSource.tab_name == tab)):
        raise SourceError("This tab is already connected.")
    src = m.SheetSource(client_id=client_id, spreadsheet_id=spreadsheet_id, spreadsheet_title=title[:300],
                        tab_name=tab, inspection={}, status="unmapped", protected=not allow_writes,
                        is_test_copy=False, created_by_user_id=user.id,
                        plan_settings={"window": DEFAULT_NEW_WINDOW}, auto_write_7d=True)
    db.add(src)
    db.flush()
    inspect_source(db, src, reader)
    return src


def inspect_source(db: Session, src: m.SheetSource, reader) -> m.SheetSource:
    """(Re)read the tab read-only. If confirmed mappings exist and the header fingerprint
    changed, the source is marked 'drifted' and must be re-confirmed before use."""
    try:
        result = reader.inspect_tab(src.tab_name)
    except SheetsError as e:
        src.status, src.last_error = "error", str(e)[:500]
        db.commit()
        raise
    has_mapping = db.scalar(select(m.ColumnMapping.id).where(m.ColumnMapping.source_id == src.id).limit(1))
    previous = src.header_fingerprint
    src.inspection, src.header_row = result, result["header_row"]
    src.inspected_at, src.last_error = utcnow(), None
    if has_mapping and previous and previous != result["fingerprint"]:
        src.status = "drifted"
    elif not has_mapping:
        src.status, src.header_fingerprint = "unmapped", result["fingerprint"]
    db.commit()
    return src


def confirm_mapping(db: Session, user: m.User, src: m.SheetSource, choices: dict[int, str]) -> list[m.ColumnMapping]:
    """choices: {column_index: field or 'ignore'} for every column the user reviewed."""
    insp = src.inspection or {}
    cols = {c["index"]: c for c in insp.get("columns", [])}
    if not cols:
        raise SourceError("Inspect the sheet before confirming a mapping.")
    chosen = {i: f for i, f in choices.items() if f and f != si.IGNORE}
    unknown = [f for f in chosen.values() if f not in si.FIELDS]
    if unknown:
        raise SourceError(f"Unknown field(s): {', '.join(unknown)}")
    if len(set(chosen.values())) != len(chosen):
        raise SourceError("Each field can be mapped to only one column.")
    for f in REQUIRED_FIELDS:
        if f not in chosen.values():
            raise SourceError(f"Map a column to '{si.FIELDS[f]['label']}' (required).")
    for i, f in chosen.items():
        if i not in cols:
            raise SourceError(f"Column {i} does not exist in the inspected sheet.")
        c = cols[i]
        if f in WRITE_FIELDS and c["formula_column"]:
            raise SourceError(f"Column {c['letter']} contains formulas and cannot receive metric values.")
        if f in LIVE_FIELDS and c.get("age") is not None:
            raise SourceError(f"Column {c['letter']} states a {c['age']} measurement age and cannot receive "
                              f"lifetime/change values ({si.FIELDS[f]['label']}).")
        if c.get("protected_reason"):
            raise SourceError(f"Column {c['letter']} ({c['header'].strip()}) is protected: {c['protected_reason']}.")
        age = c.get("age")
        if f in METRIC_FIELDS and not si.age_fits(f, age, (src.plan_settings or {}).get("window") or "7d"):
            raise SourceError(f"Column {c['letter']} states a {age} measurement age and cannot receive "
                              f"{si.FIELDS[f]['label']} values.")
    for old in db.scalars(select(m.ColumnMapping).where(m.ColumnMapping.source_id == src.id)):
        db.delete(old)
    db.flush()
    rows = []
    for i, f in sorted(chosen.items()):
        c = cols[i]
        rows.append(m.ColumnMapping(source_id=src.id, column_index=i, column_letter=c["letter"],
                                    header=c["header"][:500], field=f,
                                    write_policy=("fill_if_empty" if f in METRIC_FIELDS else
                                                  "managed" if f in LIVE_FIELDS else "never"),
                                    confidence=c["confidence"] if c["proposed_field"] == f else 0.0,
                                    confirmed_by_user_id=user.id))
    db.add_all(rows)
    src.header_fingerprint, src.status = insp["fingerprint"], "mapped"
    db.commit()
    return rows


def mappings(db: Session, source_id: int) -> dict[str, m.ColumnMapping]:
    return {x.field: x for x in db.scalars(select(m.ColumnMapping).where(m.ColumnMapping.source_id == source_id))}


def scan_links(db: Session, user: m.User | None, src: m.SheetSource, reader) -> m.LinkScan:
    """Read the tab (read-only), stop if the header changed since the mapping was confirmed,
    then give every non-empty link cell exactly one status."""
    if src.status != "mapped":
        raise SourceError("Confirm the column mapping before scanning links.")
    maps = mappings(db, src.id)
    values = reader.read_grid(src.tab_name, "UNFORMATTED_VALUE")
    hdr = (src.header_row or 1) - 1
    headers = [str(x) for x in (values[hdr] if hdr < len(values) else [])]
    width = len((src.inspection or {}).get("headers", headers))
    headers += [""] * max(0, width - len(headers))
    if si.header_fingerprint(headers[:width]) != src.header_fingerprint:
        src.status = "drifted"
        db.commit()
        raise SourceError("The sheet's header row changed since the mapping was confirmed. "
                          "Re-inspect and confirm the mapping again.")
    li, bi = maps["live_link"].column_index, (maps["brand"].column_index if "brand" in maps else None)
    rows = []
    for r in range(hdr + 1, len(values)):
        row = values[r]
        link = row[li] if li < len(row) else ""
        if str(link or "").strip() == "":
            continue
        brand = row[bi] if bi is not None and bi < len(row) else ""
        rows.append((r + 1, link, brand))
    results = lk.match_rows(db, src.client_id, rows)
    scan = m.LinkScan(source_id=src.id, header_fingerprint=src.header_fingerprint, counts=lk.summarize(results),
                      created_by_user_id=user.id if user else None)
    db.add(scan)
    db.flush()
    db.add_all([m.PostLink(scan_id=scan.id, row_number=x.row, raw_url=x.raw_url, normalized_url=x.normalized_url,
                           shortcode=x.shortcode, kind=x.kind, status=x.status, media_id=x.media_id,
                           account_id=x.account_id, brand_in_sheet=x.brand_in_sheet,
                           brand_mismatch=x.brand_mismatch, duplicate=x.duplicate,
                           detail="; ".join([x.detail] + x.flags if x.detail else x.flags)) for x in results])
    db.commit()
    return scan


def latest_scan(db: Session, source_id: int) -> m.LinkScan | None:
    return db.scalar(select(m.LinkScan).where(m.LinkScan.source_id == source_id)
                     .order_by(m.LinkScan.id.desc()).limit(1))


def scan_links_rows(db: Session, scan_id: int, status: str | None = None) -> list[m.PostLink]:
    q = select(m.PostLink).where(m.PostLink.scan_id == scan_id).order_by(m.PostLink.row_number)
    if status:
        q = q.where(m.PostLink.status == status)
    return list(db.scalars(q))
