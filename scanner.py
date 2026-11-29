"""
Quant + Telegram scanner (GitHub Actions 한 번 실행용, 개인 채널 브리핑).
 1) 일일 요약: 시장 상태 + 관심종목(watchlist.txt) 점수 상위 (지지/저항/매물대/목표가/뉴스 요약)
 2) 핵심 뉴스: 지정학·유가·금리·AI반도체·국내증시 헤드라인 (구글 뉴스 RSS, 원문 링크)
 3) 테마 모멘텀: themes.txt 의 테마별 관련주 평균 수익률
 4) 중소형주 발굴: S&P 400/600 구성종목에서 기술점수 선별 -> 재무 반영
 5) 차트 이미지: 점수 상위 종목의 가격 + 이동평균 + 볼린저 + 지지/저항/매물대
 6) 기준 점수 이상 종목 상세 알림 (기업 정보, 실적 일정, 내부자 거래, 뉴스)
- 시장 데이터: yfinance (비공식, 지연/누락 가능). 뉴스 호재/악재는 영문 헤드라인 키워드 기반 자동 분류(부정확할 수 있음).
- 참고용 신호이며 매수/매도 추천이 아닙니다.
"""
import os, io, re, json, time, math, logging, requests
import html as htmllib
import urllib.parse
import xml.etree.ElementTree as ET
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
DIGEST_TOP = int(os.getenv("DIGEST_TOP", "5"))        # 관심종목 요약에 보여줄 종목 수
WATCH_MARGIN = 10                                     # 기준보다 이 점수 이내면 🟡 관심

# --- 중소형주 발굴 설정
DISCOVER = os.getenv("DISCOVER", "1") == "1"          # "0"이면 발굴 기능 끄기
DISC_TOP = int(os.getenv("DISC_TOP", "3"))            # 발굴 요약에 보여줄 종목 수
PRE_TOP = 25                                          # 기술점수 1차 선별 수 (이후 재무 조회)
MIN_PRICE = 3.0                                       # 동전주 제외
MIN_DOLLAR_VOL = 5_000_000                            # 20일 중앙값 거래대금(달러) 최소
MCAP_MIN, MCAP_MAX = 3e8, 3e10                        # 시가총액 범위(달러)
MAX_RUNTIME_SECONDS = 1500                            # 전체 실행 시간 상한 (넘으면 남은 단계 생략)
NEWS_MAX_AGE_DAYS = 14

# --- 채널 브리핑 섹션 (끄려면 환경변수를 "0"으로)
NEWS_SECTION = os.getenv("NEWS_SECTION", "1") == "1"
THEME_SECTION = os.getenv("THEME_SECTION", "1") == "1"
CHARTS = os.getenv("CHARTS", "1") == "1"
THEMES_FILE = Path(os.getenv("THEMES_FILE", "themes.txt"))
NEWS_PER_TOPIC = 2
MAX_ALERTS = int(os.getenv("MAX_ALERTS", "5"))        # 한 번에 보내는 상세 알림 수 상한 (그룹별)
CHART_WATCH, CHART_DISC = 3, 2                        # 차트를 그릴 관심종목/발굴종목 수
NEWS_TOPICS = [   # (제목, 구글뉴스 검색어, 언어)
    ("🌍 지정학·중동", "Iran OR Israel OR Ukraine OR Taiwan OR Russia when:2d", "en"),
    ("🛢 유가·에너지", "oil OR OPEC OR crude when:2d", "en"),
    ("🏦 금리·연준·물가", "Federal Reserve OR inflation OR Treasury yields when:2d", "en"),
    ("🤖 AI·반도체", "Nvidia OR semiconductor OR AI data center when:2d", "en"),
    ("🇰🇷 국내 증시", "코스피 OR 환율 OR 증시 when:1d", "ko"),
]

START_TS = time.time()
def time_over(): return time.time() - START_TS > MAX_RUNTIME_SECONDS


