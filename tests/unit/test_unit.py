"""UNIT TESTS - all HTTP is mocked. These do NOT prove the live integration."""
import pytest
import requests

from insta_sync import normalize as n
from insta_sync.config import ConfigError, parse_spreadsheet_id
from insta_sync.errors import MetaApiError, SheetsError
from insta_sync.meta_client import MetaClient, classify_error
from insta_sync.sheets import SheetsClient, col_letter, index_keys, plan_upsert

ACCT = {"id": "1784", "username": "me", "followers_count": 10}


class FakeResp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code, self._body = status, body if body is not None else {}
        self.content = b"x"
        self.text = text if text is not None else str(self._body)

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def _next(self):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return self._next()

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self._next()


# ---- keys / normalization ----
def test_key_generation():
    assert n.daily_key("1", "2026-01-01", "reach", "day") == "1|2026-01-01|reach|day"
    assert n.media_key("1", "9", "views", "lifetime") == "1|9|views|lifetime"


def test_media_rows_parse_and_missing_not_zero():
    media = {"id": "9", "media_type": "VIDEO", "media_product_type": "REELS",
             "caption": "hi", "permalink": "p", "timestamp": "t"}
    entries = [{"name": "views", "period": "lifetime", "values": [{"value": 355}]},
               {"name": "saved", "period": "lifetime", "values": [{"value": 0}]},
               {"name": "reach", "period": "lifetime", "values": []}]
    rows, missing = n.media_rows(ACCT, media, entries, "now")
    assert {r["metric_name"]: r["metric_value"] for r in rows} == {"views": 355, "saved": 0}
    assert missing == ["reach"]  # absent value is reported, not coerced to 0
    assert rows[0]["row_key"] == "1784|9|views|lifetime"
    assert rows[0]["media_product_type"] == "REELS" and rows[0]["caption"] == "hi"


def test_account_rows_total_value():
    resp = {"reach": {"data": [{"name": "reach", "period": "day", "total_value": {"value": 307}}]},
            "likes": {"data": []}}
    rows, missing = n.account_rows(ACCT, "2026-01-01", resp, "now")
    assert rows[0]["metric_value"] == 307 and rows[0]["row_key"] == "1784|2026-01-01|reach|day"
    assert missing == ["likes"]


def test_followers_row_absent():
    assert n.followers_row({"id": "1"}, "d", "t") is None
    assert n.followers_row(ACCT, "d", "t")["period"] == "snapshot"


# ---- upsert ----
def test_plan_upsert_updates_and_inserts():
    headers = ["row_key", "v"]
    existing = {"a": 2, "b": 3}
    updates, appends = plan_upsert(existing, [{"row_key": "b", "v": 1}, {"row_key": "c", "v": 2},
                                              {"row_key": "c", "v": 3}], headers, 4)
    assert updates == [(3, ["b", 1])]
    assert appends == [(4, ["c", 3])]  # duplicate incoming key: last wins, one row


def test_index_keys_reports_duplicates_and_next_row():
    idx, dups, nxt = index_keys([["row_key"], ["a"], ["b"], ["a"], []])
    assert idx == {"a": 2, "b": 3} and dups == ["a"] and nxt == 6


def test_col_letter():
    assert [col_letter(i) for i in (1, 8, 13, 26, 27)] == ["A", "H", "M", "Z", "AA"]


class FakeSheets(SheetsClient):
    """In-memory tab to test upsert idempotency without HTTP."""
    def __init__(self):
        self.sid = "sid"
        self.store = [["row_key", "v"]]

    def read_tab(self, title, headers):
        return [r[:] for r in self.store]

    def _call(self, method, url, **kw):
        for d in kw["json"]["data"]:
            row = int(d["range"].split("!A")[1].split(":")[0])
            while len(self.store) < row:
                self.store.append([])
            self.store[row - 1] = d["values"][0]
        return {}


def test_upsert_twice_creates_no_duplicates():
    s = FakeSheets()
    rows = [{"row_key": "a", "v": 1}, {"row_key": "b", "v": 2}]
    r1 = s.upsert("T", ["row_key", "v"], rows)
    r2 = s.upsert("T", ["row_key", "v"], [{"row_key": "a", "v": 9}, {"row_key": "b", "v": 2}])
    assert (r1["inserted"], r2["inserted"], r2["updated"]) == (2, 0, 2)
    assert len(s.store) == 3 and s.store[1] == ["a", 9]


def test_upsert_preserves_unrelated_rows():
    s = FakeSheets()
    s.store.append(["manual-key", "keep me"])
    s.upsert("T", ["row_key", "v"], [{"row_key": "a", "v": 1}])
    assert s.store[1] == ["manual-key", "keep me"] and s.store[2] == ["a", 1]


# ---- meta client errors ----
def meta(responses):
    return MetaClient("SECRET-TOKEN", session=FakeSession(responses), backoff=0)


def err(code, status=400, msg="m"):
    return FakeResp(status, {"error": {"code": code, "message": msg}})


