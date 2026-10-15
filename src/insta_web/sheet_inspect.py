"""Phase 5: read-only Google Sheets source inspection.

The reader authenticates with the READ-ONLY scope (spreadsheets.readonly), so it cannot
write even by mistake. It reuses the legacy SheetsClient for HTTP, retries and error
mapping (api_disabled / permission / not_found / rate_limit).

Inspection of one tab:
- header row = the row (among the first HEADER_SCAN_ROWS) with the most text-like cells
- headers normalized (case, line breaks, repeated/trailing spaces) and fingerprinted
- per column: non-empty data cells, formula cells (read with valueRenderOption=FORMULA),
  formula column flag, a few sample values
- a proposed field for each column with a confidence score; nothing is used until a
  person confirms the mapping
"""
import hashlib
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from insta_sync.errors import SheetsError
from insta_sync.sheets import API, SheetsClient, col_letter

READONLY_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
HEADER_SCAN_ROWS = 15
MAX_ROWS = 5000          # inspection reads at most this many rows per tab
MAX_COLS = 60
SAMPLES = 3
CONFIRM_THRESHOLD = 0.8  # proposals below this always need an explicit choice

# Fields the tool understands. "source" fields are read from the sheet; "metric" fields are
# candidate write targets later (Phase 7/8), each tied to a stored metric.
FIELDS = {
    "live_link": {"label": "Instagram post link", "kind": "source",
                  "synonyms": ["live link", "post link", "instagram link", "link", "permalink", "post url", "url"]},
    "brand": {"label": "Brand", "kind": "source", "synonyms": ["brand", "brands", "brand name"]},
    "content_type": {"label": "Content type", "kind": "source",
                     "synonyms": ["content type", "deliverable", "format", "post type"]},
    "publish_date": {"label": "Publish / upload date", "kind": "source",
                     "synonyms": ["uploaded date", "date of uploading", "upload date", "publish date",
                                  "posted on", "post date", "live date"]},
    "views_7d": {"label": "Views (7-day)", "kind": "metric", "metric": "views",
                 "synonyms": ["views achieved", "views (7 days ageing)", "views 7 days", "views"]},
    "reach_7d": {"label": "Reach / viewers (7-day)", "kind": "metric", "metric": "reach",
                 "synonyms": ["viewers (7 days ageing)", "viewers", "reach", "accounts reached"]},
    "engagement_7d": {"label": "Engagement (7-day)", "kind": "metric", "metric": "total_interactions",
                      "synonyms": ["engagement (7 days ageing)", "engagement", "total interactions", "interactions"]},
    "likes_7d": {"label": "Likes (7-day)", "kind": "metric", "metric": "likes", "synonyms": ["likes"]},
    "comments_7d": {"label": "Comments (7-day)", "kind": "metric", "metric": "comments", "synonyms": ["comments"]},
    "shares_7d": {"label": "Shares (7-day)", "kind": "metric", "metric": "shares", "synonyms": ["shares"]},
    "saves_7d": {"label": "Saves (7-day)", "kind": "metric", "metric": "saved", "synonyms": ["saves", "saved"]},
}
IGNORE = "ignore"


def normalize_header(text) -> str:
    s = str(text or "").replace(" ", " ")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def header_fingerprint(headers: list[str]) -> str:
    norm = "|".join(normalize_header(h) for h in headers)
    return hashlib.sha256(norm.encode()).hexdigest()


def parse_spreadsheet_ref(value: str) -> str:
    v = (value or "").strip()
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", v)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", v):
        return v
    raise ValueError("Not a Google Sheets URL or spreadsheet ID")


def _texty(v) -> bool:
    if v is None:
        return False
    s = str(v).strip()
    if not s or s.startswith(("http://", "https://", "=")):
        return False
    return not re.fullmatch(r"[-+]?\d+(\.\d+)?%?", s)


def detect_header_row(rows: list[list]) -> int:
    """0-based index of the most header-like row among the first HEADER_SCAN_ROWS."""
    best, best_score = 0, -1
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        score = sum(_texty(v) for v in row)
        if score > best_score:
            best, best_score = i, score
    return best


