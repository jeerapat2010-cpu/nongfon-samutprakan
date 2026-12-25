#!/usr/bin/env python3
"""
น้องมายด์เฝ้าภัย สมุทรปราการ - PM2.5 alert engine (v1.0)

ดึงค่า PM2.5 "วัดจริง" จากสถานีตรวจวัดของกรมควบคุมมลพิษ (Air4Thai) ที่ใกล้แต่ละอำเภอที่สุด
และใช้ Open-Meteo Air Quality (แบบจำลอง CAMS) เป็นตัวสำรองเมื่อไม่มีสถานีใกล้พอหรือข้อมูลสถานีค้างเก่า
แล้วตัดสินใจว่าจะส่ง Push (OneSignal) หรือไม่ โดยออกแบบให้ "ไม่เตือนรัว" และ "ไม่เตือนจากค่าที่กระโดดชั่วคราว":

  * ใช้ค่าเฉลี่ย 3 ชั่วโมงล่าสุดของแต่ละอำเภอ (กันค่ากระโดดชั่วโมงเดียว) - ค่าวัดจริงเก็บสะสมรายชั่วโมงใน state
  * เกณฑ์ตามกรมควบคุมมลพิษ: >37.5 = เริ่มมีผลกระทบต่อสุขภาพ (ระดับ 3), >75 = มีผลกระทบต่อสุขภาพ (ระดับ 4)
  * Hysteresis: เมื่ออยู่ในระดับเตือนแล้ว ต้องลดต่ำกว่าเกณฑ์เกิน HYST_UGM3 จึงจะถือว่าออกจากระดับนั้น
  * ส่ง Push เมื่อ "ระดับของจังหวัดสูงขึ้น" (escalation) หรือยังสูงค้างครบ REMIND_HOURS ชม. (reminder)
  * ช่วงพัก 22:00-06:00 (เวลาไทย) ไม่ส่ง - ถ้ายังสูงอยู่จะส่งตอนเช้า
  * จำกัดไม่เกิน MAX_PUSH_PER_DAY ครั้งต่อวัน
  * ถ้าส่งไม่สำเร็จ จะไม่บันทึกว่า "เตือนแล้ว" เพื่อให้ลองใหม่รอบถัดไป

ไฟล์ที่เขียน: data/pm25_state.json (ภายใน), data/pm25_status.json, data/air4thai.json, data/iqair.json และ data/push_diag.json (สาธารณะ ให้หน้าเว็บอ่าน)
  IQAIR_API_KEY       (ไม่บังคับ) คีย์ IQAir Community API - ถ้ามีจะดึง US AQI จาก IQAir ชั่วโมงละครั้ง

ตัวแปรสภาพแวดล้อม:
  ONESIGNAL_APP_ID, ONESIGNAL_APP_API_KEY / ONESIGNAL_REST_API_KEY / ONESIGNAL_LEGACY_REST_API_KEY, SITE_URL
  PM25_DRY_RUN=true   พิมพ์ข้อความที่จะส่งแต่ไม่ส่งจริงและไม่เปลี่ยนสถานะการเตือน
  PM25_TEST_PUSH=true ส่งข้อความทดสอบหนึ่งครั้ง (ไม่เปลี่ยนสถานะการเตือน)
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BKK = timezone(timedelta(hours=7))
DATA = Path("data")
STATE_FILE = DATA / "pm25_state.json"
STATUS_FILE = DATA / "pm25_status.json"
OBS_FILE = DATA / "air4thai.json"
IQAIR_FILE = DATA / "iqair.json"          # ค่าจาก IQAir (AirVisual) - ทำงานเมื่อมี secret IQAIR_API_KEY
PUSH_DIAG_FILE = DATA / "push_diag.json"  # สถิติการส่ง Push ล่าสุดจาก OneSignal (จำนวนเครื่องที่ส่งถึง)
UA = {"User-Agent": "NongFon-SamutPrakan-PM25/1.0"}
DEFAULT_SITE = "https://jeerapat2010-cpu.github.io/nongfon-samutprakan/"

DISTRICTS = [
    {"name": "เมืองสมุทรปราการ", "short": "เมืองฯ", "lat": 13.60056, "lon": 100.59667},
    {"name": "บางพลี", "short": "บางพลี", "lat": 13.60711, "lon": 100.70795},
    {"name": "บางบ่อ", "short": "บางบ่อ", "lat": 13.58513, "lon": 100.86470},
    {"name": "พระประแดง", "short": "พระประแดง", "lat": 13.65833, "lon": 100.53389},
    {"name": "พระสมุทรเจดีย์", "short": "พระสมุทรเจดีย์", "lat": 13.56861, "lon": 100.56167},
    {"name": "บางเสาธง", "short": "บางเสาธง", "lat": 13.59472, "lon": 100.83000},
]
# จุดเฝ้าพิเศษนอกจังหวัด (ไม่นับรวมในระดับจังหวัด/การนับอำเภอ) - v12.7
WATCH_POINTS = [
    {"id": "tni", "name": "สถาบันเทคโนโลยีไทย-ญี่ปุ่น", "short": "TNI", "lat": 13.73801, "lon": 100.62839,
     "push_label": "จุดเฝ้า TNI (สถาบันเทคโนโลยีไทย-ญี่ปุ่น)"},
    # v12.8 สสจ.สมุทรปราการ ห่างจุดอำเภอเมืองฯ ~1.2 กม. ใช้ค่า IQAir ร่วมกับอำเภอเมืองฯ (ไม่เพิ่มโควตา)
    {"id": "ssj", "name": "สำนักงานสาธารณสุขจังหวัดสมุทรปราการ", "short": "สสจ.", "lat": 13.59928, "lon": 100.60734,
     "push_label": "จุดเฝ้า สสจ.สมุทรปราการ", "iq_share_district": 0},
]
WATCH_MAX_KM = 10.0          # v12.8 จุดเฝ้าใช้สถานีวัดจริงที่สดและใกล้ที่สุดภายในรัศมีนี้ (เหมือนหน้าเว็บ)

# ระดับ 0..4 : ขอบบนของแต่ละระดับ (µg/m3) ตามเกณฑ์ PCD ค่าเฉลี่ย 24 ชม.
LEVEL_MAX = [15.0, 25.0, 37.5, 75.0, float("inf")]
LEVEL_LOWER = [0.0, 15.0, 25.0, 37.5, 75.0]  # ขอบล่างของระดับ (ใช้คิด hysteresis)
LEVEL_LABEL = ["ดีมาก", "ดี", "ปานกลาง", "เริ่มมีผลกระทบต่อสุขภาพ", "มีผลกระทบต่อสุขภาพ"]

ALERT_MIN_LEVEL = 3          # เตือนตั้งแต่ระดับ 3 ขึ้นไป
HYST_UGM3 = 3.0              # ต้องต่ำกว่าขอบล่างอย่างน้อยเท่านี้ จึงถือว่าออกจากระดับ
REMIND_HOURS = 12            # ยังสูงระดับเดิมค้าง -> เตือนซ้ำทุกกี่ชั่วโมง
MAX_PUSH_PER_DAY = 4         # เพดานจำนวน Push ต่อวัน (เวลาไทย)
QUIET_START_H, QUIET_END_H = 22, 6   # ช่วงพัก 22:00-06:00
SMOOTH_HOURS = 3             # เฉลี่ยกี่ชั่วโมงล่าสุดเพื่อตัดสินระดับ
HISTORY_KEEP = 20

# Air4Thai (ค่าวัดจริงจากสถานี คพ.)
AIR4THAI_URLS = [
    "http://air4thai.pcd.go.th/services/getNewAQI_JSON.php",
    "https://air4thai.pcd.go.th/services/getNewAQI_JSON.php",
]
OBS_MAX_AGE_H = 3            # ค่าวัดเก่ากว่านี้ถือว่าค้าง ไม่ใช้
OBS_MAX_KM_IN = 12.0         # สถานีในสมุทรปราการ ใช้แทนอำเภอได้ถ้าห่างไม่เกินเท่านี้
OBS_MAX_KM_OUT = 6.0         # สถานีนอกจังหวัด ใช้ได้เฉพาะที่อยู่ใกล้มาก
OBS_NEARBY_KM = 25.0         # สถานีที่เก็บลงไฟล์ให้หน้าเว็บวาดบนแผนที่
OBS_HIST_KEEP = 3
# PM1.0 วัดจริงจากเซ็นเซอร์ AirGradient สาธารณะ (low-cost) — Air4Thai ไม่มี PM1.0
AG_URL = "https://api.airgradient.com/public/api/v1/world/locations/measures/current"
AG_CENTER = (13.60, 100.70)   # กลางจังหวัดสมุทรปราการ
AG_RADIUS_KM = 40.0           # เก็บเซ็นเซอร์รอบจังหวัดไม่เกินระยะนี้
AG_MAX_AGE_H = 2              # ค่าเก่ากว่านี้ไม่ใช้
# มลพิษอื่นจาก Air4Thai ที่เก็บลงไฟล์สำรองให้หน้าเว็บ (ชื่อคีย์ Air4Thai -> ชื่อในไฟล์)
EXTRA_KEYS = (("PM10", "pm10"), ("O3", "o3"), ("NO2", "no2"), ("CO", "co"), ("SO2", "so2"))


# ----------------------------------------------------------------------------- helpers
def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_iso(s):
    try:
        t = datetime.fromisoformat(s)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def norm_key(raw):
    v = (raw or "").strip().strip('"').strip("'")
    return re.sub(r"^(?:key|basic)\s+", "", v, flags=re.I).strip()


def credential():
    for source, name in (
        ("app_api_key", "ONESIGNAL_APP_API_KEY"),
        ("rest_api_key", "ONESIGNAL_REST_API_KEY"),
        ("legacy_rest_api_key", "ONESIGNAL_LEGACY_REST_API_KEY"),
    ):
        k = norm_key(os.getenv(name, ""))
        if k:
            return source, k
    return None, ""


def level_of(v):
    for i, mx in enumerate(LEVEL_MAX):
        if v <= mx:
            return i
    return len(LEVEL_MAX) - 1


def level_with_hysteresis(v, prev):
    """ระดับใหม่ โดยถ้าเคยอยู่ระดับสูงกว่า จะลดลงเมื่อค่าต่ำกว่าขอบล่างของระดับเดิมเกิน HYST_UGM3 เท่านั้น"""
    lv = level_of(v)
    if prev is not None and 0 <= prev < len(LEVEL_LOWER) and lv < prev and v > LEVEL_LOWER[prev] - HYST_UGM3:
        return prev
    return lv


def in_quiet_hours(now):
    h = now.astimezone(BKK).hour
    return h >= QUIET_START_H or h < QUIET_END_H


# ----------------------------------------------------------------------------- data
def fetch_aq():
    """คืนรายการ payload ต่ออำเภอ (ตามลำดับ DISTRICTS)"""
    params = {
        "latitude": ",".join(str(d["lat"]) for d in DISTRICTS),
        "longitude": ",".join(str(d["lon"]) for d in DISTRICTS),
        "current": "pm2_5",
        "hourly": "pm2_5",
        "past_days": 1,
        "forecast_days": 2,
        "timezone": "Asia/Bangkok",
    }
    r = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", params=params, headers=UA, timeout=25)
    r.raise_for_status()
    j = r.json()
    arr = j if isinstance(j, list) else [j]
    if len(arr) != len(DISTRICTS):
        raise ValueError(f"expected {len(DISTRICTS)} locations, got {len(arr)}")
    return arr


def fetch_air4thai():
    """คืนรายการสถานีทั้งหมดจาก Air4Thai (list ของ dict) - ลอง http แล้วค่อย https

    เซิร์ฟเวอร์ Air4Thai ส่งสายใบรับรอง SSL ไม่ครบ ทำให้ requests ตรวจไม่ผ่าน (CERTIFICATE_VERIFY_FAILED)
    ถ้าตั้ง AIR4THAI_INSECURE_TLS=true จะลองอีกครั้งแบบไม่ตรวจใบรับรอง "เฉพาะโดเมนนี้" เมื่อแบบปกติล้มเหลวเท่านั้น
    (ข้อมูลเป็นสาธารณะ ไม่ส่งรหัสผ่านหรือข้อมูลส่วนตัว ความเสี่ยงคือถูกดักแก้ค่า จึงตั้งปิดไว้เป็นค่าเริ่มต้น)
    """
    allow_insecure = os.getenv("AIR4THAI_INSECURE_TLS", "").strip().lower() in ("1", "true", "yes")
    last = None
    attempts = [(u, True) for u in AIR4THAI_URLS]
    if allow_insecure:
        attempts += [(u, False) for u in AIR4THAI_URLS]
    for u, verify in attempts:
        try:
            if not verify:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            r = requests.get(u, headers=UA, timeout=25, verify=verify)
            r.raise_for_status()
            j = r.json()
            st = j.get("stations") if isinstance(j, dict) else j
            if isinstance(st, list) and st:
                if not verify:
                    print("WARNING: Air4Thai fetched WITHOUT TLS verification (AIR4THAI_INSECURE_TLS=true)")
                    fetch_air4thai.insecure_used = True
                return st
            last = ValueError("no stations in response")
        except Exception as e:  # noqa: BLE001
            last = e
    raise last or RuntimeError("air4thai unavailable")


fetch_air4thai.insecure_used = False


def km_between(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, asin, sqrt
    p1, p2 = radians(lat1), radians(lat2)
    a = sin((p2 - p1) / 2) ** 2 + cos(p1) * cos(p2) * sin(radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(a))


def parse_station(st):
    """แปลง 1 สถานี -> dict ที่ใช้งานได้ หรือ None ถ้าไม่มีค่า PM2.5 / รูปแบบผิด"""
    try:
        lat, lon = float(st["lat"]), float(st["long"])
        aq = st.get("AQILast") or {}
        val = float((aq.get("PM25") or {}).get("value"))
        if not (0 < val < 1000):
            return None
        t = datetime.strptime(f"{aq['date']} {aq['time']}", "%Y-%m-%d %H:%M").replace(tzinfo=BKK)
    except Exception:  # noqa: BLE001
        return None
    area = str(st.get("areaTH") or "")
    extra = {}
    for key, name in EXTRA_KEYS:
        try:
            x = aq.get(key) or {}
            v = float(x.get("value"))
            if 0 <= v < 100000:
                extra[name] = round(v, 2)
                c = int(float(x.get("color_id") or 0))
                if 1 <= c <= 5:
                    extra[name + "_c"] = c
        except Exception:  # noqa: BLE001
            pass
    return {
        "id": str(st.get("stationID") or "").strip(),
        "name": str(st.get("nameTH") or st.get("nameEN") or "").strip(),
        "area": area.strip(),
        "in_province": "สมุทรปราการ" in area,
        "lat": lat, "lon": lon, "pm25": round(val, 1), "time": t,
        "extra": extra,
    }


def pick_obs(stations, now):
    """ต่ออำเภอ: สถานีที่ 'สด' และใกล้ที่สุด (ในจังหวัดก่อน) หรือ None ; พร้อมรายการสถานีใกล้เคียงสำหรับแผนที่"""
    parsed = [p for p in (parse_station(s) for s in stations or []) if p]
    for p in parsed:
        p["fresh"] = timedelta(0) <= now - p["time"] <= timedelta(hours=OBS_MAX_AGE_H)
    per = []
    for d in DISTRICTS:
        best = None
        for p in parsed:
            if not p["fresh"]:
                continue
            km = km_between(d["lat"], d["lon"], p["lat"], p["lon"])
            if km > (OBS_MAX_KM_IN if p["in_province"] else OBS_MAX_KM_OUT):
                continue
            key = (0 if p["in_province"] else 1, km)
            if best is None or key < best[0]:
                best = (key, p, km)
        per.append(None if best is None else {**best[1], "km": round(best[2], 1)})
    nearby = []
    for p in parsed:
        if p["in_province"] or any(km_between(d["lat"], d["lon"], p["lat"], p["lon"]) <= OBS_NEARBY_KM for d in DISTRICTS + WATCH_POINTS):
            if p["in_province"] or p["fresh"]:
                nearby.append(p)
    return per, nearby


def pick_watch_obs(stations, now):
    """v12.8 ต่อจุดเฝ้าพิเศษ: สถานี Air4Thai ที่สดและใกล้ที่สุดภายใน WATCH_MAX_KM หรือ None"""
    parsed = [p for p in (parse_station(s) for s in stations or []) if p]
    out = []
    for w in WATCH_POINTS:
        best = None
        for p in parsed:
            if not (timedelta(0) <= now - p["time"] <= timedelta(hours=OBS_MAX_AGE_H)):
                continue
            km = km_between(w["lat"], w["lon"], p["lat"], p["lon"])
            if km <= WATCH_MAX_KM and (best is None or km < best[1]):
                best = (p, km)
        out.append(None if best is None else {**best[0], "km": round(best[1], 1)})
    return out


def obs_public(p):
    return {"id": p["id"], "name": p["name"], "area": p["area"], "lat": p["lat"], "lon": p["lon"],
            "pm25": p["pm25"], "time": p["time"].isoformat(), "fresh": bool(p.get("fresh")),
            **(p.get("extra") or {})}


def parse_pm1(arr, now):
    """คัดเซ็นเซอร์ AirGradient รอบสมุทรปราการที่ออนไลน์ มีค่า PM1.0 และยังสด -> list ของ dict (ใกล้กลางจังหวัดก่อน)"""
    out = []
    for x in arr or []:
        try:
            if not isinstance(x, dict) or x.get("offline"):
                continue
            lat, lon, pm1 = float(x["latitude"]), float(x["longitude"]), float(x["pm01"])
            if not (0 <= pm1 < 1000):
                continue
            km = km_between(AG_CENTER[0], AG_CENTER[1], lat, lon)
            if km > AG_RADIUS_KM:
                continue
            t = datetime.fromisoformat(str(x["timestamp"]).replace("Z", "+00:00")).astimezone(BKK)
            if not (timedelta(hours=-1) <= now - t <= timedelta(hours=AG_MAX_AGE_H)):
                continue
            def num(k):
                try:
                    v = float(x.get(k))
                    return round(v, 1) if 0 <= v < 2000 else None
                except Exception:  # noqa: BLE001
                    return None
            name = str(x.get("publicLocationName") or "").strip() or f"เซ็นเซอร์ AirGradient #{x.get('locationId', '')}"
            out.append({"id": str(x.get("locationId") or ""), "name": name[:80], "lat": round(lat, 5), "lon": round(lon, 5),
                        "pm1": round(pm1, 1), "pm25": num("pm02"), "pm10": num("pm10"), "time": t.isoformat(),
                        "km_center": round(km, 1)})
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda r: r["km_center"])
    return out[:60]


def fetch_pm1(now=None):
    r = requests.get(AG_URL, headers=UA, timeout=45)
    r.raise_for_status()
    return parse_pm1(r.json(), (now or datetime.now(BKK)).astimezone(BKK))


def summarize(payload, d, now):
    """สรุปค่าของหนึ่งอำเภอ: now / avg3 / avg24 / max6 (None ถ้าไม่มีข้อมูล)"""
    times = (payload.get("hourly") or {}).get("time") or []
    vals = (payload.get("hourly") or {}).get("pm2_5") or []
    past, nxt = [], []
    for ts, v in zip(times, vals):
        if v is None:
            continue
        try:
            t = datetime.fromisoformat(ts).replace(tzinfo=BKK)
        except Exception:
            continue
        if now - timedelta(hours=24) < t <= now:
            past.append((t, float(v)))
        elif now < t <= now + timedelta(hours=6):
            nxt.append(float(v))
    past.sort()
    cur = (payload.get("current") or {}).get("pm2_5")
    now_v = float(cur) if cur is not None else (past[-1][1] if past else None)
    if now_v is None:
        return None
    recent = [v for _, v in past[-SMOOTH_HOURS:]] or [now_v]
    avg3 = sum(recent) / len(recent)
    avg24 = sum(v for _, v in past) / len(past) if past else None
    return {
        "name": d["name"], "short": d["short"],
        "now": round(now_v, 1), "avg3": round(avg3, 1),
        "avg24": None if avg24 is None else round(avg24, 1),
        "max6": round(max(nxt), 1) if nxt else None,
    }



# ----------------------------------------------------------------------------- IQAir (AirVisual)
IQAIR_BASE = "https://api.airvisual.com/v2"
# แผน Community ฟรี: 5 ครั้ง/นาที, 500 ครั้ง/วัน, 10,000 ครั้ง/เดือน
# ตามที่พี่จีกำหนด: ดึงเฉพาะกลางวัน 05:00-18:00 น. (เวลาไทย) ทุก 15 นาที = 53 รอบ/วัน
# รอบละ 6 ครั้ง (จุดที่ใกล้แต่ละอำเภอ) = 318 ครั้ง/วัน ~9,858 ครั้ง/เดือน 31 วัน (ไม่เกินโควตา)
IQAIR_EVERY_MIN = 14
IQAIR_WINDOW_MIN = (5 * 60, 18 * 60 + 5)   # 05:00-18:05 เวลาไทย (เผื่อรอบ 18:00 ที่ช้าไม่กี่นาที)
IQAIR_GAP_S = 13.0            # เว้นระยะระหว่างคำขอ ให้ไม่เกิน 5 ครั้ง/นาที
IQAIR_MAX_DAY = 300           # 7 จุด x 40 รอบ = 280/วัน (เพดาน 500/วัน)
IQAIR_MAX_MONTH = 9500        # เดือน 31 วันใช้ราว 8,680 (เพดาน 10,000/เดือน)
IQAIR_SKIP_MINUTE = 45        # v12.7 ข้ามรอบที่ตกช่วงนาที 45-59 = ดึง 3 รอบ/ชม. (เฉลี่ยทุก 20 นาที)
# ตาราง US AQI ของ PM2.5 (US EPA ปรับปรุง 2024) ใช้แปลง AQI ของ IQAir กลับเป็น µg/m³ โดยประมาณ
US_AQI_PM25 = [(0.0, 9.0, 0, 50), (9.1, 35.4, 51, 100), (35.5, 55.4, 101, 150), (55.5, 125.4, 151, 200),
               (125.5, 225.4, 201, 300), (225.5, 325.4, 301, 500)]


def pm25_to_usaqi(c):
    try:
        c = float(c)
    except Exception:  # noqa: BLE001
        return None
    if c < 0:
        return None
    c = int(c * 10) / 10.0
    for lo, hi, alo, ahi in US_AQI_PM25:
        if c <= hi:
            return round((ahi - alo) / (hi - lo) * (max(c, lo) - lo) + alo)
    return 500


def usaqi_to_pm25(a):
    try:
        a = float(a)
    except Exception:  # noqa: BLE001
        return None
    if a < 0:
        return None
    for lo, hi, alo, ahi in US_AQI_PM25:
        if a <= ahi:
            return round((hi - lo) / (ahi - alo) * (max(a, alo) - alo) + lo, 1)
    return 325.4


def _iqair_get(path, params, key):
    r = requests.get(f"{IQAIR_BASE}/{path}", params={**params, "key": key}, headers=UA, timeout=25)
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        j = {}
    if r.status_code != 200 or j.get("status") != "success":
        msg = ((j.get("data") or {}).get("message") if isinstance(j.get("data"), dict) else None) or f"HTTP {r.status_code}"
        raise RuntimeError(str(msg)[:80])
    return j["data"]


def _iqair_row(data):
    pol = ((data.get("current") or {}).get("pollution") or {})
    coords = ((data.get("location") or {}).get("coordinates") or [None, None])
    aqi = pol.get("aqius")
    main = pol.get("mainus")
    return {"city": data.get("city"), "state": data.get("state"),
            "lat": coords[1] if len(coords) > 1 else None, "lon": coords[0] if coords else None,
            "aqius": aqi, "mainus": main, "ts": pol.get("ts"),
            "pm25_est": usaqi_to_pm25(aqi) if main in ("p2", None) else None}


def update_iqair(now, key=None, sleeper=None):
    """ดึง IQAir ชั่วโมงละครั้ง -> data/iqair.json ; ไม่มี key = บันทึกว่ายังไม่ได้ตั้งค่า"""
    import time
    key = (key if key is not None else os.getenv("IQAIR_API_KEY", "")).strip()
    prev = read_json(IQAIR_FILE, {})
    if not key:
        # รอบที่เริ่มก่อนใส่คีย์ (secrets อ่านตอนเริ่ม job) ต้องไม่ลบข้อมูล IQAir ที่รอบอื่นดึงมาได้
        if not prev:
            write_json(IQAIR_FILE, {"version": "1.0", "configured": False, "checked_at": now.isoformat(),
                                    "note": "ยังไม่ได้ใส่ IQAIR_API_KEY ใน GitHub Secrets"})
        return None
    last = parse_iso(prev.get("generated_at") or "") if prev.get("configured") else None
    if last and (now - last) < timedelta(minutes=IQAIR_EVERY_MIN):
        return prev
    bkk = now.astimezone(BKK)
    mins = bkk.hour * 60 + bkk.minute
    if not (IQAIR_WINDOW_MIN[0] <= mins <= IQAIR_WINDOW_MIN[1]):
        return prev  # นอกช่วง 05:00-18:00 ไม่ดึง (หน้าเว็บจะซ่อนค่า IQAir ที่เก่าเกิน 3 ชม.เอง)
    if bkk.minute >= IQAIR_SKIP_MINUTE and mins < IQAIR_WINDOW_MIN[1] - 5:
        return prev  # รอบตรวจฝุ่นทุก 15 นาที -> ข้าม 1 ใน 4 รอบ เพื่อให้ 7 จุดอยู่ในโควตาฟรี
    calls = [("nearest_city", {"lat": d["lat"], "lon": d["lon"]}, d) for d in DISTRICTS]
    calls += [("nearest_city", {"lat": w["lat"], "lon": w["lon"]}, {**w, "_watch": True}) for w in WATCH_POINTS
              if w.get("iq_share_district") is None]
    usage = dict(prev.get("usage") or {})
    day, month = bkk.strftime("%Y-%m-%d"), bkk.strftime("%Y-%m")
    if usage.get("day") != day:
        usage.update({"day": day, "day_calls": 0})
    if usage.get("month") != month:
        usage.update({"month": month, "month_calls": 0})
    if usage["day_calls"] + len(calls) > IQAIR_MAX_DAY or usage["month_calls"] + len(calls) > IQAIR_MAX_MONTH:
        if prev.get("configured"):
            prev["usage"] = usage
            prev["paused"] = "ใกล้ครบโควตาฟรีของ IQAir จึงพักการดึงไว้ก่อน"
            write_json(IQAIR_FILE, prev)
        return prev
    sleeper = sleeper or time.sleep
    out = {"version": "1.1", "configured": True, "generated_at": now.isoformat(),
           "source": "IQAir (AirVisual) Community API - ค่า AQI แบบสหรัฐฯ (US AQI) ของเมือง/สถานีที่ใกล้แต่ละอำเภอ",
           "note": "pm25_est = แปลง US AQI กลับเป็น µg/m³ โดยประมาณ (ตาราง US EPA 2024) • ดึงเฉพาะ 05:00-18:00 น. 3 รอบ/ชม. (6 อำเภอ + จุดเฝ้า TNI)",
           "city": None, "districts": [], "watch": [], "errors": [], "usage": usage}
    for n, (path, params, d) in enumerate(calls):
        if n:
            sleeper(IQAIR_GAP_S)
        usage["day_calls"] += 1
        usage["month_calls"] += 1
        try:
            row = _iqair_row(_iqair_get(path, params, key))
            if d is None:
                out["city"] = row
            else:
                if row.get("lat") is not None and row.get("lon") is not None:
                    row["km"] = round(km_between(d["lat"], d["lon"], float(row["lat"]), float(row["lon"])), 1)
                if d.get("_watch"):
                    out["watch"].append({"id": d["id"], "name": d["name"], "short": d["short"], **row})
                else:
                    out["districts"].append({"name": d["name"], "short": d["short"], **row})
        except Exception as e:  # noqa: BLE001
            out["errors"].append({"call": path if d is None else d["short"], "error": str(e)[:80]})
            if d is not None and d.get("_watch"):
                out["watch"].append({"id": d["id"], "name": d["name"], "short": d["short"], "error": str(e)[:80]})
            elif d is not None:
                out["districts"].append({"name": d["name"], "short": d["short"], "error": str(e)[:80]})
            if "limit" in str(e).lower() or "key" in str(e).lower():
                break
    ok_rows = [x for x in out["districts"] if isinstance(x.get("aqius"), (int, float))]
    if ok_rows:  # ภาพรวมจังหวัด = จุดที่ค่าสูงสุด (ไม่เสียโควตาเพิ่ม)
        top = max(ok_rows, key=lambda x: x["aqius"])
        out["city"] = {k: top.get(k) for k in ("city", "state", "lat", "lon", "aqius", "mainus", "ts", "pm25_est")}
    out["ok"] = bool(ok_rows)
    write_json(IQAIR_FILE, out)
    return out


# ----------------------------------------------------------------------------- OneSignal delivery stats
PUSH_DIAG_EVERY_MIN = 55


def update_push_diag(now, key=None, app=None):
    """อ่านสถิติ Push 10 รายการล่าสุดจาก OneSignal (อ่านอย่างเดียว ไม่ส่งอะไร) -> data/push_diag.json"""
    app = (app if app is not None else os.getenv("ONESIGNAL_APP_ID", "")).strip()
    if key is None:
        _, key = credential()
    if not app or not key:
        return None
    prev = read_json(PUSH_DIAG_FILE, {})
    last = parse_iso(prev.get("generated_at") or "")
    if last and (now - last) < timedelta(minutes=PUSH_DIAG_EVERY_MIN) and prev.get("ok"):
        return prev
    out = {"version": "1.0", "generated_at": now.isoformat(), "ok": False, "notifications": []}
    try:
        r = requests.get("https://api.onesignal.com/notifications", params={"app_id": app, "limit": 10},
                         headers={"Authorization": f"Key {key}", "Accept": "application/json"}, timeout=20)
        if r.status_code in (401, 403):
            r = requests.get("https://onesignal.com/api/v1/notifications", params={"app_id": app, "limit": 10},
                             headers={"Authorization": f"Basic {key}", "Accept": "application/json"}, timeout=20)
        r.raise_for_status()
        j = r.json()
        for x in (j.get("notifications") or [])[:10]:
            def n(k):
                try:
                    return int(x.get(k) or 0)
                except Exception:  # noqa: BLE001
                    return 0
            ts = x.get("completed_at") or x.get("queued_at") or x.get("send_after")
            try:
                ts = datetime.fromtimestamp(int(ts), timezone.utc).astimezone(BKK).isoformat()
            except Exception:  # noqa: BLE001
                ts = None
            title = ((x.get("headings") or {}).get("th") or (x.get("headings") or {}).get("en") or "")[:90]
            out["notifications"].append({"time": ts, "title": title, "successful": n("successful"), "failed": n("failed"),
                                         "errored": n("errored"), "clicked": n("converted"), "remaining": n("remaining")})
        out["total_count"] = j.get("total_count")
        out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    write_json(PUSH_DIAG_FILE, out)
    return out

# ----------------------------------------------------------------------------- decision
def decide(province_level, state, now):
    """คืน (action, reason, kind) : action = send | skipped | suppressed | none"""
    notified = int(state.get("notified_level", 0) or 0)
    if province_level < ALERT_MIN_LEVEL:
        return "none", "ฝุ่นต่ำกว่าเกณฑ์แจ้งเตือน", None
    if province_level > notified:
        kind = "escalation"
    elif province_level == notified:
        last = parse_iso(state.get("last_push_at") or "")
        hrs = (now - last).total_seconds() / 3600 if last else 1e9
        if hrs >= REMIND_HOURS:
            kind = "reminder"
        else:
            return "skipped", "แจ้งเตือนระดับนี้ไปแล้ว", None
    else:
        return "skipped", "ระดับลดลงจากที่เคยแจ้ง ปรับสถานะเงียบ ๆ", None
    if in_quiet_hours(now):
        return "suppressed", f"ช่วงพัก {QUIET_START_H:02d}:00-{QUIET_END_H:02d}:00 จะส่งตอนเช้าหากยังสูง", kind
    day = now.astimezone(BKK).strftime("%Y-%m-%d")
    daily = state.get("daily") or {}
    if daily.get("date") == day and int(daily.get("count", 0)) >= MAX_PUSH_PER_DAY:
        return "suppressed", f"ครบโควตา {MAX_PUSH_PER_DAY} ครั้งต่อวันแล้ว", kind
    return "send", "ระดับสูงขึ้น" if kind == "escalation" else f"ยังสูงต่อเนื่องครบ {REMIND_HOURS} ชม.", kind


def build_message(rows, kind, watch_rows=None):
    watch_rows = [w for w in (watch_rows or []) if w.get("level") is not None]
    allr = list(rows) + watch_rows
    lvl = max(r["level"] for r in allr)
    alerting = [r for r in rows if r["level"] >= ALERT_MIN_LEVEL]
    w_alert = [w for w in watch_rows if w["level"] >= ALERT_MIN_LEVEL]
    top = max(allr, key=lambda r: r["avg3"])
    icon = "🚨" if lvl >= 4 else "😷"
    title = f"{icon} น้องมายด์เตือนฝุ่น PM2.5: {LEVEL_LABEL[lvl]}"
    if kind == "reminder":
        title += " (ยังสูงต่อเนื่อง)"
    parts = []
    if alerting:
        parts.append("ทั้ง 6 อำเภอ" if len(alerting) == len(DISTRICTS) else f"{len(alerting)}/6 อำเภอ ({', '.join(r['short'] for r in alerting)})")
    parts += [w["push_label"] for w in w_alert]
    where = " และ ".join(parts) or "—"
    advice = "ทุกคนควรลดกิจกรรมกลางแจ้ง สวมหน้ากาก N95" if lvl >= 4 else "กลุ่มเสี่ยงควรลดกิจกรรมกลางแจ้ง สวมหน้ากาก N95"
    src = " (ค่าวัดจริง)" if top.get("source") == "measured" else ""
    top_name = top.get("push_label") or top["short"]
    if w_alert and not alerting:
        title += f" • {w_alert[0]['push_label']}"
    body = f"สูงสุด {top_name} {top['avg3']:.0f} µg/ลบ.ม.{src} • เกินเกณฑ์ {where} • {advice}"
    return title, body, lvl


# ----------------------------------------------------------------------------- OneSignal
def send_push(title, body, url, extra_data, key):
    """ส่งผ่าน OneSignal ตามวิธีเดียวกับ Push Guardian : App key ก่อน แล้วค่อยลอง legacy"""
    app = os.getenv("ONESIGNAL_APP_ID", "").strip()
    payload = {
        "app_id": app,
        "target_channel": "push",
        "included_segments": ["Subscribed Users"],
        "headings": {"en": title, "th": title},
        "contents": {"en": body, "th": body},
        "url": url,
        "data": extra_data,
        # ไม่ให้แจ้งเตือนเก่าค้างส่งช้า และให้ข้อความฝุ่นใหม่แทนที่ของเดิม (web push)
        "ttl": 6 * 3600,
        "web_push_topic": "nongfon-pm25",
    }

    def post(p, legacy=False):
        if not legacy:
            return requests.post("https://api.onesignal.com/notifications",
                                 headers={"Authorization": f"Key {key}", "Content-Type": "application/json"},
                                 json=p, timeout=20)
        q = dict(p)
        q.pop("target_channel", None)
        return requests.post("https://onesignal.com/api/v1/notifications",
                             headers={"Authorization": f"Basic {key}", "Content-Type": "application/json"},
                             json=q, timeout=20)

    r, method = post(payload), "app-key"
    if r.status_code == 400:  # เผื่อพารามิเตอร์เสริมไม่ถูกรับ -> ลองใหม่แบบเรียบง่าย
        plain = {k: v for k, v in payload.items() if k not in ("ttl", "web_push_topic")}
        r, method = post(plain), "app-key-plain"
    if not r.ok and r.status_code in (401, 403, 404):
        r, method = post(payload, legacy=True), "legacy-basic"
    return r, method


# ----------------------------------------------------------------------------- main
def run(now=None, fetch=fetch_aq, sender=send_push, dry_run=False, test_push=False, data_dir=None, fetch_obs=fetch_air4thai,
        fetch_pm1_fn=fetch_pm1):
    global STATE_FILE, STATUS_FILE, OBS_FILE
    if data_dir:
        STATE_FILE, STATUS_FILE = Path(data_dir) / "pm25_state.json", Path(data_dir) / "pm25_status.json"
        OBS_FILE = Path(data_dir) / "air4thai.json"
    now = (now or datetime.now(BKK)).astimezone(BKK)
    site = os.getenv("SITE_URL", "").strip() or DEFAULT_SITE
    url = site.rstrip("/") + "/#pm"
    state = read_json(STATE_FILE, {})
    state.setdefault("districts", {})
    prev_status = read_json(STATUS_FILE, {})
    history = [h for h in (prev_status.get("push", {}) or {}).get("history", []) if isinstance(h, dict)]
    status = {
        "version": "1.0",
        "generated_at": now.isoformat(),
        "source": "Air4Thai (ค่าวัดจริง คพ.) เมื่อมีสถานีใกล้และข้อมูลสด มิฉะนั้นใช้ Open-Meteo CAMS (แบบจำลอง)",
        "thresholds": {
            "alert_min_level": ALERT_MIN_LEVEL, "alert_above_ugm3": LEVEL_LOWER[3], "critical_above_ugm3": LEVEL_LOWER[4],
            "hysteresis_ugm3": HYST_UGM3, "smoothing_hours": SMOOTH_HOURS, "remind_hours": REMIND_HOURS,
            "quiet_hours": f"{QUIET_START_H:02d}:00-{QUIET_END_H:02d}:00", "max_push_per_day": MAX_PUSH_PER_DAY,
        },
    }

    # 1) ดึงข้อมูล : แบบจำลอง (CAMS) และค่าวัดจริง (Air4Thai) - อย่างใดอย่างหนึ่งล้มเหลวได้ ไม่ทำให้ระบบหยุด
    payloads, model_err = None, None
    try:
        payloads = fetch()
    except Exception as e:  # noqa: BLE001
        model_err = f"{type(e).__name__}"
        print("model fetch failed:", type(e).__name__, str(e)[:160])
    picks, nearby, obs_err, obs_diag = [None] * len(DISTRICTS), [], None, {}
    watch_picks = [None] * len(WATCH_POINTS)
    pm1_list, pm1_err = [], None
    try:
        pm1_list = fetch_pm1_fn(now) if fetch_pm1_fn else []
    except Exception as e:  # noqa: BLE001 - PM1.0 เป็นข้อมูลเสริม ล้มเหลวได้โดยไม่กระทบการเตือน PM2.5
        pm1_err = f"{type(e).__name__}: {str(e)[:160]}"
        print("airgradient fetch failed:", pm1_err)
    status["airgradient"] = {"ok": pm1_err is None, "count": len(pm1_list), **({"error": pm1_err} if pm1_err else {})}
    try:
        raw_obs = fetch_obs()
        obs_diag["stations_total"] = len(raw_obs)
        picks, nearby = pick_obs(raw_obs, now)
        watch_picks = pick_watch_obs(raw_obs, now)
        write_json(OBS_FILE, {
            "version": "1.0", "generated_at": now.isoformat(),
            "source": "Air4Thai - กรมควบคุมมลพิษ (ค่าวัดจริงรายชั่วโมง)",
            "max_age_hours": OBS_MAX_AGE_H,
            "districts": [None if o is None else {**obs_public(o), "km": o["km"]} for o in picks],
            "stations": [obs_public(p) for p in nearby],
            "pm1_source": "AirGradient public sensors (low-cost, ค่าวัดจริง PM1.0) รอบสมุทรปราการ",
            "pm1_generated_at": now.isoformat(),
            "pm1_sensors": pm1_list,
        })
    except Exception as e:  # noqa: BLE001
        obs_err = f"{type(e).__name__}"
        obs_diag["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        print("air4thai fetch failed:", type(e).__name__, str(e)[:160])

    if payloads is None and not any(picks):
        status["province"] = prev_status.get("province")
        status["districts"] = prev_status.get("districts", [])
        status["push"] = {"last_decision": {"time": now.isoformat(), "action": "fetch_failed",
                                            "reason": f"ดึงข้อมูลฝุ่นไม่สำเร็จ: {model_err or obs_err or 'unknown'}"},
                          "last_sent_at": state.get("last_push_at"), "history": history[-HISTORY_KEEP:]}
        write_json(STATUS_FILE, status)
        return status

    rows = []
    for i, d in enumerate(DISTRICTS):
        s_model = summarize(payloads[i], d, now) if payloads and i < len(payloads) else None
        o = picks[i]
        hist = list((state["districts"].get(d["name"]) or {}).get("obs_hist") or [])
        if o:
            t_iso = o["time"].isoformat()
            if not hist or hist[-1][0] != t_iso:
                hist.append([t_iso, o["pm25"]])
            hist = [h for h in hist if (parse_iso(h[0]) or now) >= now - timedelta(hours=OBS_MAX_AGE_H + OBS_HIST_KEEP)][-OBS_HIST_KEEP:]
            vals = [h[1] for h in hist]
            row = s_model or {"name": d["name"], "short": d["short"], "avg24": None, "max6": None}
            row.update({
                "model_now": None if not s_model else s_model["now"],
                "now": o["pm25"], "avg3": round(sum(vals) / len(vals), 1), "source": "measured",
                "station": {"id": o["id"], "name": o["name"], "km": o["km"], "time": o["time"].isoformat()},
            })
            rows.append(row)
        elif s_model:
            hist = []
            s_model["source"] = "model"
            rows.append(s_model)
        else:
            hist = []
        state["districts"].setdefault(d["name"], {})["obs_hist"] = hist
    if not rows:
        status["province"] = None
        status["districts"] = []
        status["push"] = {"last_decision": {"time": now.isoformat(), "action": "no_data", "reason": "ไม่มีค่า PM2.5 ใช้งานได้"},
                          "last_sent_at": state.get("last_push_at"), "history": history[-HISTORY_KEEP:]}
        write_json(STATUS_FILE, status)
        return status
    status["measured_count"] = sum(1 for r in rows if r.get("source") == "measured")
    status["air4thai"] = {"ok": obs_err is None, **obs_diag}
    if getattr(fetch_air4thai, "insecure_used", False) and obs_err is None:
        status["air4thai"]["insecure_tls"] = True

    # 2) ระดับรายอำเภอ (มี hysteresis) และระดับจังหวัด
    for r in rows:
        prev = (state["districts"].get(r["name"]) or {}).get("level")
        r["level"] = level_with_hysteresis(r["avg3"], prev)
        r["label"] = LEVEL_LABEL[r["level"]]
        state["districts"].setdefault(r["name"], {})["level"] = r["level"]
    prov_level = max(r["level"] for r in rows)
    top = max(rows, key=lambda r: r["avg3"])
    status["province"] = {"level": prov_level, "label": LEVEL_LABEL[prov_level],
                          "max_district": top["name"], "max_value": top["avg3"]}
    status["districts"] = rows

    # 2b) v12.8 จุดเฝ้าพิเศษ (TNI): ใช้เกณฑ์เดียวกับอำเภอ ร่วมตัดสิน Push แต่ไม่นับในระดับจังหวัด
    watch_rows = []
    wstate = state.setdefault("watch", {})
    for w, o in zip(WATCH_POINTS, watch_picks):
        ws = wstate.setdefault(w["id"], {})
        hist = list(ws.get("obs_hist") or [])
        if not o:
            ws["obs_hist"] = []
            ws.pop("level", None)
            watch_rows.append({"id": w["id"], "name": w["name"], "short": w["short"], "push_label": w["push_label"],
                               "watch": True, "now": None, "avg3": None, "level": None, "label": None, "source": None})
            continue
        t_iso = o["time"].isoformat()
        if not hist or hist[-1][0] != t_iso:
            hist.append([t_iso, o["pm25"]])
        hist = [h for h in hist if (parse_iso(h[0]) or now) >= now - timedelta(hours=OBS_MAX_AGE_H + OBS_HIST_KEEP)][-OBS_HIST_KEEP:]
        vals = [h[1] for h in hist]
        avg3 = round(sum(vals) / len(vals), 1)
        lv = level_with_hysteresis(avg3, ws.get("level"))
        ws.update({"obs_hist": hist, "level": lv})
        watch_rows.append({"id": w["id"], "name": w["name"], "short": w["short"], "push_label": w["push_label"],
                           "watch": True, "now": o["pm25"], "avg3": avg3, "level": lv, "label": LEVEL_LABEL[lv],
                           "source": "measured",
                           "station": {"id": o["id"], "name": o["name"], "km": o["km"], "time": t_iso}})
    status["watch"] = watch_rows
    w_levels = [w["level"] for w in watch_rows if w["level"] is not None]
    alert_level = max([prov_level] + w_levels)
    status["alert_level"] = alert_level

    # 3) ตัดสินใจ (ใช้ระดับสูงสุดของ 6 อำเภอและจุดเฝ้าพิเศษ)
    action, reason, kind = decide(alert_level, state, now)
    decision = {"time": now.isoformat(), "action": action, "reason": reason, "level": alert_level, "kind": kind}

    if test_push:
        title = "🧪 ทดสอบ: น้องมายด์เตือนฝุ่น PM2.5"
        body = f"ระบบแจ้งเตือนฝุ่นทำงานปกติ ตอนนี้สูงสุด {top['short']} {top['avg3']:.0f} µg/ลบ.ม. ({LEVEL_LABEL[prov_level]})"
        action, kind = "test", "test"
        decision.update({"action": "test", "reason": "ส่งข้อความทดสอบตามที่สั่ง", "kind": "test"})
    elif action == "send":
        title, body, _ = build_message(rows, kind, watch_rows)

    if action in ("send", "test"):
        src, key = credential()
        entry = {"time": now.isoformat(), "level": alert_level, "kind": kind, "title": title, "body": body}
        if dry_run:
            decision.update({"action": "dry_run", "reason": "dry-run: ไม่ได้ส่งจริง"})
            print("[DRY RUN]", title, "|", body)
        elif not os.getenv("ONESIGNAL_APP_ID", "").strip() or not key:
            decision.update({"action": "failed", "reason": "ไม่พบ OneSignal App ID / API key"})
            entry["status"] = "failed"
            history.append(entry)
        else:
            try:
                resp, method = sender(title, body, url, {"type": "pm25", "level": alert_level, "kind": kind}, key)
                try:
                    rj = resp.json() if resp.content else {}
                except Exception:  # noqa: BLE001
                    rj = {}
                if resp.ok and isinstance(rj, dict):
                    if rj.get("id"):
                        entry["notification_id"] = str(rj.get("id"))[:64]
                    if rj.get("errors"):
                        entry["onesignal_note"] = json.dumps(rj.get("errors"), ensure_ascii=False)[:160]
                    if "recipients" in rj:
                        entry["recipients"] = rj.get("recipients")
                no_rcpt = resp.ok and isinstance(rj, dict) and not rj.get("id")
                if no_rcpt:
                    # OneSignal ตอบ 200 แต่ไม่สร้างการแจ้งเตือน = ไม่มีเครื่องที่ลงทะเบียนรับ Push อยู่เลย
                    decision.update({"action": "no_recipients", "auth_method": method,
                                     "reason": "OneSignal ไม่พบเครื่องที่ลงทะเบียนรับ Push"})
                    entry["status"] = "no_recipients"
                    history.append(entry)
                    if action == "send":
                        state.update({"notified_level": alert_level, "last_push_at": now.isoformat()})
                elif resp.ok:
                    decision.update({"action": "sent" if action == "send" else "test_sent", "auth_method": method})
                    entry["status"] = "sent" if action == "send" else "test"
                    history.append(entry)
                    if action == "send":
                        day = now.strftime("%Y-%m-%d")
                        daily = state.get("daily") or {}
                        cnt = int(daily.get("count", 0)) + 1 if daily.get("date") == day else 1
                        state.update({"notified_level": alert_level, "last_push_at": now.isoformat(),
                                      "daily": {"date": day, "count": cnt}})
                else:
                    err = f"HTTP {resp.status_code}: {resp.text[:160]}"
                    decision.update({"action": "failed", "reason": "OneSignal ปฏิเสธคำขอ", "error": err})
                    entry.update({"status": "failed", "error": err})
                    history.append(entry)
            except Exception as e:
                decision.update({"action": "failed", "reason": "เครือข่าย/OneSignal ผิดพลาด", "error": f"{type(e).__name__}: {str(e)[:120]}"})
                entry.update({"status": "failed", "error": decision["error"]})
                history.append(entry)
    else:
        # ไม่ส่ง: ปรับ notified_level ตามความเป็นจริง (ลดระดับ/กลับสู่ปกติ) -- ยกเว้นช่วงถูกระงับ ให้คงไว้เพื่อส่งทีหลัง
        if alert_level < ALERT_MIN_LEVEL:
            state["notified_level"] = 0
        elif action == "skipped" and alert_level < int(state.get("notified_level", 0) or 0):
            state["notified_level"] = alert_level

    status["push"] = {"last_decision": decision, "last_sent_at": state.get("last_push_at"),
                      "history": history[-HISTORY_KEEP:]}
    if not dry_run and data_dir is None:
        for fn in (update_iqair, update_push_diag):
            try:
                fn(now)
            except Exception as e:  # noqa: BLE001 - ข้อมูลเสริม ล้มเหลวได้โดยไม่กระทบการเตือน
                print(fn.__name__, "failed:", type(e).__name__, str(e)[:120])
        iq = read_json(IQAIR_FILE, {})
        status["iqair"] = {"configured": bool(iq.get("configured")), "ok": bool(iq.get("ok")),
                           "generated_at": iq.get("generated_at")}
    state["updated_at"] = now.isoformat()
    if not dry_run:
        write_json(STATE_FILE, state)
    write_json(STATUS_FILE, status)
    print(f"level={prov_level} ({LEVEL_LABEL[prov_level]}) top={top['short']} {top['avg3']} -> {decision['action']}: {decision['reason']}")
    return status


if __name__ == "__main__":
    truthy = lambda n: os.getenv(n, "").strip().lower() in ("1", "true", "yes")
    run(dry_run=truthy("PM25_DRY_RUN"), test_push=truthy("PM25_TEST_PUSH"))
    sys.exit(0)