# ---------------------------------------------------------------- 공통
def telegram(text, html=False):
    """전송 성공(또는 콘솔 출력)이면 True. 에러 로그에 토큰이 찍히지 않도록 예외 내용은 숨김."""
    if not BOT_TOKEN or not CHAT_ID:
        logging.warning("Telegram credentials missing; output only to console.")
        print(text)
        return True
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": text if html else text[:4000], "disable_web_page_preview": True}
    if html: payload["parse_mode"] = "HTML"
    try:
        r = requests.post(url, json=payload, timeout=20)
        if not r.ok:
            logging.error("Telegram send failed: HTTP %s", r.status_code)
            return False
        return True
    except requests.RequestException as e:
        logging.error("Telegram send failed: %s", type(e).__name__)
        return False

def telegram_photo(png_bytes, caption):
    if not BOT_TOKEN or not CHAT_ID:
        logging.warning("Telegram credentials missing; chart skipped (console only).")
        print("[chart image]", caption)
        return True
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        r = requests.post(url, data={"chat_id": CHAT_ID, "caption": caption[:1000]},
                          files={"photo": ("chart.png", png_bytes, "image/png")}, timeout=60)
        if not r.ok:
            logging.error("Telegram photo failed: HTTP %s", r.status_code)
            return False
        return True
    except requests.RequestException as e:
        logging.error("Telegram photo failed: %s", type(e).__name__)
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

def fmt_cap(x, t=""):
    if not isinstance(x, (int, float)) or not math.isfinite(x) or x <= 0: return "N/A"
    if is_kr(t): return f"{x/1e12:.1f}조원" if x >= 1e12 else f"{x/1e8:,.0f}억원"
    return f"${x/1e12:.2f}T" if x >= 1e12 else (f"${x/1e9:.1f}B" if x >= 1e9 else f"${x/1e6:,.0f}M")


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
            "numberOfAnalystOpinions","sector","industry","shortName",
            "recommendationKey","recommendationMean"]}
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


# ---------------------------------------------------------------- 시장 상태 / 내부자 / 실적일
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

def next_earnings(t):
    """다음 실적 발표일 문자열 (없으면 None)."""
    try:
        cal=yf.Ticker(t).calendar
        ed=cal.get("Earnings Date") if isinstance(cal,dict) else None
        if isinstance(ed,(list,tuple)): ed=ed[0] if ed else None
        if ed is None: return None
        d=pd.to_datetime(ed).date()
        days=(d-datetime.now(timezone.utc).date()).days
        if days<0: return None
        warn=" ⚠️ 실적 임박" if days<=14 else ""
        return f"📅 다음 실적 발표 {d} (D-{days}){warn}"
    except Exception:
        return None


# ---------------------------------------------------------------- 뉴스 (호재/악재 자동 분류)
POS_WORDS=["beat","beats","raise","raises","raised","upgrade","upgraded","upgrades","surge","surges","soar","soars",
           "jump","jumps","record","approval","approved","wins","won","contract","partnership","buyback",
           "outperform","rally","rallies","breakthrough","expands","expansion","strong","accelerat"]
NEG_WORDS=["miss","misses","missed","cut","cuts","downgrade","downgraded","downgrades","plunge","plunges","tumble",
           "tumbles","slump","falls","drop","drops","lawsuit","sued","probe","investigation","recall","layoff",
           "layoffs","bankruptcy","offering","dilution","warning","delay","delays","halt","fraud","weak","concern","concerns"]
_POS_RE=re.compile(r"\b("+"|".join(POS_WORDS)+r")",re.I)
_NEG_RE=re.compile(r"\b("+"|".join(NEG_WORDS)+r")",re.I)

def tag_news(text):
    p=len(_POS_RE.findall(text)); n=len(_NEG_RE.findall(text))
    return "pos" if p>n else ("neg" if n>p else "neu")

