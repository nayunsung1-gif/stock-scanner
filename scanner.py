"""
Quant + Telegram scanner starter.
- Market data: yfinance (best-effort; delays/coverage vary by instrument).
- Telegram: Bot API.
- Macro proxy symbols: ^VIX, CL=F, DX-Y.NYB, ^TNX, ^TYX, ^IRX.
- Not a trading system guarantee. Confirm data and signals before acting.
"""
import os, json, time, math, logging, requests
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import pandas as pd
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
WATCHLIST_FILE = Path(os.getenv("WATCHLIST_FILE", "watchlist.txt"))
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL_SECONDS", "3600"))
MIN_SCORE = float(os.getenv("MIN_SCORE", "65"))

def telegram(text):
    """전송 성공(또는 콘솔 출력)이면 True. 에러 로그에 토큰이 찍히지 않도록 예외 내용은 숨김."""
    if not BOT_TOKEN or not CHAT_ID:
        logging.warning("Telegram credentials missing; output only to console.")
        print(text)
        return True
    url=f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r=requests.post(url, json={"chat_id":CHAT_ID, "text":text[:4000], "disable_web_page_preview":True}, timeout=20)
        if not r.ok:
            logging.error("Telegram send failed: HTTP %s", r.status_code)
            return False
        return True
    except requests.RequestException as e:
        logging.error("Telegram send failed: %s", type(e).__name__)
        return False

def load_state():
    try: return json.loads(STATE_FILE.read_text())
    except Exception: return {}

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))

def symbols():
    if WATCHLIST_FILE.exists():
        return [s.strip() for s in WATCHLIST_FILE.read_text().splitlines()
                if s.strip() and not s.startswith("#")]
    return ["NVDA","MSFT","GOOGL","AMZN","META","PLTR","RKLB","RDW","IONQ","TEM","HIMS"]

def fetch_history(ticker, period="2y"):
    df=yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
    if df is None or df.empty or len(df)<220:
        return None
    df=df.dropna()
    return df

def indicators(df):
    c=df["Close"]; h=df["High"]; l=df["Low"]; v=df["Volume"]
    delta=c.diff()
    gain=delta.clip(lower=0).rolling(14).mean()
    loss=(-delta.clip(upper=0)).rolling(14).mean()
    rs=gain/(loss.replace(0,np.nan))
    rsi=100-(100/(1+rs))
    ema12=c.ewm(span=12,adjust=False).mean()
    ema26=c.ewm(span=26,adjust=False).mean()
    macd=ema12-ema26
    signal=macd.ewm(span=9,adjust=False).mean()
    bbmid=c.rolling(20).mean()
    bbstd=c.rolling(20).std()
    bblo=bbmid-2*bbstd; bbhi=bbmid+2*bbstd
    low14=l.rolling(14).min(); high14=h.rolling(14).max()
    stoch=100*(c-low14)/(high14-low14).replace(0,np.nan)
    stochk=stoch.rolling(3).mean(); stochd=stochk.rolling(3).mean()
    tr=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1)
    atr=tr.rolling(14).mean()
    ma20=c.rolling(20).mean(); ma50=c.rolling(50).mean(); ma200=c.rolling(200).mean()
    volratio=v/v.rolling(20).mean()
    obv=(np.sign(c.diff()).fillna(0)*v).cumsum()
    # Fibonacci from 1-year rolling high/low, retracement levels from high downward.
    hi=float(h.tail(252).max()); lo=float(l.tail(252).min()); span=hi-lo
    fib={f"fib_{p}":hi-span*p for p in [0.236,0.382,0.5,0.618,0.786]} if span else {}
    # Volume-by-price approximation: bins over recent 6 months; max-volume bin as POC.
    recent=df.tail(126)
    bins=np.linspace(float(recent["Low"].min()),float(recent["High"].max()),25)
    typical=(recent["High"]+recent["Low"]+recent["Close"])/3
    hist,_=np.histogram(typical,bins=bins,weights=recent["Volume"])
    poc=float((bins[np.argmax(hist)]+bins[np.argmax(hist)+1])/2) if len(hist) else np.nan
    return dict(price=float(c.iloc[-1]), rsi=float(rsi.iloc[-1]), macd=float(macd.iloc[-1]),
      macd_signal=float(signal.iloc[-1]), macd_hist=float((macd-signal).iloc[-1]),
      stoch_k=float(stochk.iloc[-1]), stoch_d=float(stochd.iloc[-1]),
      bb_low=float(bblo.iloc[-1]), bb_mid=float(bbmid.iloc[-1]), bb_high=float(bbhi.iloc[-1]),
      ma20=float(ma20.iloc[-1]), ma50=float(ma50.iloc[-1]), ma200=float(ma200.iloc[-1]),
      atr=float(atr.iloc[-1]), volume_ratio=float(volratio.iloc[-1]), obv_trend=float(obv.iloc[-1]-obv.iloc[-6]),
      fib=fib, poc=poc, high_52w=hi, low_52w=lo, timestamp=str(df.index[-1]))

