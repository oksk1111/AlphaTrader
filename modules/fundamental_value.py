"""
modules/fundamental_value.py — 개별주 펀더멘털 점수 (흑자 · 영업이익률 · 저평가)

사전 등록: docs/preregistration/2026-12-01-fundamental-value.md
봇이 쓰게 되더라도 백테스트와 같은 함수를 써야 한다 (momentum_rotation 과 같은 원칙).

재무 레코드 형식 (US EDGAR · KR DART 공통):
    {"start": "YYYY-MM-DD" | None, "end": "YYYY-MM-DD", "val": float, "filed": "YYYY-MM-DD"}
    start 가 있으면 기간값(손익·현금흐름, 회계연도 시작부터의 누적), 없으면 시점값(자본·주식수).

시점 정합성: asof 일에 쓸 수 있는 레코드는 filed < asof 인 것뿐이다 (공시 다음 날부터 반영).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

DURATION_FIELDS = ("revenue", "op_income", "net_income", "ocf")
INSTANT_FIELDS = ("equity", "shares")
STALE_DAYS = 456          # 최근 재무 기간 끝이 15개월보다 오래면 쓰지 않는다
_TOL = 10                 # 회계 기간 날짜 맞춤 허용 오차(일) — 52/53주 회계연도


def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def _dur(r: Dict) -> int:
    return (_d(r["end"]) - _d(r["start"])).days + 1


def _latest_by_period(records: Iterable[Dict], asof: str, duration: bool) -> List[Dict]:
    """asof 전에 공시된 레코드만, 같은 기간은 가장 늦게 공시된 값(정정 반영)으로."""
    best: Dict[Tuple, Dict] = {}
    for r in records:
        if not r.get("filed") or r["filed"] >= asof or r.get("val") is None:
            continue
        if duration != bool(r.get("start")):
            continue
        key = (r.get("start"), r["end"])
        if key not in best or r["filed"] > best[key]["filed"]:
            best[key] = r
    return list(best.values())


def ttm(records: Sequence[Dict], asof: str) -> Optional[Tuple[float, str]]:
    """TTM = 최근 사업연도 + (당해 누적 − 전년 동기 누적). 반환 (값, 기간 끝)."""
    recs = _latest_by_period(records, asof, duration=True)
    annual = [r for r in recs if 350 <= _dur(r) <= 380]
    if not annual:
        return None
    a = max(annual, key=lambda r: r["end"])
    fy_start = _d(a["end"]) + timedelta(days=1)
    ytd = [r for r in recs if _dur(r) < 350 and r["end"] > a["end"]
           and abs((_d(r["start"]) - fy_start).days) <= _TOL]
    val, end = float(a["val"]), a["end"]
    if ytd:
        y = max(ytd, key=lambda r: r["end"])
        prev_end = _d(y["end"]) - timedelta(days=365)
        prev = [r for r in recs if abs((_d(r["end"]) - prev_end).days) <= _TOL
                and abs(_dur(r) - _dur(y)) <= _TOL]
        if prev:
            p = max(prev, key=lambda r: r["filed"])
            val, end = float(a["val"]) + float(y["val"]) - float(p["val"]), y["end"]
    if (_d(asof) - _d(end)).days > STALE_DAYS:
        return None
    return val, end


def instant(records: Sequence[Dict], asof: str) -> Optional[Tuple[float, str]]:
    """가장 최근 시점값. 같은 시점·같은 공시에 여러 줄(주식 종류별)이면 합한다."""
    recs = [r for r in records if r.get("filed") and r["filed"] < asof
            and not r.get("start") and r.get("val") is not None]
    if not recs:
        return None
    last_end = max(r["end"] for r in recs)
    same = [r for r in recs if r["end"] == last_end]
    last_filed = max(r["filed"] for r in same)
    total = sum(float(r["val"]) for r in same if r["filed"] == last_filed)
    if (_d(asof) - _d(last_end)).days > STALE_DAYS:
        return None
    return total, last_end


@dataclass
class Snapshot:
    revenue: float
    op_income: float
    net_income: float
    ocf: Optional[float]
    equity: float
    shares: float
    shares_asof: str


def snapshot(facts: Dict[str, Sequence[Dict]], asof: str) -> Optional[Snapshot]:
    """asof 시점에 알 수 있던 재무. 필수 항목이 없으면 None (점수 대상 아님)."""
    got = {}
    for f in ("revenue", "op_income", "net_income"):
        v = ttm(facts.get(f, []), asof)
        if v is None:
            return None
        got[f] = v[0]
    ocf = ttm(facts.get("ocf", []), asof)
    eq = instant(facts.get("equity", []), asof)
    sh = instant(facts.get("shares", []), asof)
    if eq is None or sh is None or sh[0] <= 0:
        return None
    return Snapshot(got["revenue"], got["op_income"], got["net_income"],
                    ocf[0] if ocf else None, eq[0], sh[0], sh[1])


def split_factor(splits: Dict[str, float], since: str, upto: str) -> float:
    """since 이후 ~ upto 까지의 액면분할 배율 곱. 공시 주식수를 분할 반영 가격과 맞출 때 쓴다."""
    f = 1.0
    for d, ratio in splits.items():
        if since < d <= upto and ratio and ratio > 0:
            f *= ratio
    return f


def is_profitable(s: Snapshot) -> bool:
    """흑자 필터: TTM 순이익 > 0, TTM 영업이익 > 0, 자본 > 0, 매출 > 0."""
    return s.net_income > 0 and s.op_income > 0 and s.equity > 0 and s.revenue > 0


def score_table(rows: Dict[str, Tuple[Snapshot, float]]) -> pd.DataFrame:
    """rows = {code: (snapshot, 시가총액)} → 흑자 종목만 점수 내림차순.

    저평가 = E/P·B/P·S/P·CF/P 백분위 평균 (CF≤0 이면 CF/P 백분위 0)
    품질   = TTM 영업이익률 백분위
    종합   = 0.5 × 저평가 + 0.5 × 품질
    """
    recs = []
    for code, (s, mcap) in rows.items():
        if mcap <= 0 or not is_profitable(s):
            continue
        recs.append({"code": code, "ep": s.net_income / mcap, "bp": s.equity / mcap,
                     "sp": s.revenue / mcap,
                     "cfp": (s.ocf / mcap) if s.ocf is not None and s.ocf > 0 else None,
                     "opm": s.op_income / s.revenue})
    if not recs:
        return pd.DataFrame(columns=["value", "quality", "score"])
    df = pd.DataFrame(recs).set_index("code")
    ranks = {c: df[c].rank(pct=True) for c in ("ep", "bp", "sp", "cfp")}
    ranks["cfp"] = ranks["cfp"].fillna(0.0)
    df["value"] = sum(ranks.values()) / 4.0
    df["quality"] = df["opm"].rank(pct=True)
    df["score"] = 0.5 * df["value"] + 0.5 * df["quality"]
    return df.sort_values("score", ascending=False)


def select(ranked: Sequence[str], held: Sequence[str], n: int, keep_rank: int) -> List[str]:
    """보유 종목은 순위 keep_rank 안이면 유지, 남는 자리는 상위부터 채운다."""
    pos = {c: i for i, c in enumerate(ranked)}
    keep = [c for c in held if c in pos and pos[c] < keep_rank]
    keep = sorted(keep, key=lambda c: pos[c])[:n]
    out = list(keep)
    for c in ranked:
        if len(out) >= n:
            break
        if c not in out:
            out.append(c)
    return out
