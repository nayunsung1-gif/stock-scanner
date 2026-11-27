"""
Quant + Telegram scanner (GitHub Actions 한 번 실행용).
- 시장 데이터: yfinance (비공식, 지연/누락 가능)
- 메시지 1: 일일 요약 (시장 상태 + 점수 상위 종목의 지지/저항/매물대/목표가)
- 메시지 2~: 기준 점수 이상 종목 상세 알림 (내부자 거래 포함)
- 참고용 신호이며 매수/매도 추천이 아닙니다.
"""
import os, json, time, math, logging, requests
from datetime import datetime, timezone, timedelta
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
GEOPOLITICAL_RISK_HIGH = os.getenv("GEOPOLITICAL_RISK_HIGH", "0") == "1"   # 큰 지정학 이벤트 때 "1"로 (수동 스위치)
REGIME_ADJ = {"AGGRESSIVE": -5, "NEUTRAL": 0, "DEFENSIVE": 10}          # 시장 상태별 알림 기준 가감
MODE_KR = {"AGGRESSIVE": "공격", "NEUTRAL": "중립", "DEFENSIVE": "방어"}
INSIDER_DAYS = 90
DIGEST_TOP = int(os.getenv("DIGEST_TOP", "5"))   # 일일 요약에 보여줄 종목 수
WATCH_MARGIN = 10                                # 기준보다 이 점수 이내면 🟡 관심


# ---------------------------------------------------------------- 공통
def telegram(text):
    """전송 성공(또는 콘솔 출력)이면 True. 에러 로그에 토큰이 찍히지 않도록 예외 내용은 숨김."""
    if not BOT_TOKEN or not CHAT_ID:
        logging.warning("Telegram credentials missing; output only to console.")
        print(text)
        return True
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": True}, timeout=20)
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

def is_kr(t): return t.endswith((".KS", ".KQ"))

def money(x, t=""):
    if not isinstance(x, (int, float)) or not math.isfinite(x): return "N/A"
    return f"{x:,.0f}원" if is_kr(t) else f"${x:,.2f}"

def pct(x):
    return f"{x*100:+.0f}%" if isinstance(x, (int, float)) and math.isfinite(x) else "N/A"

def num(x, f="{:.1f}"):
    return f.format(x) if isinstance(x, (int, float)) and math.isfinite(x) else "N/A"


# ---------------------------------------------------------------- 데이터/지표
def fetch_history(ticker, period="2y"):
    df = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
    if df is None or df.empty or len(df) < 220:
        return None
    return df.dropna()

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
    hi=float(h.tail(252).max()); lo=float(l.tail(252).min()); span=hi-lo
    fib={f"fib_{p}":hi-span*p for p in [0.236,0.382,0.5,0.618,0.786]} if span else {}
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
    try:
        info=yf.Ticker(ticker).get_info()
        return {k:info.get(k) for k in [
            "marketCap","trailingPE","forwardPE","priceToSalesTrailing12Months",
            "enterpriseToRevenue","revenueGrowth","earningsGrowth","profitMargins",
            "operatingMargins","freeCashflow","totalCash","totalDebt",
            "sharesOutstanding","targetMeanPrice","targetHighPrice","targetLowPrice",
            "numberOfAnalystOpinions"]}
    except Exception as e:
        logging.warning("%s fundamentals fetch failed: %s",ticker,type(e).__name__)
        return {}

def score(m, f):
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
    s=max(0,min(100,s))
    return s,notes

def macro():
    tickers=["^VIX","CL=F","DX-Y.NYB","^TNX","^TYX","^IRX"]
    out={}
    try:
        data=yf.download(tickers, period="5d", interval="1d", auto_adjust=False, progress=False)
        for t in tickers:
            try:
                out[t]=float(data["Close"][t].dropna().iloc[-1])
            except Exception: out[t]=None
    except Exception as e: logging.warning("Macro data error: %s",type(e).__name__)
    try:
        r=requests.get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata/",
                       headers={"User-Agent":"Mozilla/5.0"},timeout=10)
        r.raise_for_status()
        fg=r.json().get("fear_and_greed",{})
        out["CNN_FearGreed"]=fg.get("score"); out["CNN_FearGreed_label"]=fg.get("rating")
    except Exception: out["CNN_FearGreed"]=None
    return out


