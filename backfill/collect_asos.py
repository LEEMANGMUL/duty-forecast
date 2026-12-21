# -*- coding: utf-8 -*-
"""
보강근무 기준을 찾기 위해 서울(108) 지상관측 1시간 자료를 겨울 내내 받아 두는 스크립트 (한 번만 실행).
- 기간: 2024-25 겨울, 2025-26 겨울(11/15~3/20), 이번 겨울(11/15~오늘)
- 보강이 걸린 날과 안 걸린 날을 비교하려고 기간 전체를 받음
결과: backfill/out_asos/ 폴더에 원문 그대로 저장
"""
import os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

KEY = os.environ.get("KMA_KEY", "").strip()
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out_asos")
os.makedirs(OUT, exist_ok=True)
URL = "https://apihub.kma.go.kr/api/typ01/url/kma_sfctm3.php"
KST = timezone(timedelta(hours=9))
today = datetime.now(KST).replace(tzinfo=None, minute=0, second=0, microsecond=0)

RANGES = [
    (datetime(2024, 11, 15), datetime(2025, 3, 21)),
    (datetime(2025, 11, 15), datetime(2026, 3, 21)),
    (datetime(2026, 11, 15), today),
]
STEP = timedelta(days=3)
START = time.time()
LIMIT = 40 * 60          # 40분이 지나면 받은 데까지만 저장하고 끝냄 (다시 실행하면 이어서 받음)


def get(params, tries=4):
    q = urllib.parse.urlencode(dict(params, authKey=KEY))
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(URL + "?" + q, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read()
            for enc in ("utf-8", "euc-kr", "cp949"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    pass
            return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return "#ERROR HTTP %s %s" % (e.code, e.reason)   # 403 같은 거절은 다시 시도해도 같음
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    return "#ERROR %s" % last


log = []
stop = False


def flush():
    with open(os.path.join(OUT, "_log.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(log))


for a, b in RANGES:
    if stop:
        break
    t = a
    while t < b:
        if time.time() - START > LIMIT:
            log.append("시간 제한으로 중단 — 다시 실행하면 이어서 받음")
            stop = True
            break
        t2 = min(t + STEP, b)
        fn = os.path.join(OUT, "asos108_%s.txt" % t.strftime("%Y%m%d"))
        if os.path.exists(fn) and "#ERROR" not in open(fn, encoding="utf-8").read(300):
            t = t2
            continue                      # 이미 받은 구간은 건너뜀 (다시 실행해도 안전)
        txt = get(dict(tm1=t.strftime("%Y%m%d%H%M"), tm2=t2.strftime("%Y%m%d%H%M"), stn="108", help="1"))
        with open(fn, "w", encoding="utf-8") as f:
            f.write(txt)
        ok = "#ERROR" not in txt[:300] and "403" not in txt[:300]
        log.append("%s~%s %s %d자" % (t.strftime("%Y-%m-%d"), t2.strftime("%Y-%m-%d"), "OK" if ok else "실패", len(txt)))
        flush()
        t = t2
        if txt.startswith("#ERROR HTTP 4"):
            log.append("기상청이 거절함(%s) — 활용신청 승인 여부 확인 필요, 중단" % txt[:40])
            stop = True
            break
        time.sleep(1)
flush()
print("\n".join(log))
