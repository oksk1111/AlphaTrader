"""
scripts/backtest_fundamental.py — 개별주 펀더멘털 전략 5년 백테스트 (사전 등록 판정)

사전 등록: docs/preregistration/2026-12-01-fundamental-value.md  ← 기준·후보는 거기서 바꾸지 않는다.

    python scripts/backtest_fundamental.py --market US
    python scripts/backtest_fundamental.py --market KR        # DART_API_KEY 필요 (첫 실행 ~1.2만 호출)
    python scripts/backtest_fundamental.py --market US --json out.json

신호는 월말 종가, 체결은 다음 거래일 시가 (backtest_real 과 같다). 재무는 공시일 이후에만 쓴다.
비용은 backtest_real.COSTS (개별주 매도세 포함). 자본은 1주 정수 효과를 없앨 만큼 크게 둔다 —
이것은 팩터 판정이지 계좌 규모 판정이 아니다 (계좌 규모는 통과 뒤 별도로 본다).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import pandas as pd  # noqa: E402

import backtest_real as bt  # noqa: E402
import fundamental_data as fd  # noqa: E402
from modules.fundamental_value import score_table, select, snapshot, split_factor  # noqa: E402
from modules.momentum_rotation import market_risk_on  # noqa: E402

START, END, MID = "2021-12-01", "2026-11-28", "2024-06-01"
N, KEEP = 10, 20
LIQ = {"US": 20e6, "KR": 1e9}
CAP = {"US": 10_000_000.0, "KR": 10_000_000_000.0}


# ---------------------------------------------------------------------------
def load(market: str, refresh: bool):
    if market == "US":
        uni = fd.us_universe(refresh)
        facts = {}
        for k, r in enumerate(uni):
            f = fd.us_facts(r["cik"], refresh)
            if f:
                facts[r["symbol"]] = f
            if k % 50 == 0:
                print(f"  EDGAR {k}/{len(uni)}")
        bench = "SPY"
        px = fd.prices([r["symbol"] for r in uni] + [bench], refresh)
    else:
        comps = fd.kr_companies(300, refresh)
        facts = {}
        for k, c in enumerate(comps):
            sym = c["code"] + (".KS" if c["market"] == "KOSPI" else ".KQ")
            facts[sym] = fd.kr_facts(c["corp_code"])
            if k % 25 == 0:
                print(f"  DART {k}/{len(comps)} (호출 {fd.DART_CALLS})")
        bench = "069500.KS"
        px = fd.prices(list(facts) + [bench], refresh)
    return facts, px, bench


def _adj(df: pd.DataFrame) -> pd.DataFrame:
    f = df["Adj Close"] / df["Close"]
    return pd.DataFrame({"Open": df["Open"] * f, "Close": df["Adj Close"], "Raw": df["Close"],
                         "DV": df["Close"] * df["Volume"]})


def _splits(df: pd.DataFrame) -> Dict[str, float]:
    s = df["Stock Splits"]
    s = s[(s > 0) & (s != 1)]
    return {d.strftime("%Y-%m-%d"): float(v) for d, v in s.items()}


def run(market: str, facts, px, bench: str, variant: str, start=START, end=END,
        cost_mult: float = 1.0) -> Dict:
    orig = bt.COSTS[market]
    bt.COSTS[market] = bt.Cost(orig.buy * cost_mult, orig.sell * cost_mult, orig.sell_tax_stock * cost_mult)
    try:
        return _run(market, facts, px, bench, variant, start, end)
    finally:
        bt.COSTS[market] = orig


def _run(market, facts, px, bench, variant, start, end) -> Dict:
    cal_all = px[bench].index
    cal = cal_all[(cal_all >= pd.Timestamp(start)) & (cal_all < pd.Timestamp(end))]
    codes = [c for c in facts if c in px]
    adj = {c: _adj(px[c]).reindex(cal_all) for c in codes}
    splits = {c: _splits(px[c]) for c in codes}
    bench_close = px[bench]["Adj Close"]
    month_end = {d for d, nxt in zip(cal[:-1], cal[1:]) if d.month != nxt.month}

    book = bt.Book(cash=CAP[market], market=market, stocks=set(codes))
    curve, exposure, coverage = {}, [], []
    pending: Optional[List[str]] = None
    for d in cal:
        i = cal_all.get_loc(d)
        if pending is not None:
            opx = {c: float(adj[c]["Open"].iloc[i]) for c in set(pending) | set(book.pos)
                   if not pd.isna(adj[c]["Open"].iloc[i])}
            for c in list(book.pos):
                if c not in pending and c in opx:
                    book.sell(c, opx[c])
            eq = book.cash + sum(p.qty * opx.get(c, p.avg) for c, p in book.pos.items())
            n = len(pending) if variant == "EW" else N
            for c in pending:
                if c not in book.pos and c in opx:
                    book.buy(c, opx[c], min(eq / max(n, 1), book.cash), i)
            pending = None

        cpx = {c: float(adj[c]["Close"].iloc[i]) for c in codes if not pd.isna(adj[c]["Close"].iloc[i])}
        if d in month_end:
            asof = d.strftime("%Y-%m-%d")
            liquid = [c for c in cpx if adj[c]["DV"].iloc[max(0, i - 19): i + 1].mean() >= LIQ[market]]
            if variant == "EW":
                pending = liquid
            else:
                rows, have = {}, 0
                for c in liquid:
                    s = snapshot(facts[c], asof)
                    if s is None:
                        continue
                    have += 1
                    raw = float(adj[c]["Raw"].iloc[i])
                    rows[c] = (s, raw * s.shares * split_factor(splits[c], s.shares_asof, "9999-12-31"))
                coverage.append(have / max(len(liquid), 1))
                ranked = list(score_table(rows).index)
                if variant == "F3":
                    ranked = [c for c in ranked
                              if cpx[c] > adj[c]["Close"].iloc[max(0, i - 59): i + 1].mean()]
                targets = select(ranked, list(book.pos), N, KEEP)
                if variant == "F2":
                    closes = bench_close[bench_close.index <= d].tolist()[-200:]
                    if not market_risk_on(closes):
                        targets = []
                pending = targets
        eq = book.equity(cpx)
        curve[d] = eq
        exposure.append(1 - book.cash / eq if eq > 0 else 0)
    s = pd.Series(curve)
    m = bt.metrics(s, book, exposure)
    m["coverage_pct"] = round(sum(coverage) / len(coverage) * 100, 1) if coverage else None
    m["_curve"] = s
    return m


def sharpe(curve: pd.Series, a: str, b: str) -> float:
    c = curve[(curve.index >= pd.Timestamp(a)) & (curve.index < pd.Timestamp(b))]
    r = c.pct_change().dropna()
    return round(float(r.mean() / r.std() * math.sqrt(252)), 2) if r.std() > 0 else 0.0


def controls(market: str) -> Dict[str, Dict]:
    """BH · ROT — backtest_real 의 운영 로테이션 그대로 (운영설정을 읽는다)."""
    rc = bt._load_rotation(market)
    uni = bt._operational_universe(market)
    benchcode = rc.get("benchmark", "069500" if market == "KR" else "SPY")
    data = bt.load_prices(list(dict.fromkeys(uni + rc.get("defensive", []) + [benchcode])),
                          market, "2017-01-01")
    uni = [c for c in uni if c in data]
    cap = 2_700_000.0 if market == "KR" else 2000.0
    sliced = {k: v[v.index < pd.Timestamp(END)] for k, v in data.items()}
    return {"BH": bt.run_buy_hold(sliced, START, cap, benchcode, market),
            "ROT": bt.run_operational(data, market, START, cap, uni, end=END)}


def judge(market: str, res: Dict[str, Dict], cost2: Dict[str, Dict]) -> Dict[str, Dict]:
    ew, bh, rot = res["EW"], res["BH"], res["ROT"]
    out = {}
    for f in ("F1", "F2", "F3"):
        r = res[f]
        c = {
            "1 Sharpe > EW·BH·ROT": r["sharpe"] > max(ew["sharpe"], bh["sharpe"], rot["sharpe"]),
            "2 전반·후반 Sharpe > EW": (r["sharpe_h1"] > ew["sharpe_h1"]) and (r["sharpe_h2"] > ew["sharpe_h2"]),
            "3 MDD ≥ BH MDD": r["mdd_pct"] >= bh["mdd_pct"],
            "4 비용2배 Sharpe > EW·BH": cost2[f]["sharpe"] > max(cost2["EW"]["sharpe"], bh["sharpe"]),
            "데이터 coverage ≥ 70%": (r.get("coverage_pct") or 0) >= 70,
        }
        c = {k: bool(v) for k, v in c.items()}
        out[f] = {"checks": c, "pass": all(c.values())}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["US", "KR"], required=True)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--json")
    a = ap.parse_args()
    facts, px, bench = load(a.market, a.refresh)
    print(f"[{a.market}] 재무 {len(facts)}종목 · 가격 {len(px)}종목")
    res = {v: run(a.market, facts, px, bench, v) for v in ("EW", "F1", "F2", "F3")}
    for v in ("EW", "F1", "F2", "F3"):
        res[v]["sharpe_h1"] = sharpe(res[v]["_curve"], START, MID)
        res[v]["sharpe_h2"] = sharpe(res[v]["_curve"], MID, END)
    res.update(controls(a.market))
    cost2 = {v: run(a.market, facts, px, bench, v, cost_mult=2.0) for v in ("EW", "F1", "F2", "F3")}
    verdict = judge(a.market, res, cost2)

    print(f"\n=== {a.market} {START} ~ {END} ===")
    print(f"{'':6}{'CAGR':>8}{'MDD':>8}{'Sharpe':>8}{'전반':>7}{'후반':>7}{'노출':>7}{'회전x':>7}{'cov':>6}{'비용2x':>8}")
    for k in ("F1", "F2", "F3", "EW", "BH", "ROT"):
        r = res[k]
        print(f"{k:6}{r['cagr_pct']:>7.1f}%{r['mdd_pct']:>7.1f}%{r['sharpe']:>8.2f}"
              f"{r.get('sharpe_h1', float('nan')):>7.2f}{r.get('sharpe_h2', float('nan')):>7.2f}"
              f"{r['avg_exposure_pct']:>6.0f}%{r['turnover_x_per_year']:>7.1f}"
              f"{(r.get('coverage_pct') or 0):>6.0f}{cost2.get(k, {}).get('sharpe', float('nan')):>8.2f}")
    for k in ("F1", "F2", "F3", "EW", "BH", "ROT"):
        print(f"  {k} 연도별: {res[k].get('yearly_pct')}")
    print("\n판정 (사전 등록 기준):")
    for f, v in verdict.items():
        print(f"  {f}: {'통과' if v['pass'] else '기각'}  " +
              "  ".join(f"{k}={'O' if ok else 'X'}" for k, ok in v["checks"].items()))
    if a.json:
        dump = {k: {kk: vv for kk, vv in v.items() if kk != "_curve"} for k, v in res.items()}
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"results": dump, "cost2": {k: {kk: vv for kk, vv in v.items() if kk != "_curve"}
                       for k, v in cost2.items()}, "verdict": verdict}, fh, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
