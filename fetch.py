# -*- coding: utf-8 -*-
"""
서남권 비상근무 예보 - 자료 받기·계산 스크립트
GitHub Actions가 1시간마다 실행합니다. 결과는 duty/data.json 에 저장됩니다.
필요한 것: 저장소 Secrets 에 KMA_KEY (공공데이터포털 일반 인증키, Decoding 값)
"""
import json, os, re, sys, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
KEY = os.environ.get("KMA_KEY", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data.json")

# 서울서남권 7개 구가 걸치는 기상청 격자 (구청·동 위치로 계산 + 기상청 격자표)
GRIDS = [(58, 126), (58, 125), (58, 124), (59, 124), (59, 125), (59, 126)]   # 서울서남권 (비 기준)
# 서울 25개 구 격자 (눈 기준: 금천구 제설 발령은 서울시 전체 발령을 따름)
GRIDS_SEOUL = sorted(set(GRIDS + [(60, 127), (60, 126), (61, 127), (62, 126), (62, 128), (61, 128),
                                  (61, 129), (59, 127), (61, 125), (61, 126)]))

# 인증키 종류에 따라 주소를 고릅니다.
#  - 공공데이터포털 키: 길고 % 또는 = 가 섞인 경우가 많음
#  - 기상청 API허브 키: 22자 안팎 (예: P_Jsj8k...)
IS_HUB = len(KEY) <= 30
if IS_HUB:
    BASE = "https://apihub.kma.go.kr/api/typ02/openApi"
    KEY_NAME = "authKey"
else:
    BASE = "http://apis.data.go.kr/1360000"
    KEY_NAME = "serviceKey"
FCST_URL = BASE + "/VilageFcstInfoService_2.0/getVilageFcst"
WRN_URL = BASE + "/WthrWrnInfoService/getWthrWrnMsg"  # 기상특보 통보문 (서울 지점 109)


def open_retry(req, tries=3, timeout=40):
    """기상청 서버가 느릴 때를 대비해 40초씩 최대 3번 시도."""
    import time
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500:      # 4xx(인증·신청 문제)는 다시 해도 같으니 바로 알림
                raise
            last = e              # 5xx(기상청 서버 과부하 등)는 다시 시도
            time.sleep(5)
        except Exception as e:
            last = e
            time.sleep(5)
    raise RuntimeError("%d번 시도했지만 응답 없음 (%s)" % (tries, last))


def call(url, params, tries=3, timeout=40):
    q = urllib.parse.urlencode(dict(params, dataType="JSON", **{KEY_NAME: KEY}))
    req = urllib.request.Request(url + "?" + q, headers={"User-Agent": "Mozilla/5.0"})
    try:
        txt = open_retry(req, tries, timeout).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300].replace("\n", " ")
        raise RuntimeError("HTTP %s (%s) 응답내용: %s" % (e.code, "API허브" if IS_HUB else "공공데이터포털", body))
    try:
        data = json.loads(txt)
    except ValueError:
        raise RuntimeError("JSON이 아닌 응답: " + txt[:200])
    head = data.get("response", {}).get("header", {})
    if head.get("resultCode") == "03":   # NO_DATA: 해당 기간 자료 없음
        return []
    if head.get("resultCode") not in ("00", None):
        raise RuntimeError("API 오류 %s %s" % (head.get("resultCode"), head.get("resultMsg")))
    items = data.get("response", {}).get("body", {}).get("items", {})
    items = items.get("item", []) if isinstance(items, dict) else []
    return items if isinstance(items, list) else [items]


def latest_base(now):
    # 단기예보 발표: 02,05,08,11,14,17,20,23시 (발표 후 약 10분 뒤 제공)
    t = now - timedelta(minutes=15)
    for h in (23, 20, 17, 14, 11, 8, 5, 2):
        if t.hour >= h:
            return t.strftime("%Y%m%d"), "%02d00" % h
    y = t - timedelta(days=1)
    return y.strftime("%Y%m%d"), "2300"


def num(v, unit):
    """'적설없음' '1.0cm 미만' '3.2cm' '5.0cm 이상' '30.0~50.0mm' 같은 글자를 숫자로."""
    if v is None:
        return 0.0
    s = str(v)
    if "없음" in s:
        return 0.0
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", s)]
    if not nums:
        return 0.0
    if "미만" in s:
        return nums[0] / 2
    return max(nums)  # 범위는 큰 쪽(보수적으로)


GC = (59, 124)          # 금천구 격자 (현재 날씨용)
GC_SKY = {}             # 금천구 하늘상태: 'YYYYMMDDHH' -> 1 맑음 / 3 구름많음 / 4 흐림
GC_TMNX = {}            # 금천구 최저·최고: 'YYYYMMDD' -> {"tmn":, "tmx":}
GC_HOUR = {}            # 금천구 시간별 예보: 'YYYYMMDDHH' -> {tmp, sky, pty, pop, pcp, sno, reh, wsd}