def _age_days(when):
    try:
        if isinstance(when,(int,float)): dtm=datetime.fromtimestamp(when,timezone.utc)
        else: dtm=pd.to_datetime(when,utc=True).to_pydatetime()
        return max(0,(datetime.now(timezone.utc)-dtm).days)
    except Exception:
        return None

def get_news(t, n=5):
    """야후 파이낸스 뉴스 헤드라인 (신/구 형식 모두 처리). 실패하면 빈 리스트."""
    try:
        items=yf.Ticker(t).news or []
    except Exception:
        return []
    out=[]
    for it in items:
        try:
            c=it.get("content") if isinstance(it.get("content"),dict) else it
            title=(c.get("title") or "").strip()
            if not title: continue
            summary=c.get("summary") or ""
            prov=c.get("provider")
            pub=(prov.get("displayName") if isinstance(prov,dict) else None) or c.get("publisher") or ""
            url=""
            for k in ("canonicalUrl","clickThroughUrl"):
                v=c.get(k)
                if isinstance(v,dict) and v.get("url"): url=v["url"]; break
            url=url or c.get("link") or ""
            age=_age_days(c.get("pubDate") or c.get("providerPublishTime"))
            if age is not None and age>NEWS_MAX_AGE_DAYS: continue
            out.append(dict(title=title,pub=pub,url=url,age=age,tag=tag_news(title+" "+summary)))
            if len(out)>=n: break
        except Exception:
            continue
    return out

TAG_ICON={"pos":"🔺호재","neg":"🔻악재","neu":"⚪중립"}

def news_line(news):
    if not news: return "📰 최근 뉴스 없음"
    pos=sum(x["tag"]=="pos" for x in news); neg=sum(x["tag"]=="neg" for x in news); neu=len(news)-pos-neg
    top=news[0]["title"]; top=top[:60]+("…" if len(top)>60 else "")
    return f"📰 🔺{pos} 🔻{neg} ⚪{neu} | {top}"

def news_block(news, n=3):
    if not news: return ["📰 최근 뉴스 없음"]
    lines=["📰 최근 뉴스 (키워드 자동분류)"]
    for x in news[:n]:
        title=x["title"][:90]+("…" if len(x["title"])>90 else "")
        age=f", {x['age']}일 전" if x["age"] is not None else ""
        lines.append(f" {TAG_ICON[x['tag']]} {title} ({x['pub']}{age})")
        if x["url"]: lines.append(f"   {x['url']}")
    return lines


# ---------------------------------------------------------------- 중소형주 발굴
def load_universe():
    """S&P 400(중형) + S&P 600(소형) 구성종목 (위키피디아). 실패하면 빈 리스트."""
    urls=["https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
          "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies"]
    tickers=[]
    for url in urls:
        try:
            r=requests.get(url,headers={"User-Agent":"stock-scanner/1.0 (personal use; GitHub Actions)"},timeout=30)
            r.raise_for_status()
            for tb in pd.read_html(io.StringIO(r.text)):
                col=next((c for c in tb.columns if str(c).strip().lower() in ("symbol","ticker symbol","ticker")),None)
                if col is not None and len(tb)>200:
                    tickers+=[str(x).strip().replace(".","-") for x in tb[col].tolist()]
                    break
        except Exception as e:
            logging.warning("Universe load failed (%s): %s",url.rsplit("/",1)[-1],type(e).__name__)
    tickers=[t for t in dict.fromkeys(tickers) if re.fullmatch(r"[A-Z0-9\-]{1,6}",t)]
    return tickers

