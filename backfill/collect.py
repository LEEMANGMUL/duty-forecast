# -*- coding: utf-8 -*-
"""
작년 겨울 금천구 제설 발령 기록과 비교할 기상청 과거 자료를 한 번만 모으는 스크립트.
- 서울(108) 지상관측 1시간 자료: 기온, 강수, 적설, 현재날씨
- 기상특보 발표 이력 (서울서남권 대설 특보·예비특보 확인용)
결과: backfill/out/ 폴더에 원문 그대로 저장 (형식 확인 후 분석)
"""
import os, time, urllib.parse, urllib.request
from datetime import datetime, timedelta

KEY = os.environ.get("KMA_KEY", "").strip()
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
os.makedirs(OUT, exist_ok=True)
HUB = "https://apihub.kma.go.kr/api/typ01/url/"

# 발령 사건: (시작, 끝) — 앞뒤로 하루씩 넉넉히
EVENTS = [
    ("202411250000", "202411290000"), ("202412190000", "202412220000"),
    ("202501030000", "202501090000"), ("202501120000", "202501170000"),
    ("202501250000", "202502010000"), ("202502050000", "202502080000"),
    ("202502100000", "202502130000"), ("202503010000", "202503050000"),
    ("202503160000", "202503190000"), ("202512030000", "202512060000"),
    ("202512120000", "202512150000"), ("202601220000", "202601250000"),
    ("202601310000", "202602030000"), ("202602090000", "202602120000"),
    ("202602220000", "202602250000"), ("202603010000", "202603070000"),
]


def get(name, params, tries=3):
    q = urllib.parse.urlencode(dict(params, authKey=KEY))
    url = HUB + name + "?" + q
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read()
            for enc in ("utf-8", "euc-kr", "cp949"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    pass
            return raw.decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(8)
    return "#ERROR %s" % last


def save(fn, txt):
    with open(os.path.join(OUT, fn), "w", encoding="utf-8") as f:
        f.write(txt)


log = []
for a, b in EVENTS:
    # 1) 서울 지상관측 1시간 자료 (하루씩 나눠 받기)
    t = datetime.strptime(a, "%Y%m%d%H%M"); end = datetime.strptime(b, "%Y%m%d%H%M")
    parts = []
    while t < end:
        t2 = min(t + timedelta(days=1), end)
        txt = get("kma_sfctm3.php", dict(tm1=t.strftime("%Y%m%d%H%M"), tm2=t2.strftime("%Y%m%d%H%M"),
                                          stn="108", help="1"))
        parts.append(txt)
        t = t2
    save("asos108_%s.txt" % a[:8], "\n".join(parts))
    # 2) 기상특보 발표 이력
    txt = get("wrn_met_data.php", dict(wrn="A", reg="0", tmfc1=a, tmfc2=b, disp="0", help="1"))
    save("warn_%s.txt" % a[:8], txt)
    log.append("%s~%s 관측 %d자 / 특보 %d자" % (a, b, sum(len(p) for p in parts), len(txt)))
save("_log.txt", "\n".join(log))
print("\n".join(log))
