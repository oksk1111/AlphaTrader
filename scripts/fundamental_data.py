"""
scripts/fundamental_data.py — 펀더멘털 백테스트용 데이터 수집 (연구 PC 전용, 토스 API 안 씀)

    US 재무 : SEC EDGAR companyfacts (키 불필요, 공시일 `filed` 포함)
    US 종목 : Wikipedia S&P 500 표 (CIK · GICS 섹터)
    KR 재무 : OpenDART 정기보고서 전체 재무제표 + 주식총수현황 (환경변수 DART_API_KEY)
    KR 종목 : 네이버 금융 시가총액 순위 (현재 시점 — 생존편향, 사전 등록 문서에 명시)
    가격    : yfinance (분할 반영 종가 · 수정주가 · 거래량 · 분할 이력)

전부 data_cache/fund/ 에 캐시한다. 재실행은 캐시에서 읽는다 (--refresh 로 다시 받기).
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional

import pandas as pd
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data_cache", "fund")
os.makedirs(CACHE, exist_ok=True)

SEC_HEADERS = {"User-Agent": "US-ETF-Sniper-backtest/1.0 research"}
WEB_HEADERS = {"User-Agent": "Mozilla/5.0"}


def _cache_json(name: str, fetch, refresh: bool = False):
    path = os.path.join(CACHE, name)
    if os.path.exists(path) and not refresh:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    data = fetch()
    if data is not None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    return data


# ===========================================================================
# US
# ===========================================================================
US_CONCEPTS = {
    "revenue": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet"],
    "op_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"],
    "ocf": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "equity": ["StockholdersEquity",
               "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
}


def us_universe(refresh: bool = False) -> List[Dict]:
    def fetch():
        html = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                            headers=WEB_HEADERS, timeout=30).text
        df = pd.read_html(io.StringIO(html))[0]
        return [{"symbol": str(r["Symbol"]).replace(".", "-"), "cik": int(r["CIK"]),
                 "sector": r["GICS Sector"], "name": r["Security"]} for _, r in df.iterrows()]
    rows = _cache_json("us_universe.json", fetch, refresh)
    return [r for r in rows if r["sector"] not in ("Financials", "Real Estate")]


def _pick_concept(gaap: Dict, names: List[str]) -> List[Dict]:
    """후보 개념 중 기록을 모두 합친다. 같은 기간이 겹치면 앞 개념이 우선 (회사가 중간에 개념을 바꾸는 경우)."""
    out: Dict[tuple, Dict] = {}
    for name in names:
        for unit, rows in (gaap.get(name, {}).get("units") or {}).items():
            if unit != "USD":
                continue
            for r in rows:
                if r.get("form") not in ("10-K", "10-Q", "10-K/A", "10-Q/A"):
                    continue
                key = (r.get("start"), r["end"], r["filed"])
                if key not in out:
                    out[key] = {"start": r.get("start"), "end": r["end"], "val": r["val"],
                                "filed": r["filed"]}
    return list(out.values())


def us_facts(cik: int, refresh: bool = False) -> Optional[Dict[str, List[Dict]]]:
    def fetch():
        time.sleep(0.12)   # SEC 10 req/s
        r = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
                         headers=SEC_HEADERS, timeout=60)
        if r.status_code != 200:
            print(f"  [skip] CIK {cik}: HTTP {r.status_code}")
            return None
        j = r.json()
        gaap = j.get("facts", {}).get("us-gaap", {})
        out = {k: _pick_concept(gaap, v) for k, v in US_CONCEPTS.items()}
        sh = []
        for r_ in (j.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {})
                   .get("units", {}).get("shares", [])):
            sh.append({"start": None, "end": r_["end"], "val": r_["val"], "filed": r_["filed"]})
        out["shares"] = sh
        return out
    return _cache_json(f"US_facts_{cik}.json", fetch, refresh)


# ===========================================================================
# KR
# ===========================================================================
DART = "https://opendart.fss.or.kr/api"
# 보고서코드 → (기간 끝 MM-DD). 손익은 누적, 현금흐름도 누적이다.
REPORTS = {"11013": "03-31", "11012": "06-30", "11014": "09-30", "11011": "12-31"}
KR_ACCOUNTS = {
    "revenue": (["ifrs-full_Revenue", "ifrs_Revenue"], ["매출액", "수익(매출액)", "영업수익", "매출"]),
    "op_income": (["dart_OperatingIncomeLoss"], ["영업이익", "영업이익(손실)"]),
    "net_income": (["ifrs-full_ProfitLossAttributableToOwnersOfParent", "ifrs-full_ProfitLoss",
                    "ifrs_ProfitLoss"], ["당기순이익", "당기순이익(손실)"]),
    "ocf": (["ifrs-full_CashFlowsFromUsedInOperatingActivities",
             "ifrs_CashFlowsFromUsedInOperatingActivities"], ["영업활동현금흐름", "영업활동으로 인한 현금흐름"]),
    "equity": (["ifrs-full_EquityAttributableToOwnersOfParent", "ifrs-full_Equity", "ifrs_Equity"],
               ["자본총계"]),
}
DART_CALLS = 0


def _dart_key() -> str:
    key = os.getenv("DART_API_KEY", "").strip()
    if not key and sys.platform == "win32":   # setx 로 넣은 값은 새 셸에만 보인다
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                key = str(winreg.QueryValueEx(k, "DART_API_KEY")[0]).strip()
        except OSError:
            key = ""
    if not key:
        raise SystemExit("DART_API_KEY 가 없습니다. opendart.fss.or.kr 에서 발급 후 setx DART_API_KEY <키>")
    return key


def _dart_get(path: str, **params) -> Dict:
    global DART_CALLS
    for attempt in range(3):
        DART_CALLS += 1
        r = requests.get(f"{DART}/{path}", params={"crtfc_key": _dart_key(), **params}, timeout=30)
        try:
            j = r.json()
        except ValueError:
            time.sleep(2 ** attempt)
            continue
        status = j.get("status")
        if status == "020":
            raise SystemExit("DART 일일 호출 한도 초과 — 내일 이어서 실행하면 캐시된 것은 건너뛴다")
        if status in ("000", "013"):   # 013 = 데이터 없음
            return j
        if status == "800":
            time.sleep(5)
            continue
        raise RuntimeError(f"DART {path} {status}: {j.get('message')}")
    return {"status": "error"}


def kr_universe(top: int = 300, refresh: bool = False) -> List[Dict]:
    """네이버 증권(모바일 API) 시가총액 순위 (KOSPI·KOSDAQ) → 보통주 상위 top. 우선주·스팩·리츠·ETF 제외."""
    def fetch():
        rows = []
        for mkt in ("KOSPI", "KOSDAQ"):
            for page in range(1, 5):
                j = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mkt}",
                                 params={"page": page, "pageSize": 100}, headers=WEB_HEADERS,
                                 timeout=30).json()
                for s in j.get("stocks") or []:
                    if s.get("stockEndType") != "stock":
                        continue
                    rows.append({"code": s["itemCode"], "name": s["stockName"], "market": mkt,
                                 "mcap_eok": float(str(s["marketValue"]).replace(",", ""))})
                time.sleep(0.3)
        return rows
    rows = _cache_json("kr_marketcap.json", fetch, refresh)
    bad = re.compile(r"(스팩|리츠|우$|우B$|우\(전환\)$|ETN|KODEX|TIGER|KBSTAR|ARIRANG|HANARO|SOL |ACE )")
    rows = [r for r in rows if r["code"].endswith("0") and not bad.search(r["name"])]
    rows.sort(key=lambda r: -r["mcap_eok"])
    return rows[: top * 2]   # 금융업 제외 뒤 top 을 채우기 위해 넉넉히. 최종 컷은 kr_companies


def kr_corp_codes(refresh: bool = False) -> Dict[str, str]:
    def fetch():
        import zipfile
        import xml.etree.ElementTree as ET
        r = requests.get(f"{DART}/corpCode.xml", params={"crtfc_key": _dart_key()}, timeout=60)
        z = zipfile.ZipFile(io.BytesIO(r.content))
        root = ET.fromstring(z.read(z.namelist()[0]))
        out = {}
        for el in root.iter("list"):
            sc = (el.findtext("stock_code") or "").strip()
            if sc:
                out[sc] = el.findtext("corp_code")
        return out
    return _cache_json("kr_corp_codes.json", fetch, refresh)


def kr_companies(top: int = 300, refresh: bool = False) -> List[Dict]:
    """시총 상위 보통주 중 금융업(KSIC 64~66) 제외 상위 top."""
    corp = kr_corp_codes(refresh)
    out = []
    for r in kr_universe(top, refresh):
        cc = corp.get(r["code"])
        if not cc:
            continue
        info = _cache_json(f"KR_company_{cc}.json", lambda: _dart_get("company.json", corp_code=cc))
        ind = str((info or {}).get("induty_code") or "")
        if ind[:2] in ("64", "65", "66"):
            continue
        out.append({**r, "corp_code": cc, "induty": ind})
        if len(out) >= top:
            break
    return out


def _amount(s) -> Optional[float]:
    s = str(s or "").replace(",", "").strip()
    if s in ("", "-", "None", "nan"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _report(cc: str, year: int, rc: str) -> Optional[Dict]:
    def fetch():
        for fs in ("CFS", "OFS"):
            j = _dart_get("fnlttSinglAcntAll.json", corp_code=cc, bsns_year=str(year),
                          reprt_code=rc, fs_div=fs)
            if j.get("status") == "000" and j.get("list"):
                return {"fs": fs, "list": [{k: x.get(k) for k in
                        ("sj_div", "account_id", "account_nm", "thstrm_amount", "thstrm_add_amount",
                         "rcept_no")} for x in j["list"]]}
        return {"fs": None, "list": []}
    return _cache_json(f"KR_fs_{cc}_{year}_{rc}.json", fetch)


def _shares(cc: str, year: int, rc: str) -> Optional[Dict]:
    def fetch():
        j = _dart_get("stockTotqySttus.json", corp_code=cc, bsns_year=str(year), reprt_code=rc)
        return {"list": [{k: x.get(k) for k in ("se", "istc_totqy", "tesstk_co", "rcept_no")}
                         for x in (j.get("list") or [])]}
    return _cache_json(f"KR_sh_{cc}_{year}_{rc}.json", fetch)


def kr_facts(cc: str, years=range(2020, 2027)) -> Dict[str, List[Dict]]:
    """DART 정기보고서 → 공통 레코드 형식. 12월 결산 가정 (기간 = 1/1 ~ 보고 기준일)."""
    out: Dict[str, List[Dict]] = {k: [] for k in list(KR_ACCOUNTS) + ["shares"]}
    for y in years:
        for rc, mmdd in REPORTS.items():
            if f"{y}-{mmdd}" >= "2026-11-28":
                continue
            rep = _report(cc, y, rc)
            rows = (rep or {}).get("list") or []
            if not rows:
                continue
            filed = None
            for x in rows:
                if x.get("rcept_no"):
                    d = str(x["rcept_no"])[:8]
                    filed = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                    break
            if not filed:
                continue
            end = f"{y}-{mmdd}"
            for field, (ids, names) in KR_ACCOUNTS.items():
                hit = None
                for want in ids:
                    hit = next((x for x in rows if x.get("account_id") == want), None)
                    if hit:
                        break
                if not hit:
                    sj = ("BS",) if field == "equity" else (("CF",) if field == "ocf" else ("IS", "CIS"))
                    hit = next((x for x in rows if x.get("sj_div") in sj
                                and (x.get("account_nm") or "").replace(" ", "") in
                                [n.replace(" ", "") for n in names]), None)
                if not hit:
                    continue
                if field == "equity":
                    val = _amount(hit.get("thstrm_amount"))
                    start = None
                elif field == "ocf":
                    val = _amount(hit.get("thstrm_amount"))   # 현금흐름표는 누적
                    start = f"{y}-01-01"
                else:
                    # 분·반기 손익: thstrm_add_amount = 누적, thstrm_amount = 3개월. 1분기·사업보고서는 thstrm_amount
                    val = _amount(hit.get("thstrm_add_amount")) if rc in ("11012", "11014") else None
                    if val is None:
                        val = _amount(hit.get("thstrm_amount")) if rc in ("11013", "11011") else None
                    start = f"{y}-01-01"
                if val is not None:
                    out[field].append({"start": start, "end": end, "val": val, "filed": filed})
            if rc in ("11012", "11011"):
                sh = _shares(cc, y, rc)
                for x in (sh or {}).get("list") or []:
                    if (x.get("se") or "").replace(" ", "") == "보통주":
                        q = _amount(x.get("istc_totqy"))
                        if q:
                            out["shares"].append({"start": None, "end": end, "val": q, "filed": filed})
                        break
    return out


# ===========================================================================
# 가격
# ===========================================================================
def prices(symbols: List[str], refresh: bool = False, start: str = "2020-06-01") -> Dict[str, pd.DataFrame]:
    """yfinance — Close(분할 반영), AdjClose, Open, Volume, Splits. 심볼별 csv 캐시."""
    import yfinance as yf
    out, missing = {}, []
    for s in symbols:
        p = os.path.join(CACHE, f"px_{s}.csv")
        if os.path.exists(p) and not refresh:
            out[s] = pd.read_csv(p, index_col=0, parse_dates=True)
        else:
            missing.append(s)
    for i in range(0, len(missing), 50):
        batch = missing[i:i + 50]
        raw = yf.download(batch, start=start, end="2026-11-29", auto_adjust=False, actions=True,
                          progress=False, threads=True, group_by="ticker")
        for s in batch:
            try:
                df = raw[s] if len(batch) > 1 else raw
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(-1)
                df = df[["Open", "Close", "Adj Close", "Volume", "Stock Splits"]].dropna(subset=["Close"])
            except Exception as e:
                print(f"  [skip] {s}: {e}")
                continue
            if df.empty:
                print(f"  [skip] {s}: no data")
                continue
            df.to_csv(os.path.join(CACHE, f"px_{s}.csv"))
            out[s] = df
        time.sleep(1)
    return out