def get_forecast():
    """서울 전체(주 계산)와 서울서남권(참고) 두 가지로 격자 최댓값을 모음."""
    base_date, base_time = latest_base(datetime.now(KST))
    seoul, sw = {}, {}
    new = lambda: {"pop": 0, "sno": 0.0, "pcp": 0.0, "pty": 0, "tmp": 99.0}
    for nx, ny in GRIDS_SEOUL:
        targets = [seoul] + ([sw] if (nx, ny) in GRIDS else [])
        items = call(FCST_URL, dict(pageNo=1, numOfRows=1500, base_date=base_date,
                                    base_time=base_time, nx=nx, ny=ny))
        for it in items:
            k = it["fcstDate"] + it["fcstTime"][:2]
            c, v = it["category"], it["fcstValue"]
            for T in targets:
                h = T.setdefault(k, new())
                if c == "POP":
                    h["pop"] = max(h["pop"], int(float(v)))
                elif c == "SNO":
                    h["sno"] = max(h["sno"], num(v, "cm"))
                elif c == "PCP":
                    h["pcp"] = max(h["pcp"], num(v, "mm"))
                elif c == "PTY":
                    h["pty"] = max(h["pty"], int(float(v)))
                elif c == "TMP":
                    h["tmp"] = min(h["tmp"], float(v))
            if (nx, ny) == GC:
                g = GC_HOUR.setdefault(k, {})
                if c in ("TMP", "WSD"):
                    g[c.lower()] = round(float(v), 1)
                elif c in ("SKY", "PTY", "POP", "REH"):
                    g[c.lower()] = int(float(v))
                elif c == "PCP":
                    g["pcp"] = num(v, "mm")
                elif c == "SNO":
                    g["sno"] = num(v, "cm")
                if c == "SKY":
                    GC_SKY[k] = int(float(v))
                elif c in ("TMN", "TMX"):
                    GC_TMNX.setdefault(it["fcstDate"], {})[c.lower()] = float(v)
    return base_date + base_time, dict(sorted(seoul.items())), dict(sorted(sw.items()))


def gc_detail():
    """금천구 상세 예보: 지금부터 24시간 시간별 + 오늘·내일·모레 오전/오후 요약 (기상청 단기예보, 금천구 격자)."""
    now = datetime.now(KST).strftime("%Y%m%d%H")
    keys = [k for k in sorted(GC_HOUR) if k >= now and "tmp" in GC_HOUR[k]]
    hourly = [dict(k=k, **GC_HOUR[k]) for k in keys[:24]]
    def wcode(hs):
        p = max((h.get("pty", 0) for h in hs), default=0)
        if p:
            return {1: "rain", 2: "sleet", 3: "snow", 4: "rain"}.get(p, "rain")
        sk = [h.get("sky", 1) for h in hs]
        return {1: "sun", 3: "partly", 4: "cloud"}.get(max(set(sk), key=sk.count), "cloud")
    days = []
    for d in sorted({k[:8] for k in GC_HOUR})[:5]:      # 중기예보가 시작되는 날 전까지 빈 날이 없게
        hs = [GC_HOUR[k] for k in sorted(GC_HOUR) if k[:8] == d]
        if len(hs) < 2 and d != now[:8]:                 # 마지막 날 0시 한 칸만 있는 날은 뺌
            continue
        am = [h for k, h in sorted(GC_HOUR.items()) if k[:8] == d and int(k[8:]) < 12]
        pm = [h for k, h in sorted(GC_HOUR.items()) if k[:8] == d and int(k[8:]) >= 12]
        mm = GC_TMNX.get(d, {})
        tt = [h["tmp"] for h in hs if "tmp" in h]
        days.append({"d": d,
                     "tmn": mm.get("tmn", min(tt) if tt else None), "tmx": mm.get("tmx", max(tt) if tt else None),
                     "amPop": max((h.get("pop", 0) for h in am), default=None) if am else None,
                     "pmPop": max((h.get("pop", 0) for h in pm), default=None) if pm else None,
                     "am": wcode(am) if am else "", "pm": wcode(pm) if pm else ""})
    return {"hourly": hourly, "days": days}


MID_LAND_URL = BASE + "/MidFcstInfoService/getMidLandFcst"   # 중기 육상예보 (날씨·강수확률)
MID_TA_URL = BASE + "/MidFcstInfoService/getMidTa"           # 중기 기온예보
MID_LAND_REG = "11B00000"   # 서울·인천·경기도
MID_TA_REG = "11B10101"     # 서울


def mid_tmfc(now):
    """중기예보 발표시각: 06시·18시 하루 두 번. 발표 직후엔 자료가 늦게 올라오므로 30분 여유."""
    t = now - timedelta(minutes=30)
    if t.hour >= 18:
        return t.strftime("%Y%m%d") + "1800", t.date()
    if t.hour >= 6:
        return t.strftime("%Y%m%d") + "0600", t.date()
    y = t - timedelta(days=1)
    return y.strftime("%Y%m%d") + "1800", y.date()


def wf_code(txt):
    txt = txt or ""
    if "눈" in txt and "비" in txt:
        return "sleet"
    if "눈" in txt:
        return "snow"
    if "비" in txt or "소나기" in txt:
        return "rain"
    if "흐림" in txt:
        return "cloud"
    if "구름많음" in txt:
        return "partly"
    if "맑음" in txt:
        return "sun"
    return ""


def get_mid():
    """기상청 중기예보(3~10일 뒤) — 서울·인천·경기 육상예보 + 서울 기온. '비상근무 점쳐보기'용."""
    now = datetime.now(KST)
    tmfc, d0 = mid_tmfc(now)
    land = call(MID_LAND_URL, {"pageNo": 1, "numOfRows": 10, "regId": MID_LAND_REG, "tmFc": tmfc})
    if not land:
        tmfc, d0 = mid_tmfc(now - timedelta(hours=12))   # 아직 안 올라왔으면 직전 발표분
        land = call(MID_LAND_URL, {"pageNo": 1, "numOfRows": 10, "regId": MID_LAND_REG, "tmFc": tmfc})
    if not land:
        raise RuntimeError("중기 육상예보 자료 없음 (%s)" % tmfc)
    L = land[0]
    try:
        ta = call(MID_TA_URL, {"pageNo": 1, "numOfRows": 10, "regId": MID_TA_REG, "tmFc": tmfc})
        T = ta[0] if ta else {}
    except Exception:
        T = {}
    days = []
    for n in range(3, 11):
        d = (d0 + timedelta(days=n)).strftime("%Y%m%d")
        am, pm = L.get("wf%dAm" % n), L.get("wf%dPm" % n)
        if am is None and pm is None:
            am = pm = L.get("wf%d" % n)
        if am is None:
            continue
        pa = L.get("rnSt%dAm" % n, L.get("rnSt%d" % n))
        pp = L.get("rnSt%dPm" % n, L.get("rnSt%d" % n))
        def to_i(v):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return None
        days.append({"d": d, "am": wf_code(am), "pm": wf_code(pm), "amPop": to_i(pa), "pmPop": to_i(pp),
                     "tmn": to_i(T.get("taMin%d" % n)), "tmx": to_i(T.get("taMax%d" % n)),
                     "amTxt": am, "pmTxt": pm})
    return {"tmFc": tmfc, "days": days}