def bulk_history(batch, min_rows=220):
    """여러 종목 가격을 한 번에 내려받기. {티커: DataFrame}"""
    try:
        data=yf.download(batch,period="1y",interval="1d",auto_adjust=True,group_by="ticker",progress=False,threads=True)
    except Exception:
        return {}
    out={}
    if data is None or data.empty: return out
    need=["Open","High","Low","Close","Volume"]
    if isinstance(data.columns,pd.MultiIndex):
        lv0=set(data.columns.get_level_values(0))
        for t in batch:
            if t in lv0:
                df=data[t].dropna(subset=["Close"])
                if len(df)>=min_rows and all(c in df.columns for c in need): out[t]=df
    elif len(batch)==1 and all(c in data.columns for c in need):
        df=data.dropna(subset=["Close"])
        if len(df)>=min_rows: out[batch[0]]=df
    return out

def discover(exclude):
    """(결과 리스트, 정보 dict). 1차: 가격/거래대금 필터 + 기술점수, 2차: 상위만 재무 반영."""
    info={"universe":0,"screened":0,"note":None}
    uni=[t for t in load_universe() if t not in exclude]
    info["universe"]=len(uni)
    if not uni:
        info["note"]="종목 목록을 가져오지 못해 이번에는 발굴을 건너뛰었습니다."
        return [],info
    pre=[]
    for i in range(0,len(uni),100):
        if time_over(): info["note"]="실행 시간 제한으로 일부 종목만 검토했습니다."; break
        frames=bulk_history(uni[i:i+100])
        for t,df in frames.items():
            try:
                price=float(df["Close"].iloc[-1]); dv=float((df["Close"]*df["Volume"]).tail(20).median())
                if price<MIN_PRICE or dv<MIN_DOLLAR_VOL: continue
                m=indicators(df); s0,_=score(m,{})
                info["screened"]+=1
                pre.append((s0,t,m,df))
            except Exception:
                continue
        time.sleep(1)
    pre.sort(key=lambda x:-x[0])
    results=[]
    for s0,t,m,df in pre[:PRE_TOP]:
        if time_over(): info["note"]="실행 시간 제한으로 일부 후보만 재무 확인했습니다."; break
        f=fundamentals(t); mc=f.get("marketCap")
        if isinstance(mc,(int,float)) and not (MCAP_MIN<=mc<=MCAP_MAX): continue
        s,notes=score(m,f)
        results.append(dict(t=t,m=m,f=f,s=s,notes=notes,df=df))
    if not results and not info["note"]:
        info["note"]="조건에 맞는 후보가 없습니다."
    return results,info


# ---------------------------------------------------------------- 핵심 뉴스 (구글 뉴스 RSS)
def fetch_rss(query, lang, n=2):
    cfg={"en":("en-US","US","US:en"),"ko":("ko","KR","KR:ko")}[lang]
    url="https://news.google.com/rss/search?"+urllib.parse.urlencode({"q":query,"hl":cfg[0],"gl":cfg[1],"ceid":cfg[2]})
    try:
        r=requests.get(url,headers={"User-Agent":"Mozilla/5.0"},timeout=15); r.raise_for_status()
        root=ET.fromstring(r.content)
    except Exception as e:
        logging.warning("RSS failed (%s): %s",query[:20],type(e).__name__)
        return []
    out=[]; seen=set()
    for it in root.iter("item"):
        title=(it.findtext("title") or "").strip(); link=(it.findtext("link") or "").strip()
        src_el=it.find("source"); source=((src_el.text or "").strip() if src_el is not None else "")
        if source and title.endswith(" - "+source): title=title[:-len(" - "+source)]
        key=re.sub(r"\W+","",title.lower())[:40]
        if not title or not link or key in seen: continue
        seen.add(key)
        title=title[:100]+("…" if len(title)>100 else "")
        out.append(dict(title=title,link=link,source=source))
        if len(out)>=n: break
    return out