# ---------------------------------------------------------------- 시장 상태 / 내부자
def _hist(ticker, period, min_rows):
    try:
        df=yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True).dropna(subset=["Close"])
        return df if len(df)>=min_rows else None
    except Exception:
        return None

def market_regime(index_symbol="^GSPC"):
    """지수 200일선, VIX, 10년물 금리 추세, 유가 급등, 수동 지정학 경고 -> (모드, 점수, 사유, 수치)."""
    idx=_hist(index_symbol,"2y",210); vix=_hist("^VIX","6mo",25)
    tnx=_hist("^TNX","6mo",25); oil=_hist("CL=F","6mo",25)
    pts=0; used=0; notes=[]; vals={}
    if idx is not None:
        used+=1
        above=idx["Close"].iloc[-1]>idx["Close"].rolling(200).mean().iloc[-1]
        pts+=2 if above else 0
        notes.append("지수 200일선 "+("위" if above else "아래"))
    if vix is not None:
        used+=1
        v=float(vix["Close"].iloc[-1]); vals["vix"]=v
        pts+=2 if v<20 else (1 if v<30 else 0)
        easing=v<float(vix["Close"].iloc[-6])
        if easing: pts+=1
        label="안정" if v<20 else ("경계" if v<30 else "높음")
        notes.append(f"VIX {label}"+(" (하락 중)" if easing else ""))
    if tnx is not None:
        used+=1
        raw=float(tnx["Close"].iloc[-1]); y=raw/10 if raw>20 else raw; vals["y10"]=y
        falling=raw<float(tnx["Close"].tail(20).mean())
        pts+=1 if falling else 0
        pts-=1 if y>5.0 else 0
        notes.append(f"금리 {'하락' if falling else '상승'}추세"+(" (5% 초과)" if y>5.0 else ""))
    if oil is not None:
        used+=1
        o=float(oil["Close"].iloc[-1]); vals["oil"]=o
        spike=o>1.08*float(oil["Close"].tail(20).mean())
        pts-=1 if spike else 0
        notes.append("유가 급등" if spike else "유가 안정")
    if GEOPOLITICAL_RISK_HIGH:
        pts-=2; notes.append("지정학 리스크 수동 경고 ON")
    if used==0:
        return "NEUTRAL",0,["시장 상태 데이터 없음 -> 기본 기준 적용"],vals
    mode="AGGRESSIVE" if pts>=4 else ("NEUTRAL" if pts>=2 else "DEFENSIVE")
    return mode,pts,notes,vals

def insider_summary(t):
    if is_kr(t):
        return "내부자 거래: 한국 종목은 DART에서 직접 확인"
    try:
        df=yf.Ticker(t).insider_transactions
        if df is None or df.empty: return "내부자 거래: 데이터 없음"
        date_col=next((c for c in df.columns if "Date" in c),None)
        if date_col:
            d=pd.to_datetime(df[date_col],errors="coerce")
            df=df[d>=pd.Timestamp.now()-pd.Timedelta(days=INSIDER_DAYS)]
        col="Text" if "Text" in df.columns else ("Transaction" if "Transaction" in df.columns else None)
        if col is None: return "내부자 거래: 형식 확인 불가"
        text=df[col].astype(str).str.lower()
        buys=int(text.str.contains("purchase|buy").sum()); sells=int(text.str.contains("sale|sell").sum())
        return f"내부자 거래(최근 {INSIDER_DAYS}일): 매수 {buys}건 / 매도 {sells}건"
    except Exception:
        return "내부자 거래: 확인 실패"