def propose_field(header: str) -> tuple[str, float]:
    """-> (field key or IGNORE, confidence 0..1)."""
    h = normalize_header(header)
    if not h:
        return IGNORE, 0.0
    best, conf = IGNORE, 0.0
    for key, spec in FIELDS.items():
        for syn in spec["synonyms"]:
            if h == syn:
                c = 1.0
            elif h.startswith(syn) or syn in h:
                c = 0.8 if len(syn) >= 6 else 0.6
            else:
                tokens = set(syn.split())
                c = 0.5 * len(tokens & set(h.split())) / len(tokens) if tokens else 0
            if c > conf:
                best, conf = key, c
    return (best, round(conf, 2)) if conf >= 0.5 else (IGNORE, 0.0)


METRIC_AGE = "7d"  # every metric field in FIELDS is a 7-day (milestone) value

_AGE_PATTERNS = [
    (re.compile(r"\b(7|seven)\s*-?\s*days?\b"), "7d"),
    (re.compile(r"\b(1|one)\s*-?\s*weeks?\b"), "7d"),
    (re.compile(r"\b(1|one)\s*-?\s*months?\b"), "1m"),
    (re.compile(r"\b(\d+)\s*-?\s*months?\b"), "m"),   # other month counts -> "<n>m"
    (re.compile(r"\b(\d+)\s*-?\s*days?\b"), "d"),     # other day counts -> "<n>d"
]
# Metrics the Meta API does not provide (or that are derived ratios kept by the team).
_MANUAL_METRIC = re.compile(r"hook\s*rate|retention|completion\s*(rate|%|ratio)|skip\s*rate|\ber\s*%|"
                            r"engagement\s*%|engagement\s*rate|rate\s*%")


def detect_age(header) -> str | None:
    """Measurement age stated in a header: '7d', '1m', '<n>d', or None if not stated."""
    h = normalize_header(header)
    for rx, age in _AGE_PATTERNS:
        hit = rx.search(h)
        if hit:
            return age if age in ("7d", "1m") else f"{hit.group(1)}{age}"
    return None


# Test-only columns refreshed by the hourly test sync (hourly_test.py); never mappable.
# Lifetime = cumulative totals at the latest capture. "Change since previous capture" = difference
# between two lifetime captures (NOT activity during the last hour; Meta data can lag up to 48 h).
HOURLY_TEST_HEADERS = {
    "lifetime views (latest)": "views",
    "lifetime reach (latest, estimated)": "reach",
    "lifetime interactions (latest)": "total_interactions",
    "lifetime captured at (utc)": "captured_at",
    "views change since previous capture": "views_change",
    "interactions change since previous capture": "interactions_change",
    "previous capture at (utc)": "previous_captured_at",
}


def manual_metric_reason(header) -> str | None:
    h = normalize_header(header)
    if h in HOURLY_TEST_HEADERS:
        return "hourly test column: written only by the hourly test sync (lifetime values and changes)"
    if _MANUAL_METRIC.search(h):
        return "manual metric (not available from the Instagram API): never filled by the tool"
    return None


@dataclass
class ColumnInfo:
    index: int               # 0-based
    letter: str
    header: str
    normalized: str
    non_empty: int = 0
    formulas: int = 0
    formula_column: bool = False
    samples: list = field(default_factory=list)
    proposed_field: str = IGNORE
    confidence: float = 0.0
    needs_confirmation: bool = True
    age: str | None = None              # measurement age stated in the header ('7d', '1m', ...)
    protected_reason: str | None = None  # set -> the column can never be mapped
    note: str | None = None              # ambiguity shown to the reviewer