@pytest.mark.parametrize("code,status,kind", [(190, 400, "invalid_token"), (10, 403, "permission"),
                                              (200, 403, "permission"), (4, 400, "rate_limit"),
                                              (100, 400, "invalid_param"), (1, 400, "api")])
def test_error_classification(code, status, kind):
    assert classify_error(status, {"code": code}) == kind
    with pytest.raises(MetaApiError) as e:
        meta([err(code, status)]).get_account("1")
    assert e.value.kind == kind


def test_token_never_in_url_or_error():
    m = meta([err(190)])
    with pytest.raises(MetaApiError) as e:
        m.get_account("1")
    assert "SECRET-TOKEN" not in str(e.value)
    url, kw = m._s.calls[0]
    assert "SECRET-TOKEN" not in url and "access_token" not in kw["params"]
    assert kw["headers"]["Authorization"] == "Bearer SECRET-TOKEN"


def test_network_error_retries_then_raises_without_leaking():
    m = meta([requests.ConnectionError("https://x?access_token=SECRET-TOKEN")] * 4)
    with pytest.raises(MetaApiError) as e:
        m.get_account("1")
    assert e.value.kind == "network" and "SECRET-TOKEN" not in str(e.value)
    assert len(m._s.calls) == 4


def test_5xx_retried_then_success():
    m = meta([FakeResp(503, {}), FakeResp(200, {"id": "1"})])
    assert m.get_account("1") == {"id": "1"}


def test_media_pagination_follows_cursor_not_next_url():
    pages = [FakeResp(200, {"data": [{"id": "1"}, {"id": "2"}],
                            "paging": {"cursors": {"after": "C"}, "next": "https://tok?access_token=X"}}),
             FakeResp(200, {"data": [{"id": "3"}], "paging": {"cursors": {"after": "D"}}})]
    m = meta(pages)
    assert [i["id"] for i in m.iter_media("a", 10)] == ["1", "2", "3"]
    assert m._s.calls[1][1]["params"]["after"] == "C"


def test_media_insights_falls_back_per_metric_on_invalid_param():
    ok = lambda name: FakeResp(200, {"data": [{"name": name, "values": [{"value": 1}]}]})
    responses = [err(100)] + [ok("reach"), err(100, msg="bad metric")] + [ok("x")] * 20
    m = meta(responses)
    entries, errors = m.get_media_insights({"id": "9", "media_product_type": "FEED"})
    assert entries[0]["name"] == "reach" and any("bad metric" in e for e in errors)


# ---- sheets errors / config ----
def sheets(responses):
    return SheetsClient("unused", "sid", session=FakeSession(responses), backoff=0)


def test_sheets_api_disabled():
    r = FakeResp(403, {"error": {"message": "Google Sheets API has not been used in project 1"}},
                 text="Google Sheets API has not been used")
    with pytest.raises(SheetsError) as e:
        sheets([r]).tab_titles()
    assert e.value.kind == "api_disabled"


def test_sheets_not_shared_and_not_found():
    with pytest.raises(SheetsError) as e:
        sheets([FakeResp(403, {"error": {"message": "caller does not have permission"}})]).tab_titles()
    assert e.value.kind == "permission"
    with pytest.raises(SheetsError) as e:
        sheets([FakeResp(404, {"error": {"message": "not found"}})]).tab_titles()
    assert e.value.kind == "not_found"


def test_header_mismatch_refuses_to_overwrite():
    s = sheets([FakeResp(200, {"sheets": [{"properties": {"title": "T"}}]}),
                FakeResp(200, {"values": [["wrong", "headers"]]})])
    with pytest.raises(SheetsError) as e:
        s.ensure_tab("T", ["row_key", "v"])
    assert e.value.kind == "header_mismatch"
    assert len(s._s.calls) == 2  # no write attempted


def test_ensure_tab_creates_and_writes_headers():
    s = sheets([FakeResp(200, {"sheets": []}), FakeResp(200, {}),
                FakeResp(200, {}), FakeResp(200, {})])
    assert s.ensure_tab("T", ["row_key", "v"]) is True
    assert s._s.calls[-1][0] == "PUT"


def test_parse_spreadsheet_id():
    sid = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    assert parse_spreadsheet_id(f"https://docs.google.com/spreadsheets/d/{sid}/edit#gid=0") == sid
    assert parse_spreadsheet_id(sid) == sid
    with pytest.raises(ConfigError):
        parse_spreadsheet_id("nope")


# ---- issue 1: explicit zero vs missing, Meta day windows ----
def test_explicit_zero_kept_missing_and_empty_not_zeroed():
    resp = {
        "reach": {"data": [{"name": "reach", "period": "day", "total_value": {"value": 0}}]},
        "views": {"data": [{"name": "views", "period": "day", "total_value": {}}]},
        "likes": {"data": [{"name": "likes", "period": "day"}]},
        "shares": {"data": []},
        "saves": {"data": [{"name": "saves", "period": "day", "total_value": {"value": None}}]},
    }
    rows, missing = n.account_rows(ACCT, "2026-10-08", resp, "now")
    assert [(r["metric_name"], r["metric_value"]) for r in rows] == [("reach", 0)]
    assert sorted(missing) == ["likes", "saves", "shares", "views"]