# ---------------------------------------------------------------- 메시지 만들기
def levels(m, p):
    """현재가 아래 지지 / 위 저항 후보 (이름 표시, 1.5% 이내 중복 제거, 가까운 순 3개)."""
    cands={"볼린저 하단":m["bb_low"],"볼린저 중단":m["bb_mid"],"볼린저 상단":m["bb_high"],
           "20일선":m["ma20"],"50일선":m["ma50"],"200일선":m["ma200"],"매물대":m["poc"],
           "52주 저점":m["low_52w"],"52주 고점":m["high_52w"]}
    for k,v in m["fib"].items():
        cands[f"피보 {float(k.split('_')[1])*100:.1f}%"]=v
    items=[(lab,v) for lab,v in cands.items() if isinstance(v,(int,float)) and math.isfinite(v) and v>0]
    sup=sorted([x for x in items if x[1]<p], key=lambda x:-x[1])
    res=sorted([x for x in items if x[1]>p], key=lambda x:x[1])
    def dedup(lst):
        out=[]
        for lab,v in lst:
            if all(abs(v/o[1]-1)>0.015 for o in out): out.append((lab,v))
        return out[:3]
    return dedup(sup), dedup(res)

def fmt_levels(lst, t, n=3):
    return " · ".join(f"{money(v,t)}({lab})" for lab,v in lst[:n]) if lst else "없음"

def target_text(f, p, t):
    target=f.get("targetMeanPrice"); n=f.get("numberOfAnalystOpinions")
    if not isinstance(target,(int,float)) or not p: return "목표가 정보 없음"
    extra=f", 애널리스트 {int(n)}명" if isinstance(n,(int,float)) else ""
    return f"컨센서스 목표가 {money(target,t)} ({(target/p-1)*100:+.0f}%{extra})"

def macro_text(mac, vals, mode, pts, rnotes, thr, results):
    kst=datetime.now(timezone.utc)+timedelta(hours=9)
    wd="월화수목금토일"[kst.weekday()]
    head=f"📋 일일 주식 요약 | {kst.month}/{kst.day}({wd})"
    if results:
        head+=f"\n기준: 미국장 {results[0]['m']['timestamp'][:10]} 종가"
    vix=mac.get("^VIX") or vals.get("vix"); oil=mac.get("CL=F") or vals.get("oil")
    y10=mac.get("^TNX") if mac.get("^TNX") else vals.get("y10")
    lines=[head,"",
      "🌎 시장",
      f"VIX {num(vix)} · 유가(WTI) {money(oil)} · 달러지수 {num(mac.get('DX-Y.NYB'))}",
      f"미 국채금리: 3개월 {num(mac.get('^IRX'),'{:.2f}%')} · 10년 {num(y10,'{:.2f}%')} · 30년 {num(mac.get('^TYX'),'{:.2f}%')}"]
    fg=mac.get("CNN_FearGreed")
    if isinstance(fg,(int,float)):
        lines.append(f"공포탐욕지수 {fg:.0f} ({mac.get('CNN_FearGreed_label')})")
    lines+=[f"🧭 시장 상태: {MODE_KR[mode]} (점수 {pts}) | 알림 기준 {thr:g}점",
            " · ".join(rnotes)]
    return "\n".join(lines)

def digest(mac, vals, mode, pts, rnotes, thr, results):
    text=macro_text(mac, vals, mode, pts, rnotes, thr, results)
    if not results:
        return text+"\n\n종목 데이터를 가져오지 못했습니다 (야후 오류일 수 있음)."
    ranked=sorted(results, key=lambda r:-r["s"])[:DIGEST_TOP]
    lines=[text,"",f"📊 점수 상위 {len(ranked)}개 (관찰 {len(results)}개)"]
    for i,r in enumerate(ranked,1):
        t,m,f,s=r["t"],r["m"],r["f"],r["s"]
        p=m["price"]; sup,res=levels(m,p)
        icon="🟢" if s>=thr else ("🟡" if s>=thr-WATCH_MARGIN else "⚪")
        lines+=["",
          f"{i}) {icon} {t} · {s}점 · {money(p,t)}",
          f"   🎯 {target_text(f,p,t)}",
          f"   🛡 지지 {fmt_levels(sup,t,2)}",
          f"   🚧 저항 {fmt_levels(res,t,1)}",
          f"   📦 매물대 {money(m['poc'],t)} | RSI {num(m['rsi'],'{:.0f}')} · MACD {'상승' if m['macd']>m['macd_signal'] else '약세'}"]
    lines+=["","🟢 기준 충족 · 🟡 기준-10점 이내 · ⚪ 대기",
            "※ 야후 데이터(지연/오류 가능). 참고용이며 매수·매도 추천이 아닙니다."]
    return "\n".join(lines)

