"""Build idempotent Google Sheets formatting requests (pure functions, no I/O).

Only formatting, column widths, row heights, freeze and hyperlinks are touched.
Values, headers, tab names and row order are never changed.
"""

# header -> (pixel width, kind). kind: text | wrap | number | ts | date | url
COLUMN_SPECS = {
    "row_key": (230, "text"),
    "date": (95, "date"),
    "ig_username": (120, "text"),
    "ig_account_id": (145, "text"),
    "media_id": (150, "text"),
    "media_type": (95, "text"),
    "media_product_type": (125, "text"),
    "caption": (300, "wrap"),
    "permalink": (260, "url"),
    "media_timestamp": (165, "ts"),
    "metric_name": (230, "text"),
    "metric_value": (105, "number"),
    "period": (80, "text"),
    "fetched_at": (165, "ts"),
}
DEFAULT_SPEC = (120, "text")
NUMBER_PATTERN = "#,##0"
HEADER_BG = {"red": 0.91, "green": 0.93, "blue": 0.96}
LINK_COLOR = {"red": 0.07, "green": 0.33, "blue": 0.80}


def row_height(headers: list[str]) -> int:
    """Fixed data-row height: room for ~2 wrapped caption lines, else one line."""
    return 42 if "caption" in headers else 21


def _rng(sheet_id, r0, r1, c0, c1):
    return {"sheetId": sheet_id, "startRowIndex": r0, "endRowIndex": r1,
            "startColumnIndex": c0, "endColumnIndex": c1}


def build_format_requests(sheet_id: int, headers: list[str], n_data_rows: int,
                          links: list[tuple[int, str]] | None = None) -> list[dict]:
    """links: (0-based sheet row index, url) for the permalink column."""
    ncols = len(headers)
    reqs = [
        {"updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount"}},
        {"repeatCell": {
            "range": _rng(sheet_id, 0, 1, 0, ncols),
            "cell": {"userEnteredFormat": {
                "textFormat": {"bold": True}, "backgroundColor": HEADER_BG,
                "wrapStrategy": "CLIP", "verticalAlignment": "MIDDLE"}},
            "fields": "userEnteredFormat(textFormat.bold,backgroundColor,wrapStrategy,verticalAlignment)"}},
    ]
    last_row = n_data_rows + 1
    for c, h in enumerate(headers):
        width, kind = COLUMN_SPECS.get(h, DEFAULT_SPEC)
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": c, "endIndex": c + 1},
            "properties": {"pixelSize": width}, "fields": "pixelSize"}})
        if n_data_rows <= 0:
            continue
        fmt = {"wrapStrategy": "WRAP" if kind == "wrap" else "CLIP", "verticalAlignment": "TOP"}
        if kind == "number":
            fmt["numberFormat"] = {"type": "NUMBER", "pattern": NUMBER_PATTERN}
            fmt["horizontalAlignment"] = "RIGHT"
        else:
            # Text format keeps IDs, dates and timestamps exactly as written.
            fmt["numberFormat"] = {"type": "TEXT"}
            fmt["horizontalAlignment"] = "LEFT"
        reqs.append({"repeatCell": {
            "range": _rng(sheet_id, 1, last_row, c, c + 1),
            "cell": {"userEnteredFormat": fmt},
            "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,numberFormat,horizontalAlignment)"}})
    if n_data_rows > 0:
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": last_row},
            "properties": {"pixelSize": row_height(headers)}, "fields": "pixelSize"}})
    if links and "permalink" in headers:
        c = headers.index("permalink")
        for r, url in links:
            # Rewrites the same string value, adding a link to it.
            reqs.append({"updateCells": {
                "range": _rng(sheet_id, r, r + 1, c, c + 1),
                "rows": [{"values": [{
                    "userEnteredValue": {"stringValue": url},
                    "userEnteredFormat": {"textFormat": {
                        "link": {"uri": url}, "underline": True, "foregroundColor": LINK_COLOR}}}]}],
                "fields": "userEnteredValue,userEnteredFormat.textFormat(link,underline,foregroundColor)"}})
    return reqs


def permalink_cells(values: list[list], headers: list[str]) -> list[tuple[int, str]]:
    """(0-based row index, url) for http(s) permalinks in the data rows."""
    if "permalink" not in headers:
        return []
    c = headers.index("permalink")
    out = []
    for i, row in enumerate(values[1:], start=1):
        url = str(row[c]) if len(row) > c else ""
        if url.startswith(("https://", "http://")):
            out.append((i, url))
    return out
