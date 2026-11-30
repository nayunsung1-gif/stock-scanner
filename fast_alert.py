"""
fast_alert.py - 준실시간 속보 알림 (GitHub Actions 30분 간격 실행, 새 소식이 있을 때만 전송)
 1) 뉴스 속보: 지정학 / 유가 / 금리 / 국내 증시 핵심 헤드라인 (구글 뉴스 RSS, 최근 2시간, 중복 제거)
 2) 급변동: 관심종목(watchlist.txt) 일간 ±N%, VIX 급등·30 돌파, 20일 고점 돌파/저점 이탈,
            52주 신고가, 200일선 상향 돌파/하향 이탈
- 같은 소식은 다시 보내지 않습니다. 첫 실행은 현재 뉴스를 조용히 저장만 합니다.
- 야후 시세는 지연될 수 있고, 참고용이며 매수·매도 추천이 아닙니다.
환경변수: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (필수) / FAST_STOCK_MOVE(%) FAST_VIX_MOVE(%) FAST_NEWS_MAX (선택)
"""
import os, re, json, hashlib, logging, requests
import html as htmllib
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path
import pandas as pd
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
STATE_FILE = Path(os.getenv("FAST_STATE_FILE", "fast_state.json"))
WATCHLIST_FILE = Path(os.getenv("WATCHLIST_FILE", "watchlist.txt"))
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
STOCK_MOVE = float(os.getenv("FAST_STOCK_MOVE", "5")) / 100   # 종목 일간 변동 알림 기준
VIX_MOVE = float(os.getenv("FAST_VIX_MOVE", "10")) / 100      # VIX 일간 상승 알림 기준
NEWS_MAX = int(os.getenv("FAST_NEWS_MAX", "6"))                # 한 번에 보내는 뉴스 수 상한

NEWS_TOPICS = [   # (제목, 구글뉴스 검색어, 언어)  - 최근 2시간 이내 기사만
    ("🌍 지정학", '(Iran OR Israel OR Hormuz OR Taiwan OR Russia OR Ukraine OR "North Korea") (strike OR attack OR missile OR sanctions OR ceasefire OR blockade) when:2h', "en"),
    ("🛢 유가", "(oil OR crude OR OPEC) (surge OR plunge OR jumps OR tumbles OR cut OR output) when:2h", "en"),
    ("🏦 금리·연준", '(Fed OR "Federal Reserve" OR Powell OR "Treasury yields" OR inflation) (rate OR hike OR cut OR surprise OR emergency) when:2h', "en"),
    ("🇰🇷 국내", "(속보 OR 긴급 OR 급락 OR 폭락 OR 서킷브레이커 OR 사이드카) (코스피 OR 환율 OR 증시) when:2h", "ko"),
]


# ---------------------------------------------------------------- 공통
def telegram(text, html=False):
    """전송 성공(또는 콘솔 출력)이면 True. 에러 로그에 토큰이 찍히지 않도록 예외 내용은 숨김."""
    if not BOT_TOKEN or not CHAT_ID:
        logging.warning("Telegram credentials missing; output only to console.")
        print(text)
        return True
    payload = {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True}
    if html: payload["parse_mode"] = "HTML"
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json=payload, timeout=20)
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
    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False))

def symbols():
    if WATCHLIST_FILE.exists():
        return [s.strip() for s in WATCHLIST_FILE.read_text().splitlines() if s.strip() and not s.startswith("#")]
    return ["NVDA","MSFT","GOOGL","AMZN","META","PLTR","RKLB","RDW","IONQ","TEM","HIMS"]

def is_kr(t): return t.endswith((".KS", ".KQ"))

def money(x, t=""):
    return f"{x:,.0f}원" if is_kr(t) else f"${x:,.2f}"

def kst_now():
    return datetime.now(timezone.utc) + timedelta(hours=9)


# ---------------------------------------------------------------- 뉴스 속보
def fetch_rss(query, lang, n=5):
    cfg = {"en": ("en-US", "US", "US:en"), "ko": ("ko", "KR", "KR:ko")}[lang]
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, "hl": cfg[0], "gl": cfg[1], "ceid": cfg[2]})
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception as e:
        logging.warning("RSS failed (%s): %s", query[:18], type(e).__name__)
        return None
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip(); link = (it.findtext("link") or "").strip()
        src_el = it.find("source"); source = ((src_el.text or "").strip() if src_el is not None else "")
        if source and title.endswith(" - " + source): title = title[:-len(" - " + source)]
        if not title or not link: continue
        out.append(dict(title=title[:110] + ("…" if len(title) > 110 else ""), link=link, source=source))
        if len(out) >= n: break
    return out

def news_id(title):
    return hashlib.sha1(re.sub(r"\W+", "", title.lower()).encode("utf-8")).hexdigest()[:12]