NOW_URL = BASE + "/VilageFcstInfoService_2.0/getUltraSrtNcst"


# 초단기예보(앞으로 6시간): 단기예보에 안 나오는 '눈날림'까지 표시됨. 서울 다섯 곳만 봄
ULTRA_URL = BASE + "/VilageFcstInfoService_2.0/getUltraSrtFcst"
GRIDS_ULTRA = [(59, 124), (58, 126), (60, 127), (61, 126), (61, 129)]


def is_snow(pty, tmp):
    """3 눈, 7 눈날림은 눈. 2 비/눈, 6 빗방울·눈날림은 1도 이하일 때만 눈으로 봄."""
    return pty in (3, 7) or (pty in (2, 6) and tmp is not None and tmp <= 1)


def get_ultra():
    """앞으로 6시간 안에 서울에 눈·눈날림 예보가 있는 첫 시각('YYYYMMDDHH'), 없으면 ''."""
    t = datetime.now(KST) - timedelta(minutes=45)      # 매시 30분 발표, 45분쯤 제공
    first, got = "", 0
    for nx, ny in GRIDS_ULTRA:
        cell = {}
        for it in call(ULTRA_URL, dict(pageNo=1, numOfRows=100, base_date=t.strftime("%Y%m%d"),
                                       base_time=t.strftime("%H30"), nx=nx, ny=ny), tries=1, timeout=20):
            if it["category"] in ("PTY", "T1H"):
                cell.setdefault(it["fcstDate"] + it["fcstTime"][:2], {})[it["category"]] = float(it["fcstValue"])
                got += 1
        for k, c in cell.items():
            if is_snow(int(c.get("PTY", 0)), c.get("T1H")) and (not first or k < first):
                first = k
    if not got:
        raise RuntimeError("초단기예보 자료 없음")      # '눈 없음'과 구분해서 기록
    return first


# ---- 서울시 비상근무 단계: 뉴스 목록(RSS)의 제목·요약에서 뽑음. 못 읽어도 다른 계산에는 영향 없음
NEWS_KINDS = {"제설": ("서울시 제설 비상근무 단계", r"제설|강설|적설"),
              "수방": ("서울시 풍수해 비상근무 단계", r"풍수해|호우|수방|집중호우")}
NEWS_URLS = {"google": "https://news.google.com/rss/search?q=%s%%20when%%3A2d&hl=ko&gl=KR&ceid=KR:ko",
             "bing": "https://www.bing.com/news/search?q=%s&format=rss&setlang=ko&cc=KR"}
STAGE_RE = re.compile(r"([123])\s*단계(?:를|로|\s|비상근무|근무|체제|체계|'|\"|’|”)*(발령|돌입|가동|격상|상향)(?!\s*(?:을|를)?\s*(?:검토|하는 방안|여부|가능))")
TIME_RE = re.compile(r"(?:(\d{1,2})일(?:\([^)]*\))?\s*)?(오전|오후|새벽|밤|저녁|낮)\s*(\d{1,2})시\s*(?:(\d{1,2})분)?\s*부터")


def parse_news(text, pub, words):
    """기사 제목+요약 한 건 → (단계, 시작시각 또는 None). 서울시 발령 기사가 아니면 None."""
    text = re.sub(r"<[^>]+>|&nbsp;|\*", " ", text)
    if "서울" not in text or not re.search(words, text):
        return None
    m = STAGE_RE.search(text)
    if not m:
        return None
    st = None
    t = TIME_RE.search(text)
    if t:
        h = int(t.group(3)) % 24
        if t.group(2) in ("오후", "저녁", "밤", "낮") and 1 <= h < 12 and not (t.group(2) == "밤" and h < 5):
            h += 12
        st = pub.replace(hour=h, minute=int(t.group(4) or 0), second=0, microsecond=0)
        if t.group(1):
            for k in (0, 1, -1, 2, -2):          # 기사 날짜에서 가까운 'N일'
                if (st + timedelta(days=k)).day == int(t.group(1)):
                    st += timedelta(days=k)
                    break
            else:
                st = None
    return int(m.group(1)), st


def pick_order(items, kind, now):
    """기사 여러 건 → 발령 상태. 36시간 안 기사 2건 이상이 같은 단계를 말할 때만 믿음."""
    got = []
    for text, pub in items:
        if not timedelta(0) <= now - pub <= timedelta(hours=36):
            continue
        r = parse_news(text, pub, NEWS_KINDS[kind][1])
        if r:
            got.append((r[0], r[1], pub))
    ok = [n for n in (3, 2, 1) if sum(1 for g in got if g[0] == n) >= 2]
    if not ok:
        return None
    # 단계가 바뀌면 가장 최근 기사 쪽을 따름
    n = max(ok, key=lambda k: max(g[2] for g in got if g[0] == k))
    G = [g for g in got if g[0] == n]
    ts = [g[1] for g in G if g[1]]
    start = max(set(ts), key=ts.count) if ts else min(g[2] for g in G)
    if now - start > timedelta(hours=48):
        return None
    return {"kind": kind, "n": n, "start": start.strftime("%Y-%m-%d %H:%M"), "timeKnown": bool(ts), "count": len(G)}


