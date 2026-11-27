#!/usr/bin/env python3
"""
scanner_v3.py - 시장 상태(금리/유가/VIX/지수 추세) + 기술지표 종합 스캐너 -> 텔레그램 알림

사용법:
  python scanner_v3.py --dry-run            # 텔레그램 전송 없이 콘솔 출력(테스트)
  python scanner_v3.py --market us          # 미국만
  python scanner_v3.py --market kr          # 한국만
  python scanner_v3.py --always-report      # 후보가 없어도 시장 상태 요약 전송

환경변수(코드에 토큰을 직접 쓰지 마세요):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

설치: pip install --user yfinance pandas requests
"""
import os
import json
import time
import argparse
import datetime as dt

import requests
import pandas as pd
import yfinance as yf

# ===================== 설정 (여기만 수정) =====================
US_WATCHLIST = [
    "NVDA", "AVGO", "TSM", "AMD", "MU", "ANET", "VRT", "MSFT", "GOOGL",
    "PLTR", "RKLB", "LMT", "RTX", "NOC", "KTOS", "IONQ", "RGTI", "QBTS",
]
KR_WATCHLIST = {
    "005930.KS": "삼성전자",
    "000660.KS": "SK하이닉스",
    "012450.KS": "한화에어로스페이스",
    "079550.KS": "LIG넥스원",
    "047810.KS": "한국항공우주",
}
# 지정학 리스크는 가격 데이터로 직접 계산이 안 됩니다.
# 큰 이벤트가 있을 때 직접 True로 바꾸면 알림 기준이 더 엄격해집니다.
GEOPOLITICAL_RISK_HIGH = False

MIN_REV_GROWTH = 0.10      # 매출성장률 최소 기준(10%). 데이터가 없으면 '미확인'으로 통과
COOLDOWN_DAYS = 5          # 같은 종목 재알림 최소 간격
THRESHOLD = {"AGGRESSIVE": 4, "NEUTRAL": 5, "DEFENSIVE": 6}   # 만점 9점
MIN_OSC_SIGNALS = 2        # RSI/MACD/스토캐스틱/볼린저 중 최소 2개 이상 충족
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alerts_state.json")
# ============================================================


def get_hist(ticker, period="1y", min_rows=60):
    try:
        df = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
        df = df.dropna(subset=["Close"])
        return df if len(df) >= min_rows else None
    except Exception:
        return None


def add_indicators(df):
    c, h, l = df["Close"], df["High"], df["Low"]
    d = c.diff()
    up, down = d.clip(lower=0), -d.clip(upper=0)
    rs = up.ewm(alpha=1 / 14, adjust=False).mean() / down.ewm(alpha=1 / 14, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + rs)

    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_sig"] = df["macd"].ewm(span=9, adjust=False).mean()

    ll, hh = l.rolling(14).min(), h.rolling(14).max()
    raw = 100 * (c - ll) / (hh - ll)
    df["k"] = raw.rolling(3).mean()
    df["d"] = df["k"].rolling(3).mean()

    ma20, sd = c.rolling(20).mean(), c.rolling(20).std()
    df["bb_lo"] = ma20 - 2 * sd
    df["sma50"] = c.rolling(50).mean()
    df["sma200"] = c.rolling(200).mean()
    return df


def signals(df, n=3):
    last = df.iloc[-1]
    r, m, s, k, d = df["rsi"], df["macd"], df["macd_sig"], df["k"], df["d"]
    sig = {
        # RSI: 최근 5일 내 과매도(32 미만) 후 반등 중
        "RSI": bool(r.tail(5).min() < 32 and r.iloc[-1] > r.iloc[-2]),
        # MACD: 최근 3일 내 시그널선 상향 돌파
        "MACD": any(bool(m.iloc[-i - 1] <= s.iloc[-i - 1] and m.iloc[-i] > s.iloc[-i])
                    for i in range(1, n + 1)),
        # 스토캐스틱: 최근 3일 내 30 아래에서 %K가 %D 상향 돌파
        "STOCH": any(bool(k.iloc[-i - 1] <= d.iloc[-i - 1] and k.iloc[-i] > d.iloc[-i] and k.iloc[-i] < 30)
                     for i in range(1, n + 1)),
        # 볼린저: 최근 3일 내 하단 터치 후 밴드 안으로 복귀 + 전일 대비 상승
        "BB": bool((df["Low"].tail(n) <= df["bb_lo"].tail(n)).any()
                   and last["Close"] > last["bb_lo"] and df["Close"].iloc[-1] > df["Close"].iloc[-2]),
        # 추세: 200일선 위
        "TREND": bool(pd.notna(last["sma200"]) and last["Close"] > last["sma200"]),
    }
    osc = sum(sig[x] for x in ("RSI", "MACD", "STOCH", "BB"))
    score = 2 * osc + (1 if sig["TREND"] else 0)
    return sig, score, osc


