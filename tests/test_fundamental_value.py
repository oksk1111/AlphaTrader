"""사전 등록 펀더멘털 점수(modules/fundamental_value) — 시점 정합성·TTM·분할·필터 회귀."""

from modules.fundamental_value import (
    Snapshot, instant, is_profitable, score_table, select, snapshot, split_factor, ttm,
)


def _r(start, end, val, filed):
    return {"start": start, "end": end, "val": val, "filed": filed}


FY = [_r("2023-01-01", "2023-12-31", 100, "2024-03-10"),
      _r("2024-01-01", "2024-12-31", 120, "2025-03-10"),
      _r("2024-01-01", "2024-09-30", 80, "2024-11-14"),
      _r("2025-01-01", "2025-09-30", 110, "2025-11-14")]


def test_ttm_uses_annual_plus_ytd_minus_prior_ytd():
    # 2025-12-01: FY2024 120 + 2025 9M 110 − 2024 9M 80 = 150
    assert ttm(FY, "2025-12-01") == (150.0, "2025-09-30")


def test_ttm_ignores_filings_on_or_after_asof():
    # 2025-11-14 공시는 그날 판단에 쓰지 않는다 → FY2024 만
    assert ttm(FY, "2025-11-14") == (120.0, "2024-12-31")
    assert ttm(FY, "2024-03-10") is None


def test_ttm_prefers_restated_value():
    recs = FY + [_r("2024-01-01", "2024-12-31", 130, "2025-06-01")]
    assert ttm(recs, "2025-05-01")[0] == 120.0
    assert ttm(recs, "2025-07-01")[0] == 130.0


def test_ttm_stale_is_none():
    assert ttm(FY[:1], "2025-06-01") is None


def test_instant_sums_share_classes_of_latest_filing():
    recs = [_r(None, "2024-10-20", 5, "2024-10-30"), _r(None, "2024-10-20", 3, "2024-10-30"),
            _r(None, "2024-07-20", 7, "2024-07-30")]
    assert instant(recs, "2024-11-01") == (8.0, "2024-10-20")
    assert instant(recs, "2024-10-30") == (7.0, "2024-07-20")


def test_split_factor_only_after_share_count_date():
    sp = {"2024-06-10": 10.0, "2021-07-20": 4.0}
    assert split_factor(sp, "2024-05-24", "9999-12-31") == 10.0
    assert split_factor(sp, "2024-08-01", "9999-12-31") == 1.0
    assert split_factor(sp, "2020-01-01", "9999-12-31") == 40.0


def test_snapshot_requires_core_fields():
    f = {"revenue": FY, "op_income": FY, "net_income": FY,
         "equity": [_r(None, "2025-09-30", 500, "2025-11-14")],
         "shares": [_r(None, "2025-10-30", 10, "2025-11-14")]}
    s = snapshot(f, "2025-12-01")
    assert s and s.ocf is None and s.shares == 10
    assert snapshot({**f, "op_income": []}, "2025-12-01") is None


def _s(rev, op, ni, ocf, eq):
    return Snapshot(rev, op, ni, ocf, eq, 1.0, "2025-01-01")


def test_loss_makers_are_excluded():
    assert not is_profitable(_s(100, 10, -1, 5, 50))
    assert not is_profitable(_s(100, -1, 5, 5, 50))
    assert not is_profitable(_s(100, 10, 5, 5, -50))
    t = score_table({"A": (_s(100, 10, -1, 5, 50), 100.0), "B": (_s(100, 10, 5, 5, 50), 100.0)})
    assert list(t.index) == ["B"]


def test_cheap_high_margin_ranks_first():
    t = score_table({
        "cheap_quality": (_s(100, 30, 20, 25, 80), 100.0),
        "expensive_low": (_s(100, 2, 1, 1, 10), 1000.0),
        "mid": (_s(100, 10, 8, 9, 40), 300.0),
    })
    assert list(t.index) == ["cheap_quality", "mid", "expensive_low"]


def test_select_keeps_holdings_inside_buffer():
    ranked = [f"S{i}" for i in range(30)]
    out = select(ranked, ["S15", "S25"], 10, 20)
    assert "S15" in out and "S25" not in out and len(out) == 10
