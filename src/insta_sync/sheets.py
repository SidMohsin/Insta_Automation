"""Google Sheets access (service account, REST) and deterministic upsert.

Rows are matched by `row_key` (column A). Existing matches are updated in place,
new keys are written after the last used row. Nothing is ever cleared, and
values are written RAW so a caption like "=SUM(...)" stays text.
"""
import time
from urllib.parse import quote

import requests
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from .errors import SheetsError
from .formatting import build_format_requests, permalink_cells

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"


def col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def plan_upsert(existing: dict, incoming: list[dict], headers: list[str], next_row: int):
    """Pure function. existing: {row_key: sheet_row_number}. Returns
    (updates, appends): lists of (row_number, values). Duplicate incoming keys:
    last one wins. Existing duplicate keys are not touched (verify reports them)."""
    deduped = {}
    for row in incoming:
        deduped[row["row_key"]] = row
    updates, appends = [], []
    row_no = next_row
    for key, row in deduped.items():
        values = [row.get(h, "") for h in headers]
        if key in existing:
            updates.append((existing[key], values))
        else:
            appends.append((row_no, values))
            row_no += 1
    return updates, appends


def index_keys(values: list[list]):
    """values = full tab contents including header row.
    Returns ({key: row_number}, duplicate_keys, next_row)."""
    index, dups = {}, []
    for i, row in enumerate(values[1:], start=2):
        key = str(row[0]) if row else ""
        if not key:
            continue
        if key in index:
            dups.append(key)
        else:
            index[key] = i
    return index, dups, len(values) + 1


class SheetsClient:
    def __init__(self, sa_file: str, spreadsheet_id: str, *, session=None,
                 max_retries: int = 3, backoff: float = 1.0):
        self.sid = spreadsheet_id
        self._retries, self._backoff = max_retries, backoff
        if session is None:
            try:
                creds = service_account.Credentials.from_service_account_file(sa_file, scopes=SCOPES)
            except (ValueError, OSError):
                raise SheetsError("Service-account file is unreadable or not a valid key file",
                                  kind="auth") from None
            session = AuthorizedSession(creds)
        self._s = session

    def _call(self, method: str, url: str, *, params=None, json=None) -> dict:
        for attempt in range(self._retries + 1):
            try:
                r = self._s.request(method, url, params=params, json=json, timeout=60)
            except (requests.RequestException, TransportError) as e:
                if attempt < self._retries:
                    time.sleep(self._backoff * 2 ** attempt)
                    continue
                raise SheetsError(f"Network error calling Google ({type(e).__name__})",
                                  kind="network") from None
            except GoogleAuthError as e:
                raise SheetsError(f"Google authentication failed ({type(e).__name__})",
                                  kind="auth") from None
            if r.status_code in (429, 500, 502, 503) and attempt < self._retries:
                time.sleep(self._backoff * 2 ** attempt)
                continue
            if r.status_code >= 400:
                raise self._to_error(r)
            return r.json() if r.content else {}
        raise SheetsError("Network error calling Google", kind="network")

    @staticmethod
    def _to_error(r) -> SheetsError:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        msg = err.get("message", f"HTTP {r.status_code}")
        text = r.text.lower()
        if r.status_code == 403 and ("has not been used" in text or "service_disabled" in text
                                     or "is disabled" in text):
            return SheetsError(f"Google Sheets API is not enabled for the service account's "
                               f"project: {msg}", status=403, kind="api_disabled")
        if r.status_code == 403:
            return SheetsError(f"Permission denied - is the sheet shared with the service-account "
                               f"email as Editor? ({msg})", status=403, kind="permission")
        if r.status_code == 404:
            return SheetsError(f"Spreadsheet not found - check GOOGLE_SPREADSHEET_ID and that it "
                               f"is shared with the service account ({msg})", status=404,
                               kind="not_found")
        if r.status_code == 429:
            return SheetsError(f"Google rate limit: {msg}", status=429, kind="rate_limit")
        return SheetsError(f"Google Sheets API error {r.status_code}: {msg}", status=r.status_code)

    # ---- tabs ----
    def tab_titles(self) -> list[str]:
        body = self._call("GET", f"{API}/{self.sid}", params={"fields": "sheets.properties.title"})
        return [s["properties"]["title"] for s in body.get("sheets", [])]

    def ensure_tab(self, title: str, headers: list[str]) -> bool:
        """Create the tab if missing; write headers if row 1 is empty; refuse to
        proceed if row 1 holds different headers. Returns True if tab was created."""
        created = False
        if title not in self.tab_titles():
            self._call("POST", f"{API}/{self.sid}:batchUpdate",
                       json={"requests": [{"addSheet": {"properties": {"title": title}}}]})
            created = True
        last = col_letter(len(headers))
        rng = quote(f"'{title}'!A1:{last}1", safe="")
        row1 = self._call("GET", f"{API}/{self.sid}/values/{rng}").get("values", [[]])
        row1 = row1[0] if row1 else []
        if not row1:
            self._call("PUT", f"{API}/{self.sid}/values/{rng}",
                       params={"valueInputOption": "RAW"}, json={"values": [headers]})
        elif [str(c) for c in row1] != headers:
            raise SheetsError(
                f"Tab '{title}' has unexpected headers {row1!r}; expected {headers!r}. "
                f"Refusing to modify it.", kind="header_mismatch")
        return created

    # ---- rows ----
    def read_tab(self, title: str, headers: list[str]) -> list[list]:
        last = col_letter(len(headers))
        rng = quote(f"'{title}'!A:{last}", safe="")
        body = self._call("GET", f"{API}/{self.sid}/values/{rng}",
                          params={"valueRenderOption": "UNFORMATTED_VALUE"})
        return body.get("values", [])

    def upsert(self, title: str, headers: list[str], rows: list[dict]) -> dict:
        existing_vals = self.read_tab(title, headers)
        index, dups, next_row = index_keys(existing_vals)
        updates, appends = plan_upsert(index, rows, headers, next_row)
        last = col_letter(len(headers))
        data = [{"range": f"'{title}'!A{n}:{last}{n}", "values": [vals]}
                for n, vals in updates + appends]
        for i in range(0, len(data), 500):  # stay well under request-size limits
            self._call("POST", f"{API}/{self.sid}/values:batchUpdate",
                       json={"valueInputOption": "RAW", "data": data[i:i + 500]})
        return {"updated": len(updates), "inserted": len(appends),
                "existing_duplicate_keys": dups}

    def sheet_id(self, title: str) -> int:
        body = self._call("GET", f"{API}/{self.sid}",
                          params={"fields": "sheets.properties(title,sheetId)"})
        for s in body.get("sheets", []):
            if s["properties"]["title"] == title:
                return s["properties"]["sheetId"]
        raise SheetsError(f"Tab '{title}' not found", kind="not_found")

    def format_tab(self, title: str, headers: list[str]) -> int:
        """Apply idempotent formatting. Returns the number of requests sent."""
        values = self.read_tab(title, headers)
        reqs = build_format_requests(self.sheet_id(title), headers, max(0, len(values) - 1),
                                     permalink_cells(values, headers))
        for i in range(0, len(reqs), 500):
            self._call("POST", f"{API}/{self.sid}:batchUpdate", json={"requests": reqs[i:i + 500]})
        return len(reqs)

    def summarize(self, title: str, headers: list[str]) -> dict:
        values = self.read_tab(title, headers)
        index, dups, _ = index_keys(values)
        return {"rows": len(index), "keys": set(index), "duplicate_keys": dups}