def report(t, m, f, s, notes, thr, ins=None):
    p=m["price"]; sup,res=levels(m,p)
    lines=[f"🟢 {t} · 점수 {s}/100 (기준 {thr:g})",
      f"💵 현재가 {money(p,t)}",
      f"🎯 {target_text(f,p,t)}",
      f"🛡 지지: {fmt_levels(sup,t)}",
      f"🚧 저항: {fmt_levels(res,t)}",
      f"📦 매물대(POC): {money(m['poc'],t)}",
      f"📈 RSI {num(m['rsi'],'{:.0f}')} · MACD {'상승' if m['macd']>m['macd_signal'] else '약세'} · Stoch {num(m['stoch_k'],'{:.0f}')}/{num(m['stoch_d'],'{:.0f}')} · 거래량 {num(m['volume_ratio'],'{:.1f}')}배 · ATR {money(m['atr'],t)}",
      f"💼 선행PER {num(f.get('forwardPE'))} · 매출성장 {pct(f.get('revenueGrowth'))} · 이익성장 {pct(f.get('earningsGrowth'))}"]
    if ins: lines.append("🕴 "+ins)
    lines.append("✅ 근거: "+(", ".join(notes) if notes else "데이터 부족"))
    lines.append("⚠️ 참고용 신호이며 매수·매도 추천이 아닙니다. 데이터는 야후(지연/오류 가능).")
    return "\n".join(lines)


# ---------------------------------------------------------------- 실행
def run_scan():
    state=load_state(); old=state.get("signals",{})
    syms=symbols()
    mac=macro()
    mode,pts,rnotes,vals=market_regime()
    thr=MIN_SCORE+REGIME_ADJ[mode]

    results=[]
    for t in syms:
        try:
            df=fetch_history(t)
            if df is None: logging.info("Skip insufficient data %s",t); continue
            m=indicators(df); f=fundamentals(t); s,notes=score(m,f)
            results.append(dict(t=t,m=m,f=f,s=s,notes=notes))
        except Exception:
            logging.exception("Scan failed for %s",t)

    telegram(digest(mac,vals,mode,pts,rnotes,thr,results))   # 1) 일일 요약

    new={t:old[t] for t in syms if t in old}
    for r in results:                                         # 2) 기준 충족 종목 상세 알림
        t,m,f,s,notes=r["t"],r["m"],r["f"],r["s"],r["notes"]
        prev=old.get(t,{})
        new[t]={"score":s,"qualified":s>=thr,"price":m["price"],"date":m["timestamp"]}
        changed=(s>=thr and (not prev.get("qualified") or abs(s-prev.get("score",0))>=10))
        if changed:
            ins=insider_summary(t)
            if not telegram(report(t,m,f,s,notes,thr,ins)):
                new[t]["qualified"]=False   # 전송 실패 시 다음 실행에서 다시 시도
        elif s>=thr:
            logging.info("%s score %s; no material change alert",t,s)
    state["signals"]=new; state["last_scan"]=datetime.now(timezone.utc).isoformat()
    save_state(state)

if __name__=="__main__":
    if os.getenv("RUN_ONCE","0")=="1":   # GitHub Actions: 한 번만 실행하고 종료
        run_scan()
    else:
        while True:
            run_scan()
            time.sleep(SCAN_INTERVAL)