def get_order():
    import email.utils
    import html
    import xml.etree.ElementTree as ET
    now = datetime.now(KST)
    kind = "제설" if now.month in (11, 12, 1, 2, 3) else "수방"
    items, seen, log = [], set(), {}
    for name, u in NEWS_URLS.items():
        try:
            req = urllib.request.Request(u % urllib.parse.quote(NEWS_KINDS[kind][0]), headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(open_retry(req, 1, 15))
            c = 0
            for it in root.iter("item"):
                title = html.unescape(it.findtext("title") or "")
                key = re.sub(r"\W", "", title.rsplit(" - ", 1)[0])
                p = email.utils.parsedate_to_datetime(it.findtext("pubDate"))
                p = (p if p.tzinfo else p.replace(tzinfo=timezone.utc)).astimezone(KST)
                c += 1
                if key not in seen:
                    seen.add(key)
                    items.append((title + " " + html.unescape(it.findtext("description") or ""), p))
            log[name] = c
        except Exception as e:
            log[name] = str(e)[:120]
    if not any(isinstance(v, int) for v in log.values()):
        raise RuntimeError("뉴스 받기 실패: %s" % log)
    return pick_order(items, kind, now), log


def recent_snow_warning(hours=36):
    """최근 36시간 안에 서울 대설특보(예비 포함)가 있었는지 예측 기록에서 확인."""
    lim = (datetime.now(KST) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
    try:
        for ln in open(HIST, encoding="utf-8").read().splitlines()[1:]:
            c = ln.split(",")
            if len(c) > 12 and c[0] >= lim and (c[11] not in ("", "0") or c[12] == "1"):
                return True
    except OSError:
        pass
    return False


def get_now(old):
    """금천구 현재 날씨 (기상청 초단기실황: 매시 정시 관측, 약 40분 뒤 제공)."""
    t = datetime.now(KST) - timedelta(minutes=45)
    items = call(NOW_URL, dict(pageNo=1, numOfRows=50, base_date=t.strftime("%Y%m%d"),
                               base_time=t.strftime("%H00"), nx=GC[0], ny=GC[1]))
    v = {it["category"]: it["obsrValue"] for it in items}
    if "T1H" not in v:
        raise RuntimeError("실황 자료 없음")
    f = lambda x: None if x in (None, "") else float(x)
    now = {"t1h": round(f(v["T1H"]), 1), "reh": int(f(v.get("REH")) or 0) if v.get("REH") else None,
           "wsd": f(v.get("WSD")), "rn1": f(v.get("RN1")) or 0, "pty": int(f(v.get("PTY")) or 0),
           "time": t.strftime("%H:00"), "date": t.strftime("%Y%m%d")}
    sky = GC_SKY.get(t.strftime("%Y%m%d%H")) or GC_SKY.get((t + timedelta(hours=1)).strftime("%Y%m%d%H"))
    if sky:
        now["sky"] = {1: "맑음", 3: "구름많음", 4: "흐림"}.get(sky, "")
    mm = GC_TMNX.get(now["date"], {})
    o = (old or {}).get("now") or {}
    for k in ("tmn", "tmx"):
        if k in mm:
            now[k] = mm[k]
        elif o.get("date") == now["date"] and o.get(k) is not None:
            now[k] = o[k]          # 오늘 최저·최고는 아침 발표에만 있어 이전 값 유지
    return now


SNOW_WORDS = {"대설경보": 3, "대설주의보": 2}
RAIN_WORDS = {"호우경보": 2, "호우주의보": 1}


def covers_southwest(text):
    """특보 문장에 서울서남권이 포함되는지. '서울' 단독(구역 나눔 없이 서울 전체)도 포함으로 봄."""
    if "서울서남권" in text:
        return True
    return re.search(r"서울(?![동서남북(])", text) is not None


def join_lines(t):
    out = []
    for ln in (t or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        if out and not re.match(r"^(o|ㅇ|○|\(\d+\))", ln):
            out[-1] += " " + ln
        else:
            out.append(ln)
    return out


def get_text(url, params):
    q = urllib.parse.urlencode(dict(params, authKey=KEY))
    req = urllib.request.Request(url + "?" + q, headers={"User-Agent": "Mozilla/5.0"})
    try:
        raw = open_retry(req)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200].replace("\n", " ")
        raise RuntimeError("HTTP %s 응답내용: %s" % (e.code, body))
    for enc in ("utf-8", "euc-kr", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", "replace")


# 특보 종류 글자: R 호우, S 대설 / 수준: 1 예비특보, 2 주의보, 3 경보 (기상청 API허브 특보 현황 자료 형식)
def warnings_from_hub_now():
    txt = get_text("https://apihub.kma.go.kr/api/typ01/url/wrn_now_data.php",
                   dict(fe="f", tm="", disp="0", help="0"))
    if txt.lstrip().startswith("{"):
        raise RuntimeError(txt[:200].replace("\n", " "))
    res = {"snow": {"level": 0, "pre": False}, "rain": {"level": 0, "pre": False}, "t6": "", "t7": ""}
    res_sw = {"snow": {"level": 0, "pre": False}, "rain": {"level": 0, "pre": False}}
    lines, sample = [], []
    for ln in txt.splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if len(sample) < 8:
            sample.append(ln.strip())          # 전국 자료 몇 줄 (형식 확인용)
        in_sw = "서울서남권" in ln
        in_seoul = re.search(r"서울(동남|동북|서남|서북)권", ln) is not None
        if not in_seoul:
            continue
        lines.append(ln.strip())
        cols = [c.strip() for c in re.split(r"[,\s]+", ln.strip()) if c.strip()]
        kind = None
        for c in cols:
            if c in ("S", "대설"):
                kind = "snow"
            elif c in ("R", "호우"):
                kind = "rain"
        if kind is None:
            if "대설" in ln: kind = "snow"
            elif "호우" in ln: kind = "rain"
        lvl = 0
        for c in cols:
            if c in ("1", "예비", "예비특보"): lvl = max(lvl, 1)
            elif c in ("2", "주의보", "주의"): lvl = max(lvl, 2)
            elif c in ("3", "경보"): lvl = max(lvl, 3)
        if not lvl:
            lvl = 3 if "경보" in ln else 2 if "주의보" in ln else 1 if "예비" in ln else 0
        if not kind or not lvl:
            continue
        for R, ok, area in ((res, True, "서울"), (res_sw, in_sw, "서울서남권")):
            if not ok:
                continue
            if lvl == 1:
                R[kind]["pre"] = True
                R[kind]["preText"] = ("대설" if kind == "snow" else "호우") + " 예비특보 (" + area + ")"
            else:
                lv = (lvl if kind == "snow" else lvl - 1)   # 대설: 주의보2·경보3 / 호우: 주의보1·경보2
                R[kind]["level"] = max(R[kind]["level"], lv)
    res["sw"] = res_sw
    res["sample"] = "\n".join(sample)
    res["t6"] = "\n".join(lines) if lines else "(서울 관련 줄 없음)\n--- 원문 앞부분 ---\n" + txt[:800]
    res["tmFc"] = datetime.now(KST).strftime("%Y%m%d%H%M")
    # 코드 설명(# 로 시작하는 줄)을 따로 저장: 특보종류·수준 코드 확인용
    res["legend"] = "\n".join(l for l in txt.splitlines() if l.lstrip().startswith("#"))[:4000]
    return res


def warnings_from_msg():
    today = datetime.now(KST)
    items = call(WRN_URL, dict(pageNo=1, numOfRows=100, stnId=109,
                               fromTmFc=(today - timedelta(days=6)).strftime("%Y%m%d"),
                               toTmFc=today.strftime("%Y%m%d")))
    items = sorted(items, key=lambda x: str(x.get("tmFc", "")))
    it = items[-1] if items else {}
    t6, t7 = it.get("t6", ""), it.get("t7", "")
    res = {"snow": {"level": 0, "pre": False}, "rain": {"level": 0, "pre": False},
           "tmFc": str(it.get("tmFc", "")), "t6": t6, "t7": t7}
    for ln in join_lines(t6):
        for w, lv in SNOW_WORDS.items():
            if w in ln and covers_southwest(ln.split(":", 1)[-1]):
                res["snow"]["level"] = max(res["snow"]["level"], lv)
        for w, lv in RAIN_WORDS.items():
            if w in ln and covers_southwest(ln.split(":", 1)[-1]):
                res["rain"]["level"] = max(res["rain"]["level"], lv)
    cur = None
    for ln in join_lines(t7):
        if "예비특보" in ln and ln.startswith("("):
            cur = "snow" if "대설" in ln else "rain" if "호우" in ln else None
            continue
        if cur and covers_southwest(ln.split(":", 1)[-1]):
            res[cur]["pre"] = True
            res[cur].setdefault("preText", ln)
    return res


def get_warnings():
    """여러 방법을 차례로 시도하고, 모두 실패하면 각 실패 이유를 모아서 알려 줌."""
    if IS_HUB:
        tries = [("특보 현황(API허브)", warnings_from_hub_now)]   # API허브는 통보문 기능을 허용하지 않음
    else:
        tries = [("특보 통보문", warnings_from_msg)]
    fails = []
    for name, fn in tries:
        try:
            r = fn()
            r["source"] = name
            return r
        except Exception as e:
            fails.append("%s: %s" % (name, e))
    raise RuntimeError(" / ".join(fails))


# ---------- 단계·확률 계산 (임시 규칙: 발령 기록이 쌓이면 보정) ----------
SNOW_TH = [(10, 3), (5, 2), (1, 1)]   # 서울시 강설 대응 단계 (cm 이상 -> 단계)


def snow_stage(total):
    for th, st in SNOW_TH:
        if total >= th:
            return st
    return 0.5 if total > 0 else 0   # 0.5 = 보강


def prob(amount, th, pop):
    if amount >= th:
        return pop
    if amount >= th * 0.6:
        return pop * 0.5
    return pop * 0.1 if amount > 0 else 0


MARGIN = 0.7   # 살짝 보수적: 공식 기준의 70%에 닿으면 '가능성 있음'으로 봄


def official_prob(amount, th, pop):
    """서울시 공식 기준선 + 살짝 보수적 여유.
    기준 이상 → 기상청 강수확률 그대로 / 기준의 70% 이상 → 그 절반 / 그 아래 → 0"""
    if amount >= th:
        return pop
    if amount >= th * MARGIN:
        return pop * 0.5
    return 0


def snow_stage1(total, pop):
    """눈 1단계 확률. 기상청 강수확률(눈이 올 확률)이 아니라 '그만큼 예보됐을 때 발령된 비율'을 씀.
    서울 관측 2024.11~2026.3: 1cm 이상 쌓인 눈 15차례 중 12차례가 1단계 이상(80%), 3cm 이상은 8차례 중 7차례.
    발령은 눈이 온 뒤가 아니라 예보를 보고 나므로 강수확률을 그대로 쓰면 낮게 나옴(예보값이 보통 60%에서 멈춤)."""
    base = 90 if total >= 3 else 80 if total >= 1 else 50 if total >= 0.7 else 0
    return base if pop >= 60 else base * pop / 60


def snow_stage2(total, pop):
    """눈 2단계 확률. 서울에 5cm 이상 온 눈 6차례 중 3차례가 2단계(50%). 표본이 적어 참고용.
    기준의 70%(3.5cm) 이상이면 20%."""
    base = 50 if total >= 5 else 20 if total >= 5 * MARGIN else 0
    return base if pop >= 60 else base * pop / 60


def snow_prob(amount, th, pop):
    """눈은 발령이 잦아서 보수적으로(발령 쪽으로) 계산."""
    if amount >= th:
        return pop
    if amount >= th * 0.5:
        return pop * 0.8
    return pop * 0.4 if amount > 0 else 0


def rain_prob(amount, th, pop):
    """비도 보수적으로(발령 쪽으로) 계산. 아주 약한 비는 거의 0으로 둠."""
    if amount >= th:
        return pop
    if amount >= th * 0.5:
        return pop * 0.8
    if amount >= th * 0.25:
        return pop * 0.4
    return pop * 0.1 if amount > 0 else 0


def analyse(hours, wr, snow_soon=False, after_warn=False):
    keys = list(hours.keys())
    now_k = datetime.now(KST).strftime("%Y%m%d%H")
    keys = [k for k in keys if k >= now_k]
    H = [dict(hours[k], k=k) for k in keys]

    # 눈: 연속으로 눈이 오는 구간(이벤트)별 총 적설
    events, cur = [], None
    for i, h in enumerate(H):
        if h["sno"] > 0:
            if cur is None:
                cur = {"start": i, "end": i, "total": 0.0, "pop": 0}  # pop: 서울 전체
                events.append(cur)
            cur["end"] = i
            cur["total"] += h["sno"]
            cur["pop"] = max(cur["pop"], h["pop"])
        elif cur is not None and i - cur["end"] > 3:
            cur = None
    for h in H:
        h["snowStage"] = 0
    for e in events:
        st = snow_stage(e["total"])
        for i in range(e["start"], e["end"] + 1):
            H[i]["snowStage"] = st
            H[i]["snowEvent"] = round(e["total"], 1)

    # 비: 3시간·12시간 누적
    for i, h in enumerate(H):
        s3 = sum(x["pcp"] for x in H[i:i + 3])
        s12 = sum(x["pcp"] for x in H[i:i + 12])
        h["r3"], h["r12"] = round(s3, 1), round(s12, 1)
        h["rainStage"] = 2 if (s3 >= 90 or s12 >= 180) else 1 if (s3 >= 60 or s12 >= 110) else 0

    win = H[:24]                 # 앞으로 24시간 (비, 추위 조건)
    win48 = H[:48]               # 눈은 48시간: 2026-12-27 1단계 문자가 17시간 전에 와서 24시간으로는 늦었음
    # ---- 눈 확률
    ev = [e for e in events if e["start"] < 48]
    tot = max([e["total"] for e in ev], default=0.0)
    pop = max([e["pop"] for e in ev], default=max([h["pop"] for h in win], default=0))
    # 보강: 금천구 보강 발령 10건 × 서울 관측자료, 2026년 12월 예보 기록과 대조해 정함
    boost = pop if tot > 0 else 0                                   # 쌓이는 눈 예보: 강수확률 그대로
    flurry = [h["pop"] for h in win48 if is_snow(h.get("pty", 0), h.get("tmp"))]
    boost = max(boost, max(flurry, default=0) * 0.6)                # 쌓이지 않는 눈 예보
    if any(h["pop"] >= 30 and h.get("tmp", 99) < 2 for h in win):
        boost = max(boost, 10)      # 흐리고 춥기만 함: 이런 날 9일 중 보강은 1일(2026-12-21)
    if snow_soon:
        boost = max(boost, 60)      # 6시간 안 눈·눈날림 예보 또는 지금 눈 (눈 관측일 43일 중 27일이 발령 전후)
    if after_warn:
        boost = max(boost, 15)      # 대설특보가 끝난 뒤의 후속 보강 (1단계 이상 12차례 중 2차례)
    p = {
        "boost": boost,
        # 1단계 1cm, 2단계 5cm, 3단계 10cm (서울시 강설 대응 단계)
        "s1": snow_stage1(tot, pop), "s2": snow_stage2(tot, pop), "s3": official_prob(tot, 10, pop),
    }
    lv, pre = wr["snow"]["level"], wr["snow"]["pre"]
    # 금천구 제설 발령 기록(2024~2026, 22건) × 서울 대설특보 이력 대조 결과로 보정
    #  - 예비특보만 나온 4건: 모두 1단계 이상(1건은 2단계)
    #  - 대설주의보 6건 중 2단계는 2건(2026-12-27 포함), 나머지는 1단계
    #  - 대설경보 1건(117년 만의 폭설)도 2단계, 3단계는 기록 없음
    p["s3"] = min(p["s3"], 20)
    if pre:                                   # 대설 예비특보
        p["boost"] = max(p["boost"], 95)
        p["s1"] = max(p["s1"], 90)
        p["s2"] = min(60, p["s2"] + 20)       # 예비특보 4건 중 2단계 1건
    if lv >= 2:                               # 대설주의보: 6건 중 2단계 2건, 나머지 1단계
        p["boost"] = p["s1"] = 100
        p["s2"] = 60 if tot >= 5 else 40      # 주의보에 5cm 이상 예보까지 겹치면 더 높게
        p["s3"] = max(p["s3"], 5)             # 3단계 기록은 없지만 특보 중에 0%로 보이지 않게(추정값)
    if lv >= 3:                               # 대설경보: 2단계 (3단계는 드묾)
        p["s2"] = 100
        p["s3"] = max(p["s3"], 20)
    p["s1"] = max(p["s1"], p["s2"]); p["boost"] = max(p["boost"], p["s1"])
    snow = {"total24": round(tot, 1), "pop": pop, "level": lv, "pre": pre,
            "preText": wr["snow"].get("preText", ""),
            "probs": {k: round(min(v, 100)) for k, v in p.items()}}
    firsth = next((h for h in H[:48] if h["sno"] > 0), None)
    if firsth:
        first = firsth["k"]
        st = datetime.strptime(first, "%Y%m%d%H")
        t = st - timedelta(hours=3)
        if st.hour <= 9:                      # 새벽·아침 눈 → 전날 밤 10시 발령이 많았음(기록 6건)
            t = min(t, (st - timedelta(days=1)).replace(hour=22))
        elif st.hour <= 18:                   # 낮·초저녁 눈 → 아침 9시쯤으로 당김
            # 낮 눈 1단계 이상 첫 발령 5건: 8시, 9시, 9시, 12시, 14시 (눈 시작 4~8시간 전)
            t = min(t, st.replace(hour=9))
        snow["start"], snow["callTime"] = first, t.strftime("%Y%m%d%H")
        snow["startStage"] = firsth["snowStage"]

    # ---- 비 확률
    m3 = max([h["r3"] for h in win], default=0.0)
    m12 = max([h["r12"] for h in win], default=0.0)
    rpop = max([h["pop"] for h in win], default=0)
    m24 = round(sum(h["pcp"] for h in win), 1)
    q = {
        # 1단계 = 호우주의보 기준(3시간 60mm 또는 12시간 110mm), 2단계 = 호우경보 기준(90mm·180mm)
        "s1": max(official_prob(m3, 60, rpop), official_prob(m12, 110, rpop)),
        "s2": max(official_prob(m3, 90, rpop), official_prob(m12, 180, rpop)),
    }
    rb = official_prob(m24, 30, rpop)        # 보강(공식) = 하루 30mm 이상 예보
    lv, pre = wr["rain"]["level"], wr["rain"]["pre"]
    # 금천구 풍수해 발령 기록(2025~2026, 13건) × 호우특보 이력 대조 결과로 보정
    #  - 호우 예비특보(보통 16시 발표) 6건 중 5건이 그날 밤 22~23시 1단계, 1건은 보강
    #  - 호우주의보 발효 시각 = 1단계, 호우경보 발효 시각 = 2단계 (분 단위까지 일치)
    if pre:
        rb = max(rb, 95)
        q["s1"] = max(q["s1"], 85)
    if lv >= 1:
        q["s1"] = 100
    if lv >= 2:
        q["s2"] = 100
    q["s1"] = max(q["s1"], q["s2"])
    q["boost"] = max(rb, q["s1"])
    if lv >= 1:
        q["boost"] = 100
    rain = {"max3": m3, "max12": m12, "max24": m24, "pop": rpop, "level": lv, "pre": pre,
            "preText": wr["rain"].get("preText", ""),
            "probs": {k: round(min(v, 100)) for k, v in q.items()}}
    # 비: 3시간·12시간 누적이 호우특보 기준에 처음 닿는 시각 (앞으로 48시간)
    rfirst = next((h for h in H[:48] if h["rainStage"] >= 1), None)
    if rfirst:
        rain["start"], rain["startStage"] = rfirst["k"], rfirst["rainStage"]
    elif pre:
        # 예비특보만 있고 기준량 예보가 없을 때: 기록상 그날 밤 10시 전후 1단계가 많았음
        n = datetime.now(KST)
        t = n.replace(hour=22, minute=0, second=0, microsecond=0)
        if t <= n:
            t = n + timedelta(hours=1)
        rain["start"], rain["startStage"] = t.strftime("%Y%m%d%H"), 1

    # ---- 3시간 칸 (00·03·…·21시 단위로 맞춤, 최대 3일)
    groups = {}
    for h in H:
        key = h["k"][:8] + "%02d" % (int(h["k"][8:10]) // 3 * 3)
        groups.setdefault(key, []).append(h)
    slots = []
    for key, g in groups.items():
        slots.append({
            "k": key,
            "snow": max(x["snowStage"] for x in g),
            "rain": max(x["rainStage"] for x in g),
            "sno": round(sum(x["sno"] for x in g), 1),
            "snoEvent": max(x.get("snowEvent", 0) for x in g),
            "pcp": round(sum(x["pcp"] for x in g), 1),
            "r3": max(x["r3"] for x in g),
            "r12": max(x["r12"] for x in g),
            "pop": max(x["pop"] for x in g),
        })
    return snow, rain, slots


HIST = os.path.join(HERE, "history.csv")
HIST_HEAD = ("기록시각,자료시각,금천구_보강이상,금천구_1단계이상,금천구_2단계이상,"
             "눈_보강이상,눈_1단계,눈_2단계,비_보강이상,비_1단계,비_2단계,"
             "대설특보,대설예비,호우특보,호우예비,눈시작예상,비시작예상,오류\n")


def order_ended(o, now=None):
    """뉴스는 해제를 잘 알려 주지 않으므로, 발령 뒤 1단계 확률이 50% 이상이었다가
    0%로 2시간 넘게 이어진 적이 있으면 끝난 것으로 봄. (추정: 해제 확정은 문자)
    처음부터 0%였던 경우(예측이 놓친 발령)는 내리지 않음."""
    import csv
    now = now or datetime.now(KST)
    try:
        start = datetime.strptime(o["start"], "%Y-%m-%d %H:%M")
        peak, zero = False, None
        with open(HIST, encoding="utf-8-sig") as f:
            for x in csv.DictReader(f):
                t = datetime.strptime(x["기록시각"], "%Y-%m-%d %H:%M")
                if t < start or t > now.replace(tzinfo=None) or x["오류"] == "Y":
                    continue
                v = float(x["금천구_1단계이상"] or 0)
                peak = peak or v >= 50
                if v > 0:
                    zero = None
                elif peak:
                    zero = zero or t
                    if t - zero >= timedelta(hours=2):
                        return True
    except Exception as e:
        print("발령 종료 판단 실패:", e)
    return False


def append_history(out):
    """정확도 확인용: 계산할 때마다 한 줄씩 기록 (나중에 실제 발령과 비교)."""
    try:
        sn, rn = out.get("snow") or {}, out.get("rain") or {}
        ps, pr_ = sn.get("probs", {}), rn.get("probs", {})
        comb = lambda k: round(100 - (100 - ps.get(k, 0)) * (100 - pr_.get(k, 0)) / 100)
        row = [datetime.now(KST).strftime("%Y-%m-%d %H:%M"), out.get("updated", ""),
               comb("boost"), comb("s1"), comb("s2"),
               ps.get("boost", ""), ps.get("s1", ""), ps.get("s2", ""),
               pr_.get("boost", ""), pr_.get("s1", ""), pr_.get("s2", ""),
               sn.get("level", ""), int(bool(sn.get("pre"))), rn.get("level", ""), int(bool(rn.get("pre"))),
               sn.get("start", ""), rn.get("start", ""), "Y" if out.get("errors") else ""]
        new = not os.path.exists(HIST)
        with open(HIST, "a", encoding="utf-8") as f:
            if new:
                f.write(HIST_HEAD)
            f.write(",".join(str(x) for x in row) + "\n")
    except Exception as e:
        print("기록 실패:", e)


def main():
    old = {}
    if os.path.exists(OUT):
        try:
            old = json.load(open(OUT, encoding="utf-8"))
        except Exception:
            old = {}
    out = {"updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "errors": []}
    if not KEY:
        out["errors"].append("KMA_KEY(인증키)가 설정되지 않았습니다.")
    try:
        base, hours, hours_sw = get_forecast()
        out["base"] = base
    except Exception as e:
        out["errors"].append("예보 받기 실패: %s" % e)
        hours, hours_sw = {}, {}
    try:
        wr = get_warnings()
        out["warnState"] = {"snow": wr["snow"], "rain": wr["rain"], "sw": wr.get("sw")}
        out["warnTime"] = out["updated"]
    except Exception as e:
        out["errors"].append("특보 받기 실패: %s" % e)
        wr = {"snow": {"level": 0, "pre": False}, "rain": {"level": 0, "pre": False}, "t6": "", "t7": ""}
        # 3시간 안에 받아 둔 특보 상태가 있으면 그것을 대신 씀 (특보 없음으로 잘못 보이지 않게)
        ws, wt = old.get("warnState"), old.get("warnTime")
        if ws and wt:
            try:
                age = datetime.now(KST) - datetime.strptime(wt, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
                if age <= timedelta(hours=3):
                    wr["snow"], wr["rain"] = ws["snow"], ws["rain"]
                    if ws.get("sw"):
                        wr["sw"] = ws["sw"]
                    out["warnState"], out["warnTime"] = ws, wt
            except Exception:
                pass
        out["warnFail"] = True
    out["warn"] = {"tmFc": wr.get("tmFc", ""), "t6": wr.get("t6", ""), "t7": wr.get("t7", ""), "source": wr.get("source", ""), "legend": wr.get("legend", ""), "sample": wr.get("sample", "")}
    try:
        out["now"] = get_now(old)
    except Exception as e:
        out["nowError"] = str(e)[:200]
        # 못 받으면 마지막으로 받은 날씨를 6시간까지 그대로 보여 줌 (화면에 '응답 지연' 표시)
        o = old.get("now")
        if o and o.get("date") and o.get("time"):
            try:
                ot = datetime.strptime(o["date"] + o["time"][:2], "%Y%m%d%H").replace(tzinfo=KST)
                if datetime.now(KST) - ot <= timedelta(hours=6):
                    out["now"] = o
                    out["nowStale"] = True
            except ValueError:
                pass
    if hours:
        wsw = wr.get("sw") or {"snow": {"level": 0, "pre": False}, "rain": {"level": 0, "pre": False}}
        n = out.get("now") or {}
        snow_now = not out.get("nowStale") and is_snow(n.get("pty", 0), n.get("t1h"))
        first = ""
        try:
            first = get_ultra()
        except Exception as e:
            out["ultraError"] = str(e)[:200]      # 못 받아도 단기예보만으로 계산
        out["snowSoon"] = {"now": snow_now, "first": first}
        soon, after = bool(snow_now or first), recent_snow_warning()
        sA, rA, slA = analyse(hours, wr, soon, after)          # 서울 전체 예보·서울 특보
        sB, rB, slB = analyse(hours_sw, wsw, soon, after)      # 서울서남권 예보·서남권 특보
        # 주 계산: 눈은 서울 전체(서울시 제설 발령을 따름), 비는 서남권(서남권 호우특보 시각에 발령)
        out["snow"], out["rain"] = sA, rB
        rmap = {x["k"]: x for x in slB}
        for x in slA:
            y = rmap.get(x["k"])
            if y:
                for key in ("rain", "pcp", "r3", "r12"):
                    if key in y:
                        x[key] = y[key]
        out["slots"] = slA
        try:
            out["gc"] = gc_detail()
        except Exception as e:
            out["errors"].append("금천구 상세 예보 정리 실패: %s" % e)
        # 참고: 반대 기준 (눈은 서남권, 비는 서울 전체)
        out["alt"] = {"snow": sB, "rain": rA}
    elif old.get("slots"):
        # 예보를 못 받으면 이전 결과를 그대로 두고 오류만 표시
        for k in ("base", "snow", "rain", "slots", "alt", "gc"):
            if k in old:
                out[k] = old[k]
        out["stale"] = True
        out["checked"] = out["updated"]                  # 마지막으로 시도한 시각
        out["updated"] = old.get("updated", out["updated"])  # 화면의 '기준 시각'은 실제 자료 시각 유지
    # 실제 발령 상태 (뉴스)
    try:
        out["order"], out["newsLog"] = get_order()
    except Exception as e:
        out["newsError"] = str(e)[:300]
        o = old.get("order")
        if o and datetime.now(KST) - datetime.strptime(o["start"], "%Y-%m-%d %H:%M").replace(tzinfo=KST) <= timedelta(hours=48):
            out["order"] = o
    if out.get("order") and order_ended(out["order"]):
        out["order"] = None
    # 중기예보 (비상근무 점쳐보기용, 실패해도 다른 화면에는 영향 없음)
    try:
        out["mid"] = get_mid()
    except Exception as e:
        out["midError"] = str(e)[:200]
        if old.get("mid"):
            out["mid"] = old["mid"]
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    append_history(out)
    print(json.dumps({"updated": out["updated"], "errors": out["errors"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