def news_message():
    """HTML 메시지(링크가 제목에 걸림). 너무 길면 토픽당 1개로 줄임. 가져온 게 없으면 None."""
    fetched=[(label,fetch_rss(q,lang,3)) for label,q,lang in NEWS_TOPICS]
    for n in (NEWS_PER_TOPIC,1):
        lines=["🌐 <b>핵심 뉴스</b> (구글 뉴스 헤드라인 · 제목을 누르면 원문)"]
        got=0
        for label,items in fetched:
            if not items: continue
            lines.append(f"\n<b>{htmllib.escape(label)}</b>")
            for it in items[:n]:
                got+=1
                lines.append(f"• <a href=\"{htmllib.escape(it['link'],quote=True)}\">{htmllib.escape(it['title'])}</a>"
                             +(f" ({htmllib.escape(it['source'])})" if it["source"] else ""))
        if not got: return None
        lines.append("\n※ 헤드라인만 모은 것이며 요약·번역은 하지 않았습니다. 영문 기사는 원문 그대로입니다.")
        msg="\n".join(lines)
        if len(msg)<=3800: return msg
    return msg[:3800].rsplit("\n",1)[0]


# ---------------------------------------------------------------- 테마 모멘텀 (themes.txt)
def load_themes():
    if not THEMES_FILE.exists(): return {}
    themes={}
    for line in THEMES_FILE.read_text(encoding="utf-8").splitlines():
        line=line.strip()
        if not line or line.startswith("#") or ":" not in line: continue
        name,rest=line.split(":",1)
        items=[]
        for tok in rest.split(","):
            tk,_,nm=tok.strip().partition("=")
            if tk.strip(): items.append((tk.strip(), nm.strip() or tk.strip()))
        if items: themes[name.strip()]=items
    return themes

def theme_message():
    themes=load_themes()
    if not themes: return None
    allt=sorted({tk for v in themes.values() for tk,_ in v})
    frames={}
    for i in range(0,len(allt),60):
        if time_over(): break
        frames.update(bulk_history(allt[i:i+60],min_rows=30))
    rows=[]
    for name,items in themes.items():
        rets=[]
        for tk,nm in items:
            df=frames.get(tk)
            if df is None: continue
            c=df["Close"]
            rets.append((nm,float(c.iloc[-1]/c.iloc[-6]-1),float(c.iloc[-1]/c.iloc[-22]-1)))
        if len(rets)>=2:
            rows.append((name,sum(x[1] for x in rets)/len(rets),sum(x[2] for x in rets)/len(rets),rets))
    if not rows: return None
    rows.sort(key=lambda x:-x[2])
    lines=["🧩 테마 모멘텀 (관련주 평균 수익률, 1개월 기준 정렬)"]
    f=lambda x:f"{x*100:+.1f}%"
    for i,(name,w,mth,rets) in enumerate(rows[:6],1):
        ranked=sorted(rets,key=lambda x:-x[2])
        best=" · ".join(f"{nm} {f(r)}" for nm,_,r in ranked[:2])
        worst=f"{ranked[-1][0]} {f(ranked[-1][2])}"
        lines+=["",f"{i}) {name}  1주 {f(w)} · 1개월 {f(mth)}",f"   강세 {best} | 약세 {worst}"]
    lines+=["","※ themes.txt 에 적은 종목만 계산합니다. 수익률은 종가 기준 과거 성과이며 앞으로를 보장하지 않습니다."]
    return "\n".join(lines)