def inspect_values(values: list[list], formulas: list[list]) -> dict:
    """Pure inspection of a tab's value grid and formula grid (same shape, row-major)."""
    hdr = detect_header_row(values)
    headers = [str(x) for x in (values[hdr] if hdr < len(values) else [])]
    ncols = min(MAX_COLS, max([len(headers)] + [len(r) for r in values[hdr + 1:hdr + 200]] or [0]))
    headers += [""] * (ncols - len(headers))
    cols = []
    for c in range(ncols):
        info = ColumnInfo(index=c, letter=col_letter(c + 1), header=headers[c], normalized=normalize_header(headers[c]))
        for r in range(hdr + 1, len(values)):
            v = values[r][c] if c < len(values[r]) else None
            f = formulas[r][c] if r < len(formulas) and c < len(formulas[r]) else None
            if v not in (None, ""):
                info.non_empty += 1
                if len(info.samples) < SAMPLES:
                    info.samples.append(str(v)[:60])
            if isinstance(f, str) and f.startswith("="):
                info.formulas += 1
        info.formula_column = info.formulas > 0 and info.formulas >= 0.5 * max(info.non_empty, 1)
        info.age = detect_age(info.header)
        info.protected_reason = manual_metric_reason(info.header)
        if info.formula_column and not info.protected_reason:
            info.protected_reason = "formula column: calculated by the sheet, never written"
        field_, conf = propose_field(info.header)
        if info.protected_reason:
            field_, conf = IGNORE, 0.0
        elif field_ in FIELDS and FIELDS[field_]["kind"] == "metric" and info.age != METRIC_AGE:
            label = FIELDS[field_]["label"]
            if info.age is None:
                info.note = (f"Looks like '{label}' but the header states no measurement age; choose a "
                             f"7-day field only if this column really holds values at 7 days.")
            else:
                info.note = (f"Header states a {info.age} measurement age; it cannot receive 7-day values.")
            field_, conf = IGNORE, 0.0
        info.proposed_field, info.confidence = field_, conf
        cols.append(info)
    # The same field proposed for several columns is ambiguous: keep the best, demote the rest.
    for key in {c.proposed_field for c in cols if c.proposed_field != IGNORE}:
        same = sorted([c for c in cols if c.proposed_field == key], key=lambda c: (-c.confidence, c.index))
        for c in same[1:]:
            c.confidence = min(c.confidence, 0.5)
    for c in cols:
        c.needs_confirmation = (c.proposed_field == IGNORE or c.confidence < CONFIRM_THRESHOLD
                                or c.formula_column or bool(c.note))
    return {"header_row": hdr + 1, "data_rows": max(0, len(values) - hdr - 1),
            "headers": headers, "fingerprint": header_fingerprint(headers),
            "columns": [asdict(c) for c in cols]}


class SheetsReader(SheetsClient):
    """Read-only Sheets access (read-only OAuth scope)."""

    def __init__(self, sa_file: str, spreadsheet_id: str, *, session=None):
        if session is None:
            if not sa_file:
                raise SheetsError("GOOGLE_SERVICE_ACCOUNT_FILE is not set", kind="auth")
            try:
                creds = service_account.Credentials.from_service_account_file(sa_file, scopes=READONLY_SCOPES)
            except (ValueError, OSError):
                raise SheetsError("Service-account file is unreadable or not a valid key file",
                                  kind="auth") from None
            session = AuthorizedSession(creds)
        super().__init__(sa_file, spreadsheet_id, session=session)

    def metadata(self) -> dict:
        body = self._call("GET", f"{API}/{self.sid}", params={
            "fields": "properties.title,sheets.properties(title,sheetId,gridProperties(rowCount,columnCount))"})
        return {"title": body.get("properties", {}).get("title", ""),
                "tabs": [{"title": s["properties"]["title"],
                          "rows": s["properties"].get("gridProperties", {}).get("rowCount"),
                          "cols": s["properties"].get("gridProperties", {}).get("columnCount")}
                         for s in body.get("sheets", [])]}

    def read_grid(self, tab: str, render: str, rows: int = MAX_ROWS, cols: int = MAX_COLS) -> list[list]:
        rng = quote(f"'{tab}'!A1:{col_letter(cols)}{rows}", safe="")
        return self._call("GET", f"{API}/{self.sid}/values/{rng}",
                          params={"valueRenderOption": render, "majorDimension": "ROWS"}).get("values", [])

    def inspect_tab(self, tab: str) -> dict:
        values = self.read_grid(tab, "UNFORMATTED_VALUE")
        formulas = self.read_grid(tab, "FORMULA")
        return inspect_values(values, formulas)

    # Explicitly unavailable: this reader must never write.
    def upsert(self, *a, **k):  # pragma: no cover - guard
        raise SheetsError("SheetsReader is read-only", kind="api")

    ensure_tab = format_tab = upsert
