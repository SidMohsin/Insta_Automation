"""Phase 8: minimal Google Sheets cell reader/writer for guarded apply.

Uses the legacy SheetsClient (service account, read-write scope, retries on 429/5xx, error
mapping). Only two operations exist: read specific cells (values + formulas) and write
specific cells with valueInputOption=RAW (so text can never become a formula). There is no
range clearing, row insertion, formatting or tab creation here.
"""
from insta_sync.sheets import API, SheetsClient


def a1(tab: str, cell: str) -> str:
    return "'" + tab.replace("'", "''") + "'!" + cell


class SheetsWriter(SheetsClient):
    def _batch_get(self, tab: str, cells: list[str], render: str) -> dict:
        if not cells:
            return {}
        body = self._call("GET", f"{API}/{self.sid}/values:batchGet",
                          params={"ranges": [a1(tab, c) for c in cells], "valueRenderOption": render,
                                  "majorDimension": "ROWS"})
        out = {}
        for cell, vr in zip(cells, body.get("valueRanges", [])):
            vals = vr.get("values") or []
            out[cell] = vals[0][0] if vals and vals[0] else None
        return out

    def read_cells(self, tab: str, cells: list[str]) -> dict:
        """-> {cell: (value, formula_or_None)} for the given A1 cells."""
        values = self._batch_get(tab, cells, "UNFORMATTED_VALUE")
        formulas = self._batch_get(tab, cells, "FORMULA")
        return {c: (values.get(c), formulas.get(c) if isinstance(formulas.get(c), str)
                    and formulas[c].startswith("=") else None) for c in cells}

    def write_cells(self, tab: str, updates: dict) -> None:
        """updates: {cell: value}. RAW input; idempotent (re-sending sets the same values)."""
        if not updates:
            return
        self._call("POST", f"{API}/{self.sid}/values:batchUpdate",
                   json={"valueInputOption": "RAW",
                         "data": [{"range": a1(tab, c), "values": [[v]]} for c, v in updates.items()]})

    # ---- structure helpers used only by "Add missing columns" (never touch existing cells)
    def _tab_props(self, tab: str) -> dict:
        body = self._call("GET", f"{API}/{self.sid}", params={"fields": "sheets.properties"})
        for sh in body.get("sheets", []):
            if sh["properties"]["title"] == tab:
                return sh["properties"]
        raise KeyError(tab)

    def prepare_columns(self, tab: str, needed_columns: int, header_row: int, format_from_col: int,
                        first_new_col: int, last_new_col: int) -> None:
        """Grow the grid to `needed_columns` if smaller, then copy the header cell format of
        column `format_from_col` (0-based) onto the new header cells. No values are written."""
        props = self._tab_props(tab)
        sid, have = props["sheetId"], props["gridProperties"]["columnCount"]
        reqs = []
        if have < needed_columns:
            reqs.append({"appendDimension": {"sheetId": sid, "dimension": "COLUMNS", "length": needed_columns - have}})
        reqs.append({"copyPaste": {
            "source": {"sheetId": sid, "startRowIndex": header_row - 1, "endRowIndex": header_row,
                       "startColumnIndex": format_from_col, "endColumnIndex": format_from_col + 1},
            "destination": {"sheetId": sid, "startRowIndex": header_row - 1, "endRowIndex": header_row,
                            "startColumnIndex": first_new_col, "endColumnIndex": last_new_col + 1},
            "pasteType": "PASTE_FORMAT"}})
        self._call("POST", f"{API}/{self.sid}:batchUpdate", json={"requests": reqs})