def market_regime(index_symbol):
    idx = get_hist(index_symbol, "2y", 210)
    vix = get_hist("^VIX", "6mo", 25)
    tnx = get_hist("^TNX", "6mo", 25)
    oil = get_hist("CL=F", "6mo", 25)
    notes, pts = [], 0

    if idx is not None:
        above = idx["Close"].iloc[-1] > idx["Close"].rolling(200).mean().iloc[-1]
        pts += 2 if above else 0
        notes.append(f"지수 200일선 {'위' if above else '아래'}")
    if vix is not None:
        v = vix["Close"].iloc[-1]
        pts += 2 if v < 20 else (1 if v < 30 else 0)
        if v < vix["Close"].iloc[-6]:
            pts += 1
        notes.append(f"VIX {v:.1f}")
    if tnx is not None:
        y = tnx["Close"].iloc[-1] / 10 if tnx["Close"].iloc[-1] > 20 else tnx["Close"].iloc[-1]
        falling = tnx["Close"].iloc[-1] < tnx["Close"].tail(20).mean()
        pts += 1 if falling else 0
        pts -= 1 if y > 5.0 else 0
        notes.append(f"10년물 {y:.2f}% ({'하락' if falling else '상승'}추세)")
    if oil is not None:
        o = oil["Close"].iloc[-1]
        spike = o > 1.08 * oil["Close"].tail(20).mean()
        pts -= 1 if spike else 0
        notes.append(f"WTI {o:.1f}{' (급등)' if spike else ''}")
    if GEOPOLITICAL_RISK_HIGH:
        pts -= 2
        notes.append("지정학 리스크 수동 경고 ON")

    mode = "AGGRESSIVE" if pts >= 4 else ("NEUTRAL" if pts >= 2 else "DEFENSIVE")
    return mode, pts, notes


def fundamentals(t):
    try:
        info = yf.Ticker(t).info
    except Exception:
        info = {}
    return {k: info.get(v) for k, v in
            {"rev_g": "revenueGrowth", "eps_g": "earningsGrowth", "pe": "trailingPE", "fpe": "forwardPE"}.items()}


def insider_summary(t):
    if t.endswith(".KS") or t.endswith(".KQ"):
        return "내부자 거래: 한국 종목은 DART에서 직접 확인"
    try:
        df = yf.Ticker(t).insider_transactions
        if df is None or df.empty:
            return "내부자 거래: 데이터 없음"
        date_col = next((c for c in df.columns if "Date" in c), None)
        if date_col:
            df = df[pd.to_datetime(df[date_col], errors="coerce") >= pd.Timestamp.now() - pd.Timedelta(days=90)]
        col = "Text" if "Text" in df.columns else "Transaction"
        text = df[col].astype(str).str.lower()
        buys = int(text.str.contains("purchase|buy").sum())
        sells = int(text.str.contains("sale|sell").sum())
        return f"내부자 거래(최근 90일): 매수 {buys}건 / 매도 {sells}건"
    except Exception:
        return "내부자 거래: 확인 실패"


def fmt(x, pct=False):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return "미확인"
    return f"{x * 100:.0f}%" if pct else f"{x:.1f}"


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send(text, dry):
    """전송 성공(또는 dry-run)이면 True. 에러 메시지에 토큰이 찍히지 않도록 예외 내용은 출력하지 않음."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if dry or not token or not chat:
        print(text + "\n" + "-" * 40)
        if not dry:
            print("[경고] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 미설정 -> 콘솔 출력만 함")
        return dry
    ok = True
    for i in range(0, len(text), 4000):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              data={"chat_id": chat, "text": text[i:i + 4000]}, timeout=15)
            if not r.ok:
                print(f"[오류] 텔레그램 전송 실패: HTTP {r.status_code}")
                ok = False
        except requests.RequestException as e:
            print(f"[오류] 텔레그램 전송 실패: {type(e).__name__}")
            ok = False
    return ok


def scan(market, universe, index_symbol, state, dry, always):
    mode, pts, notes = market_regime(index_symbol)
    need = THRESHOLD[mode]
    header = f"[{market}] 시장 상태: {mode} (점수 {pts}) | 알림 기준 {need}/9점\n" + " · ".join(notes)
    today = dt.date.today()
    hits = []
    fired_tickers = []

    for t, name in universe.items():
        df = get_hist(t, "1y", 60)
        if df is None:
            continue
        df = add_indicators(df)
        sig, score, osc = signals(df)
        if score < need or osc < MIN_OSC_SIGNALS:
            time.sleep(0.3)
            continue
        last_sent = state.get(t)
        if last_sent and (today - dt.date.fromisoformat(last_sent)).days < COOLDOWN_DAYS:
            continue
        f = fundamentals(t)
        if f["rev_g"] is not None and f["rev_g"] < MIN_REV_GROWTH:
            continue
        last = df.iloc[-1]
        stop = df["Low"].tail(10).min()
        fired = ", ".join(k for k, v in sig.items() if v)
        hits.append(
            f"🔔 {name} ({t}) {score}/9점\n"
            f"신호: {fired}\n"
            f"종가 {last['Close']:.2f} | RSI {last['rsi']:.0f} | %K {last['k']:.0f}\n"
            f"P/E {fmt(f['pe'])} / 포워드 {fmt(f['fpe'])} | 매출성장 {fmt(f['rev_g'], True)} | EPS성장 {fmt(f['eps_g'], True)}\n"
            f"{insider_summary(t)}\n"
            f"참고 지지선(최근 10일 저가): {stop:.2f}"
        )
        fired_tickers.append(t)
        time.sleep(0.3)

    if hits:
        if send(header + "\n\n" + "\n\n".join(hits) + "\n\n※ 참고용 신호이며 매수·매도 추천이 아닙니다.", dry):
            for t in fired_tickers:
                state[t] = today.isoformat()
    elif always:
        send(header + "\n조건 충족 종목 없음", dry)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["us", "kr", "all"], default="all")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--always-report", action="store_true")
    a = ap.parse_args()

    state = load_state()
    if a.market in ("us", "all"):
        scan("US", {t: t for t in US_WATCHLIST}, "^GSPC", state, a.dry_run, a.always_report)
    if a.market in ("kr", "all"):
        scan("KR", KR_WATCHLIST, "^KS11", state, a.dry_run, a.always_report)
    if not a.dry_run:
        save_state(state)


if __name__ == "__main__":
    main()