def fundamentals(ticker):
    # yfinance fundamentals can be incomplete, stale or unavailable. Treat missing values as unknown.
    try:
        info=yf.Ticker(ticker).get_info()
        return {k:info.get(k) for k in [
            "marketCap","trailingPE","forwardPE","priceToSalesTrailing12Months",
            "enterpriseToRevenue","revenueGrowth","earningsGrowth","profitMargins",
            "operatingMargins","freeCashflow","totalCash","totalDebt",
            "sharesOutstanding","targetMeanPrice","targetHighPrice","targetLowPrice",
            "numberOfAnalystOpinions"]}
    except Exception as e:
        logging.warning("%s fundamentals fetch failed: %s",ticker,e)
        return {}

def score(m, f):
    # transparent heuristic, not statistically validated model
    s=0; notes=[]
    r=m["rsi"]
    if 35<=r<=60: s+=12; notes.append("RSI 건강한 구간")
    elif r<30: s+=8; notes.append("RSI 과매도(반전 확인 필요)")
    elif r>75: s-=8; notes.append("RSI 과열")
    if m["macd"]>m["macd_signal"]: s+=10; notes.append("MACD 우위")
    if m["stoch_k"]<25 and m["stoch_k"]>m["stoch_d"]: s+=8; notes.append("스토캐스틱 반전")
    if m["price"]<=m["bb_low"]*1.03: s+=10; notes.append("볼린저 하단 근접")
    elif m["price"]<m["bb_mid"]: s+=4; notes.append("볼린저 중단 아래")
    if m["price"]>m["ma50"] and m["ma50"]>m["ma200"]: s+=12; notes.append("중장기 상승 추세")
    elif m["price"]>m["ma200"]: s+=6; notes.append("200일선 위")
    if m["volume_ratio"]>=1.5: s+=8; notes.append("거래량 증가")
    if m["price"]>=m["poc"]*0.97 and m["price"]<=m["poc"]*1.04: s+=5; notes.append("매물대 POC 부근")
    rg=f.get("revenueGrowth"); eg=f.get("earningsGrowth")
    if isinstance(rg,(int,float)) and rg>0.15: s+=10; notes.append("매출 성장")
    elif isinstance(rg,(int,float)) and rg<0: s-=7; notes.append("매출 역성장")
    if isinstance(eg,(int,float)) and eg>0.15: s+=8; notes.append("이익 성장")
    elif isinstance(eg,(int,float)) and eg<0: s-=5; notes.append("이익 감소")
    cash=f.get("totalCash"); debt=f.get("totalDebt")
    if isinstance(cash,(int,float)) and isinstance(debt,(int,float)) and cash>debt: s+=5; notes.append("현금>부채")
    pe=f.get("forwardPE")
    if isinstance(pe,(int,float)) and pe>0 and pe<25: s+=5; notes.append("Forward PE 25배 미만")
    elif isinstance(pe,(int,float)) and pe>60: s-=5; notes.append("고평가 가능성")
    # Clamp and label. Missing fundamental data is not rewarded.
    s=max(0,min(100,s))
    return s,notes

def macro():
    tickers=["^VIX","CL=F","DX-Y.NYB","^TNX","^TYX","^IRX"]
    out={}
    try:
        data=yf.download(tickers, period="5d", interval="1d", auto_adjust=False, progress=False)
        for t in tickers:
            try:
                val=float(data["Close"][t].dropna().iloc[-1])
                out[t]=val
            except Exception: out[t]=None
    except Exception as e: logging.warning("Macro data error: %s",e)
    # CNN Fear & Greed endpoint is unofficial; failure means no value, not a guess.
    try:
        r=requests.get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata/",
                       headers={"User-Agent":"Mozilla/5.0"},timeout=10)
        r.raise_for_status()
        j=r.json()
        fg=j.get("fear_and_greed",{})
        out["CNN_FearGreed"]=fg.get("score")
        out["CNN_FearGreed_label"]=fg.get("rating")
        out["CNN_FearGreed_timestamp"]=fg.get("timestamp")
    except Exception: out["CNN_FearGreed"]="Unavailable (unofficial endpoint)"
    return out

