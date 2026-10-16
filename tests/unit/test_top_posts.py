"""'Top posts' ranking: highest first, posts without the chosen value are not ranked (never 0),
7-day measures only use on-time first-seven-days values, engagement rate = engagement / reach."""
from datetime import datetime, timezone

from insta_web import reports as rp


def row(sc, seven=None, life=None, status="on_time"):
    return rp.PostRow(media_id=1, client="C", client_id=1, timezone="UTC", brand="B", account="acc",
                      assignee="", content_type="REELS", shortcode=sc, permalink="", published_utc=None,
                      published_local=datetime(2026, 10, 1, tzinfo=timezone.utc), seven_day_status=status,
                      seven_day_reason="", seven_day_age_hours=170.0, seven_day=seven or {},
                      lifetime_as_of=None, lifetime=life or {})


def test_ranks_highest_first_and_skips_missing():
    rows = [row("A", {"views": 100, "reach": 50, "total_interactions": 5}),
            row("B", {"views": 300, "reach": 100, "total_interactions": 30}),
            row("C", {"views": None}),                                      # missing, not 0
            row("D", {"views": 999}, status="late")]                        # late: not a first-7-days value
    top, unranked = rp.top_posts(rows, "views_7d")
    assert [(rank, r.shortcode, v) for rank, r, v in top] == [(1, "B", 300), (2, "A", 100)]
    assert unranked == 2


def test_engagement_rate_and_lifetime_ranking():
    rows = [row("A", life={"views": 10, "reach": 10, "total_interactions": 5}),
            row("B", life={"views": 50, "reach": 100, "total_interactions": 10}),
            row("C", life={"views": 70, "reach": 0, "total_interactions": 3})]  # reach 0 -> no rate
    top, unranked = rp.top_posts(rows, "er_lifetime")
    assert [(r.shortcode, v) for _, r, v in top] == [("A", 50.0), ("B", 10.0)] and unranked == 1
    top, _ = rp.top_posts(rows, "views_lifetime")
    assert [r.shortcode for _, r, _ in top] == ["C", "B", "A"]
    assert rp.top_posts(rows, "bogus")[0] == rp.top_posts(rows, "views_7d")[0]   # unknown -> default
