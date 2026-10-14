"""Phase 6: Instagram link parsing and matching to indexed media.

Every link gets exactly ONE status:
  matched                 shortcode found on exactly one connected account of this client
  other_client            found, but on an account belonging to a different client (never linked)
  ambiguous               found on more than one connected account (never auto-assigned)
  index_incomplete        not found, and some enabled account of this client has no complete scan
  not_found               not found in any connected account (third-party/collab/unauthorized post)
  unsupported_url         Instagram URL that is not a post (profile, story, highlight, ...)
  external_link           a URL that is not Instagram (Drive, YouTube, ...)
  not_a_url               text such as "Not Live", or empty
Flags (not statuses): duplicate (same post in several rows), brand_mismatch.
Ownership always comes from the media row's account; a sheet's brand text never assigns a post.
"""
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m

POST_PATHS = ("p", "reel", "reels", "tv")
_SC = re.compile(r"^[A-Za-z0-9_-]{5,}$")

MATCHED, OTHER_CLIENT, AMBIGUOUS = "matched", "other_client", "ambiguous"
INDEX_INCOMPLETE, NOT_FOUND = "index_incomplete", "not_found"
UNSUPPORTED, EXTERNAL, NOT_A_URL = "unsupported_url", "external_link", "not_a_url"
STATUSES = (MATCHED, OTHER_CLIENT, AMBIGUOUS, INDEX_INCOMPLETE, NOT_FOUND, UNSUPPORTED, EXTERNAL, NOT_A_URL)


@dataclass
class ParsedLink:
    kind: str                       # post | unsupported_url | external_link | not_a_url
    shortcode: str | None = None
    normalized_url: str | None = None


def parse_instagram_url(raw) -> ParsedLink:
    s = str(raw or "").strip()
    if not s:
        return ParsedLink(NOT_A_URL)
    if not re.match(r"^(https?://|www\.|instagram\.com|m\.instagram\.com)", s, re.I):
        return ParsedLink(NOT_A_URL)
    if not s.lower().startswith(("http://", "https://")):
        s = "https://" + s
    try:
        u = urlsplit(s)
    except ValueError:
        return ParsedLink(NOT_A_URL)
    host = (u.hostname or "").lower()
    if host not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        return ParsedLink(EXTERNAL)
    parts = [p for p in u.path.split("/") if p]
    for i, part in enumerate(parts[:-1]):
        # /p/<sc>, /reel/<sc>, /reels/<sc>, /tv/<sc>, and /<username>/p/<sc>
        if part.lower() in POST_PATHS and i <= 1 and _SC.match(parts[i + 1]):
            sc = parts[i + 1]
            kind = "reel" if part.lower() in ("reel", "reels") else part.lower()
            return ParsedLink("post", sc, f"https://www.instagram.com/{kind}/{sc}/")
    return ParsedLink(UNSUPPORTED)


def norm_brand(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


@dataclass
class LinkResult:
    row: int                       # 1-based sheet row
    raw_url: str
    kind: str
    shortcode: str | None
    normalized_url: str | None
    status: str
    media_id: int | None = None
    account_id: int | None = None
    brand_in_sheet: str = ""
    brand_mismatch: bool = False
    duplicate: bool = False
    detail: str = ""
    flags: list = field(default_factory=list)


def match_rows(db: Session, client_id: int, rows: list[tuple[int, str, str]]) -> list[LinkResult]:
    """rows: (sheet_row, link_cell, brand_cell). Read-only DB lookups."""
    parsed = [(r, raw, brand, parse_instagram_url(raw)) for r, raw, brand in rows]
    shortcodes = {p.shortcode for *_, p in parsed if p.shortcode}
    media = list(db.scalars(select(m.Media).where(m.Media.shortcode.in_(shortcodes or {"-"}))))
    by_sc: dict[str, list[m.Media]] = {}
    for x in media:
        by_sc.setdefault(x.shortcode, []).append(x)
    accounts = {a.id: a for a in db.scalars(select(m.InstagramAccount))}
    client_accounts = [a for a in accounts.values() if a.client_id == client_id and a.enabled]
    complete = {r for (r,) in db.execute(select(m.SyncRun.account_id).where(m.SyncRun.pagination_complete.is_(True)))}
    incomplete = [a for a in client_accounts if a.id not in complete]
    seen: dict[str, int] = {}

    out = []
    for row, raw, brand, p in parsed:
        res = LinkResult(row=row, raw_url=str(raw or "")[:500], kind=p.kind, shortcode=p.shortcode,
                         normalized_url=p.normalized_url, status=p.kind, brand_in_sheet=str(brand or "")[:200])
        if p.kind == "post":
            hits = by_sc.get(p.shortcode, [])
            owners = {x.account_id for x in hits}
            if len(owners) > 1:
                res.status, res.detail = AMBIGUOUS, f"post found on {len(owners)} connected accounts"
            elif len(owners) == 1:
                hit = hits[0]
                acc = accounts.get(hit.account_id)
                if acc is None or acc.client_id != client_id:
                    res.status, res.detail = OTHER_CLIENT, "post belongs to an account of another client"
                else:
                    res.status, res.media_id, res.account_id = MATCHED, hit.id, acc.id
                    if brand and norm_brand(brand) and norm_brand(brand) not in norm_brand(acc.brand.name) \
                            and norm_brand(acc.brand.name) not in norm_brand(brand):
                        res.brand_mismatch = True
                        res.detail = f"sheet brand '{brand}' vs account brand '{acc.brand.name}'"
            elif incomplete:
                res.status = INDEX_INCOMPLETE
                res.detail = f"{len(incomplete)} account(s) of this client have no complete media scan yet"
            else:
                res.status = NOT_FOUND
                res.detail = ("no connected account of this client" if not client_accounts
                              else "not in any connected account (third-party, collab or unauthorized)")
            if p.shortcode in seen:
                res.duplicate = True
                res.flags.append(f"same post as row {seen[p.shortcode]}")
            else:
                seen[p.shortcode] = row
        if res.brand_mismatch:
            res.flags.append("brand mismatch")
        out.append(res)
    return out


def summarize(results: list[LinkResult]) -> dict:
    counts = {s: 0 for s in STATUSES}
    for r in results:
        counts[r.status] += 1
    counts["duplicates"] = sum(r.duplicate for r in results)
    counts["brand_mismatch"] = sum(r.brand_mismatch for r in results)
    counts["total"] = len(results)
    return counts