# ---------------------------------------------------------------- 차트 이미지
def make_chart(t, df, m, sup, res, score_):
    """가격 + 이동평균 + 볼린저 + 지지/저항/매물대 PNG (영문 라벨: 서버에 한글 폰트가 없어도 깨지지 않게)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return None
    try:
        close=df["Close"]; d=df.tail(160); c=d["Close"]
        ma20=close.rolling(20).mean().loc[d.index]; sd=close.rolling(20).std().loc[d.index]
        fig,ax=plt.subplots(figsize=(9,5.2),dpi=110)
        ax.fill_between(d.index,ma20-2*sd,ma20+2*sd,color="#93c5fd",alpha=0.18,label="Bollinger (20,2)")
        ax.plot(d.index,c,color="#111827",lw=1.7,label="Close")
        ax.plot(d.index,ma20,color="#f59e0b",lw=1,label="MA20")
        ax.plot(d.index,close.rolling(50).mean().loc[d.index],color="#8b5cf6",lw=1,label="MA50")
        ax.plot(d.index,close.rolling(200).mean().loc[d.index],color="#ef4444",lw=1,label="MA200")
        x0=d.index[0]
        for lab,v in sup[:2]:
            ax.axhline(v,color="#16a34a",ls="--",lw=1); ax.text(x0,v,f" S {v:,.2f}",color="#16a34a",va="bottom",fontsize=8)
        for lab,v in res[:2]:
            ax.axhline(v,color="#dc2626",ls="--",lw=1); ax.text(x0,v,f" R {v:,.2f}",color="#dc2626",va="bottom",fontsize=8)
        if isinstance(m.get("poc"),float) and math.isfinite(m["poc"]):
            ax.axhline(m["poc"],color="#2563eb",ls=":",lw=1.3); ax.text(d.index[-1],m["poc"]," POC",color="#2563eb",va="bottom",ha="right",fontsize=8)
        ax.set_title(f"{t}   |   Score {score_}   |   Last {c.iloc[-1]:,.2f}",fontsize=11)
        ax.grid(alpha=0.25); ax.legend(loc="lower right",fontsize=7,ncol=5,frameon=False)
        fig.autofmt_xdate()
        buf=io.BytesIO(); fig.savefig(buf,format="png",bbox_inches="tight"); plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        logging.warning("Chart failed for %s: %s",t,type(e).__name__)
        return None

def chart_caption(r):
    t,m,f,s=r["t"],r["m"],r["f"],r["s"]
    p=m["price"]; sup,res=levels(m,p)
    return "\n".join([f"📈 {t} · {s}점 · {money(p,t)}",
        f"🛡 지지 {fmt_levels(sup,t,2)}",
        f"🚧 저항 {fmt_levels(res,t,2)}",
        f"📦 매물대 {money(m['poc'],t)} | {target_text(f,p,t)}",
        "차트: 초록 점선=지지(S) · 빨간 점선=저항(R) · 파란 점선=매물대(POC)"])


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

def company_line(f, t):
    bits=[]
    if f.get("sector"): bits.append(f["sector"]+(f"/{f['industry']}" if f.get("industry") else ""))
    bits.append(f"시총 {fmt_cap(f.get('marketCap'),t)}")
    return " · ".join(bits)

REC_KR={"strong_buy":"적극매수","buy":"매수","hold":"중립","underperform":"비중축소","sell":"매도"}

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

def stock_block(i, r, thr, news):
    t,m,f,s=r["t"],r["m"],r["f"],r["s"]
    p=m["price"]; sup,res=levels(m,p)
    icon="🟢" if s>=thr else ("🟡" if s>=thr-WATCH_MARGIN else "⚪")
    return ["",
      f"{i}) {icon} {t} · {s}점 · {money(p,t)}",
      f"   🏢 {company_line(f,t)}",
      f"   🎯 {target_text(f,p,t)}",
      f"   🛡 지지 {fmt_levels(sup,t,2)}",
      f"   🚧 저항 {fmt_levels(res,t,1)}",
      f"   📦 매물대 {money(m['poc'],t)} | RSI {num(m['rsi'],'{:.0f}')} · MACD {'상승' if m['macd']>m['macd_signal'] else '약세'}",
      f"   {news_line(news)}"]

def digest(mac, vals, mode, pts, rnotes, thr, results, news_cache):
    text=macro_text(mac, vals, mode, pts, rnotes, thr, results)
    if not results:
        return text+"\n\n관심종목 데이터를 가져오지 못했습니다 (야후 오류일 수 있음)."
    ranked=sorted(results, key=lambda r:-r["s"])[:DIGEST_TOP]
    lines=[text,"",f"📊 관심종목 점수 상위 {len(ranked)}개 (관찰 {len(results)}개)"]
    for i,r in enumerate(ranked,1):
        lines+=stock_block(i,r,thr,news_cache.get(r["t"],[]))
    lines+=["","🟢 기준 충족 · 🟡 기준-10점 이내 · ⚪ 대기",
            "※ 야후 데이터(지연/오류 가능). 호재/악재는 영문 헤드라인 키워드 자동 분류라 부정확할 수 있습니다. 참고용이며 매수·매도 추천이 아닙니다."]
    return "\n".join(lines)

def disc_digest(results, info, thr, news_cache):
    lines=["🔎 중소형주 발굴 (S&P 400/600 구성종목)",
           f"검토 {info['screened']}개 → 기술점수 상위 {PRE_TOP}개 재무 확인 → 후보 {len(results)}개"]
    if info.get("note"): lines.append(f"ℹ️ {info['note']}")
    ranked=sorted(results, key=lambda r:-r["s"])[:DISC_TOP]
    for i,r in enumerate(ranked,1):
        lines+=stock_block(i,r,thr,news_cache.get(r["t"],[]))
    lines+=["","⚠️ 중소형주는 변동성·유동성 위험이 큽니다. 후보는 기술적 신호와 재무 점수 기준의 참고용 목록입니다."]
    return "\n".join(lines)

def report(t, m, f, s, notes, thr, ins=None, news=None, earn=None, disc=False):
    p=m["price"]; sup,res=levels(m,p)
    name=f.get("shortName") or t
    lines=[f"🟢 {t} · 점수 {s}/100 (기준 {thr:g})"+(" · 🔎중소형 발굴" if disc else ""),
      f"🏢 {name} · {company_line(f,t)}",
      f"💵 현재가 {money(p,t)}",
      f"🎯 {target_text(f,p,t)}"]
    rec=f.get("recommendationKey")
    if rec in REC_KR:
        mean=f.get("recommendationMean")
        lines.append(f"🗳 애널리스트 의견: {REC_KR[rec]}"+(f" (평균 {mean:.1f}/5, 1=적극매수)" if isinstance(mean,(int,float)) else ""))
    if earn: lines.append(earn)
    lines+=[f"🛡 지지: {fmt_levels(sup,t)}",
      f"🚧 저항: {fmt_levels(res,t)}",
      f"📦 매물대(POC): {money(m['poc'],t)}",
      f"📈 RSI {num(m['rsi'],'{:.0f}')} · MACD {'상승' if m['macd']>m['macd_signal'] else '약세'} · Stoch {num(m['stoch_k'],'{:.0f}')}/{num(m['stoch_d'],'{:.0f}')} · 거래량 {num(m['volume_ratio'],'{:.1f}')}배 · ATR {money(m['atr'],t)}",
      f"💼 선행PER {num(f.get('forwardPE'))} · 매출성장 {pct(f.get('revenueGrowth'))} · 이익성장 {pct(f.get('earningsGrowth'))} · 영업마진 {pct(f.get('operatingMargins'))}",
      f"💰 현금 {fmt_cap(f.get('totalCash'),t)} / 부채 {fmt_cap(f.get('totalDebt'),t)}"]
    if ins: lines.append("🕴 "+ins)
    lines+=news_block(news or [])
    lines.append("✅ 근거: "+(", ".join(notes) if notes else "데이터 부족"))
    lines.append("⚠️ 참고용 신호이며 매수·매도 추천이 아닙니다. 데이터는 야후(지연/오류 가능).")
    return "\n".join(lines)


# ---------------------------------------------------------------- 실행
def process_alerts(results, base, thr, news_cache, disc=False):
    """기준 충족(신규/점수 10점 이상 변화) 종목 상세 알림. 점수 상위 MAX_ALERTS개만 상세, 나머지는 한 줄 요약."""
    new=dict(base); sent=0; overflow=[]
    for r in sorted(results,key=lambda r:-r["s"]):
        t,m,f,s,notes=r["t"],r["m"],r["f"],r["s"],r["notes"]
        prev=base.get(t,{})
        new[t]={"score":s,"qualified":s>=thr,"price":m["price"],"date":m["timestamp"]}
        changed=(s>=thr and (not prev.get("qualified") or abs(s-prev.get("score",0))>=10))
        if changed:
            if sent>=MAX_ALERTS:
                overflow.append(f"{t}({s})")
                continue
            news=news_cache.get(t) or get_news(t)
            msg=report(t,m,f,s,notes,thr,insider_summary(t),news,next_earnings(t),disc)
            if telegram(msg):
                sent+=1
            else:
                new[t]["qualified"]=False   # 전송 실패 시 다음 실행에서 다시 시도
        elif s>=thr:
            logging.info("%s score %s; no material change alert",t,s)
    if overflow:
        label="중소형 발굴" if disc else "관심종목"
        telegram(f"➕ {label} 기준 충족 {len(overflow)}개 더 있음 (상세 알림은 점수 상위 {MAX_ALERTS}개만): "+", ".join(overflow[:15]))
    return new

def run_scan():
    global START_TS
    START_TS=time.time()
    state=load_state(); old=state.get("signals",{}); old_disc=state.get("disc",{})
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
            results.append(dict(t=t,m=m,f=f,s=s,notes=notes,df=df))
        except Exception:
            logging.exception("Scan failed for %s",t)

    disc_results,disc_info=[],{"universe":0,"screened":0,"note":None}
    if DISCOVER and not time_over():
        try:
            disc_results,disc_info=discover(set(syms))
        except Exception:
            logging.exception("Discovery failed")
            disc_info["note"]="발굴 중 오류가 나서 이번에는 건너뛰었습니다."

    news_cache={}
    for r in sorted(results,key=lambda r:-r["s"])[:DIGEST_TOP]+sorted(disc_results,key=lambda r:-r["s"])[:DISC_TOP]:
        if not time_over(): news_cache[r["t"]]=get_news(r["t"])

    telegram(digest(mac,vals,mode,pts,rnotes,thr,results,news_cache))            # 1) 일일 요약
    if NEWS_SECTION and not time_over():                                          # 2) 핵심 뉴스
        try:
            nm=news_message()
            if nm: telegram(nm, html=True)
        except Exception:
            logging.exception("News section failed")
    if THEME_SECTION and not time_over():                                         # 3) 테마 모멘텀
        try:
            tm=theme_message()
            if tm: telegram(tm)
        except Exception:
            logging.exception("Theme section failed")
    if DISCOVER:                                                                  # 4) 중소형주 발굴
        telegram(disc_digest(disc_results,disc_info,thr,news_cache))
    if CHARTS:                                                                    # 5) 차트 이미지
        picks=sorted(results,key=lambda r:-r["s"])[:CHART_WATCH]+sorted(disc_results,key=lambda r:-r["s"])[:CHART_DISC]
        for r in picks:
            if time_over(): break
            sup,res=levels(r["m"],r["m"]["price"])
            png=make_chart(r["t"],r["df"],r["m"],sup,res,r["s"])
            if png: telegram_photo(png,chart_caption(r))

    base={t:old[t] for t in syms if t in old}
    state["signals"]=process_alerts(results,base,thr,news_cache)                  # 상세 알림
    state["disc"]={t:v for t,v in process_alerts(disc_results,old_disc,thr,news_cache,disc=True).items()
                   if t in {r["t"] for r in disc_results}}
    state["last_scan"]=datetime.now(timezone.utc).isoformat()
    save_state(state)

if __name__=="__main__":
    if os.getenv("RUN_ONCE","0")=="1":   # GitHub Actions: 한 번만 실행하고 종료
        run_scan()
    else:
        while True:
            run_scan()
            time.sleep(SCAN_INTERVAL)