def report(ticker,m,f,s,notes,mac):
    p=m["price"]; target=f.get("targetMeanPrice")
    upside=(target/p-1)*100 if isinstance(target,(int,float)) and p else None
    supports=sorted([x for x in [m["bb_low"],m["ma20"],m["ma50"],m["ma200"],m["poc"],*m["fib"].values()] if x<p], reverse=True)
    resist=sorted([x for x in [m["bb_mid"],m["bb_high"],m["ma20"],m["ma50"],m["ma200"],*m["fib"].values()] if x>p])
    def fmt(x): return f"${x:.2f}" if isinstance(x,(int,float)) and math.isfinite(x) else "N/A"
    lines=[f"📊 {ticker} | 점수 {s}/100 | {m['timestamp']}",
      f"현재가 {fmt(p)} | RSI {m['rsi']:.1f} | MACD {'상승' if m['macd']>m['macd_signal'] else '약세'} | Stoch {m['stoch_k']:.1f}/{m['stoch_d']:.1f}",
      f"BB {fmt(m['bb_low'])} / {fmt(m['bb_mid'])} / {fmt(m['bb_high'])} | ATR {fmt(m['atr'])}",
      f"MA20/50/200 {fmt(m['ma20'])}/{fmt(m['ma50'])}/{fmt(m['ma200'])} | 거래량배수 {m['volume_ratio']:.2f}x",
      f"매물대 POC {fmt(m['poc'])} | Fib " + ", ".join(f"{k}:{fmt(v)}" for k,v in m["fib"].items()),
      "지지 후보: "+", ".join(fmt(x) for x in supports[:4])+" | 저항 후보: "+", ".join(fmt(x) for x in resist[:4]),
      f"Forward PE {f.get('forwardPE')} | 매출성장 {f.get('revenueGrowth')} | 이익성장 {f.get('earningsGrowth')} | FCF {f.get('freeCashflow')}",
      f"기관컨센서스 평균목표가 {fmt(target)}" + (f" ({upside:+.1f}%)" if upside is not None else " (없음/검증 필요)"),
      "점수근거: "+", ".join(notes) if notes else "점수 근거 데이터 부족",
      "⚠️ 데이터는 yfinance 등 비공식/지연 데이터일 수 있습니다. 목표가·재무정보는 출처와 시점 별도 검증 필요."]
    return "\n".join(lines)

def run_scan():
    state=load_state(); old=state.get("signals",{})
    mac=macro()
    macroline="🌎 시장 매크로 | "+ " | ".join(f"{k}={v}" for k,v in mac.items())
    telegram(macroline)
    new={}
    for t in symbols():
        try:
            df=fetch_history(t)
            if df is None: logging.info("Skip insufficient data %s",t); continue
            m=indicators(df); f=fundamentals(t); s,notes=score(m,f)
            key=f"{t}:{s>=MIN_SCORE}"
            new[t]={"score":s,"qualified":s>=MIN_SCORE,"price":m["price"],"date":m["timestamp"]}
            # alert only new qualifying tickers or score changes >= 10, and threshold-crossing
            prev=old.get(t,{})
            changed=(s>=MIN_SCORE and (not prev.get("qualified") or abs(s-prev.get("score",0))>=10))
            if changed:
                if not telegram("🟢 퀀트 조건 충족/변화\n"+report(t,m,f,s,notes,mac)):
                    new[t]["qualified"]=False  # 전송 실패 시 다음 실행에서 다시 시도
            elif s>=MIN_SCORE:
                logging.info("%s score %s; no material change alert",t,s)
        except Exception as e:
            logging.exception("Scan failed for %s",t)
    state["signals"]=new; state["last_scan"]=datetime.now(timezone.utc).isoformat()
    save_state(state)

if __name__=="__main__":
    if os.getenv("RUN_ONCE","0")=="1":   # GitHub Actions: 한 번만 실행하고 종료
        run_scan()
    else:
        while True:
            run_scan()
            time.sleep(SCAN_INTERVAL)