def news_alerts(state):
    """(메시지 또는 None, 기록할 id 목록, 조회 성공 여부). 첫 실행이면 조용히 저장만."""
    first = not state.get("news_init")
    seen = state["news_seen"]; fresh, ids, ok = [], set(), False
    for label, q, lang in NEWS_TOPICS:
        items = fetch_rss(q, lang)
        if items is None: continue
        ok = True
        for it in items:
            i = news_id(it["title"])
            if i in seen or i in ids: continue
            ids.add(i); it["id"] = i; it["topic"] = label; fresh.append(it)
    if not ok: return None, [], False
    if first:
        logging.info("First run: %d headlines saved silently.", len(fresh))
        return None, [x["id"] for x in fresh], True
    if not fresh: return None, [], True
    show = fresh[:NEWS_MAX]
    lines = [f"🚨 <b>뉴스 속보</b> {len(show)}건 (KST {kst_now():%H:%M})"]
    last = None
    for it in show:
        if it["topic"] != last:
            lines.append(f"\n<b>{htmllib.escape(it['topic'])}</b>"); last = it["topic"]
        lines.append(f"• <a href=\"{htmllib.escape(it['link'], quote=True)}\">{htmllib.escape(it['title'])}</a>"
                     + (f" ({htmllib.escape(it['source'])})" if it["source"] else ""))
    if len(fresh) > len(show): lines.append(f"\n…외 {len(fresh)-len(show)}건 더 있음")
    lines.append("\n※ 헤드라인만 전달합니다. 영문 기사는 원문 그대로입니다.")
    msg = "\n".join(lines)
    if len(msg) > 3900: msg = msg[:3900].rsplit("\n", 1)[0]
    return msg, [x["id"] for x in fresh], True


# ---------------------------------------------------------------- 급변동 감지
def _frames(tickers):
    try:
        data = yf.download(tickers, period="1y", interval="1d", auto_adjust=True, group_by="ticker", progress=False, threads=True)
    except Exception as e:
        logging.warning("Price download failed: %s", type(e).__name__); return {}
    out = {}
    if data is None or data.empty or not isinstance(data.columns, pd.MultiIndex): return out
    lv0 = set(data.columns.get_level_values(0))
    for t in tickers:
        if t in lv0:
            df = data[t].dropna(subset=["Close"])
            if len(df) >= 60 and all(c in df.columns for c in ("High", "Low", "Close")): out[t] = df
    return out

def price_alerts(state):
    """(메시지 또는 None, 기록할 키 {key: 날짜})."""
    syms = symbols(); frames = _frames(syms + ["^VIX"])
    done = state["events"]; lines = []; newkeys = {}
    for t in syms + ["^VIX"]:
        df = frames.get(t)
        if df is None: continue
        c = df["Close"]; last = float(c.iloc[-1]); prev = float(c.iloc[-2]); chg = last / prev - 1
        day = str(df.index[-1].date()); labels = []
        def add(tag, text):
            key = f"{t}:{tag}:{day}"
            if key not in done: labels.append(text); newkeys[key] = day
        if t == "^VIX":
            if chg >= VIX_MOVE: add("vixup", f"급등 {chg*100:+.1f}%")
            if prev < 30 <= last: add("vix30", "30 상향 돌파")
            if labels: lines.append(f"😨 VIX {last:.1f} — " + ", ".join(labels))
            continue
        if chg >= STOCK_MOVE: add("up", f"일간 급등 {chg*100:+.1f}%")
        if chg <= -STOCK_MOVE: add("down", f"일간 급락 {chg*100:+.1f}%")
        hi20 = float(df["High"].iloc[-21:-1].max()); lo20 = float(df["Low"].iloc[-21:-1].min())
        hi52 = float(df["High"].iloc[-253:-1].max())
        if last > hi52: add("hi52", "52주 신고가")
        elif last > hi20: add("hi20", "20일 고점 돌파(저항)")
        if last < lo20: add("lo20", "20일 저점 이탈(지지)")
        if len(c) >= 201:
            s = c.rolling(200).mean()
            if prev < float(s.iloc[-2]) and last >= float(s.iloc[-1]): add("ma200up", "200일선 상향 돌파")
            if prev >= float(s.iloc[-2]) and last < float(s.iloc[-1]): add("ma200dn", "200일선 하향 이탈")
        if labels:
            icon = "📉" if chg <= -STOCK_MOVE or any("이탈" in x for x in labels) else "🚀" if chg >= STOCK_MOVE else "🔺"
            lines.append(f"{icon} {t} {money(last, t)} ({chg*100:+.1f}%) — " + ", ".join(labels))
    if not lines: return None, {}
    msg = "\n".join([f"⚡ 급변동 알림 (KST {kst_now():%H:%M})"] + lines +
                    ["", "※ 야후 시세(지연 가능), 일봉 기준. 참고용이며 매수·매도 추천이 아닙니다."])
    return msg, newkeys


# ---------------------------------------------------------------- 실행
def main():
    state = load_state()
    state.setdefault("news_seen", {}); state.setdefault("events", {})
    now = datetime.now(timezone.utc); stamp = now.isoformat()

    try:
        msg, ids, ok = news_alerts(state)
        if ok and (msg is None or telegram(msg, html=True)):     # 조용히 저장(첫 실행/새 글 없음) 또는 전송 성공
            for i in ids: state["news_seen"][i] = stamp
            state["news_init"] = True
    except Exception:
        logging.exception("News check failed")

    try:
        msg, keys = price_alerts(state)
        if msg and telegram(msg):
            for k in keys: state["events"][k] = stamp
    except Exception:
        logging.exception("Price check failed")

    state["news_seen"] = {k: v for k, v in state["news_seen"].items() if v >= (now - timedelta(days=3)).isoformat()}
    state["events"] = {k: v for k, v in state["events"].items() if v >= (now - timedelta(days=10)).isoformat()}
    state["last_run"] = stamp
    save_state(state)

if __name__ == "__main__":
    main()
