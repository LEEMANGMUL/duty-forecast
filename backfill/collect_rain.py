# -*- coding: utf-8 -*-
"""
금천구 풍수해(비) 비상근무 기록과 비교할 기상청 특보 이력(호우 포함)을 한 번 모으는 스크립트.
결과: backfill/out_rain/ 폴더 (서울 구역 줄만 골라 저장)
"""
import os, time, urllib.parse, urllib.request

KEY = os.environ.get("KMA_KEY", "").strip()
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out_rain")
os.makedirs(OUT, exist_ok=True)
URL = "https://apihub.kma.go.kr/api/typ01/url/wrn_met_data.php"

WINDOWS = [
    ("202505150000", "202505180000"), ("202506120000", "202506170000"),
    ("202507070000", "202507100000"), ("202507150000", "202507210000"),
    ("202508020000", "202508050000"), ("202508120000", "202508150000"),
    ("202508310000", "202509030000"), ("202509050000", "202509080000"),
    ("202509110000", "202509140000"), ("202607070000", "202607110000"),
    ("202607160000", "202607220000"),
]


def get(params, tries=3):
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
        except Exception as e:
            last = e
            time.sleep(8)
    return "#ERROR %s" % last


log = []
for a, b in WINDOWS:
    txt = get(dict(wrn="A", reg="0", tmfc1=a, tmfc2=b, disp="0", help="1"))
    keep = [ln for ln in txt.splitlines() if ln.startswith("#") or ", L11" in ln]
    with open(os.path.join(OUT, "warn_%s.txt" % a[:8]), "w", encoding="utf-8") as f:
        f.write("\n".join(keep))
    log.append("%s~%s 전체 %d자 / 서울 %d줄" % (a, b, len(txt), sum(1 for k in keep if not k.startswith("#"))))
with open(os.path.join(OUT, "_log.txt"), "w", encoding="utf-8") as f:
    f.write("\n".join(log))
print("\n".join(log))