def test_media_none_value_is_missing():
    rows, missing = n.media_rows(ACCT, {"id": "9"}, [{"name": "views", "values": [{"value": None}]}], "t")
    assert rows == [] and missing == ["views"]


def test_report_days_use_pacific_midnight_pdt_and_pst():
    from datetime import datetime, timezone
    from insta_sync.sync import report_days
    # 2026-10-09 05:00 UTC is still 2026-10-08 in Los Angeles (PDT, UTC-7)
    days = report_days(2, datetime(2026, 10, 9, 5, tzinfo=timezone.utc))
    assert [d[0] for d in days] == ["2026-10-06", "2026-10-07"]
    label, since, until = days[-1]
    assert datetime.fromtimestamp(since, timezone.utc) == datetime(2026, 10, 7, 7, tzinfo=timezone.utc)
    assert until - since == 86400
    # Winter (PST, UTC-8) boundary, and the 25-hour DST-end day (2026-11-01)
    (_, s, _), = report_days(1, datetime(2026, 12, 2, 12, tzinfo=timezone.utc))
    assert datetime.fromtimestamp(s, timezone.utc) == datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    (_, s, u), = report_days(1, datetime(2026, 11, 2, 12, tzinfo=timezone.utc))
    assert u - s == 25 * 3600


def test_fmt_ts():
    assert n.fmt_ts("2026-09-17T17:53:05+0000") == "2026-09-17 17:53:05 UTC"
    assert n.fmt_ts("2026-09-17T19:53:05+0200") == "2026-09-17 17:53:05 UTC"
    assert n.fmt_ts("") == "" and n.fmt_ts("garbage") == "garbage"


# ---- issue 2: formatting ----
from insta_sync.formatting import build_format_requests, permalink_cells, row_height


def _kinds(reqs, key):
    return [r[key] for r in reqs if key in r]


def test_format_requests_media():
    reqs = build_format_requests(7, n.MEDIA_HEADERS, 3, [(1, "https://instagram.com/reel/x/")])
    freeze = _kinds(reqs, "updateSheetProperties")[0]
    assert freeze["properties"]["gridProperties"]["frozenRowCount"] == 1
    header = _kinds(reqs, "repeatCell")[0]
    assert header["cell"]["userEnteredFormat"]["textFormat"]["bold"] is True
    assert header["range"]["endRowIndex"] == 1
    cells = {r["range"]["startColumnIndex"]: r["cell"]["userEnteredFormat"]
             for r in _kinds(reqs, "repeatCell")[1:]}
    ci, vi = n.MEDIA_HEADERS.index("caption"), n.MEDIA_HEADERS.index("metric_value")
    assert cells[ci]["wrapStrategy"] == "WRAP"
    assert cells[vi]["numberFormat"]["type"] == "NUMBER"
    assert all(f["wrapStrategy"] == "CLIP" for c, f in cells.items() if c != ci)
    rows = [d for d in _kinds(reqs, "updateDimensionProperties") if d["range"]["dimension"] == "ROWS"]
    assert rows[0]["properties"]["pixelSize"] == row_height(n.MEDIA_HEADERS) == 42
    assert rows[0]["range"] == {"sheetId": 7, "dimension": "ROWS", "startIndex": 1, "endIndex": 4}
    link = _kinds(reqs, "updateCells")[0]
    v = link["rows"][0]["values"][0]
    assert v["userEnteredValue"]["stringValue"] == v["userEnteredFormat"]["textFormat"]["link"]["uri"]
    assert link["range"]["startColumnIndex"] == n.MEDIA_HEADERS.index("permalink")


def test_format_requests_never_touch_header_values_or_delete():
    reqs = build_format_requests(1, n.DAILY_HEADERS, 5)
    allowed = {"updateSheetProperties", "repeatCell", "updateDimensionProperties", "updateCells"}
    assert all(set(r) <= allowed for r in reqs)
    assert not _kinds(reqs, "updateCells")  # no permalink column in Daily_Account
    assert row_height(n.DAILY_HEADERS) == 21


def test_format_requests_empty_tab_and_idempotent():
    assert build_format_requests(1, n.DAILY_HEADERS, 0) == build_format_requests(1, n.DAILY_HEADERS, 0)
    assert not [d for d in _kinds(build_format_requests(1, n.DAILY_HEADERS, 0), "updateDimensionProperties")
                if d["range"]["dimension"] == "ROWS"]


def test_permalink_cells_only_urls():
    h = ["row_key", "permalink"]
    assert permalink_cells([h, ["a", "https://x"], ["b", ""], ["c"], ["d", "=evil()"]], h) == [(1, "https://x")]
