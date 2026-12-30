"""Garmin MCP server — personal health data bridge for Claude.

Env vars:
  GARMINTOKENS_B64  base64 Garmin OAuth token (from gen_token.py)
  MCP_SECRET        secret path segment so only you can reach the server
  PORT              set by Cloud Run
"""
import os
from datetime import date, timedelta

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

mcp = FastMCP(
    "garmin",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_garmin = None


def client():
    """Lazy login; reuse session across requests in the same instance."""
    global _garmin
    if _garmin is None:
        from garminconnect import Garmin
        g = Garmin()
        try:
            g.login(os.environ["GARMINTOKENS_B64"])
        except Exception:
            email = os.environ.get("GARMIN_EMAIL")
            pw = os.environ.get("GARMIN_PASSWORD")
            if not (email and pw):
                raise
            g = Garmin(email=email, password=pw)
            g.login()
        _garmin = g
    return _garmin


# Universal noise keys stripped from every Garmin response: array-format
# descriptors (useless once the array itself is dropped), chart-rendering
# offsets, internal profile ids, and redundant timestamp variants.
_JUNK_SUFFIX = ("DescriptorDTOList", "DescriptorsDTOList", "ValueDescriptorDTOList",
                "ValueDescriptorsDTOList", "ChartValueOffset", "ChartYAxisOrigin")
_JUNK_EXACT = ("userProfilePK", "userProfileId", "userDailySummaryId", "uuid",
               "startTimestampGMT", "endTimestampGMT",
               "startTimestampLocal", "endTimestampLocal")


def _is_junk(k):
    return k in _JUNK_EXACT or k.endswith(_JUNK_SUFFIX)


def slim(obj, max_list=40, depth=0):
    """Drop huge time-series arrays + universal metadata noise so responses stay small."""
    if depth > 8:
        return "..."
    if isinstance(obj, dict):
        return {k: slim(v, max_list, depth + 1)
                for k, v in obj.items() if v is not None and not _is_junk(k)}
    if isinstance(obj, list):
        if len(obj) > max_list:
            return f"<{len(obj)} data points omitted>"
        return [slim(v, max_list, depth + 1) for v in obj]
    if isinstance(obj, float):
        return round(obj, 3)
    return obj


def _today_local():
    # Single source of truth for "today". Cloud Run runs in UTC, so a bare
    # date.today() is up to 7h behind and mis-files 00:00-07:00 events to the
    # previous day. Everything that means "the user's today" must go through here.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(os.environ.get("TZ_NAME", "Asia/Bangkok"))).date()


def day(d: str) -> str:
    today = _today_local()
    if not d or d == "today":
        return today.isoformat()
    if d == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    return d


def _tabulate(obj):
    """Compact a homogeneous list of dicts into cols/rows (keys sent once, not per row)."""
    if isinstance(obj, list) and len(obj) >= 3 and all(isinstance(x, dict) for x in obj):
        cols = []
        for x in obj:
            for k in x:
                if k not in cols:
                    cols.append(k)
        if len(cols) >= 4:
            return {"cols": cols, "rows": [[x.get(c) for c in cols] for x in obj]}
    if isinstance(obj, dict):
        return {k: _tabulate(v) for k, v in obj.items()}
    return obj


_call_cache = {}  # key -> (ts, value, ttl_seconds)
_usage = {}  # tool -> [calls, chars, cache_hits]


def _cget(key):
    import time as _t
    hit = _call_cache.get(key)
    if hit and _t.time() - hit[0] < hit[2]:
        return hit[1]
    return None


def _cput(key, val, ttl):
    import time as _t
    _call_cache[key] = (_t.time(), val, ttl)
    if len(_call_cache) > 800:
        _call_cache.clear()


def _bump(tool, result):
    import json as _j
    u = _usage.setdefault(tool, [0, 0, 0])
    u[0] += 1
    try:
        u[1] += len(_j.dumps(result, default=str))
    except Exception:
        pass
    return u


def _contains_error(obj):
    """True if a dict/list contains an 'error' key anywhere (so partial-failure composite results
    like get_coach_snapshot with out['sleep']={'error':...} are NOT cached as if successful)."""
    if isinstance(obj, dict):
        return "error" in obj or any(_contains_error(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_error(v) for v in obj)
    return False


def call(fn, *args, retry=True, ckey=None, cacheable=None, max_list=40):
    global _garmin
    import sys
    import time as _t
    tool = sys._getframe(1).f_code.co_name
    key = (tool, ckey if ckey is not None else args)  # ckey = explicit key when args are hidden in a closure
    if cacheable is None:
        cacheable = tool.startswith("get_")
    if cacheable:
        hit = _cget(key)
        if hit is not None:
            _bump(tool, hit)[2] += 1
            return hit
    try:
        r = _tabulate(slim(fn(client())(*args), max_list))
    except Exception as e:
        if not retry:
            return {"error": str(e)}  # non-idempotent write — never blind-retry (avoid duplicates)
        _garmin = None  # token likely expired in-session: retry once with fresh login
        try:
            r = _tabulate(slim(fn(client())(*args), max_list))
        except Exception as e2:
            return {"error": str(e2)}
    if cacheable and not _contains_error(r):
        _cput(key, r, 600)
    _bump(tool, r)
    return r


_SLEEP_NOISE = (
    "sleepLevels", "sleepMovement", "sleepRestlessMoments", "sleepHeartRate",
    "sleepStress", "sleepBodyBattery", "hrvData", "breathingDisruptionData",
    "wellnessEpochRespirationDataDTOList", "wellnessEpochRespirationAveragesList",
    "wellnessEpochSPO2DataDTOList", "sleepNeed", "nextSleepNeed",
)


def get_sleep(date: str = "", full: bool = False) -> dict:
    """Sleep for a night: score, duration, deep/light/REM/awake, HRV during sleep, resting HR, body battery change. date=YYYY-MM-DD, default today (i.e. last night). full=true returns the expanded response (very large time-series arrays may still be compacted by the payload-safety layer)."""
    r = call(lambda g: g.get_sleep_data, day(date))
    if not full and isinstance(r, dict):
        r = {k: v for k, v in r.items() if k not in _SLEEP_NOISE}
    return r


def get_hrv(date: str = "") -> dict:
    """HRV status for a night: last-night avg, weekly avg, baseline, status. date=YYYY-MM-DD."""
    return call(lambda g: g.get_hrv_data, day(date))


def get_stress(date: str = "") -> dict:
    """All-day stress summary for a date."""
    return call(lambda g: g.get_stress_data, day(date))


def get_body_battery(date: str = "") -> dict:
    """Body Battery levels for a date (charged/drained, high/low)."""
    d = day(date)
    return call(lambda g: g.get_body_battery, d, d)


_DS_KEYS = ("calendarDate", "totalKilocalories", "activeKilocalories", "bmrKilocalories",
            "totalSteps", "dailyStepGoal", "totalDistanceMeters",
            "moderateIntensityMinutes", "vigorousIntensityMinutes", "intensityMinutesGoal",
            "restingHeartRate", "lastSevenDaysAvgRestingHeartRate", "minHeartRate", "maxHeartRate",
            "averageStressLevel", "bodyBatteryMostRecentValue", "bodyBatteryAtWakeTime",
            "bodyBatteryHighestValue", "bodyBatteryLowestValue",
            "sleepingSeconds", "floorsAscended", "lastSyncTimestampGMT")


@mcp.tool()
def get_daily_summary(date: str = "", full: bool = False) -> dict:
    """Daily wellness summary: steps, calories, distance, intensity minutes, heart rate, stress, body battery. Compact by default; full=true returns the expanded fields (very large arrays may still be compacted for payload safety)."""
    r = call(lambda g: g.get_stats, day(date))
    if full or not isinstance(r, dict):
        return r
    return {k: r[k] for k in _DS_KEYS if k in r}


def get_heart_rate(date: str = "") -> dict:
    """Heart rate summary for a date: resting, min, max, last 7 days avg resting."""
    return call(lambda g: g.get_heart_rates, day(date))


def get_spo2(date: str = "") -> dict:
    """Blood oxygen (SpO2) summary for a date."""
    return call(lambda g: g.get_spo2_data, day(date))


def get_respiration(date: str = "") -> dict:
    """Respiration rate summary for a date."""
    return call(lambda g: g.get_respiration_data, day(date))


def get_training_readiness(date: str = "") -> dict:
    """Training readiness score and contributing factors."""
    return call(lambda g: g.get_training_readiness, day(date))


def get_training_status(date: str = "") -> dict:
    """Training status: load, VO2max, acute/chronic load."""
    return call(lambda g: g.get_training_status, day(date))


# Compact keep-list for activity LISTS (coach_snapshot, get_activities, analyze).
# Running-form / power detail (vertical oscillation, ground contact, stride length,
# avgPower, maxSpeed) is intentionally omitted here — fetch it on demand via
# get_activity(view="summary"), which returns the full untrimmed activity.
_ACT_KEEP = (
    "activityId", "activityName", "startTimeLocal", "distance",
    "duration", "calories", "averageHR", "maxHR", "averageSpeed",
    "activityType", "aerobicTrainingEffect", "anaerobicTrainingEffect",
    "averageRunningCadenceInStepsPerMinute", "vO2MaxValue",
)


def _act_slim(acts):
    return [{k: a.get(k) for k in _ACT_KEEP if a.get(k) is not None} for a in (acts or [])]


def _activities_recent(limit: int = 10) -> list | dict:
    """Recent activities (runs, rides, workouts...). Returns key fields per activity."""
    return call(lambda g: lambda: _act_slim(g.get_activities(0, min(limit, 50))), ckey=(limit,), cacheable=True, max_list=60)


def get_body_composition(date: str = "") -> dict:
    """Weight / body composition entries for a date."""
    return call(lambda g: g.get_body_composition, day(date))


def get_activity_details(activity_id: str) -> dict:
    """Full summary of one activity: cadence, power, VO2max, running dynamics, weather. Get activity_id from get_activities."""
    return call(lambda g: g.get_activity, activity_id)


def get_activity_splits(activity_id: str) -> dict:
    """Per-lap/km splits of one activity: pace, HR, cadence per split."""
    return call(lambda g: g.get_activity_splits, activity_id, max_list=100)


def get_activity_hr_zones(activity_id: str) -> list | dict:
    """Time spent in each heart-rate zone for one activity."""
    return call(lambda g: g.get_activity_hr_in_timezones, activity_id)


def get_activities_range(start_date: str, end_date: str = "", activity_type: str = "") -> list | dict:
    """Activities between two dates (YYYY-MM-DD). Optional activity_type: running, cycling, swimming, fitness_equipment..."""
    return call(lambda g: lambda: _act_slim(g.get_activities_by_date(start_date, end_date or None, activity_type or None)), ckey=(start_date, end_date, activity_type), max_list=200)


def get_race_predictions() -> dict:
    """Predicted race times for 5K, 10K, half marathon, marathon."""
    return call(lambda g: lambda: g.get_race_predictions())


def get_vo2max(date: str = "") -> dict:
    """VO2max and max metrics for a date."""
    return call(lambda g: g.get_max_metrics, day(date))


def get_fitness_age(date: str = "") -> dict:
    """Fitness age estimate and contributing factors."""
    return call(lambda g: g.get_fitnessage_data, day(date))


def get_endurance_score(date: str = "") -> dict:
    """Endurance score for a date."""
    return call(lambda g: g.get_endurance_score, day(date))


def get_hill_score(date: str = "") -> dict:
    """Hill score (running strength on hills) for a date."""
    return call(lambda g: g.get_hill_score, day(date))


def get_personal_records() -> list | dict:
    """All personal records (fastest 1K/5K/10K, longest run/ride, max steps...)."""
    return call(lambda g: lambda: g.get_personal_record())


@mcp.tool()
def get_weight_history(start_date: str, end_date: str = "") -> dict:
    """Weigh-in history between dates (YYYY-MM-DD)."""
    return call(lambda g: lambda: g.get_weigh_ins(start_date, end_date or day("")), ckey=(start_date, end_date), max_list=200)


def get_hydration(date: str = "") -> dict:
    """Water intake logged for a date."""
    return call(lambda g: g.get_hydration_data, day(date))


def get_blood_pressure(start_date: str = "", end_date: str = "") -> dict:
    """Blood pressure readings between dates (if logged in Garmin Connect)."""
    return call(lambda g: lambda: g.get_blood_pressure(start_date or day(""), end_date or None), ckey=(start_date, end_date))


def get_intensity_minutes(date: str = "") -> dict:
    """Intensity minutes (moderate/vigorous) for a date."""
    return call(lambda g: g.get_intensity_minutes_data, day(date))


def get_lactate_threshold() -> dict:
    """Latest lactate threshold (pace and heart rate)."""
    return call(lambda g: lambda: g.get_lactate_threshold(latest=True))


@mcp.tool()
def add_body_composition(
    weight_kg: float,
    percent_fat: float | None = None,
    muscle_mass_kg: float | None = None,
    bone_mass_kg: float | None = None,
    percent_hydration: float | None = None,
    visceral_fat_rating: float | None = None,
    metabolic_age: float | None = None,
    bmi: float | None = None,
    basal_met: float | None = None,
    timestamp: str = "",
) -> dict:
    """WRITE a weigh-in with body composition (e.g. from InBody) into Garmin Connect.
    Only call when the user explicitly asks to save/record. timestamp=YYYY-MM-DDTHH:MM:SS, default now."""
    def f(g):
        r = g.add_body_composition(
            timestamp or None,
            weight=weight_kg,
            percent_fat=percent_fat,
            percent_hydration=percent_hydration,
            bone_mass=bone_mass_kg,
            muscle_mass=muscle_mass_kg,
            basal_met=basal_met,
            metabolic_age=metabolic_age,
            visceral_fat_rating=visceral_fat_rating,
            bmi=bmi,
        )
        return {"status": "saved", "response": r}
    return call(lambda g: lambda: f(g), retry=False)


@mcp.tool()
def get_coach_snapshot() -> dict:
    """ONE-CALL coaching snapshot: today's training readiness, last night's sleep summary (score/HRV/RHR/body battery), today's status, and last 7 days activities (compact). Prefer this over separate calls for daily coaching questions."""
    def f(g):
        from datetime import date as _d, timedelta as _td
        today = _today_local().isoformat()
        week_ago = (_today_local() - _td(days=7)).isoformat()
        out = {}
        try:
            tr = g.get_training_readiness(today)
            if isinstance(tr, list) and tr:
                tr = tr[0]
            if isinstance(tr, dict):
                keys = ("score", "level", "feedbackShort", "sleepScore",
                        "recoveryTime", "acuteLoad", "hrvFactorPercent",
                        "sleepHistoryFactorPercent")
                tr = {k: tr.get(k) for k in keys if tr.get(k) is not None}
            out["readiness"] = tr
        except Exception as e:
            out["readiness"] = {"error": str(e)}
        try:
            s = g.get_sleep_data(today) or {}
            dto = s.get("dailySleepDTO") or {}
            out["sleep"] = {
                "score": ((dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
                "sleepTimeSeconds": dto.get("sleepTimeSeconds"),
                "deepSeconds": dto.get("deepSleepSeconds"),
                "remSeconds": dto.get("remSleepSeconds"),
                "awakeSeconds": dto.get("awakeSleepSeconds"),
                "avgOvernightHrv": s.get("avgOvernightHrv"),
                "hrvStatus": s.get("hrvStatus"),
                "restingHeartRate": s.get("restingHeartRate"),
                "bodyBatteryChange": s.get("bodyBatteryChange"),
            }
        except Exception as e:
            out["sleep"] = {"error": str(e)}
        try:
            ds = g.get_stats(today) or {}
            keys = ("totalSteps", "totalKilocalories", "restingHeartRate",
                    "lastSevenDaysAvgRestingHeartRate", "bodyBatteryMostRecentValue",
                    "averageStressLevel")
            out["today"] = {k: ds.get(k) for k in keys}
        except Exception as e:
            out["today"] = {"error": str(e)}
        try:
            acts = g.get_activities_by_date(week_ago, today) or []
            keep = ("activityName", "startTimeLocal", "distance", "duration",
                    "calories", "averageHR", "maxHR", "aerobicTrainingEffect",
                    "anaerobicTrainingEffect")
            out["last7d_activities"] = [
                {k: a.get(k) for k in keep if a.get(k) is not None} for a in acts]
        except Exception as e:
            out["last7d_activities"] = {"error": str(e)}
        return out
    return call(lambda g: lambda: f(g))


# ---- Nightly close-day: write real TDEE from Garmin into Notion FoodLog ----
import json as _json
import urllib.request as _url

FOODLOG_DS = os.environ.get("NOTION_FOODLOG_DS", "")
TRAINING_DS = os.environ.get("NOTION_TRAININGLOG_DS", "")
EXERCISELIB_DS = os.environ.get("NOTION_EXERCISELIB_DS", "")
BODYMETRICS_DS = os.environ.get("NOTION_BODYMETRICS_DS", "")
LIFTS_DS = os.environ.get("NOTION_LIFTS_DS", "")
WIDGET_KEY = os.environ.get("WIDGET_KEY", "")  # read-only key for the phone/watch "today" widget endpoint (unset = endpoint off)  # Phase2: flat per-lift DB (query accelerator; page table stays the durable copy)


def _notion(method, path, payload, version):
    req = _url.Request(
        "https://api.notion.com/v1" + path,
        data=_json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": "Bearer " + os.environ.get("NOTION_TOKEN", ""),
            "Notion-Version": version,
            "Content-Type": "application/json",
        },
    )
    with _url.urlopen(req, timeout=30) as r:
        return _json.loads(r.read())


def _notion_query_all(ds, filt=None):
    """Query a Notion db/data_source following pagination — for places that need COMPLETE history
    (avoids silent truncation at 100 as history grows). Returns the flat list of result rows."""
    out, cursor = [], None
    while True:
        payload = {"page_size": 100}
        if filt:
            payload["filter"] = filt
        if cursor:
            payload["start_cursor"] = cursor
        try:
            r = _notion("POST", f"/databases/{ds}/query", payload, "2022-06-28")
        except Exception:
            r = _notion("POST", f"/data_sources/{ds}/query", payload, "2025-09-03")
        out.extend(r.get("results", []))
        if not r.get("has_more"):
            break
        cursor = r.get("next_cursor")
    return out


def _find_row(d):
    flt = {"filter": {"property": "date", "date": {"equals": d}}}
    try:
        r = _notion("POST", f"/databases/{FOODLOG_DS}/query", flt, "2022-06-28")
    except Exception:
        r = _notion("POST", f"/data_sources/{FOODLOG_DS}/query", flt, "2025-09-03")
    res = r.get("results", [])
    return res[0] if res else None


def _deficit_val(props):
    """deficit_actual may be a number (legacy) or a formula property (v10.2+)."""
    d = props.get("deficit_actual") or {}
    if d.get("type") == "formula" or "formula" in d:
        return (d.get("formula") or {}).get("number")
    return d.get("number")


_CARDIO = ("running", "cycling", "walking", "treadmill_running",
           "indoor_cycling", "lap_swimming", "open_water_swimming")
CARDIO_BURN_FACTOR = 0.90  # conservative user-set adjustment on Garmin kcal
OTHER_BURN_FACTOR = 0.85


def _fmt_dur(sec):
    sec = int(sec or 0)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_dur(txt):
    """'1:11:18' or '45:31' -> seconds. Reverse of _fmt_dur."""
    try:
        parts = [int(x) for x in (txt or "").strip().split(":")]
    except Exception:
        return None
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return None


def _fmt_pace(sec, km):
    if not km:
        return ""
    p = int((sec or 0) / km)
    return f"{p // 60}:{p % 60:02d} /km"


def _tl_type(a):
    name = (a.get("activityName") or "").lower()
    t = ((a.get("activityType") or {}).get("typeKey") or "").lower()
    if "hyrox" in name:
        return "hyrox-sim"
    if "muay" in name or "boxing" in t or "kickbox" in t:
        return "muay-thai"
    if "run" in t or "run" in name:
        # the treadmill files an incline WALK as treadmill_running; slower than 11:30/km is not a run
        # (his easiest real runs are ~9:30/km) — calling it a run corrupts 80/20 and run-volume reads
        dist, dur = a.get("distance") or 0, a.get("duration") or 0
        if dist >= 500 and dur and (dur / 60.0) / (dist / 1000.0) > 11.5:
            return "walk"
        return "run"
    if "cycl" in t or "bik" in t or "ride" in name:
        return "ride"
    if "walk" in t or "hik" in t:
        return "walk"
    if "strength" in t or "weight" in t:
        return "weights"
    return "other"


_CATEGORY = {"weights": "weight",
    "run": "cardio", "tempo": "cardio", "threshold": "cardio", "vo2max": "cardio",
    "interval": "cardio", "recovery-run": "cardio", "ride": "cardio", "walk": "cardio",
    "hyrox-sim": "hiit", "muay-thai": "hiit", "mobility": "mobility", "corrective": "mobility"}


def _category(t):
    """Coarse grouping for TrainingLog analysis: weight / cardio / hiit / mobility / other."""
    return _CATEGORY.get(str(t or "").lower(), "other")


def _group_activities(acts, gap_sec=1800):
    """Cluster activities that are really ONE workout Garmin split into pieces (pause->walk, warmup+main,
    cooldown-walk): same local day + <=gap between one activity's end and the next's start. Returns a
    list of groups (each = list of activities). Un-parseable start times -> each its own group (never dropped)."""
    from datetime import datetime as _dt, timedelta as _td3
    def _p(x):
        try:
            return _dt.fromisoformat(str(x).replace("Z", "").split(".")[0].strip())
        except Exception:
            return None
    dated = sorted([(_p(a.get("startTimeLocal")), a.get("duration") or 0, a)
                    for a in acts if _p(a.get("startTimeLocal"))], key=lambda x: x[0])
    groups, cur, last_end = [], [], None
    for st, dur, a in dated:
        if cur and last_end and st.date() == last_end.date() and (st - last_end).total_seconds() <= gap_sec:
            cur.append(a)
        else:
            if cur:
                groups.append(cur)
            cur = [a]
        last_end = st + _td3(seconds=dur)
    if cur:
        groups.append(cur)
    groups += [[a] for a in acts if not _p(a.get("startTimeLocal"))]
    return groups


_TE_LABEL_MAP = (
    ("RECOVERY", "recovery-run"), ("AEROBIC_BASE", "run"), ("BASE", "run"),
    ("TEMPO", "tempo"), ("THRESHOLD", "threshold"), ("VO2MAX", "vo2max"),
    ("ANAEROBIC", "interval"), ("SPRINT", "interval"),
)


def _run_subtype(aid):
    """Garmin's own trainingEffectLabel -> run subtype for the TrainingLog `type` select.
    Tolerant: returns None on ANY failure so _log_training always falls back to the basic
    type and the row is still created. Uses Garmin's classification, not a home-made one."""
    ck = ("runsub", str(aid))
    hit = _cget(ck)
    if hit is not None:
        return hit or None  # "" = cached "Garmin gave no label", not a cache miss
    try:
        det = client().get_activity(str(aid)) or {}
        lbl = (((det.get("summaryDTO") or {}).get("trainingEffectLabel")) or "").upper()
        sub = next((val for key, val in _TE_LABEL_MAP if key in lbl), "")
    except Exception:
        return None  # transient failure: never cache it as "no subtype"
    # A finished activity's label never changes, and the nightly close asks for the same one
    # twice (_log_training, then the food-row label) across 3 days — cache it so that is 1 call.
    _cput(ck, sub, 86400)
    return sub or None



def _log_training(d, acts):
    """Cron auto-creates a bare TrainingLog row per Garmin activity (idempotent by
    date+session title). Coach enriches coach_notes/body_signals later in chat."""
    if not TRAINING_DS or not acts:
        return {"created": 0, "failed": 0}
    existing = []
    try:
        flt = {"filter": {"property": "date", "date": {"equals": d}}, "page_size": 100}
        try:
            r = _notion("POST", f"/databases/{TRAINING_DS}/query", flt, "2022-06-28")
        except Exception:
            r = _notion("POST", f"/data_sources/{TRAINING_DS}/query", flt, "2025-09-03")
        for row in r.get("results", []):
            rp = row.get("properties", {})
            ti = (rp.get("session") or {}).get("title") or []
            dt = (rp.get("duration") or {}).get("rich_text") or []
            gd = (rp.get("garmin_activity_id") or {}).get("rich_text") or []
            existing.append({"id": row.get("id"), "type": ((rp.get("type") or {}).get("select") or {}).get("name"),
                             "props": rp,
                             "title": "".join(x.get("plain_text", "") for x in ti).lower(),
                             "km": (rp.get("distance_km") or {}).get("number"),
                             "sec": _parse_dur("".join(x.get("plain_text", "") for x in dt)),
                             "gid": "".join(x.get("plain_text", "") for x in gd)})
    except Exception as e:
        # dedup state is UNKNOWN — do NOT create blindly, and do NOT report false success.
        return {"created": 0, "failed": len(acts), "error": f"traininglog-query-failed: {str(e)[:80]}"}

    def _is_dup(aid, name, km):
        """PRIMARY identity = Garmin activityId (exact). Fallback for legacy rows without an id =
        name-substring + distance (never duration alone — two different workouts can share a duration)."""
        aid = str(aid) if aid else ""
        for e in existing:
            if aid and e.get("gid") and aid in _gids(e["gid"]):  # a session row may carry several ids
                return True
        n = (name or "").lower().strip()
        for e in existing:
            if e.get("gid"):
                continue  # id-tagged rows already checked above
            if n and (e["title"] == n or n in e["title"]):
                if km and e["km"]:
                    if abs(km - e["km"]) < 0.2:
                        return True
                elif not km and not e["km"]:
                    return True
        return False
    made = 0
    failed = 0
    attached = 0
    degraded = []
    for a in acts:
        raw = a.get("activityName") or ((a.get("activityType") or {}).get("typeKey") or "activity")
        # Title = the SAME label that goes on the food row (_activity_label), so TrainingLog and
        # FoodLog can never drift apart: they are literally one function. `Tempo Run 5k` instead of
        # Garmin's `Bang Kapi Running` - the district says nothing about the session, and identical
        # place-names made same-day fragments indistinguishable in the Notion table. Fall back to
        # Garmin's own name if the label comes out empty, so a row is never left nameless.
        name = _activity_label([a]) or raw
        tkey = ((a.get("activityType") or {}).get("typeKey") or "")
        dur = a.get("duration") or 0
        km = (a.get("distance") or 0) / 1000.0
        btype = _tl_type(a)
        # dedup on BOTH names: `name` (new standard) and `raw` (what pre-rename rows were titled),
        # so renaming history can never make the cron re-create a row it already has.
        if _is_dup(a.get("activityId"), name, round(km, 2) if km else None) or \
           _is_dup(a.get("activityId"), raw, round(km, 2) if km else None):
            continue
        cals = a.get("calories") or 0
        if btype == "weights" and a.get("activityId"):
            # He already has a weights row today (typed in chat / imported) -> this watch Strength
            # activity IS that session: attach its id + burn there instead of a 2nd "Strength" row.
            # Lifts are never touched here — the cron only ever adds the id/burn.
            host = next((e for e in existing if e.get("type") == "weights" and e.get("id")), None)
            if host:
                try:
                    _stamp_activity(host["id"], host.get("props") or {}, _gids(host.get("gid")),
                                    str(a["activityId"]), a, {})
                    host["gid"] = ",".join(_gids(host.get("gid")) + [str(a["activityId"])])
                    attached += 1
                    continue
                except Exception:
                    pass  # fall through: a visible extra row beats a silently missing workout
        ftype = (_run_subtype(a.get("activityId")) or btype) if btype == "run" else btype
        props = {
            "session": {"title": [{"text": {"content": name[:200]}}]},
            "date": {"date": {"start": d}},
            "type": {"select": {"name": ftype}},
            "category": {"select": {"name": _category(ftype)}},
            "kcal_burn_app": {"number": round(cals)},
            "kcal_burn_adjusted": {"number": round(cals * (CARDIO_BURN_FACTOR if tkey in _CARDIO else OTHER_BURN_FACTOR))},
        }
        if a.get("activityId"):
            props["garmin_activity_id"] = {"rich_text": [{"text": {"content": str(a["activityId"])}}]}
        if km:
            props["distance_km"] = {"number": round(km, 2)}
        if dur:
            props["duration"] = {"rich_text": [{"text": {"content": _fmt_dur(dur)}}]}
        if km and dur:
            props["pace"] = {"rich_text": [{"text": {"content": _fmt_pace(dur, km)}}]}
        if a.get("averageHR"):
            props["avg_hr"] = {"number": round(a["averageHR"])}
        if a.get("maxHR"):
            props["max_hr"] = {"number": round(a["maxHR"])}
        if a.get("aerobicTrainingEffect") is not None:
            props["training_effect_aerobic"] = {"number": round(a["aerobicTrainingEffect"], 1)}
        if a.get("anaerobicTrainingEffect") is not None:
            props["training_effect_anaerobic"] = {"number": round(a["anaerobicTrainingEffect"], 1)}
        def _create(p):
            try:
                _notion("POST", "/pages",
                        {"parent": {"database_id": TRAINING_DS}, "properties": p}, "2022-06-28")
            except Exception:
                _notion("POST", "/pages",
                        {"parent": {"type": "data_source_id", "data_source_id": TRAINING_DS},
                         "properties": p}, "2025-09-03")
        try:
            _create(props)
            made += 1
        except Exception:
            # progressive degradation for older/partial schemas: drop garmin_activity_id first
            # (dedup falls back to name+distance), then also drop the optional category tag.
            ok = False
            for _drop in (["garmin_activity_id"], ["garmin_activity_id", "category"]):
                try:
                    _create({k: v for k, v in props.items() if k not in _drop})
                    made += 1
                    ok = True
                    degraded.append("+".join(_drop))
                    break
                except Exception:
                    pass
            if not ok:
                failed += 1
    out = {"created": made, "failed": failed}
    if attached:
        out["attached_to_session"] = attached
    if degraded:
        # The ladder exists for a genuinely older schema, but a PERMANENTLY missing property
        # used to degrade silently forever - garmin_activity_id was absent from Notion for
        # months, so id-based dedup never once ran and every row fell back to name matching
        # (which is what made renaming rows risky). Surfacing it turns a silent permanent
        # downgrade into something the closeday response actually shows.
        out["degraded"] = sorted(set(degraded))
    return out


def _recovery_props(d):
    """A day's recovery metrics from Garmin as Notion number props (non-None only).
    Sleep for day D = the night ending the morning of D. Pure data-gather, no writes."""
    out = {}
    try:
        s = client().get_sleep_data(d) or {}
        dto = s.get("dailySleepDTO") or {}
        secs = dto.get("sleepTimeSeconds")
        for k, v in {
            "sleep_score": ((dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
            "sleep_hrs": round(secs / 3600, 1) if secs else None,
            "hrv": s.get("avgOvernightHrv"),
            "rhr": s.get("restingHeartRate"),
            "body_battery_change": s.get("bodyBatteryChange"),
        }.items():
            if v is not None:
                out[k] = {"number": v}
    except Exception:
        pass
    try:
        tr = client().get_training_readiness(d)
        if isinstance(tr, list) and tr:
            tr = tr[0]
        if isinstance(tr, dict) and tr.get("score") is not None:
            out["readiness"] = {"number": tr["score"]}
    except Exception:
        pass
    return out



_SLEEP_COLS = ("bed_time", "wake_time")


def _sleep_window(d):
    """Bed / wake clock time (HH:MM, his local time) of the night ENDING the morning of D, from
    Garmin's sleep window. {} when Garmin has no confirmed window yet (watch not synced / not worn)
    — never a guess. Pure read, never raises."""
    from datetime import datetime as _dt, timezone as _tz
    try:
        dto = (client().get_sleep_data(d) or {}).get("dailySleepDTO") or {}
        a, b = dto.get("sleepStartTimestampLocal"), dto.get("sleepEndTimestampLocal")
        if not a or not b or b <= a:
            return {}
        # *Local fields are local wall-clock encoded as if UTC -> format in UTC
        hm = lambda ms: _dt.fromtimestamp(ms / 1000, _tz.utc).strftime("%H:%M")
        return {"bed_time": hm(a), "wake_time": hm(b)}
    except Exception:
        return {}


def _fill_sleep_window(row, d):
    """Write bed_time / wake_time onto the FoodLog row of D — ISOLATED from everything else the
    nightly close does: its own PATCH, only when the columns exist in the schema and are still
    empty, and any failure is swallowed into a note (it can never block or roll back the
    TDEE / sync / recovery write). Returns a short status for the closeday result, or None."""
    props = (row or {}).get("properties") or {}
    if not all(k in props for k in _SLEEP_COLS):
        return None  # columns not in this schema -> do nothing
    if any((props.get(k) or {}).get("rich_text") for k in _SLEEP_COLS):
        return None  # already filled -> never overwrite
    w = _sleep_window(d)
    if not w:
        return "no-sleep-data"
    try:
        _notion_write("PATCH", "/pages/" + row["id"], {"properties": {
            k: {"rich_text": [{"text": {"content": w[k]}}]} for k in _SLEEP_COLS}})
        return f"{w['bed_time']}-{w['wake_time']}"
    except Exception as e:
        return f"error: {str(e)[:80]}"



_LABEL_SEP = " + "

_RUN_LABEL = {"recovery-run": "Recovery Run", "tempo": "Tempo Run", "threshold": "Threshold Run",
              "vo2max": "VO2max Run", "interval": "Interval Run"}
# NOTE there is deliberately no "run" key. `run` is the FALLBACK type, meaning "Garmin returned no
# trainingEffectLabel" - i.e. the intensity is UNKNOWN, not easy. Calling it `Easy Run` would assert
# something we never measured (his 6:24/km @ HR166 rows carry type=run), so unknown stays plain `Run`.


def _amount(dist_m, dur_s):
    """`5k` / `6.2k` for anything with distance, else `44min`. Nothing when we have neither."""
    if dist_m and dist_m >= 100:
        km = round(dist_m / 1000.0, 1)
        return f"{int(km) if km == int(km) else km}k"
    if dur_s and dur_s >= 60:
        return f"{int(round(dur_s / 60.0))}min"
    return ""


def _activity_label(acts):
    """One scannable name for ONE workout (a group of Garmin activities that are really one
    session): `<what> <how much>` — `Run 5k`, `Tempo Run 6.2k (Treadmill)`, `Ride 15k`,
    `Cardio 49min`. Distance sports carry km, everything else minutes.

    Deliberately DROPS the noise Garmin puts in activityName — the place ("Bang Kapi Running"),
    pace/HR/cadence, splits — because the label is an INDEX for scanning the food table; the full
    record already lives in TrainingLog. It keeps what identifies the session: kind, amount,
    treadmill, and any intensity marker in the name (Hyrox `Sim 50%`), which is data, not noise.
    Unknown shape -> fall back to Garmin's own name so information is never lost."""
    if not acts:
        return ""
    dist = sum((a.get("distance") or 0) for a in acts)
    dur = sum((a.get("duration") or 0) for a in acts)
    main_a = max(acts, key=lambda a: (a.get("distance") or 0, a.get("duration") or 0))
    name = (main_a.get("activityName") or "").strip()
    tkey = ((main_a.get("activityType") or {}).get("typeKey") or "").lower()
    kind = _tl_type(main_a)
    # Garmin files an incline/walk session on the treadmill as `treadmill_running`, so the typeKey
    # alone would call a walk a run. The activity NAME is the honest source when it says walk.
    if kind == "run" and "walk" in name.lower():
        kind = "walk"
    amt = _amount(dist, dur)
    tm = " (Treadmill)" if ("treadmill" in tkey or "indoor_running" in tkey) else ""
    if kind == "run":
        sub = _run_subtype(main_a.get("activityId")) or "run"
        return f"{_RUN_LABEL.get(sub, 'Run')} {amt}{tm}".strip()
    if kind == "walk":
        incline = "Incline " if "incline" in name.lower() else ""
        return f"{incline}Walk {amt}{tm}".strip()
    if kind == "ride":
        return f"Ride {amt}".strip()
    if kind == "muay-thai":
        return f"Muay Thai {amt}".strip()
    if kind == "hyrox-sim":
        return name or f"Hyrox {amt}".strip()  # keep the user's own Hyrox wording (Sim 50%, Engine, A-F)
    if kind == "weights":
        return name or "Weights"
    generic = ("cardio", "other", "", "generic")
    if name and name.lower() not in generic:
        return f"{name} {amt}".strip()  # a named class (Spin, Bodypump, Badminton…)
    return f"Cardio {amt}".strip()


def _compose_label(cur, weights, cardio):
    """The day's exercise label: WEIGHTS FIRST, then whatever the row already had, then any new
    cardio — joined by ' + ' (e.g. `Push + Treadmill Running`).

    It never PARSES `cur`: Garmin and hand-written descriptions contain commas and plus signs
    ("Tempo run (WU897m+tempo5km@6:40+CD283m), HR162"), so splitting on them would corrupt the
    text. Membership is a plain substring check, so this only ever prepends or appends — existing
    text is passed through byte-for-byte. Returns None when there is nothing to add, which keeps
    both writers (log-time + nightly closer) idempotent and unable to fight each other."""
    cur = cur or ""
    lead = [n for n in weights if n and n not in cur]
    tail = [n for n in cardio if n and n not in cur and n not in lead]  # never "Strength + Strength"
    if not lead and not tail:
        return None
    return _LABEL_SEP.join(lead + ([cur] if cur else []) + tail)


def _weight_sessions(d):
    """Session titles of manually-logged weight sessions on date d (Push / Pull / Legs A / Legs B).
    LABEL ONLY — their burn is already inside Garmin's daily totalKilocalories (watch worn, HR up),
    so it must NEVER be added to exercise_burn: on a watch day with no Garmin activity the closer
    does `tdee = total + row_burn`, which would double-count the session.
    A failed read returns [] on purpose: the label is cosmetic and the nightly close re-runs the
    last 3 days, so it self-heals — it can never produce a wrong NUMBER."""
    if not TRAINING_DS:
        return []
    try:
        rows = _notion_query_all(TRAINING_DS, {"and": [{"property": "date", "date": {"equals": d}},
                                                       {"property": "type", "select": {"equals": "weights"}}]})
    except Exception:
        return []
    out = []
    for r in rows:
        t = "".join(x.get("plain_text", "") for x in
                    ((r.get("properties", {}).get("session") or {}).get("title") or [])).strip()
        if t:
            out.append(t)
    return out


def _stats_partial(d, stats):
    """True when Garmin's daily summary for D clearly covers only part of the day (watch hasn't
    uploaded the rest yet). Missing fields -> False (can't tell -> keep the old behaviour)."""
    try:
        dur = stats.get("durationInMilliseconds")
        if dur is not None and float(dur) < 22 * 3600 * 1000:
            return True
        end = str(stats.get("wellnessEndTimeLocal") or "")
        if len(end) >= 16:
            return end[:10] <= d and end[11:16] < "22:00"  # data stops before 22:00 on D itself
    except Exception:
        return False
    return False


def _close_one(d):
    # Auto-log workouts to TrainingLog FIRST — independent of whether food was
    # logged that day (a training day with no food row must still get its rows).
    try:
        acts = client().get_activities_by_date(d, d) or []
        acts_ok = True
    except Exception:
        acts = []
        acts_ok = False  # unknown activity state — do NOT infer "no activity"
    try:
        trained = _log_training(d, acts)
    except Exception as e:
        trained = {"created": 0, "failed": len(acts), "error": str(e)[:120]}
    if not acts_ok:
        # Garmin activity fetch failed — never imply "no training happened"; flag it so the
        # closeday result tells the truth. The existing 3-day re-close retries this naturally.
        trained = {**trained, "activities_unknown": True}
    row = _find_row(d)
    if not row:
        return {"date": d, "status": "no-foodlog-row", "trained": trained}
    sw = _fill_sleep_window(row, d)  # isolated: own write, never raises
    swk = {"sleep_window": sw} if sw else {}
    props = row.get("properties", {})
    kcal = (props.get("kcal") or {}).get("number")
    row_burn = (props.get("exercise_burn") or {}).get("number") or 0
    try:
        stats = client().get_stats(d) or {}
    except Exception:
        stats = {}
    total = stats.get("totalKilocalories")
    new_props = {}
    partial = bool(total) and _stats_partial(d, stats)
    if partial:
        # watch synced only part of the day (e.g. data up to 12:35) -> Garmin's total is a fraction of
        # the real burn (D254: 1,971 vs 3,608). Never stamp it `synced`: use the baseline like a no-watch
        # day, tag `partial`, and the re-close window retries it until the full day arrives.
        base = os.environ.get("TDEE_BASELINE", "")
        tdee = round(float(base) + row_burn) if base else round(total)
        tag = "partial"
    elif total:
        tdee = round(total)
        if acts_ok and not acts and row_burn:
            tdee = round(total + row_burn)
        tag = "synced"
    else:
        base = os.environ.get("TDEE_BASELINE", "")
        if not base:
            return {"date": d, "status": "no-garmin-data", **swk}
        tdee = round(float(base) + row_burn)
        tag = "estimated"
    old = (props.get("tdee_est") or {}).get("number")
    old_tag = (((props.get("sync") or {}).get("select")) or {}).get("name")
    if old is None or abs(old - tdee) >= 1 or old_tag != tag:
        new_props["tdee_est"] = {"number": tdee}
        if kcal is not None and (props.get("deficit_actual") or {}).get("type") == "number":
            new_props["deficit_actual"] = {"number": tdee - kcal}
        new_props["sync"] = {"select": {"name": tag}}
    burn = 0.0
    for a in acts:
        t = ((a.get("activityType") or {}).get("typeKey") or "")
        burn += (a.get("calories") or 0) * (CARDIO_BURN_FACTOR if t in _CARDIO else OTHER_BURN_FACTOR)
    # one label per REAL workout: group the pieces Garmin split (warm-up / main / cooldown / pause)
    # before naming, so a fragmented run reads `Tempo Run 8.4k`, not five place-named fragments.
    ws = _weight_sessions(d)
    # a watch Strength activity on a day with a named session (Push / Legs A) IS that session —
    # don't also label the food row "Strength"
    lacts = [a for a in acts if not (ws and _tl_type(a) == "weights")]
    cnames = [n for n in (_activity_label(g) for g in _group_activities(lacts)) if n] if lacts else []
    cur = "".join(x.get("plain_text", "") for x in ((props.get("exercise_type") or {}).get("rich_text") or []))
    label = _compose_label(cur, ws, cnames)  # weights first; burn untouched
    if label is not None:
        new_props["exercise_type"] = {"rich_text": [{"text": {"content": label[:200]}}]}
    if acts and (props.get("exercise_burn") or {}).get("number") in (None, 0):
        new_props["exercise_burn"] = {"number": round(burn)}
    # recovery: same pattern as exercise_type/burn above — add only if this day's row
    # doesn't already carry it (keeps the nightly 3-day re-close from refetching).
    rec = _recovery_props(d) if any((props.get(k) or {}).get("number") is None
                                    for k in ("sleep_score", "readiness")) else {}
    if not new_props and not rec:
        return {"date": d, "status": "already-synced", "tdee": tdee, "trained": trained, **swk}
    try:
        _notion_write("PATCH", "/pages/" + row["id"], {"properties": {**new_props, **rec}})
        wrote = list(new_props) + list(rec)
    except Exception:
        # old schema without recovery columns -> NEVER let recovery block the core TDEE/sync write
        wrote = []
        if new_props:
            _notion_write("PATCH", "/pages/" + row["id"], {"properties": new_props})
            wrote = list(new_props)
    return {"date": d, "status": "updated", "tdee": tdee, "tag": tag,
            "wrote": wrote, "trained": trained, **swk}


def _update_progress(page_id):
    total, days = 0.0, 0
    cursor = None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        try:
            r = _notion("POST", f"/databases/{FOODLOG_DS}/query", payload, "2022-06-28")
        except Exception:
            r = _notion("POST", f"/data_sources/{FOODLOG_DS}/query", payload, "2025-09-03")
        for row in r.get("results", []):
            v = _deficit_val(row.get("properties", {}))
            if v is not None:
                total += v
                days += 1
        if not r.get("has_more"):
            break
        cursor = r.get("next_cursor")
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(os.environ.get("TZ_NAME", "Asia/Bangkok"))).date().isoformat()
    text = (f"\U0001F525 Total deficit: {round(total):,} kcal \u2248 {total/7700:.1f} kg fat "
            f"| logged days: {days} | updated {today}")
    kids = _notion("GET", f"/blocks/{page_id}/children?page_size=100", None, "2022-06-28")
    block_id = None
    for b in kids.get("results", []):
        if b.get("type") == "callout":
            rt = (b.get("callout") or {}).get("rich_text") or []
            if rt and rt[0].get("plain_text", "").startswith("\U0001F525"):
                block_id = b["id"]
                break
    body = {"callout": {"rich_text": [{"type": "text", "text": {"content": text}}]}}
    if block_id:
        _notion("PATCH", "/blocks/" + block_id, body, "2022-06-28")
    else:
        _notion("PATCH", f"/blocks/{page_id}/children",
                {"children": [{"object": "block", "type": "callout",
                               "callout": {"rich_text": [{"type": "text", "text": {"content": text}}],
                                           "icon": {"type": "emoji", "emoji": "\U0001F525"}}}]},
                "2022-06-28")
    return {"progress": text}


async def health(request):
    """Setup self-check: which env vars are set + is Notion / playbook reachable.
    Values are never returned — only booleans/statuses. Behind the secret path."""
    from starlette.responses import JSONResponse
    keys = ["MCP_SECRET", "GARMINTOKENS_B64", "NOTION_TOKEN", "NOTION_FOODLOG_DS",
            "NOTION_FOODLIB_DS", "NOTION_TRAININGLOG_DS", "NOTION_BODYMETRICS_DS", "CONFIG_PAGE_ID", "D1_DATE",
            "PLAYBOOK_URL", "TDEE_BASELINE", "PROGRESS_PAGE_ID", "TZ_NAME"]
    env = {k: bool(os.environ.get(k)) for k in keys}
    missing = [k for k, v in env.items() if not v]
    checks = {}
    try:
        try:
            _notion("POST", f"/databases/{FOODLOG_DS}/query", {"page_size": 1}, "2022-06-28")
        except Exception:
            _notion("POST", f"/data_sources/{FOODLOG_DS}/query", {"page_size": 1}, "2025-09-03")
        checks["notion_foodlog"] = "ok"
    except Exception as e:
        checks["notion_foodlog"] = f"FAIL: {str(e)[:150]}"
    for dsname, dsid in (("notion_foodlib", os.environ.get("NOTION_FOODLIB_DS", "")),
                         ("notion_traininglog", os.environ.get("NOTION_TRAININGLOG_DS", "")),
                         ("notion_exerciselib", os.environ.get("NOTION_EXERCISELIB_DS", ""))):
        if not dsid:
            checks[dsname] = "not-set"
            continue
        try:
            try:
                _notion("POST", f"/databases/{dsid}/query", {"page_size": 1}, "2022-06-28")
            except Exception:
                _notion("POST", f"/data_sources/{dsid}/query", {"page_size": 1}, "2025-09-03")
            checks[dsname] = "ok"
        except Exception as e:
            checks[dsname] = f"FAIL: {str(e)[:150]}"
    try:
        checks["playbook"] = "ok" if len(_pb_fetch()) > 100 else "empty"
    except Exception as e:
        checks["playbook"] = f"FAIL: {str(e)[:150]}"
    ok = not missing and checks.get("notion_foodlog") == "ok"
    return JSONResponse({"ok": ok, "missing_env": missing, "env_set": env, "checks": checks})


async def closeday(request):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from starlette.responses import JSONResponse
    today = datetime.now(ZoneInfo(os.environ.get("TZ_NAME", "Asia/Bangkok"))).date()
    out = []
    # TODAY: auto-log finished workouts to TrainingLog (do NOT close the day for TDEE —
    # the day isn't over). A completed activity is loggable the moment it syncs.
    try:
        td = today.isoformat()
        acts0 = client().get_activities_by_date(td, td) or []
        out.append({"date": td, "status": "today-training-only", "trained": _log_training(td, acts0)})
    except Exception as e:
        out.append({"date": today.isoformat(), "training_error": str(e)})
    days = [(today - timedelta(days=i)).isoformat() for i in range(1, 4)]
    # older rows the 3-day window missed (watch didn't sync for days): retry ONLY rows still tagged
    # estimated / partial, up to 10 days back, so a late sync still lands the real TDEE (D262).
    for i in range(4, 11):
        od = (today - timedelta(days=i)).isoformat()
        try:
            orow = _find_row(od)
        except Exception:
            continue
        tag = ((((orow or {}).get("properties") or {}).get("sync") or {}).get("select") or {}).get("name")
        if tag in ("estimated", "partial"):
            days.append(od)
    for d in days:
        try:
            out.append(_close_one(d))
        except Exception as e:
            try:
                row = _find_row(d)
                if row:
                    _notion_write("PATCH", "/pages/" + row["id"],
                                  {"properties": {"sync": {"select": {"name": "error"}}}})
            except Exception:
                pass
            out.append({"date": d, "error": str(e)})
    page_id = os.environ.get("PROGRESS_PAGE_ID", "")
    if page_id:
        try:
            out.append(_update_progress(page_id))
        except Exception as e:
            out.append({"progress_error": str(e)})
    return JSONResponse(out)


# ---- FIT streams & aerobic decoupling ---------------------------------------
def _fit_records(activity_id: str) -> list:
    import io
    import zipfile
    import fitdecode
    from garminconnect import Garmin as _G
    g = client()
    data = g.download_activity(str(activity_id),
                               dl_fmt=_G.ActivityDownloadFormat.ORIGINAL)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".fit"))
        fit_bytes = z.read(name)
    recs = []
    with fitdecode.FitReader(io.BytesIO(fit_bytes)) as fr:
        for frame in fr:
            if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "record":
                row = {}
                for f in ("timestamp", "heart_rate", "speed", "cadence",
                          "power", "altitude", "distance"):
                    if frame.has_field(f) and frame.get_value(f) is not None:
                        row[f] = frame.get_value(f)
                # Outdoor (GPS) runs on newer watches write ONLY enhanced_speed / enhanced_altitude —
                # reading just `speed` made every road run look like one long pause (D247: run_min 0,
                # pause_min 33, "not enough moving data"), while treadmill files still carry `speed`.
                for src, dst in (("enhanced_speed", "speed"), ("enhanced_altitude", "altitude")):
                    if dst not in row and frame.has_field(src) and frame.get_value(src) is not None:
                        row[dst] = frame.get_value(src)
                if row.get("timestamp") is not None:
                    recs.append(row)
    return _fill_speed(recs)


def _fill_speed(recs):
    """Last resort when a FIT file has no speed field at all: derive it from the distance counter."""
    if not recs or any(r.get("speed") is not None for r in recs):
        return recs
    prev = None
    for r in recs:
        if prev is not None and r.get("distance") is not None and prev.get("distance") is not None:
            try:
                dt = (r["timestamp"] - prev["timestamp"]).total_seconds()
            except Exception:
                dt = 0
            if 0 < dt <= 10:
                r["speed"] = max(0.0, (r["distance"] - prev["distance"]) / dt)
        prev = r
    return recs


def _moving_time_split(rows, max_gap=10.0):
    """Index that splits rows at HALF of moving time (sum of dt between samples, capping pause gaps)
    instead of half the sample count — robust to pauses / Smart Recording where samples are not
    uniformly spaced. Pure/testable. Falls back to the midpoint if timestamps are unusable."""
    if len(rows) < 3:
        return len(rows) // 2
    dts = [0.0]
    for i in range(1, len(rows)):
        try:
            dt = (rows[i]["timestamp"] - rows[i - 1]["timestamp"]).total_seconds()
        except Exception:
            dt = 0.0
        dts.append(min(dt, max_gap) if dt > 0 else 0.0)
    total = sum(dts)
    if total <= 0:
        return len(rows) // 2
    acc, half = 0.0, total / 2
    for i in range(1, len(rows)):
        acc += dts[i]
        if acc >= half:
            return max(1, i)
    return len(rows) // 2


def _decoupling_calc(recs: list, skip_warmup_min: float = 5.0) -> dict:
    """Pure calculation so it can be unit-tested. recs: dicts with timestamp/heart_rate/speed."""
    moving = [r for r in recs
              if (r.get("speed") or 0) > 0.5 and (r.get("heart_rate") or 0) > 60]
    if len(moving) < 120:
        return {"error": "not enough moving data for decoupling analysis"}
    t0 = moving[0]["timestamp"]
    work = [r for r in moving
            if (r["timestamp"] - t0).total_seconds() >= skip_warmup_min * 60]
    if len(work) < 120:
        work = moving
    mid = _moving_time_split(work)
    h1, h2 = work[:mid], work[mid:]

    def _avg(rows, key):
        vals = [r[key] for r in rows if r.get(key)]
        return sum(vals) / len(vals) if vals else 0

    s1, hr1 = _avg(h1, "speed"), _avg(h1, "heart_rate")
    s2, hr2 = _avg(h2, "speed"), _avg(h2, "heart_rate")
    if not (s1 and s2 and hr1 and hr2):
        return {"error": "missing speed/HR data"}
    ef1, ef2 = s1 / hr1, s2 / hr2
    dec = (ef1 - ef2) / ef1 * 100

    def _pace(mps):
        if not mps:
            return None
        sec = 1000 / mps
        return f"{int(sec // 60)}:{int(sec % 60):02d}/km"

    verdict = ("excellent aerobic durability (<5%)" if dec < 5 else
               "moderate drift (5-8%) — acceptable on hard/hot days" if dec < 8 else
               "high drift (>8%) — fatigue, heat, dehydration, or aerobic base needs work")
    return {
        "decoupling_pct": round(dec, 1),
        "first_half": {"avg_pace": _pace(s1), "avg_hr": round(hr1)},
        "second_half": {"avg_pace": _pace(s2), "avg_hr": round(hr2)},
        "warmup_skipped_min": skip_warmup_min,
        "interpretation": verdict,
    }


def _pacing_calc(recs: list) -> dict:
    """Lap-independent pacing read from FIT records: walk/pause detection, true
    running pace (walks/pauses excluded), first-vs-second-half fade. Pure calculation
    so it can be unit-tested."""
    rows = [r for r in recs if r.get("timestamp") is not None]
    if len(rows) < 120:
        return {"error": "not enough data for pacing analysis"}
    run_cads = sorted(r["cadence"] for r in rows
                      if (r.get("speed") or 0) >= 2.3 and r.get("cadence"))
    cad_thr = run_cads[len(run_cads) // 2] * 0.8 if len(run_cads) >= 60 else None

    def _cls(r):
        sp = r.get("speed") or 0
        if sp <= 0.5:
            return "pause"
        cad = r.get("cadence")
        if cad_thr and cad and cad < cad_thr and sp < 2.6:
            return "walk"
        if not cad_thr and sp < 1.9:
            return "walk"
        return "run"

    t0 = rows[0]["timestamp"]
    state_time = {"run": 0.0, "walk": 0.0, "pause": 0.0}
    run_dist = 0.0
    km_walk = {}
    walk_segs = []
    cur = None  # [state, duration_s]
    prev = rows[0]
    for r in rows[1:]:
        dt = (r["timestamp"] - prev["timestamp"]).total_seconds()
        if dt <= 0:
            prev = r
            continue
        if dt > 10:  # gap in records = watch (auto-)paused
            state_time["pause"] += dt
            prev = r
            continue
        st = _cls(prev)
        state_time[st] += dt
        if st == "run":
            run_dist += (prev.get("speed") or 0) * dt
        elif st == "walk":
            km = int((prev.get("distance") or 0) // 1000)
            km_walk[km] = km_walk.get(km, 0) + dt
        if cur and cur[0] == st:
            cur[1] += dt
        else:
            if cur and cur[0] == "walk" and cur[1] >= 10:
                walk_segs.append(cur[1])
            cur = [st, dt]
        prev = r
    if cur and cur[0] == "walk" and cur[1] >= 10:
        walk_segs.append(cur[1])

    runrows = [r for r in rows if _cls(r) == "run" and r.get("speed")]
    fade = None
    if len(runrows) >= 120:
        mid = _moving_time_split(runrows)
        s1 = sum(r["speed"] for r in runrows[:mid]) / mid
        s2 = sum(r["speed"] for r in runrows[mid:]) / (len(runrows) - mid)
        if s1:
            fade = round((s1 - s2) / s1 * 100, 1)

    def _pace(mps):
        if not mps:
            return None
        sec = 1000 / mps
        return f"{int(sec // 60)}:{int(sec % 60):02d}/km"

    run_t = state_time["run"]
    out = {
        "elapsed_min": round((rows[-1]["timestamp"] - t0).total_seconds() / 60, 1),
        "run_min": round(run_t / 60, 1),
        "walk_min": round(state_time["walk"] / 60, 1),
        "pause_min": round(state_time["pause"] / 60, 1),
        "walk_breaks": len(walk_segs),
        "longest_walk_s": round(max(walk_segs, default=0)),
        "walk_by_km": {f"km{k + 1}": round(v) for k, v in sorted(km_walk.items()) if v >= 5},
        "true_run_pace": _pace(run_dist / run_t if run_t else 0),
        "fade_pct": fade,
    }
    if fade is not None:
        out["fade_note"] = (
            "even pacing" if abs(fade) < 3 else
            f"negative split — second half {abs(fade):.0f}% faster" if fade < 0 else
            "faded — second half slower; check pacing/fuel" if fade < 8 else
            "blew up — went out too fast or under-fuelled")
    return out


def get_activity_pacing(activity_id: str) -> dict:
    """Walk/pause detection + pacing fade from the FIT file: true running pace (walks excluded), walk seconds per km, first-vs-second-half fade."""
    def f():
        return _pacing_calc(_fit_records(activity_id))
    return call(lambda g: lambda: f(), ckey=("pacing", activity_id))


def get_activity_stream(activity_id: str, metrics: str = "heart_rate,speed,cadence",
                        max_points: int = 40) -> dict:
    """Downsampled second-by-second sensor streams from an activity's FIT file. metrics: comma list from heart_rate,speed,cadence,power,altitude,distance. Returns ~max_points averaged buckets."""
    def f():
        recs = _fit_records(activity_id)
        if not recs:
            return {"error": "no record data in FIT file"}
        want = [m.strip() for m in metrics.split(",") if m.strip()]
        t0 = recs[0]["timestamp"]
        n = max(1, -(-len(recs) // min(max(max_points, 1), 40)))  # ceil -> <=40 buckets (slim-safe)
        points = []
        for i in range(0, len(recs), n):
            chunk = recs[i:i + n]
            pt = {"t_s": int((chunk[0]["timestamp"] - t0).total_seconds())}
            for m in want:
                vals = [r[m] for r in chunk if r.get(m) is not None]
                if vals:
                    pt[m] = round(sum(vals) / len(vals), 2)
            points.append(pt)
        return {"activity_id": str(activity_id), "raw_records": len(recs),
                "points": points}
    return call(lambda g: lambda: f(), ckey=(activity_id, metrics, max_points))


def get_aerobic_decoupling(activity_id: str, skip_warmup_min: float = 5.0) -> dict:
    """Aerobic decoupling (Pa:Hr drift) for a steady activity: compares speed/HR efficiency of first vs second half. <5% = strong aerobic base. Use on steady runs/rides, not intervals."""
    def f():
        return _decoupling_calc(_fit_records(activity_id), skip_warmup_min)
    return call(lambda g: lambda: f(), ckey=("decoupling", activity_id, skip_warmup_min))


# ---- FoodLog direct tools (exact date query — no fuzzy search) --------------
def _day_title(d: str) -> str:
    """Row title: 'D[N] | date' when D1_DATE env is set, else the plain date."""
    d1 = os.environ.get("D1_DATE", "")
    if not d1:
        return d
    from datetime import date as _d
    y, m, dd = map(int, d.split("-"))
    y1, m1, dd1 = map(int, d1.split("-"))
    n = (_d(y, m, dd) - _d(y1, m1, dd1)).days + 1
    return f"D{n} | {d}"


def _notion_write(method, path, payload):
    try:
        return _notion(method, path, payload, "2022-06-28")
    except Exception:
        return _notion(method, path, payload, "2025-09-03")


_MEAL_HEADER = ["เวลา", "รายการ", "kcal", "p", "c", "f"]
_LIFT_HEADER_V1 = ["ท่า", "นน(kg)", "เซ็ต×ครั้ง", "volume", "e1RM"]
_LIFT_HEADER = _LIFT_HEADER_V1[:3] + ["RIR"] + _LIFT_HEADER_V1[3:]  # +RIR column (reps-in-reserve)
_LIFT_HEADERS = [_LIFT_HEADER, _LIFT_HEADER_V1]  # accept new(6-col) + legacy(5-col) tables


def _replace_table(bid, table_block, header=None):
    """Replace ONLY the LeanLoop-owned table (matched by its header row), NEVER a user's own table.
    Data-safe ordering: for a REPLACE, APPEND the new table FIRST, then delete the old one(s) — so a
    failed append never destroys existing data (old stays intact). A stale old table left by a failed
    delete is harmless because the read-side parsers prefer the NEWEST matching table. For an explicit
    CLEAR (table_block=None) deletion IS the operation, so a failed delete PROPAGATES (caller must not
    report success)."""
    try:
        kids = _notion("GET", f"/blocks/{bid}/children?page_size=100", None, "2022-06-28")
    except Exception:
        if table_block is None:
            raise  # CLEAR: unknown table state must fail closed — never report a false "cleared"
        kids = {"results": []}  # REPLACE stays data-safe (new table is appended first)
    owned = []
    _hdrs = None if header is None else (header if (header and isinstance(header[0], list)) else [header])
    for b in kids.get("results", []):
        if b.get("type") != "table":
            continue
        if header is None:
            owned.append(b["id"]); continue
        try:
            rr = _notion("GET", f"/blocks/{b['id'].replace('-', '')}/children?page_size=1", None, "2022-06-28")
            fr = (rr.get("results") or [{}])[0]
            cells = ["".join(x.get("plain_text", "") for x in c).strip()
                     for c in (fr.get("table_row", {}).get("cells", []))]
            if cells in _hdrs:
                owned.append(b["id"])  # our table
        except Exception:
            if table_block is None:
                raise  # CLEAR: ownership UNKNOWN must fail closed — never a false "cleared"
            continue  # REPLACE: can't verify -> never touch it (safe, new table appended first)
    if table_block is not None:
        # APPEND new first — if this raises, propagate; the old table is still intact.
        _notion_write("PATCH", f"/blocks/{bid}/children", {"children": [table_block]})
        stale = 0
        for tid in owned:  # only NOW remove the old copy; a failure just leaves a stale dup
            try:
                _notion("DELETE", f"/blocks/{tid}", None, "2022-06-28")
            except Exception:
                stale += 1
        return {"stale_tables": stale} if stale else {}
    # CLEAR: a delete failure must NOT look like success
    err = None
    for tid in owned:
        try:
            _notion("DELETE", f"/blocks/{tid}", None, "2022-06-28")
        except Exception as e:
            err = e
    if err:
        raise err
    return {}


def _parse_meals(page_id):
    """Read the meal table already on a FoodLog day page → list of [time, item, kcal, p, c, f]."""
    if not page_id:
        return []
    bid = page_id.replace("-", "")
    try:
        kids = _notion("GET", f"/blocks/{bid}/children?page_size=50", None, "2022-06-28")
    except Exception as e:
        raise RuntimeError(f"meal-page-read-failed: {e}")  # UNKNOWN != empty (coach rewrites the FULL list)
    def _cells(r):
        return ["".join(x.get("plain_text", "") for x in c).strip()
                for c in r.get("table_row", {}).get("cells", [])]
    newest = []
    for b in kids.get("results", []):
        if b.get("type") != "table":
            continue
        tid = b["id"].replace("-", "")
        try:
            rows = _notion("GET", f"/blocks/{tid}/children?page_size=100", None, "2022-06-28")
        except Exception as e:
            raise RuntimeError(f"meal-table-read-failed: {e}")  # can't prove it's NOT the meal table -> fail visible
        rlist = [r for r in rows.get("results", []) if r.get("type") == "table_row"]
        if not rlist or _cells(rlist[0]) != _MEAL_HEADER:
            continue  # NOT the LeanLoop meal table — check the next table (never parse a user table)
        out = []
        for r in rlist[1:]:
            v = _cells(r)
            if len(v) >= 2 and v[1] == "รวม":
                continue  # intentional total row
            try:
                out.append([v[0], v[1], float(v[2]), float(v[3]), float(v[4]), float(v[5])])
            except Exception as e:
                raise RuntimeError(f"malformed meal row {v!r}: {e}")  # never silently drop a real meal
        newest = out  # prefer the newest matching table
    return newest


def _meal_key(m):
    """Identity of a meal row for loss-detection. Time + the head of the name: stable enough that
    editing an item's kcal/macros is NOT seen as a delete, strict enough that a genuinely different
    item is."""
    return (str(m[0]).strip(), str(m[1]).strip()[:24].lower())


def _dropped_meals(existing, incoming):
    """Meals that exist on the page but are absent from the list about to replace it."""
    inc = {_meal_key(m) for m in incoming}
    return [m for m in existing if _meal_key(m) not in inc]


# ---------------------------------------------------------------- meal-write sanity checks (data path)
# Two real misses, both "the playbook said so and it was skipped anyway":
#  D244 - a weighed FoodLib entry existed (609 kcal) and the coach logged a generic guess (480).
#  D245 - baked pumpkin CRISPS logged at fresh-pumpkin density (75 kcal/100g; real ~335).
# So the server now checks every NEWLY added meal itself and says so in the write result.

_DRY_WORDS = ("กรอบ", "อบแห้ง", "ตากแห้ง", "chips", "chip", "crisp", "dried", "jerky",
              "แผ่นอบ", "freeze-dried", "ฟรีซดราย", "กราโนล่า", "granola")


def _grams_in(name):
    import re as _re
    m = _re.search(r"(\d+(?:\.\d+)?)\s*(?:g|กรัม)(?![a-zก-๙])", (name or "").lower())
    return float(m.group(1)) if m else None


def _density_flags(meals):
    """Dry / crisp foods are energy-dense (water is gone): ~3-6 kcal per gram. A 'crisp' logged
    under 2.5 kcal/g was almost certainly priced like the fresh food."""
    out = []
    for m in meals:
        nm = str(m[1]).lower()
        g = _grams_in(nm)
        try:
            kc = float(m[2] or 0)
        except Exception:
            continue
        if g and g >= 5 and kc > 0 and any(w in nm for w in _DRY_WORDS) and kc / g < 2.5:
            out.append({"meal": m[1], "kcal_per_100g": round(kc / g * 100),
                        "why": "อาหารแห้ง/กรอบปกติ 300-600 kcal/100g — ค่านี้ใกล้ของสด ตรวจฉลากหรือประเมินใหม่ "
                               "(อย่าลดค่าเพราะเขาบอกว่า 'แคลน้อย/น้ำมันบาง')"})
    return out


def _foodlib_cached():
    c = _cget(("foodlib_all",))
    if c is not None:
        return c
    allf = _foodlib_all()
    if allf is not None:
        _cput(("foodlib_all",), allf, 600)
    return allf


def _foodlib_hints(meals):
    """For each NEW meal: the closest FoodLib entry, unless the logged macros were clearly derived
    from it (same kcal mix = a scaled portion of that entry). Best-effort; never raises."""
    try:
        allf = _foodlib_cached()
    except Exception:
        return []
    if not allf:
        return []
    import re as _re
    out = []
    for m in meals:
        raw = str(m[1])
        q = _re.sub(r"[~≈]?\d+(?:\.\d+)?\s*(?:g|กรัม|ml|kcal|ชิ้น|ลูก|ถ้วย|จาน|ขวด|ซอง|scoop|สคูป)?", " ", raw.lower())
        q = _re.sub(r"\([^)]*\)", " ", q).strip()
        toks = _fl_tokens(q)
        if not toks:
            continue
        best, bs = None, 0
        for e in allf:
            sc = _fl_score(e["name"], q, toks)
            if sc > bs:
                best, bs = e, sc
        if not best or bs < 20 or not best.get("kcal"):
            continue
        try:
            mk, lk = float(m[2] or 0), float(best["kcal"])
            if mk <= 0:
                continue
            same_mix = all(abs((float(m[i] or 0) / mk) - (float(best.get(k) or 0) / lk)) < 0.004
                           for i, k in ((3, "p"), (4, "c"), (5, "f")))
        except Exception:
            continue
        if same_mix:
            continue  # a scaled portion of the library entry — it WAS used
        out.append({"meal": raw, "logged_kcal": m[2],
                    "foodlib": {k: best.get(k) for k in ("name", "serving", "kcal", "p", "c", "f")}})
    return out[:5]


def _meal_checks(res, new_meals):
    if not new_meals:
        return
    dens = _density_flags(new_meals)
    if dens:
        res["density_check"] = dens
    hints = _foodlib_hints(new_meals)
    if hints:
        res["foodlib_check"] = {"matches": hints,
                                "do": "FoodLib already has a close entry for these. If it is the same food and you "
                                      "logged an estimate instead, resave the meal with the library values scaled "
                                      "to his portion. If it is genuinely different, ignore."}


def _date_stamp(res, d):
    """Stamp every dated WRITE with the server's real today, and shout when they differ.

    A chat left open across midnight is the killer: the model anchors the date when the
    conversation starts and keeps writing to it, so a 10:00 breakfast lands on yesterday. The
    playbook already says to re-anchor before each dated write and it still happened - so the
    check now rides along with the write itself, where it cannot be forgotten."""
    today = day("")
    res["server_today"] = _day_title(today)
    if d != today:
        res["date_check"] = (
            f"!! WROTE TO {_day_title(d)} BUT SERVER TODAY IS {_day_title(today)}. "
            "That is correct ONLY if the user explicitly meant a past/other day. If this chat has "
            "been open a while (e.g. across midnight) you are probably writing to a stale date - "
            "say so and move the entry before telling him it is saved.")
    return res


def _render_directive(meals):
    """Shipped back on every meal write. "Render the full day table" has been in the playbook for a
    long time and STILL degrades into a one-line `รวมล่าสุด: X kcal ...` after a quick edit — a rule
    read far earlier in the conversation loses to the urge to be brief. Putting the instruction in
    the tool RESULT puts it in front of the model at the moment it is about to answer, which is the
    one place it reliably survives."""
    n = len(meals)
    return (f"RENDER THE FULL DAY TABLE NOW: {n} meal row(s) + bold รวม + Target. "
            "A one-line summary (รวมล่าสุด / อัปเดตแล้ว รวม X kcal / p.. c.. f..) is a BUG — "
            "including on a one-item edit, and including when you rendered the table moments ago. "
            "Use each meal's FULL name — do not shorten or truncate it.")


_REC_KEYS = ("sleep_score", "sleep_hrs", "hrv", "rhr", "body_battery_change", "readiness")


def foodlog_get(date: str = "") -> dict:
    """Read the Notion FoodLog row for a date (exact date match). Returns page_id and all fields. date=YYYY-MM-DD, default today."""
    d = day(date)
    try:
        row = _find_row(d)
    except Exception as e:
        return {"error": str(e)}
    if not row:
        return {"date": d, "status": "no-row", "day": _day_title(d)}
    p = row.get("properties", {})

    def num(k):
        return (p.get(k) or {}).get("number")

    def txt(k):
        rt = (p.get(k) or {}).get("rich_text") or []
        return "".join(t.get("plain_text", "") for t in rt) or None

    base = {"date": d, "day": _day_title(d), "page_id": row["id"],
            "kcal": num("kcal"), "p": num("p"), "c": num("c"), "f": num("f"),
            "exercise_type": txt("exercise_type"), "exercise_burn": num("exercise_burn"),
            "tdee_est": num("tdee_est"), "deficit_actual": _deficit_val(p),
            "recovery": ({k: num(k) for k in _REC_KEYS if num(k) is not None} or None)}
    if txt("bed_time") and txt("wake_time"):
        base["sleep_window"] = f"{txt('bed_time')}-{txt('wake_time')}"  # night ending the morning of D
    try:  # a failed meal read must NEVER look like "no meals" (would delete real meals on rewrite)
        base["meals"] = _parse_meals(row["id"])
    except Exception as e:
        base["meals"] = None
        base["error"] = f"meal-table-read-failed: {e}"
    return base


def foodlog_get_range(start_date: str, end_date: str = "") -> list | dict:
    """Read FoodLog rows for a date range (inclusive, YYYY-MM-DD) in ONE call — compact rows sorted by date. Use this for weekly summaries instead of calling foodlog_get per day."""
    s, e = day(start_date), day(end_date)
    _today = _today_local().isoformat()
    _ck = ("foodlog", s, e)
    _cached = _cget(_ck)
    if _cached is not None:
        _bump("foodlog_read", _cached)[2] += 1
        return _cached
    flt = {"filter": {"and": [
        {"property": "date", "date": {"on_or_after": s}},
        {"property": "date", "date": {"on_or_before": e}},
    ]}, "page_size": 100}
    try:
        rows = _notion_query_all(FOODLOG_DS, flt.get("filter"))
    except Exception as ex:
        return {"error": str(ex)}
    out = []
    for row in rows:
        p = row.get("properties", {})

        def num(k):
            return (p.get(k) or {}).get("number")

        def txt(k):
            rt = (p.get(k) or {}).get("rich_text") or []
            return "".join(t.get("plain_text", "") for t in rt) or None

        title = (p.get("day") or {}).get("title") or []
        out.append({"page_id": row["id"],
                    "date": ((p.get("date") or {}).get("date") or {}).get("start"),
                    "day": "".join(t.get("plain_text", "") for t in title) or None,
                    "kcal": num("kcal"), "p": num("p"), "c": num("c"), "f": num("f"),
                    "exercise_type": txt("exercise_type"), "exercise_burn": num("exercise_burn"),
                    "tdee_est": num("tdee_est"), "deficit_actual": _deficit_val(p),
                    "sync": (((p.get("sync") or {}).get("select")) or {}).get("name"),
                    "recovery": ({k: num(k) for k in _REC_KEYS if num(k) is not None} or None)})
        if txt("bed_time") and txt("wake_time"):
            out[-1]["sleep_window"] = f"{txt('bed_time')}-{txt('wake_time')}"
    out.sort(key=lambda x: x["date"] or "")
    _cput(_ck, out, 21600 if e < _today else 30)
    _bump("foodlog_read", out)
    return out


@mcp.tool()
def foodlog_upsert(date: str = "", kcal: float | None = None, p: float | None = None,
                   c: float | None = None, f: float | None = None,
                   exercise_type: str | None = None,
                   exercise_burn: float | None = None,
                   tdee_est: float | None = None,
                   meals: list | str | None = None,
                   meal_note: str | None = None,
                   allow_remove: bool = False) -> dict:
    """Create or update the Notion FoodLog row for a date (one row per day, exact match — never creates duplicates). Only provided fields are written; omitted fields stay unchanged.
    meals: the FULL day's meals so far — either a native array or a JSON string, each element ["HH:MM","dish",kcal,p,c,f] (both accepted). The server rebuilds a clean meal table on the day page and recomputes kcal/p/c/f from it, so send the whole running list on every add/edit/remove. On a meal write the response echoes `meals` (the FULL saved day, sorted) + `totals` — ALWAYS render that whole table, never only the item just added.
    SAFE BY DEFAULT: a meals write that would REMOVE any meal already saved is REJECTED with
    `error: "would-drop-meals"` plus `current_meals` (the real saved day) — merge those with your new
    items and resend. This is what stops a second chat, holding a stale copy of the day, from wiping
    meals the first chat logged. Deliberately deleting a meal or clearing the day? Resend with
    allow_remove=true.
    allow_remove: set true ONLY when the user actually asked to remove/clear something.
    date=YYYY-MM-DD, default today."""
    d = day(date)
    parsed_meals = None
    if meals is not None:
        try:
            import json as _j
            data = _j.loads(meals) if isinstance(meals, str) else meals
            parsed_meals = [[str(m[0]), str(m[1]), float(m[2]), float(m[3]),
                             float(m[4]), float(m[5])] for m in data]

            # keep the day's table in clock order: standard calendar day,
            # 00:00 -> 23:59 (01:00 = early morning, sorts first; 23:00 last).
            # Unparseable times sort last.
            def _mealkey(m):
                t = str(m[0])
                try:
                    return int(t[:2]) * 60 + int(t[3:5])
                except Exception:
                    return 99999
            parsed_meals.sort(key=_mealkey)
            # totals computed from the meal table = single source of truth
            kcal = round(sum(m[2] for m in parsed_meals))
            p = round(sum(m[3] for m in parsed_meals), 1)
            c = round(sum(m[4] for m in parsed_meals), 1)
            f = round(sum(m[5] for m in parsed_meals), 1)
        except Exception:
            parsed_meals = None
    props = {}
    for k, v in (("kcal", kcal), ("p", p), ("c", c), ("f", f),
                 ("exercise_burn", exercise_burn), ("tdee_est", tdee_est)):
        if v is not None:
            props[k] = {"number": v}
    if exercise_type is not None:
        props["exercise_type"] = {"rich_text": [{"text": {"content": exercise_type[:200]}}]}
    if not props and not meal_note and meals is None:
        return {"error": "no fields provided"}
    for _k in [k for k in list(_call_cache) if isinstance(k, tuple) and k and k[0] == "foodlog"]:
        _call_cache.pop(_k, None)

    note_err = [None]

    def _cell(v):
        return [{"type": "text", "text": {"content": str(v)[:200]}}]

    def _row(vals, bold=False):
        cells = [_cell(v) for v in vals]
        if bold:
            for c_ in cells:
                c_[0]["annotations"] = {"bold": True}
        return {"type": "table_row", "table_row": {"cells": cells}}

    def _note(pid, wrote):
        if not pid:
            return wrote
        bid = pid.replace("-", "")
        if meals and parsed_meals is None:
            note_err[0] = "meals parse failed (expect JSON [[time,item,kcal,p,c,f],...])"
        if parsed_meals is not None:
            try:
                if parsed_meals:
                    rows = [[m[0], m[1], round(m[2]), round(m[3], 1), round(m[4], 1), round(m[5], 1)]
                            for m in parsed_meals]
                    tot = [round(sum(r[i] for r in rows), 1) for i in (2, 3, 4, 5)]
                    tot = [int(x) if x == int(x) else x for x in tot]
                    trows = [_row(["เวลา", "รายการ", "kcal", "p", "c", "f"], bold=True)]
                    trows += [_row([m[0], m[1], int(m[2]) if m[2] == int(m[2]) else m[2],
                                    int(m[3]) if m[3] == int(m[3]) else m[3],
                                    int(m[4]) if m[4] == int(m[4]) else m[4],
                                    int(m[5]) if m[5] == int(m[5]) else m[5]]) for m in rows]
                    trows.append(_row(["", "รวม", tot[0], tot[1], tot[2], tot[3]], bold=True))
                    _replace_table(bid, {"object": "block", "type": "table",
                                         "table": {"table_width": 6, "has_column_header": True,
                                                   "has_row_header": False, "children": trows}}, header=_MEAL_HEADER)
                else:  # empty list = all meals removed -> remove the meal table only
                    _replace_table(bid, None, header=_MEAL_HEADER)
                wrote.append("meals")
            except Exception as e:
                note_err[0] = str(e)
        elif meal_note:
            try:
                _notion_write("PATCH", f"/blocks/{bid}/children",
                              {"children": [{"object": "block", "type": "bulleted_list_item",
                                             "bulleted_list_item": {"rich_text": [
                                                 {"text": {"content": meal_note[:300]}}]}}]})
                wrote.append("meal_note")
            except Exception as e:
                note_err[0] = str(e)
        return wrote
    if any(k in props for k in ("kcal", "p", "c", "f")) and "tdee_est" not in props:
        props["sync"] = {"select": {"name": "pending"}}

    try:
        row = _find_row(d)
        if row:
            _edited = []
            _newm = []
            if parsed_meals is not None and not allow_remove:
                # A meals write REPLACES the whole table. Two chats open on the same day means one of
                # them can hold a stale copy; writing it blind silently deletes whatever the other
                # chat logged. Verify first, and hand the caller the real day so it can self-heal.
                try:
                    _cur = _parse_meals(row["id"])
                except Exception as _e:
                    return {"date": d, "error": f"cannot-verify-existing-meals: {_e}",
                            "hint": "Could not read the saved meal table, so this write cannot be "
                                    "proven safe (UNKNOWN is not empty). Retry; if it keeps failing, "
                                    "read the day with foodlog_read and resend the merged list."}
                _gone = _dropped_meals(_cur, parsed_meals)
                _was = {_meal_key(m): list(m[2:6]) for m in _cur}
                _edited = [m for m in parsed_meals if _meal_key(m) in _was and
                           any(abs(float(a or 0) - float(b or 0)) > 0.5 for a, b in zip(_was[_meal_key(m)], m[2:6]))]
                _newm = [m for m in parsed_meals if _meal_key(m) not in _was]
                if _gone:
                    return {"date": d, "error": "would-drop-meals",
                            "dropped": _gone, "current_meals": _cur,
                            "hint": "This list is missing meals that are already saved (another chat "
                                    "may have logged them). MERGE `current_meals` with your new items "
                                    "and resend the full day. If the user really asked to remove them, "
                                    "resend the same list with allow_remove=true."}
            if props:
                _notion_write("PATCH", "/pages/" + row["id"], {"properties": props})
            res = {"date": d, "status": "updated", "page_id": row["id"],
                   "wrote": _note(row["id"], list(props))}
            if note_err[0]:
                if meals is not None:  # meal-TABLE write/clear failed — must be unmistakable, never a silent success
                    res["status"] = "partial-failure"
                    res["error"] = f"meal-table-write-failed: {note_err[0]}"
                else:
                    res["meal_note_error"] = note_err[0]
            if parsed_meals is not None and "meals" in res["wrote"]:
                res["meals"] = parsed_meals   # FULL saved day — coach renders the WHOLE table, never just the new item
                res["totals"] = {"kcal": kcal, "p": p, "c": c, "f": f}
                res["render_required"] = _render_directive(parsed_meals)
                _date_stamp(res, d)
                _meal_checks(res, _newm)
                if _edited or allow_remove:
                    res["if_correction"] = ("You changed/removed an already-saved meal. If that is because "
                                            "Bank caught YOUR mistake (not new info from him), call "
                                            "log_coach_miss now — silently.")
            return res
        title = _day_title(d)
        full_props = {"day": {"title": [{"text": {"content": title}}]},
                      "date": {"date": {"start": d}}, **props}
        try:
            r = _notion("POST", "/pages",
                        {"parent": {"database_id": FOODLOG_DS},
                         "properties": full_props}, "2022-06-28")
        except Exception:
            r = _notion("POST", "/pages",
                        {"parent": {"type": "data_source_id",
                                    "data_source_id": FOODLOG_DS},
                         "properties": full_props}, "2025-09-03")
        res = {"date": d, "status": "created", "page_id": r.get("id"), "day": title,
               "wrote": _note(r.get("id"), list(props))}
        if note_err[0]:
            if meals is not None:  # meal-TABLE write/clear failed — must be unmistakable, never a silent success
                res["status"] = "partial-failure"
                res["error"] = f"meal-table-write-failed: {note_err[0]}"
            else:
                res["meal_note_error"] = note_err[0]
        if parsed_meals is not None and "meals" in res["wrote"]:
            res["meals"] = parsed_meals   # FULL saved day — coach renders the WHOLE table, never just the new item
            res["totals"] = {"kcal": kcal, "p": p, "c": c, "f": f}
            res["render_required"] = _render_directive(parsed_meals)
            _date_stamp(res, d)
            _meal_checks(res, parsed_meals)
        return res
    except Exception as e:
        return {"error": str(e)}


def _parse_lift_table(page_id):
    """Read the lift table already on a TrainingLog page -> [[exercise, load, sets, reps], ...]."""
    if not page_id:
        return []
    bid = page_id.replace("-", "")
    try:
        kids = _notion("GET", f"/blocks/{bid}/children?page_size=50", None, "2022-06-28")
    except Exception as e:
        raise RuntimeError(f"lift-page-read-failed: {e}")  # UNKNOWN != empty (blocks blind overwrite)
    def _cells(r):
        return ["".join(x.get("plain_text", "") for x in c).strip()
                for c in r.get("table_row", {}).get("cells", [])]

    def _n(x):
        try:
            return float(x)
        except Exception:
            return None  # lazy value ("-"/blank) is VALID, not malformed
    newest = []
    for b in kids.get("results", []):
        if b.get("type") != "table":
            continue
        tid = b["id"].replace("-", "")
        try:
            rows = _notion("GET", f"/blocks/{tid}/children?page_size=100", None, "2022-06-28")
        except Exception as e:
            raise RuntimeError(f"lift-table-read-failed: {e}")  # can't prove it's NOT the lift table
        rlist = [r for r in rows.get("results", []) if r.get("type") == "table_row"]
        if not rlist or _cells(rlist[0]) not in _LIFT_HEADERS:
            continue  # NOT the LeanLoop lift table
        out = []
        for r in rlist[1:]:
            v = _cells(r)
            if len(v) >= 2 and v[1] == "รวม volume":
                continue  # intentional total row
            if len(v) < 4:
                raise RuntimeError(f"malformed lift row {v!r}")  # structurally broken -> never drop a lift
            sr = v[2].split("×") if "×" in v[2] else [v[2], ""]
            out.append([v[0], _n(v[1]), _n(sr[0]), _n(sr[1] if len(sr) > 1 else ""), (_n(v[3]) if _cells(rlist[0])[3:4] == ["RIR"] and len(v) > 3 else None)])
        newest = out  # prefer the newest matching lift table (append-first write may leave a stale dup)
    return newest


def _lift_db_replace(session_pid, d, session, parsed):
    """Sync the flat Lifts DB for ONE session (1 row per lift) so per-exercise history is a single fast
    query. NO-OP (returns None) when NOTION_LIFTS_DS is unset -> feature degrades to page-table only.
    Safety doctrine (mirror _replace_table): INSERT new rows FIRST, then archive the old ones — so a
    mid-failure leaves the old rows intact (a visible, self-healing duplicate) rather than a data gap.
    The on-page lift table written by the caller remains the durable backup; this DB is the read cache.
    Raises on insert failure so the caller reports it fail-visible. Returns count of rows written."""
    if not LIFTS_DS:
        return None
    spid = str(session_pid or "")
    if not spid:
        raise RuntimeError("lift-db: missing session page id")
    # find existing rows for this session (the replace key)
    flt = {"filter": {"property": "session_pid", "rich_text": {"equals": spid}}, "page_size": 100}
    try:
        r = _notion("POST", f"/databases/{LIFTS_DS}/query", flt, "2022-06-28")
    except Exception:
        r = _notion("POST", f"/data_sources/{LIFTS_DS}/query", flt, "2025-09-03")
    old = [row["id"] for row in r.get("results", [])]
    # insert new rows FIRST
    made = 0
    for l in parsed:
        ex, load, sets, reps, rir = (list(l) + [None] * 5)[:5]
        pr = {"lift": {"title": [{"text": {"content": str(ex)[:200]}}]},
              "date": {"date": {"start": d}},
              "session": {"rich_text": [{"text": {"content": str(session)[:200]}}]},
              "session_pid": {"rich_text": [{"text": {"content": spid}}]}}
        if load is not None:
            pr["load"] = {"number": load}
        if sets is not None:
            pr["sets"] = {"number": sets}
        if reps is not None:
            pr["reps"] = {"number": reps}
        if rir is not None:
            pr["rir"] = {"number": rir}
        if load is not None and sets and reps:
            pr["volume"] = {"number": round(load * sets * reps)}
            pr["e1rm"] = {"number": round(load * (1 + reps / 30.0), 1)}
        def _mk(p):
            try:
                _notion("POST", "/pages", {"parent": {"database_id": LIFTS_DS}, "properties": p}, "2022-06-28")
            except Exception:
                _notion("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": LIFTS_DS}, "properties": p}, "2025-09-03")
        _mk(pr)
        made += 1
    # archive old rows AFTER new inserted (best-effort; a leftover = visible dup, self-heals next sync)
    for pid in old:
        try:
            _notion("PATCH", f"/pages/{pid}", {"archived": True}, "2022-06-28")
        except Exception:
            pass
    return made


def _foodlog_label(d, name):
    """Put the session label (Push / Pull / Legs A / Legs B) on that day's FoodLog row RIGHT NOW.
    Weights never come from Garmin — the chat has the session name the moment it's logged, so
    there is nothing to wait for: writing it here is the primary path, and the nightly close is
    only a backstop for a failed write. ADDITIVE + idempotent (keeps any cardio label, never
    double-adds), so the two paths can't fight. Best-effort: a FoodLog hiccup must NEVER fail the
    weight log. No FoodLog row for that date yet -> skip; the closer creates and labels it."""
    if not (FOODLOG_DS and name):
        return None
    try:
        r = foodlog_get(d)
        pid = r.get("page_id")
        if not pid:
            return None
        cur = r.get("exercise_type") or ""
        label = _compose_label(cur, [name], [])  # the weight session leads the label
        if label is None:
            return "unchanged"
        _notion("PATCH", f"/pages/{pid}",
                {"properties": {"exercise_type": {"rich_text": [{"text": {"content": label[:200]}}]}}},
                "2022-06-28")
        return "labelled"
    except Exception:
        return None


@mcp.tool()
def weightlog_upsert(date: str = "", session: str = "", lifts: list | str | None = None, page_id: str = "") -> dict:
    """Log a weight-training session as a clean lift table on its TrainingLog day page.
    Creates/updates ONE TrainingLog row (type=weights) for the date + session name, then rebuilds
    the lift table from `lifts` = array of ["exercise", load_kg, sets, reps, RIR?] (RIR = reps-in-reserve, optional; JSON string
    accepted). The server computes volume (load*sets*reps) and estimated 1RM per lift plus total
    volume, so send the WHOLE session's lifts on every add/edit. date=YYYY-MM-DD, default today."""
    d = day(date)
    sess = (session or "Weights").strip()
    def _lift(l):
        l = list(l) + [None] * (5 - len(l))
        def _n(x):
            return None if x in (None, "") else float(x)
        return [str(l[0]), _n(l[1]), _n(l[2]), _n(l[3]), _n(l[4])]  # +RIR (5th), all optional = lazy mode
    lifts_given = lifts is not None
    try:
        import json as _j
        data = _j.loads(lifts) if isinstance(lifts, str) else (lifts or [])
        parsed = [_lift(l) for l in data]
    except Exception:
        return {"error": "lifts must be [[exercise, load_kg?, sets?, reps?, rir?], ...] (numbers optional = lazy)"}
    if not parsed and not session:
        return {"error": "give a session name and/or lifts"}
    if not TRAINING_DS:
        return {"error": "NOTION_TRAININGLOG_DS not set"}

    row_id = page_id or None  # explicit page_id (from traininglog_read) = precise edit, no guessing
    if not row_id:
        flt = {"filter": {"and": [{"property": "date", "date": {"equals": d}},
                                 {"property": "type", "select": {"equals": "weights"}}]}, "page_size": 50}
        try:
            try:
                r = _notion("POST", f"/databases/{TRAINING_DS}/query", flt, "2022-06-28")
            except Exception:
                r = _notion("POST", f"/data_sources/{TRAINING_DS}/query", flt, "2025-09-03")
            watch_row = None
            for row in r.get("results", []):
                ti = "".join(x.get("plain_text", "") for x in ((row.get("properties", {}).get("session") or {}).get("title") or []))
                if ti.strip().lower() == sess.lower():  # EXACT match — never clobber a different session
                    row_id = row["id"]
                    break
                if ti.strip().lower() in ("strength", "strength training") and watch_row is None:
                    watch_row = row["id"]
        except Exception as e:
            return {"error": f"query failed: {e}"}
        if not row_id and watch_row:
            # the nightly cron's row for a watch Strength activity = this same session: name it,
            # don't open a 2nd row for one workout (cron rows carry no lift table, so nothing is lost)
            try:
                _notion("PATCH", f"/pages/{watch_row}",
                        {"properties": {"session": {"title": [{"text": {"content": sess[:200]}}]}}}, "2022-06-28")
                row_id = watch_row
            except Exception:
                pass

    total_vol = round(sum(l[1] * l[2] * l[3] for l in parsed if l[1] is not None and l[2] and l[3]))
    props = {"session": {"title": [{"text": {"content": sess[:200]}}]},
             "date": {"date": {"start": d}}, "type": {"select": {"name": "weights"}}, "category": {"select": {"name": "weight"}}}
    if not row_id:
        def _mk(p):
            try:
                return _notion("POST", "/pages", {"parent": {"database_id": TRAINING_DS}, "properties": p}, "2022-06-28")
            except Exception:
                return _notion("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": TRAINING_DS}, "properties": p}, "2025-09-03")
        try:
            try:
                cr = _mk(props)
            except Exception:  # schema may lack the optional 'category' tag -> retry without it
                cr = _mk({k: v for k, v in props.items() if k != "category"})
            row_id = cr.get("id")
        except Exception as e:
            return {"error": f"create failed: {e}"}

    _lbl = _foodlog_label(d, sess)  # show it on the food row now, not after tonight's close

    def _cell(v, bold=False):
        c = [{"type": "text", "text": {"content": str(v)[:200]}}]
        if bold:
            c[0]["annotations"] = {"bold": True}
        return c
    def _rowb(vals, bold=False):
        return {"type": "table_row", "table_row": {"cells": [_cell(v, bold) for v in vals]}}
    bid = (row_id or "").replace("-", "")
    if not lifts_given:  # lifts=None -> leave the existing lift table untouched
        return {"date": d, "session": sess, "page_id": row_id, "status": "session-row (lifts unchanged)"}
    if not parsed:  # lifts=[] -> explicitly clear the lift table (mirror meals=[])
        try:
            _replace_table(bid, None, header=_LIFT_HEADERS)
        except Exception as e:
            return {"date": d, "session": sess, "page_id": row_id,
                    "status": "clear-failed", "error": str(e)[:120]}
        try:  # Phase2: clear the flat Lifts DB rows for this session too
            _lift_db_replace(row_id, d, sess, [])
        except Exception:
            pass  # page table already cleared (authoritative); stale DB rows self-heal on next sync
        return {"date": d, "session": sess, "page_id": row_id, "status": "lifts-cleared"}
    try:
        trows = [_rowb(_LIFT_HEADER, bold=True)]
        for ex, load, sets, reps, rir in parsed:
            rc = "-" if rir is None else (int(rir) if float(rir) == int(rir) else rir)
            if load is not None and sets and reps:
                e1 = round(load * (1 + reps / 30.0), 1)
                e1 = int(e1) if e1 == int(e1) else e1
                ld = int(load) if load == int(load) else load
                trows.append(_rowb([ex, ld, f"{int(sets)}×{int(reps)}", rc, round(load * sets * reps), e1]))
            else:  # lazy row — logged without numbers
                trows.append(_rowb([ex, "-", "-", rc, "-", "-"]))
        trows.append(_rowb(["", "รวม volume", "", "", total_vol, ""], bold=True))
        _replace_table(bid, {"object": "block", "type": "table",
                             "table": {"table_width": 6, "has_column_header": True,
                                       "has_row_header": False, "children": trows}}, header=_LIFT_HEADERS)
    except Exception as e:
        return {"date": d, "session": sess, "page_id": row_id, "status": "row-ok-table-failed",
                "total_volume": total_vol, "error": str(e)}
    out = {"date": d, "session": sess, "page_id": row_id, "status": "saved",
           "lifts": len(parsed), "total_volume": total_vol}
    _date_stamp(out, d)
    if _lbl == "labelled":
        out["foodlog_label"] = sess
    try:  # Phase2: sync flat Lifts DB (read cache). Page table above is the durable copy -> a DB
        ldb = _lift_db_replace(row_id, d, sess, parsed)  # failure here never loses data.
        if ldb is not None:
            out["lift_db_rows"] = ldb
    except Exception as e:
        out["lift_db"] = f"db-sync-failed: {str(e)[:80]}"  # fail-visible; page table remains authoritative
    return out



@mcp.tool()
def lift_history(exercise: str = "", weeks: int = 6, limit: int = 40) -> list | dict:
    """Fast per-exercise strength history from the flat Lifts DB (1 row per lift) — the accurate, cheap
    way to answer "what did I lift last time" for a prescription, instead of opening many day pages.
    `exercise` = name, case-insensitive substring (empty = every lift in the window). `weeks` = look-back
    (default 6). Returns rows oldest->newest: [{date, lift, session, load, sets, reps, rir, e1rm, volume}].
    Use this FIRST for per-exercise last-load; if it errors or returns [], fall back to traininglog_read."""
    if not LIFTS_DS:
        return {"error": "NOTION_LIFTS_DS not set — flat Lifts DB unavailable; use traininglog_read (page tables) instead"}
    from datetime import date as _date, timedelta as _tdd
    try:
        since = (_date.fromisoformat(day("")) - _tdd(days=max(1, int(weeks)) * 7)).isoformat()
    except Exception:
        since = (_date.today() - _tdd(days=42)).isoformat()
    conds = [{"property": "date", "date": {"on_or_after": since}}]
    if exercise:
        conds.append({"property": "lift", "title": {"contains": exercise}})
    flt = {"filter": {"and": conds}, "sorts": [{"property": "date", "direction": "ascending"}],
           "page_size": max(1, min(int(limit) if str(limit).isdigit() else 40, 100))}
    try:
        try:
            r = _notion("POST", f"/databases/{LIFTS_DS}/query", flt, "2022-06-28")
        except Exception:
            r = _notion("POST", f"/data_sources/{LIFTS_DS}/query", flt, "2025-09-03")
    except Exception as e:
        return {"error": f"lift-query-failed: {e}"}  # UNKNOWN != empty -> never imply "no history"
    out = []
    for row in r.get("results", []):
        p = row.get("properties", {})
        def num(k):
            return (p.get(k) or {}).get("number")
        def txt(k):
            rt = (p.get(k) or {}).get("rich_text") or []
            return "".join(t.get("plain_text", "") for t in rt) or None
        ttl = (p.get("lift") or {}).get("title") or []
        out.append({"date": ((p.get("date") or {}).get("date") or {}).get("start"),
                    "lift": "".join(t.get("plain_text", "") for t in ttl) or None,
                    "session": txt("session"), "load": num("load"), "sets": num("sets"),
                    "reps": num("reps"), "rir": num("rir"), "e1rm": num("e1rm"), "volume": num("volume")})
    return out


@mcp.tool()
def lift_backfill(start: str = "", end: str = "") -> dict:
    """One-time / maintenance: fill the flat Lifts DB from the lift tables already on weight TrainingLog
    pages. Reads every weights session in range (default: all history) and (re)writes its Lifts DB rows.
    Idempotent — archives a session's existing DB rows before reinserting, so re-running is safe. Run
    once right after you enable NOTION_LIFTS_DS. Returns {sessions, lifts, errors}."""
    if not LIFTS_DS:
        return {"error": "NOTION_LIFTS_DS not set"}
    if not TRAINING_DS:
        return {"error": "NOTION_TRAININGLOG_DS not set"}
    conds = [{"property": "type", "select": {"equals": "weights"}}]
    if start:
        conds.append({"property": "date", "date": {"on_or_after": day(start)}})
    if end:
        conds.append({"property": "date", "date": {"on_or_before": day(end)}})
    try:
        rows = _notion_query_all(TRAINING_DS, {"and": conds} if len(conds) > 1 else conds[0])
    except Exception as e:
        return {"error": f"traininglog-query-failed: {e}"}
    sessions = lifts = 0
    errors = []
    for row in rows:
        p = row.get("properties", {})
        d = ((p.get("date") or {}).get("date") or {}).get("start")
        ttl = (p.get("session") or {}).get("title") or []
        sess = "".join(t.get("plain_text", "") for t in ttl) or "Weights"
        try:
            parsed = _parse_lift_table(row["id"])
        except Exception as e:
            errors.append(f"{d}/{sess}: parse {str(e)[:50]}")
            continue  # UNKNOWN page read != empty -> skip, don't wipe/replace with nothing
        if not parsed:
            continue
        try:
            n = _lift_db_replace(row["id"], d, sess, parsed)
            sessions += 1
            lifts += (n or 0)
        except Exception as e:
            errors.append(f"{d}/{sess}: sync {str(e)[:50]}")
    return {"sessions": sessions, "lifts": lifts, "errors": errors[:20]}


@mcp.tool()
def traininglog_read(date: str = "", end_date: str = "", type: str = "") -> list | dict:
    """Read TrainingLog rows (what was actually DONE) — the read side missing until now. One date (default today)
    or a range (end_date, inclusive). Optional `type` filter (run/tempo/threshold/interval/recovery-run/weights/
    muay-thai/...). Each row returns session/type/category/distance_km/duration/pace/avg_hr/max_hr/zone4_5_pct/training_effect/
    kcal_burn/coach_notes/body_signals, and for WEIGHT sessions the lift table on its page (`lifts`: [exercise,load,
    sets,reps]) + `page_id`. Read this BEFORE editing a weight session (so no lift is lost — resend the full list or
    pass page_id), and for strength progression, weekly volume-per-muscle, plan adherence, and any full training review."""
    d = day(date)
    e = day(end_date) if end_date else d
    if not TRAINING_DS:
        return {"error": "NOTION_TRAININGLOG_DS not set"}
    flt = {"filter": {"and": [{"property": "date", "date": {"on_or_after": d}},
                             {"property": "date", "date": {"on_or_before": e}}]}, "page_size": 100}
    if type:
        flt["filter"]["and"].append({"property": "type", "select": {"equals": type}})
    try:
        rows = _notion_query_all(TRAINING_DS, flt.get("filter"))
    except Exception as ex:
        return {"error": str(ex)}
    out = []
    for row in rows:
        p = row.get("properties", {})

        def num(k):
            return (p.get(k) or {}).get("number")

        def txt(k):
            rt = (p.get(k) or {}).get("rich_text") or []
            return "".join(t.get("plain_text", "") for t in rt) or None

        def sel(k):
            return (((p.get(k) or {}).get("select")) or {}).get("name")

        ttl = (p.get("session") or {}).get("title") or []
        rec = {"page_id": row["id"],
               "date": ((p.get("date") or {}).get("date") or {}).get("start"),
               "session": "".join(t.get("plain_text", "") for t in ttl) or None,
               "type": sel("type"), "category": sel("category"), "distance_km": num("distance_km"), "duration": txt("duration"),
               "pace": txt("pace"), "avg_hr": num("avg_hr"), "max_hr": num("max_hr"),
               "zone4_5_pct": num("zone4_5_pct"), "training_effect_aerobic": num("training_effect_aerobic"),
               "kcal_burn_adjusted": num("kcal_burn_adjusted"),
               "coach_notes": txt("coach_notes"), "body_signals": txt("body_signals")}
        if sel("type") == "weights":
            try:
                rec["lifts"] = _parse_lift_table(row["id"])
            except Exception as e:  # lift read UNKNOWN -> visible error, never a false "lifts=[]"
                return {"error": f"lift-table-read-failed: {e}"}
        out.append(rec)
    out.sort(key=lambda x: (x["date"] or "", x["session"] or ""))
    return out


_WELLNESS = {"hrv": get_hrv, "stress": get_stress, "body_battery": get_body_battery,
             "heart_rate": get_heart_rate, "spo2": get_spo2, "respiration": get_respiration,
             "intensity_minutes": get_intensity_minutes, "hydration": get_hydration,
             "blood_pressure": get_blood_pressure, "body_composition": get_body_composition,
             "training_readiness": get_training_readiness, "training_status": get_training_status}

_FITNESS = {"vo2max": get_vo2max, "fitness_age": get_fitness_age,
            "endurance_score": get_endurance_score, "hill_score": get_hill_score}
_FITNESS_NODATE = {"race_predictions": get_race_predictions,
                   "lactate_threshold": get_lactate_threshold,
                   "personal_records": get_personal_records}


@mcp.tool()
def get_wellness(metric: str, date: str = "", full: bool = False) -> dict | list:
    """One daily health metric. metric = sleep (last night: score/stages/HRV/RHR/body battery; full=true adds the expanded series (very large arrays may still be compacted)) | hrv | stress | body_battery | heart_rate | spo2 | respiration | intensity_minutes | hydration | blood_pressure | body_composition | training_readiness | training_status. date=YYYY-MM-DD, default today."""
    m = metric.strip().lower()
    if m == "sleep":
        return get_sleep(date, full)
    fn = _WELLNESS.get(m)
    if not fn:
        return {"error": f"unknown metric '{metric}'", "valid": ["sleep"] + sorted(_WELLNESS)}
    return fn(date)


@mcp.tool()
def get_fitness(metric: str, date: str = "") -> dict | list:
    """One long-term fitness metric. metric = vo2max | race_predictions (5K..marathon) | fitness_age | endurance_score | hill_score | lactate_threshold | personal_records. date optional (YYYY-MM-DD) where applicable."""
    m = metric.strip().lower()
    if m in _FITNESS_NODATE:
        return _FITNESS_NODATE[m]()
    fn = _FITNESS.get(m)
    if not fn:
        return {"error": f"unknown metric '{metric}'",
                "valid": sorted(list(_FITNESS) + list(_FITNESS_NODATE))}
    return fn(date)


@mcp.tool()
def get_activities(start_date: str = "", end_date: str = "", limit: int = 10,
                   activity_type: str = "") -> list | dict:
    """Activities (runs, rides, workouts...). No args = latest `limit` with key fields. With start_date (+ optional end_date, activity_type) = every activity in that date range."""
    if start_date:
        return get_activities_range(start_date, end_date, activity_type)
    return _activities_recent(limit)


@mcp.tool()
def get_activity(activity_id: str, view: str = "summary",
                 metrics: str = "heart_rate,speed,cadence", max_points: int = 60,
                 skip_warmup_min: float = 5.0) -> dict | list:
    """One activity, one view. view = summary (cadence/power/dynamics/weather) | splits (per-km pace/HR) | hr_zones (time per HR zone) | stream (downsampled FIT sensor series; metrics/max_points apply) | decoupling (Pa:Hr aerobic drift, steady sessions only; skip_warmup_min applies) | pacing (walk/pause detection from FIT: true running pace excluding walks, walk seconds per km, first-vs-second-half fade — use when overall pace may be misleading) | sets (Strength activities: every ACTIVE set in order — set_no, reps, weight_kg (null = none typed), duration, and the watch's exercise GUESS — never write the guess). Get activity_id from get_activities."""
    v = view.strip().lower()
    if v == "summary":
        return get_activity_details(activity_id)
    if v == "splits":
        return get_activity_splits(activity_id)
    if v == "hr_zones":
        return get_activity_hr_zones(activity_id)
    if v == "stream":
        return get_activity_stream(activity_id, metrics, max_points)
    if v == "decoupling":
        return get_aerobic_decoupling(activity_id, skip_warmup_min)
    if v == "pacing":
        return get_activity_pacing(activity_id)
    if v == "sets":
        return get_activity_sets(activity_id)
    return {"error": f"unknown view '{view}'", "valid": ["summary", "splits", "hr_zones", "stream", "decoupling", "pacing", "sets"]}


# ---------------------------------------------------------------- Garmin per-set strength import
# Bank logs weights with the watch's Strength activity for ONE reason: the watch records reps + kg
# with no typing. The watch CANNOT select an exercise — it only guesses (one Incline Barbell
# session came back BENCH_PRESS / UNKNOWN / TRICEPS_EXTENSION), so its guess is never written:
# the lift name always comes from Bank, by set range (exercises="set1-4=Incline Barbell Press").
# Rows are the SAME lift rows the chat path writes, so lift_history / e1RM need no special case.


def _set_weight_kg(w):
    """Garmin exerciseSets weight -> kg. The API reports GRAMS (50 kg = 50000.0; verified on real
    data); a value that is already plausible kg passes through. Missing / 0 / negative (bodyweight
    or not entered) -> None, never 0, so 'no weight typed' can't masquerade as a real 0 kg set."""
    try:
        w = float(w)
    except (TypeError, ValueError):
        return None
    if w <= 0:
        return None
    kg = w / 1000.0 if w > 500 else w  # nobody here lifts 500 kg; >500 can only be grams
    kg = round(kg, 2)
    return int(kg) if kg == int(kg) else kg


def _watch_guess(s):
    ex = [e for e in (s.get("exercises") or []) if isinstance(e, dict)]
    if not ex:
        return None
    top = max(ex, key=lambda e: e.get("probability") or 0)
    g = top.get("name") or top.get("category")
    return g.replace("_", " ").title() if g else None


def _parse_exercise_sets(raw):
    """Garmin exerciseSets payload -> ACTIVE sets in time order, numbered 1..N (REST dropped)."""
    sets = (raw or {}).get("exerciseSets") if isinstance(raw, dict) else raw
    act = [s for s in (sets or []) if isinstance(s, dict) and str(s.get("setType") or "").upper() == "ACTIVE"]
    act.sort(key=lambda s: (str(s.get("startTime") or ""), s.get("messageIndex") or 0))
    out = []
    for i, s in enumerate(act, 1):
        reps = s.get("repetitionCount")
        out.append({"set_no": i,
                    "reps": int(reps) if isinstance(reps, (int, float)) and reps >= 0 else None,
                    "weight_kg": _set_weight_kg(s.get("weight")),
                    "duration_s": round(float(s["duration"]), 1) if s.get("duration") is not None else None,
                    "start_time": s.get("startTime"),
                    "watch_guess": _watch_guess(s)})
    return out


def _garmin_raw(method, *args):
    """Direct Garmin call (no slim/tabulate — callers need the real dicts); one fresh-login retry."""
    global _garmin
    try:
        return getattr(client(), method)(*args)
    except Exception:
        _garmin = None
        return getattr(client(), method)(*args)


def get_activity_sets(activity_id: str) -> dict:
    """Per-set strength detail for one Garmin Strength activity (kg x reps per set)."""
    try:
        raw = _garmin_raw("get_activity_exercise_sets", activity_id)
    except Exception as e:
        return {"error": f"exercise-sets-fetch-failed: {str(e)[:120]}"}
    sets = _parse_exercise_sets(raw)
    out = {"activity_id": str(activity_id), "active_sets": len(sets),
           "total_reps": sum(s["reps"] or 0 for s in sets), "sets": sets,
           "note": "watch_guess is the watch's GUESS of the lift (it cannot select one) — never write it. "
                   "The lift per set range comes from Bank."}
    if not sets:
        out["note"] = "No ACTIVE sets — not a Strength activity, or the watch recorded no sets."
    return out


def _range_assign(spec, n, conv, what):
    """'set1=a, set2-4=b' / 'all=b' / a list of n values -> list of n converted values (None = unset)."""
    if spec in (None, "", []):
        return [None] * n
    if isinstance(spec, str) and spec.strip().startswith("["):
        import json as _j
        spec = _j.loads(spec)
    if isinstance(spec, (list, tuple)):
        if len(spec) != n:
            raise ValueError(f"{what} list has {len(spec)} values but the activity has {n} active sets")
        return [conv(v) for v in spec]
    out = [None] * n
    import re as _re
    for seg in _re.split(r"[,;\n]+", str(spec)):
        seg = seg.strip()
        if not seg:
            continue
        if "=" not in seg:
            raise ValueError(f"cannot read {what} segment '{seg}' (use set1-4=...)")
        k, v = seg.split("=", 1)
        k = k.strip().lower().replace("set", "").replace("เซ็ต", "").strip()
        if k in ("all", "*"):
            idx = range(1, n + 1)
        elif "-" in k:
            a, b = (int(x) for x in k.split("-", 1))
            idx = range(a, b + 1)
        else:
            idx = [int(k)]
        for i in idx:
            if not 1 <= i <= n:
                raise ValueError(f"set {i} is out of range (activity has {n} active sets)")
            out[i - 1] = conv(v)
    return out


def _rir_val(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().lower()
    if t in ("", "-", "none", "null"):
        return None
    if t in ("w", "wu", "warmup", "warm-up", "warm up", "วอร์ม"):
        return "warmup"
    return float(t)


def _parse_rir(rir, n):
    """RIR per ACTIVE set: [2,1,0,'w'] or 'set1=warmup, set2=1.5, set3-5=0'. Raises ValueError."""
    return _range_assign(rir, n, _rir_val, "rir")


def _parse_ex_assign(spec, n):
    """Which lift each ACTIVE set really was: 'set1-4=Incline Barbell Press, set5-7=Machine Chest Press'."""
    return _range_assign(spec, n, lambda v: (str(v).strip() or None) if v not in (None, "") else None, "exercises")


def _same_lift(a, b):
    """Exact name only (case/space-insensitive) — a variation like 'Hip Adduction (ก้นลอย)' is a
    DIFFERENT lift and is never touched by an import of 'Hip Adduction'."""
    return (a or "").strip().lower() == (b or "").strip().lower() != ""


def _weight_rows(d):
    rows = _notion_query_all(TRAINING_DS, {"and": [{"property": "date", "date": {"equals": d}},
                                                   {"property": "type", "select": {"equals": "weights"}}]})
    out = []
    for r in rows:
        p = r.get("properties", {})
        out.append({"id": r["id"],
                    "title": "".join(x.get("plain_text", "") for x in ((p.get("session") or {}).get("title") or [])).strip(),
                    "gid": "".join(x.get("plain_text", "") for x in ((p.get("garmin_activity_id") or {}).get("rich_text") or [])),
                    "props": p})
    return out


def _gids(s):
    return [x.strip() for x in (s or "").replace(";", ",").split(",") if x.strip()]


@mcp.tool()
def lift_import_garmin(activity_id: str, session: str, exercises: list | str | None = None,
                       rir: list | str | None = None, mode: str = "merge") -> dict:
    """Import a watch-logged Strength activity's per-set kg x reps into TrainingLog (+ Lifts DB).
    `session` = today's Config PLAN slot (Push / Pull / Legs A / Legs B). `exercises` = which plan
    lift each set was, by set_no from get_activity(view='sets'): 'set1-4=Incline Barbell Press,
    set5-7=Machine Chest Press' — the watch can't select a lift, so sets without a name here are NOT
    written (listed back as `unassigned`). `rir` = 'set1=warmup, set2=2, set3-5=0' or a list; warm-up
    sets are skipped (never feed e1RM). mode: merge (default — the imported lifts' rows are replaced,
    every other lift kept; REFUSES if that would drop sets already logged) | replace (confirmed
    overwrite) | append (keep existing rows of those lifts too, e.g. a lift split across 2 activities).
    Re-importing the same activity never duplicates."""
    if not TRAINING_DS:
        return {"error": "NOTION_TRAININGLOG_DS not set"}
    sess = (session or "").strip()
    if not sess:
        return {"error": "session is required — use today's Config PLAN slot (Push / Pull / Legs A / Legs B)"}
    mode = (mode or "merge").strip().lower()
    if mode not in ("merge", "replace", "append"):
        return {"error": "mode must be merge | replace | append"}
    try:
        det = _garmin_raw("get_activity", activity_id) or {}
        raw = _garmin_raw("get_activity_exercise_sets", activity_id)
    except Exception as e:
        return {"error": f"garmin-fetch-failed: {str(e)[:120]}"}
    summ = det.get("summaryDTO") or {}
    tkey = ((det.get("activityTypeDTO") or det.get("activityType") or {}).get("typeKey") or "").lower()
    if "strength" not in tkey:
        return {"error": f"activity {activity_id} is '{tkey or 'unknown'}', not a Strength activity"}
    start = str(summ.get("startTimeLocal") or det.get("startTimeLocal") or "")
    d = start[:10] if len(start) >= 10 else day("")

    sets = _parse_exercise_sets(raw)
    if not sets:
        return {"error": "no ACTIVE sets in this activity — nothing to import", "date": d}
    try:
        names = _parse_ex_assign(exercises, len(sets))
        rirs = _parse_rir(rir, len(sets))
    except Exception as e:
        return {"error": str(e), "active_sets": len(sets)}

    work, warm, unassigned = [], [], []
    for s, nm, r in zip(sets, names, rirs):
        if not nm:
            unassigned.append(s["set_no"])
            continue
        if r == "warmup":
            warm.append(s["set_no"])
            continue
        # bodyweight / no weight typed -> 0 in the TABLE (keeps the reps; his history uses 0 = bodyweight)
        kg = s["weight_kg"] if s["weight_kg"] is not None else 0
        prev = work[-1] if work else None
        # playbook convention: ONE row per lift while load+reps+RIR stay the same (40 3x8), a new row
        # only when something changes (pyramid / drop) — consecutive identical sets collapse into one.
        if prev and prev[0] == nm and prev[1] == kg and prev[3] == s["reps"] and prev[4] == r:
            prev[2] += 1
        else:
            work.append([nm, kg, 1, s["reps"], r])
    if not work:
        return {"error": "nothing to write — name the sets with exercises='set1-4=<plan lift>'",
                "active_sets": len(sets), "unassigned": unassigned, "date": d}

    # ---- which TrainingLog row: the session row; adopt / retire the cron's bare row for this activity
    try:
        rows = _weight_rows(d)
    except Exception as e:
        return {"error": f"traininglog-query-failed: {str(e)[:100]}"}  # UNKNOWN != empty -> no blind write
    aid = str(activity_id)
    row_s = next((r for r in rows if r["title"].lower() == sess.lower()), None)
    row_g = next((r for r in rows if aid in _gids(r["gid"])), None)
    target = row_s or row_g

    # ---- merge with what is already logged (never drop a lift that came from somewhere else)
    try:
        existing = _parse_lift_table(target["id"]) if target else []
    except Exception as e:
        return {"error": f"cannot read the existing lift table ({e}) — refusing to overwrite it"}
    lifts = []
    for w in work:
        if w[0] not in lifts:
            lifts.append(w[0])
    if mode == "merge":  # refuse to lose sets: the watch may have caught FEWER sets than were typed
        short = []
        for nm in lifts:
            had = sum(int(l[2] or 1) for l in existing if _same_lift(l[0], nm))
            new = sum(w[2] for w in work if w[0] == nm)
            if had > new:
                short.append({"lift": nm, "already_logged_sets": had, "this_import_sets": new})
        if short:
            return {"status": "refused", "error": "would-drop-sets", "date": d, "session": sess, "lifts": short,
                    "what_to_do": "Ask Bank: replace the logged sets with the watch's (mode='replace'), or keep "
                                  "both because the lift was split across activities (mode='append')."}
    kept = existing if mode == "append" else [l for l in existing if not any(_same_lift(l[0], n) for n in lifts)]
    replaced = len(existing) - len(kept)

    notes = {}
    if row_s and row_g and row_g["id"] != row_s["id"]:
        try:
            bare = not _parse_lift_table(row_g["id"])
        except Exception:
            bare = False
        if bare:  # the nightly cron's empty "Strength" row for this same workout -> retire it
            try:
                _notion("PATCH", f"/pages/{row_g['id']}", {"archived": True}, "2022-06-28")
                notes["retired_duplicate_row"] = row_g["title"] or row_g["id"]
            except Exception:
                notes["duplicate_row"] = row_g["id"]
        else:
            notes["other_row_has_this_activity"] = row_g["title"] or row_g["id"]
    if target and target["title"].lower() != sess.lower():
        try:  # cron row titled "Strength" -> it IS the session; give it the plan name
            _notion("PATCH", f"/pages/{target['id']}",
                    {"properties": {"session": {"title": [{"text": {"content": sess[:200]}}]}}}, "2022-06-28")
        except Exception as e:
            return {"error": f"rename-row-failed: {str(e)[:100]}"}

    merged = kept + work
    res = weightlog_upsert(date=d, session=sess, lifts=merged, page_id=(target or {}).get("id", ""))
    if res.get("status") != "saved":
        res["import_error"] = "lift table write did not complete"
        return res
    pid = res.get("page_id")

    # ---- stamp the activity id (cron dedup) + burn/HR, once per activity
    tgt = target or next((r for r in _safe_rows(d) if r["id"] == pid), None)
    have = _gids((tgt or {}).get("gid", ""))
    if aid not in have:
        _stamp_activity(pid, (tgt or {}).get("props", {}), have, aid, summ, notes)

    out = {"status": "imported", "date": d, "session": sess, "page_id": pid, "mode": mode,
           "working_sets": sum(w[2] for w in work), "total_reps": sum((w[3] or 0) * w[2] for w in work),
           "lifts_in_session": len(merged), "replaced_rows": replaced,
           "rows": [{"lift": w[0], "kg": w[1], "sets": w[2], "reps": w[3], "rir": w[4]} for w in work]}
    if warm:
        out["warmup_sets_skipped"] = warm
    if unassigned:
        out["unassigned"] = unassigned
        out["unassigned_note"] = "These sets have no lift name and were NOT written — ask Bank and re-run (safe)."
    if any(w[1] == 0 for w in work):
        out["bodyweight_sets"] = "sets with no weight on the watch were written as 0 kg (bodyweight)"
    for k in ("server_today", "date_check", "lift_db_rows", "lift_db", "foodlog_label"):
        if k in res:
            out[k] = res[k]
    out.update(notes)
    return out


def _stamp_activity(pid, pp, have, aid, summ, notes):
    """Put the Garmin activity id (+ its burn/HR) on a weights row so the nightly cron knows the
    workout is already recorded. Burn is ADDED (two activities on one row add up), once per id."""
    def _num(k):
        return (pp.get(k) or {}).get("number") or 0
    cals = summ.get("calories") or 0
    props = {"garmin_activity_id": {"rich_text": [{"text": {"content": ",".join(have + [aid])[:200]}}]},
             "kcal_burn_app": {"number": round(_num("kcal_burn_app") + cals)},
             "kcal_burn_adjusted": {"number": round(_num("kcal_burn_adjusted") + cals * OTHER_BURN_FACTOR)}}
    if summ.get("duration"):
        props["duration"] = {"rich_text": [{"text": {"content": _fmt_dur(summ["duration"])}}]}
    if summ.get("averageHR"):
        props["avg_hr"] = {"number": round(summ["averageHR"])}
    if summ.get("maxHR"):
        props["max_hr"] = {"number": round(summ["maxHR"])}
    try:
        _notion("PATCH", f"/pages/{pid}", {"properties": props}, "2022-06-28")
    except Exception:
        try:  # older schema: at least the id, so the cron never re-creates this workout
            _notion("PATCH", f"/pages/{pid}", {"properties": {"garmin_activity_id": props["garmin_activity_id"]}}, "2022-06-28")
            notes["degraded"] = "only garmin_activity_id written"
        except Exception as e:
            notes["activity_stamp_failed"] = str(e)[:80]


def _safe_rows(d):
    try:
        return _weight_rows(d)
    except Exception:
        return []


# ---------------------------------------------------------------- one-call lift prescription data
# Real miss (D233): the coach told Bank "no history for Single-Leg Calf Raise" and prescribed
# bodyweight — he had 12.5 kg logged the week before. The playbook already said "call lift_history
# per exercise before prescribing"; a rule that needs N separate calls gets skipped. This returns
# today's PLAN slot + every planned lift + its last session in ONE call, so there is nothing to skip.

# ---------------------------------------------------------------- per-lift progression verdict
# lift_plan used to hand the coach only "last session" and leave the up/hold/down call to it —
# so the call differed chat to chat, and it had no idea what the gym can actually load (a VIVE
# barbell moves in 5 kg jumps: 50 -> 55 is +10%). The verdict is now computed here, the same
# way every time: double progression inside the plan's rep range, on loads that exist.

_STEP_DEFAULT = {"barbell": 5.0, "db": 2.5, "machine": 2.3, "assist": 4.7}


def _gym_steps():
    """Load increments from Config `GYM|barbell=5|db=2.5|machine=2.3|assist=4.7` (defaults if absent)."""
    st = dict(_STEP_DEFAULT)
    try:
        for line in (get_config() or "").splitlines():
            if line.strip().upper().startswith("GYM|") or line.strip().upper().startswith("GYM\\|"):
                for part in line.replace("\\|", "|").split("|")[1:]:
                    if "=" in part:
                        k, v = part.split("=", 1)
                        try:
                            if k.strip().lower() in st:
                                st[k.strip().lower()] = float(v.strip().split()[0])
                        except Exception:
                            pass
    except Exception:
        pass
    return st


def _lift_kind(name):
    n = (name or "").lower()
    if "assist" in n:
        return "assist"
    if any(k in n for k in ("db", "dumbbell", "lunge", "calf", "curl")):
        return "db"
    if any(k in n for k in ("barbell", "squat", "rdl", "deadlift", "smith")):
        return "barbell"
    return "machine"


def _parse_target(target):
    """'3-4×8-12(...)' -> (min_sets, rep_lo, rep_hi); None if unreadable."""
    import re as _re
    m = _re.search(r"(\d+)(?:-(\d+))?\s*[×x]\s*(\d+)(?:-(\d+))?", target or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(3)), int(m.group(4) or m.group(3))


def _fmt_kg(x):
    x = round(float(x), 1)
    return int(x) if x == int(x) else x


def _session_main(rows):
    """One session's rows -> (main_kg, reps at main load per set, rirs). Main load = the load with
    the most sets (tie -> heavier), so ramp-up and drop sets don't pose as the working weight."""
    by = {}
    for r in rows:
        if r.get("kg") is None or not r.get("reps"):
            continue
        by.setdefault(float(r["kg"]), []).append(r)
    if not by:
        return None, [], []
    main = max(by, key=lambda k: (sum(int(r.get("sets") or 1) for r in by[k]), k))
    reps, rirs = [], []
    for r in by[main]:
        for _ in range(int(r.get("sets") or 1)):
            reps.append(int(r["reps"]))
            rirs.append(r.get("rir"))
    # the flat Lifts DB keeps no set order -> show high->low (the usual fatigue order) rather than
    # whatever order Notion happened to return
    pairs = sorted(zip(reps, rirs), key=lambda x: -x[0])
    return main, [a for a, _ in pairs], [b for _, b in pairs]


def _lift_suggest(name, target, sessions, steps=None):
    """sessions = [(date, rows)] oldest->newest. -> {'trend': [...], 'suggest': {...}} or {}."""
    steps = steps or _STEP_DEFAULT
    sess = [(d, *_session_main(rows)) for d, rows in sessions]
    sess = [s for s in sess if s[1] is not None and s[2]]
    if not sess:
        return {}
    trend = [f"{d[5:]} {_fmt_kg(kg)}×{','.join(str(x) for x in reps)}" for d, kg, reps, _ in sess[-4:]]
    out = {"trend": trend}
    tgt = _parse_target(target)
    if not tgt:
        return out
    need_sets, lo, hi = tgt
    d, kg, reps, rirs = sess[-1]
    kind = _lift_kind(name)
    step = steps.get(kind, 2.3)
    inverse = kind == "assist"  # less assistance = harder
    harder = max(0.0, kg - step) if inverse else kg + step
    easier = kg + step if inverse else max(0.0, kg - step)
    word_up = "ลดน้ำหนักช่วย" if inverse else "ขึ้นน้ำหนัก"
    same = 1
    for pd, pkg, preps, _ in reversed(sess[:-1]):
        if abs(pkg - kg) < 0.01:
            same += 1
        else:
            break
    anchored = None
    prev_kg = sess[-2][1] if len(sess) >= 2 else None
    last_rows = next((rows for dd, rows in reversed(sessions) if dd == sess[-1][0]), [])
    # the drop is a one-off (not a deliberate step down) when ANY of these hold (Bank D241/D262):
    #  (i) he did the heavier load inside the rep range the time before;
    #  (ii) the latest session itself still has a set at that heavier load (mixed session -> the
    #       heavier load is the working weight, the lighter sets were a back-off);
    #  (iii) the heavier load is his established working weight (main load in >=3 of the 4 sessions
    #       before) and he reached the rep range on at least one set of it last time.
    one_off = False
    if not inverse and same == 1 and prev_kg is not None and prev_kg > kg + 0.01:
        prior = sess[-5:-1]
        held = sum(1 for p in prior if abs(p[1] - prev_kg) < 0.01)
        one_off = (all(r >= lo for r in sess[-2][2])
                   or any(r.get("kg") is not None and float(r["kg"]) >= prev_kg - 0.01 for r in last_rows)
                   or (held >= 3 and max(sess[-2][2]) >= lo))
    if one_off:
        # Bank's rule (D241): a one-off drop is not a regression — never prescribe from the worst
        # session. He did the heavier load inside the rep range the time before, so start from that.
        anchored = (d, kg)
        d, kg, reps, rirs = sess[-2]
        harder, easier = kg + step, max(0.0, kg - step)
        same = 1
        for pd, pkg, preps, _ in reversed(sess[:-2]):
            if abs(pkg - kg) < 0.01:
                same += 1
            else:
                break
    top = all(r >= hi for r in reps)
    short = [r for r in reps if r < lo]
    far = [r for r in reps if r < lo - 2]  # clearly out of range, not just a rep or two shy
    sg = {"based_on": d}
    if anchored:
        sg["anchor_note"] = (f"ครั้งล่าสุด ({anchored[0][5:]}) ลดเป็น {_fmt_kg(anchored[1])} kg ครั้งเดียว แต่น้ำหนักทำงานจริงก่อนหน้านั้นคือ "
                             f"{_fmt_kg(kg)} kg → ยึด {_fmt_kg(kg)} เป็นจุดตั้งต้น (ดูเหตุผลที่ลดในชื่อท่า/โน้ตก่อน)")
    if top and len(reps) >= need_sets:
        best = max(reps)
        exp = None
        if not inverse and kg > 0 and harder > 0:
            exp = int(30 * ((kg * (1 + best / 30.0)) / harder - 1))
        sg.update({"verdict": "increase", "kg": _fmt_kg(harder),
                   "reps": f"{lo}-{hi}" if exp is None else f"{max(1, min(exp, hi))}+ (เป้า {lo}-{hi})",
                   "why": f"ครบ {len(reps)} เซ็ตที่ {hi}+ เรป ({_fmt_kg(kg)}×{','.join(map(str, reps))}) → {word_up}"})
        if not inverse and kg > 0 and step / kg > 0.075:
            sg["note"] = f"ขั้นต่ำของอุปกรณ์คือ +{_fmt_kg(step)} kg (= +{round(step / kg * 100)}%) เรปจะตกลงช่วงแรก ถือว่าปกติ"
    elif top:
        sg.update({"verdict": "hold", "kg": _fmt_kg(kg), "reps": f"{hi} × {need_sets} เซ็ต",
                   "why": f"ถึง {hi} เรปแล้วแต่ได้แค่ {len(reps)} เซ็ตที่น้ำหนักนี้ (แผน {need_sets}) → ทำให้ครบเซ็ตก่อนขึ้น"})
    elif len(far) >= 2 or (far and len(reps) == 1):
        sg.update({"verdict": "reduce", "kg": _fmt_kg(easier), "reps": f"{lo}-{hi}",
                   "why": f"{len(far)} เซ็ตหลุดช่วงเป้าไกล (ต่ำกว่า {lo - 2} เรป: {_fmt_kg(kg)}×{','.join(map(str, reps))}) → หนักเกิน"})
    else:
        goal = [min(hi, r + 1) for r in reps] + [lo] * max(0, need_sets - len(reps))
        sg.update({"verdict": "hold", "kg": _fmt_kg(kg), "reps": ",".join(map(str, goal)),
                   "why": f"ยังไม่ถึง {hi} ครบทุกเซ็ต ({','.join(map(str, reps))}) → น้ำหนักเดิม เก็บเรปเพิ่ม"})
    if not anchored and len(sess) >= 2 and not inverse and sess[-2][1] > kg + 0.01:
        sg["dropped_from"] = (f"ครั้งก่อนหน้านั้นใช้ {_fmt_kg(sess[-2][1])} kg — ถ้าครั้งล่าสุดลดเพราะล้า/ลำดับท่า "
                              f"ให้กลับไปลอง {_fmt_kg(sess[-2][1])} ตอนสด")
    known = [r for r in rirs if r is not None]
    if sg["verdict"] == "hold" and known and min(known) >= 2 and not short:
        sg["note"] = "RIR เหลือ ≥2 ทุกเซ็ต — ดันเรปให้สุดช่วงได้เลยวันนี้"
    if same >= 3 and sg["verdict"] != "increase":
        prev_total = sum(sess[-3][2]) if anchored and len(sess) >= 3 else sum(sess[-2][2])
        if sum(reps) <= prev_total:
            sg["stalled"] = f"ค้างที่ {_fmt_kg(kg)} kg มา {same} ครั้ง เรปรวมไม่เพิ่ม — ดูนอน/กิน/ลำดับท่าก่อนโทษแรง"
        else:
            sg["sessions_at_load"] = same
    out["suggest"] = sg
    return out


_SLOT_NAMES = {"legs_a": "Legs A", "legs_b": "Legs B", "push": "Push", "pull": "Pull"}
_WEEKDAY_KEYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_TOK_SYN = {"db": "dumbbell", "delt": "deltoid", "delts": "deltoid", "oh": "overhead",
            "ext": "extension", "rdl": "romanian deadlift"}
_TOK_DROP = {"machine", "the", "with", "and", "a"}


def _lift_tokens(name):
    """Comparable token set for a lift name: parentheticals / setN / punctuation dropped, a few
    gym synonyms folded ('DB'=dumbbell, 'OH'=overhead, Pull-up=Chin-up), 'Machine' ignored."""
    import re as _re
    s = (name or "").lower()
    s = _re.sub(r"\([^)]*\)", " ", s)
    s = _re.sub(r"\bset\s*\d+(\s*-\s*\d+)?\b", " ", s)
    s = s.replace("pull-up", "pullup").replace("pull up", "pullup").replace("chin-up", "pullup") \
         .replace("chin up", "pullup").replace("t-bar", "tbar").replace("single-leg", "single leg") \
         .replace("single-arm", "single arm").replace("chest-supported", "chest supported")
    out = set()
    for t in _re.split(r"[^a-z0-9]+", s):
        if not t or t in _TOK_DROP:
            continue
        out.update(_TOK_SYN.get(t, t).split())
    return out


def _plan_alternatives(name):
    """'Back/Front Squat' -> ['Back Squat', 'Front Squat']; 'Chest-Supported T-Bar/Cable Row' ->
    ['Chest-Supported T-Bar Row', 'Cable Row']. A part missing the shared last word gets it."""
    parts = [p.strip() for p in name.split("/") if p.strip()]
    if len(parts) < 2:
        return [name.strip()]
    tail = parts[-1].split()[-1]
    moves = ("squat", "press", "row", "curl", "raise", "pulldown", "chin-up", "pull-up", "lunge",
             "deadlift", "thrust", "extension", "ext", "fly", "flye")
    return [p if (i == len(parts) - 1 or p.split()[-1].lower() in moves) else p + " " + tail
            for i, p in enumerate(parts)]


def _parse_plan_config(cfg):
    """Config text -> ({Mon: 'legs_A', ...}, {slot_key_lower: [(name, target)]})."""
    import re as _re
    plan, ex = {}, {}
    for line in (cfg or "").splitlines():
        t = line.replace("\\|", "|").strip()
        if t.upper().startswith("PLAN|"):
            for part in t.split("|")[1:]:
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip() in _WEEKDAY_KEYS:
                        plan[k.strip()] = v.strip()
        elif t.upper().startswith("EXERCISES"):
            for part in t.split("|")[1:]:
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                key = _re.split(r"[\s(]", k.strip(), 1)[0].lower()
                if key not in _SLOT_NAMES:
                    continue
                items = []
                for it in v.split("·"):
                    it = it.strip()
                    m = _re.search(r"\s(\d+(?:-\d+)?\s*[×x]\s*\S+.*)$", it)
                    if m:
                        items.append((it[:m.start()].strip(), m.group(1).strip()))
                    elif it:
                        items.append((it, ""))
                ex[key] = items
    return plan, ex


def _slot_for(plan, weekday):
    v = (plan.get(weekday) or "").lower()
    for k in _SLOT_NAMES:
        if v.startswith(k) or ("+" + k) in v.replace(" ", ""):
            return k
    return None


@mcp.tool()
def lift_plan(session: str = "", date: str = "", weeks: int = 12) -> dict:
    """START HERE for any 'what / how much do I lift today' — ONE call returns today's PLAN slot,
    every planned lift (Config EXERCISES, in order) with its target, HIS last session of each
    lift (date + every set: kg × reps, RIR) from the Lifts DB, and every session he logged in the
    last 4 weeks (`recent_sessions` — the only valid source for "did he skip"; Garmin activities
    don't contain chat-logged lifts). Never say a lift has 'no history' unless this returns `last: null` for it (= nothing in
    `weeks`). `session` = Push / Pull / Legs A / Legs B (default: today's PLAN slot)."""
    from datetime import date as _date, timedelta as _td
    d = _date.fromisoformat(day(date))
    plan, ex = _parse_plan_config(get_config())
    key = None
    if session:
        s = session.strip().lower().replace(" ", "_")
        key = s if s in _SLOT_NAMES else next((k for k, v in _SLOT_NAMES.items() if v.lower() == session.strip().lower()), None)
    else:
        key = _slot_for(plan, _WEEKDAY_KEYS[d.weekday()])
    if not key:
        return {"date": d.isoformat(), "weekday": _WEEKDAY_KEYS[d.weekday()],
                "plan_today": plan.get(_WEEKDAY_KEYS[d.weekday()]),
                "note": "Today's PLAN slot is not a lift day (or PLAN unreadable). Pass session= to look one up."}
    lifts = ex.get(key) or []
    if not lifts:
        return {"error": f"Config EXERCISES has no list for '{key}' — fetch the Training Plan page instead"}
    if not LIFTS_DS:
        return {"error": "NOTION_LIFTS_DS not set — use traininglog_read for history"}
    since = (d - _td(days=max(1, int(weeks)) * 7)).isoformat()
    try:
        rows = _notion_query_all(LIFTS_DS, {"and": [{"property": "date", "date": {"on_or_after": since}},
                                                    {"property": "date", "date": {"on_or_before": d.isoformat()}}]})
    except Exception as e:
        return {"error": f"lift-query-failed: {e}"}  # UNKNOWN != empty -> never imply "no history"
    hist = []
    for r in rows:
        p = r.get("properties", {})
        def num(k):
            return (p.get(k) or {}).get("number")
        nm = "".join(t.get("plain_text", "") for t in ((p.get("lift") or {}).get("title") or []))
        hist.append({"date": ((p.get("date") or {}).get("date") or {}).get("start"), "lift": nm,
                     "kg": num("load"), "sets": num("sets"), "reps": num("reps"), "rir": num("rir"),
                     "e1rm": num("e1rm"), "_tok": _lift_tokens(nm)})
    monday = (d - _td(days=d.weekday())).isoformat()
    steps = _gym_steps()
    out = []
    for name, target in lifts:
        alts = [_lift_tokens(a) for a in _plan_alternatives(name)]
        mine = [h for h in hist if h["date"] and any(a and a <= h["_tok"] for a in alts)]
        past = [h for h in mine if h["date"] < d.isoformat()] or mine
        item = {"lift": name, "target": target, "last": None}
        if past:
            last_d = max(h["date"] for h in past)
            sets = [{k: h[k] for k in ("lift", "kg", "sets", "reps", "rir")} for h in past if h["date"] == last_d]
            prev_ds = sorted({h["date"] for h in past if h["date"] < last_d})
            item["last"] = {"date": last_d, "sets": sets,
                            "best_e1rm": max((h["e1rm"] or 0) for h in past if h["date"] == last_d) or None}
            if prev_ds:
                item["prev_best_e1rm"] = max((h["e1rm"] or 0) for h in past if h["date"] == prev_ds[-1]) or None
            by_date = {}
            for h in past:
                by_date.setdefault(h["date"], []).append(h)
            try:
                item.update(_lift_suggest(name, target, sorted(by_date.items()), steps))
            except Exception:
                pass  # the verdict is a convenience — never let it break the plan
        done = sorted({h["date"] for h in mine if monday <= h["date"] <= d.isoformat()})
        if done:
            item["done_this_week"] = done
        out.append(item)
    # What he ACTUALLY trained the last 4 weeks, from TrainingLog — chat-logged weight sessions never
    # appear in Garmin activities, so "the watch shows nothing" is NOT "he skipped" (real miss D234:
    # coach scolded him for skipping Legs A the day after he squatted 80 kg).
    recent = None
    if TRAINING_DS:
        try:
            tl = _notion_query_all(TRAINING_DS, {"and": [
                {"property": "date", "date": {"on_or_after": (d - _td(days=28)).isoformat()}},
                {"property": "date", "date": {"on_or_before": d.isoformat()}}]})
            recent = sorted(({"date": ((r.get("properties", {}).get("date") or {}).get("date") or {}).get("start"),
                              "session": "".join(x.get("plain_text", "") for x in
                                                 ((r.get("properties", {}).get("session") or {}).get("title") or [])),
                              "type": ((r.get("properties", {}).get("type") or {}).get("select") or {}).get("name")}
                             for r in tl), key=lambda x: x["date"] or "")
        except Exception as e:
            recent = {"error": f"traininglog-read-failed: {str(e)[:80]} — do NOT conclude he skipped anything"}
    # Order last time vs the plan: a lift done later than planned was pre-fatigued, so a drop there
    # is not lost strength (D240: Shoulder Press 37.6 -> 30.6 after Lateral Raise went first).
    try:
        last_dates = {it["last"]["date"] for it in out if it.get("last")}
        for ld in sorted(last_dates):
            pids = [r["id"] for r in (tl if isinstance(recent, list) else [])
                    if ((r.get("properties", {}).get("date") or {}).get("date") or {}).get("start") == ld
                    and ((r.get("properties", {}).get("type") or {}).get("select") or {}).get("name") == "weights"]
            order = []
            for pid in pids:
                for row in _parse_lift_table(pid):
                    tk = _lift_tokens(row[0])
                    if not order or order[-1] != tk:
                        order.append(tk)
            if not order:
                continue
            pos = {}
            for i, (nm, _t) in enumerate(lifts):
                al = [_lift_tokens(a) for a in _plan_alternatives(nm)]
                hit = next((j for j, tk in enumerate(order) if any(a and a <= tk for a in al)), None)
                if hit is not None:
                    pos[nm] = (i, hit)
            for it in out:
                nm = it["lift"]
                if not (it.get("last") and it["last"]["date"] == ld and nm in pos):
                    continue
                ahead = [o for o, (pi, hi_) in pos.items() if pi > pos[nm][0] and hi_ < pos[nm][1]]
                if ahead:
                    it["order_last_time"] = (f"ครั้งก่อนเล่น {', '.join(ahead)} ก่อนท่านี้ (แผนให้เล่นทีหลัง) "
                                             "— ถ้าตัวเลขครั้งก่อนตก อาจเป็นเพราะล้ามาก่อน ไม่ใช่แรงลด")
    except Exception:
        pass
    return {"date": d.isoformat(), "weekday": _WEEKDAY_KEYS[d.weekday()], "session": _SLOT_NAMES[key],
            "lookback_weeks": int(weeks), "lifts": out,
            "how_to_use": "`suggest` = today's starting prescription (verdict + kg that the gym can load + rep "
                          "goal + why), computed the same way every time; `trend` = his last 4 sessions. Use "
                          "suggest.kg / suggest.reps as วันนี้(เป้า) and give the why in a few words. Override "
                          "only for something the numbers can't see (pain, a note he just told you, "
                          "`order_last_time`) and say that you did.",
            "recent_sessions": recent,
            "recent_note": "This (TrainingLog, last 4 weeks) is the ONLY source for 'did he train / skip'. "
                           "Garmin activities miss every chat-logged weight session.",
            "render": "Reply with the table  ท่า | ครั้งก่อน | วันนี้(เป้า)  — EVERY lift with his real kg from "
                      "`last`. `last: null` = nothing in the lookback (say so; never invent 'no history')."}


def _misses_ds():
    import re as _re
    for line in (get_config() or "").splitlines():
        if line.strip().upper().startswith("MISSES"):
            # bare uuid on purpose: Notion turns a typed `collection://<id>` into a mention, and
            # get_config (plain_text) then sees NOTHING — the tool silently failed for 9 days (D234-243)
            m = _re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})", line)
            if m:
                return m.group(1)
    return os.environ.get("NOTION_MISSES_DS") or None


@mcp.tool()
def log_coach_miss(miss: str, category: str = "other", bank_said: str = "", rule_fix: str = "") -> dict:
    """Call the MOMENT the user corrects you or flags a coach mistake ('ผิด', 'ไม่ใช่', 'เอ๋อ', 'หลงวัน',
    'ตารางหาย', 'ทำไม…', a screenshot of your error, swearing at a wrong answer) — right after fixing it.
    One row per distinct miss; silent (don't announce it). category: food-table | date |
    lift-prescription | macro-calc | plan-recall | misread | other. miss = what went wrong (1 line),
    bank_said = his words, rule_fix = the rule that would have prevented it."""
    ds = _misses_ds()
    if not ds:
        return {"error": "no CoachMisses id: Config MISSES line needs ds_id=<uuid> (plain text) — tell Bank the miss log is broken"}
    cats = {"food-table", "date", "lift-prescription", "macro-calc", "plan-recall", "misread", "other"}
    d = day("")
    props = {"miss": {"title": [{"text": {"content": (miss or "?")[:200]}}]},
             "date": {"date": {"start": d}},
             "day": {"rich_text": [{"text": {"content": _day_title(d)}}]},
             "category": {"select": {"name": category if category in cats else "other"}},
             "bank_said": {"rich_text": [{"text": {"content": (bank_said or "")[:500]}}]},
             "rule_fix": {"rich_text": [{"text": {"content": (rule_fix or "")[:1000]}}]},
             "status": {"select": {"name": "open"}}}
    try:
        r = _notion("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds},
                                       "properties": props}, "2025-09-03")
    except Exception as e:
        return {"error": f"miss-log-failed: {str(e)[:120]}"}
    return {"status": "logged", "id": r.get("id"), "day": _day_title(d)}


@mcp.tool()
def foodlog_read(date: str = "", end_date: str = "") -> list | dict:
    """Read the Notion FoodLog. One day (default today) → a single object that ALSO includes `meals` (the per-meal table on that day's page: [time,item,kcal,p,c,f]) — read this before editing meals so nothing is lost across chats. A range (via end_date) → a list of compact daily rows sorted by date. Empty = nothing logged."""
    if not end_date or end_date == date:
        return foodlog_get(date)
    return foodlog_get_range(date, end_date)


def _weights_kg(wi):
    """Tolerant (date, kg) extractor from get_weigh_ins output."""
    pts = []
    try:
        for s in (wi or {}).get("dailyWeightSummaries", []):
            d = s.get("summaryDate")
            w = None
            for m in (s.get("allWeightMetrics") or []):
                if m.get("weight"):
                    w = m["weight"] / 1000.0
                    break
            if w is None and (s.get("latestWeight") or {}).get("weight"):
                w = s["latestWeight"]["weight"] / 1000.0
            if d and w:
                pts.append((d, round(w, 2)))
    except Exception:
        pass
    return sorted(pts)


def _avg(vals):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


@mcp.tool()
def weekly_report(days: int = 7) -> dict:
    """Pre-digested weekly review in ONE call: food averages **plus per-day rows (`food.by_day`)**, logging coverage + cron watchdog, activity list + totals, 14-day weight trend, VO2max. Coach: narrate averages to frame, then use by_day to name the specific days that missed target — do NOT re-fetch the raw data behind this."""
    from datetime import date as _d, timedelta as _td
    today = _today_local()
    start = (today - _td(days=days - 1)).isoformat()
    end = today.isoformat()
    out = {"window": f"{start}..{end}"}
    rows = foodlog_get_range(start, end)
    if isinstance(rows, dict):
        out["food_error"] = rows.get("error")
        rows = []
    logged = [r for r in rows if r.get("kcal") is not None]
    out["food"] = {
        "days_logged": len(logged), "days_in_window": days,
        "avg_kcal": _avg([r.get("kcal") for r in logged]),
        "avg_p": _avg([r.get("p") for r in logged]),
        "avg_c": _avg([r.get("c") for r in logged]),
        "avg_f": _avg([r.get("f") for r in logged]),
        "avg_deficit": _avg([r.get("deficit_actual") for r in logged]),
        "cron_missing_tdee": sum(1 for r in logged
                                 if r.get("tdee_est") is None and r.get("date") != end),
    }
    # per-day breakdown so the coach can name the specific days that missed target
    # (granularity > averages) — no extra fetch needed
    out["food"]["by_day"] = [{"date": r.get("date"), "kcal": r.get("kcal"),
                              "p": r.get("p"), "c": r.get("c"), "f": r.get("f"),
                              "deficit": r.get("deficit_actual"), "sync": r.get("sync")}
                             for r in rows]

    def f(g):
        res = {}
        try:  # 8-week running progress (volume vs target, pace at the same HR, long run, VO2max)
            back56 = (today - _td(days=56)).isoformat()
            res["run_progress"] = _run_progress(g.get_activities_by_date(back56, end, "running") or [], end, get_config())
        except Exception as e:
            res["run_progress_error"] = str(e)
        try:
            acts = _act_slim(g.get_activities_by_date(start, end))
            res["activities"] = [{"name": a.get("activityName"),
                                  "start": a.get("startTimeLocal"),
                                  "type": ((a.get("activityType") or {}).get("typeKey")),
                                  "km": round((a.get("distance") or 0) / 1000, 2),
                                  "min": round((a.get("duration") or 0) / 60),
                                  "kcal": a.get("calories"), "avgHR": a.get("averageHR"),
                                  "TE_aer": a.get("aerobicTrainingEffect")} for a in acts]
            _grp = _group_activities(acts)
            res["activity_totals"] = {"sessions": len(_grp),
                                      "raw_activities": len(acts),
                                      "km": round(sum((a.get("distance") or 0) for a in acts) / 1000, 1),
                                      "kcal": round(sum((a.get("calories") or 0) for a in acts)),
                                      "note": "sessions = time-grouped workouts (Garmin often splits one run into warmup/main/cooldown/pause); raw_activities = ungrouped"}
        except Exception as e:
            res["activities_error"] = str(e)
        try:
            w14 = (today - _td(days=13)).isoformat()
            pts = _weights_kg(g.get_weigh_ins(w14, end))
            half = len(pts) // 2 if len(pts) >= 2 else 0
            res["weight"] = {"points": len(pts),
                             "first_half_avg": _avg([p[1] for p in pts[:half]]) if half else None,
                             "last_half_avg": _avg([p[1] for p in pts[half:]]) if half else None,
                             "latest": pts[-1][1] if pts else None}
        except Exception as e:
            res["weight_error"] = str(e)
        try:
            res["vo2max"] = g.get_max_metrics(end)
        except Exception as e:
            res["vo2max_error"] = str(e)
        return res

    r = call(lambda g: lambda: f(g))
    out.update(r if isinstance(r, dict) else {"garmin_error": r})
    return out


def _run_progress(acts, end_date, cfg_text=""):
    """Running progress over the last ~8 weeks from Garmin activities (pure, no I/O):
    weekly km vs the Config target, sessions, long run, pace-at-the-same-HR trend per surface
    (efficiency = metres/min per bpm; recent 4 weeks vs the 4 before), VO2max drift. `headline` =
    ready-made Thai lines so the coach reports progress the same way every time."""
    import re as _re
    from datetime import date as _dd, timedelta as _tdd
    end = _dd.fromisoformat(end_date)
    runs = [a for a in (acts or []) if _tl_type(a) == "run" and (a.get("distance") or 0) > 0]
    surf = lambda a: "treadmill" if any(x in ((a.get("activityType") or {}).get("typeKey") or "").lower()
                                         for x in ("treadmill", "indoor")) else "outdoor"
    day = lambda a: str(a.get("startTimeLocal") or "")[:10]
    by_day = {}
    for a in runs:
        d = day(a)
        if not d:
            continue
        km, mn = by_day.get(d, (0.0, 0.0))
        by_day[d] = (km + (a.get("distance") or 0) / 1000.0, mn + (a.get("duration") or 0) / 60.0)
    monday = end - _tdd(days=end.weekday())
    weeks = []
    for w in range(6):
        ws = monday - _tdd(days=7 * w)
        we = ws + _tdd(days=6)
        ds = [d for d in by_day if ws.isoformat() <= d <= we.isoformat()]
        weeks.append({"week": ws.isoformat(), "km": round(sum(by_day[d][0] for d in ds), 1),
                      "run_days": len(ds),
                      "longest_min": round(max([by_day[d][1] for d in ds] or [0])),
                      **({"so_far": True} if w == 0 else {})})
    tgt = None
    m = _re.search(r"(\d+)\s*[-–]\s*(\d+)\s*กม\.?\s*/\s*สัปดาห์", cfg_text or "")
    if m:
        tgt = (int(m.group(1)), int(m.group(2)))
    full = weeks[1:5]
    avg4 = round(sum(w["km"] for w in full) / len(full), 1) if full else None
    long_days = sorted(d for d, (km, mn) in by_day.items() if mn >= 60 or km >= 8)
    # pace at the same HR: efficiency of real runs (>=2 km, >=12 min), same surface only
    eff = {}
    for a in runs:
        dist, dur, hr = a.get("distance") or 0, a.get("duration") or 0, a.get("averageHR")
        if dist < 2000 or dur < 720 or not hr:
            continue
        age = (end - _dd.fromisoformat(day(a))).days
        win = "recent" if age < 28 else ("prior" if age < 56 else None)
        if win:
            eff.setdefault(surf(a), {"recent": [], "prior": []})[win].append(((dist / dur) * 60.0 / hr, hr))
    pace_at_hr = {}
    for sf, v in eff.items():
        r, p = v["recent"], v["prior"]
        item = {"recent_runs": len(r), "prior_runs": len(p)}
        if len(r) >= 2 and len(p) >= 2:
            er = sum(x for x, _ in r) / len(r)
            ep = sum(x for x, _ in p) / len(p)
            hr_ref = sorted(h for _, h in r)[len(r) // 2]
            fmt = lambda e: _fmt_pace(1000.0 / (e * hr_ref) * 60.0, 1.0)
            item.update({"change_pct": round((er / ep - 1) * 100, 1), "at_hr": round(hr_ref),
                         "pace_prior": fmt(ep), "pace_recent": fmt(er)})
        pace_at_hr[sf] = item
    vo2 = [(day(a), a.get("vO2MaxValue")) for a in sorted(runs, key=day) if a.get("vO2MaxValue")]
    out = {"weeks": weeks, "avg_km_4wk": avg4, "target_km": list(tgt) if tgt else None,
           "last_long_run": long_days[-1] if long_days else None,
           "days_since_long_run": (end - _dd.fromisoformat(long_days[-1])).days if long_days else None,
           "pace_at_same_hr": pace_at_hr,
           "vo2max": {"first": vo2[0], "latest": vo2[-1]} if vo2 else None}
    h = []
    if tgt and avg4 is not None:
        gap = "ถึงเป้า" if avg4 >= tgt[0] else f"ต่ำกว่าเป้า {round(tgt[0] - avg4, 1)} กม."
        h.append(f"ระยะวิ่งเฉลี่ย 4 สัปดาห์ {avg4} กม./สัปดาห์ (เป้า {tgt[0]}-{tgt[1]}) → {gap} · สัปดาห์นี้ถึงตอนนี้ {weeks[0]['km']} กม.")
    elif avg4 is not None:
        h.append(f"ระยะวิ่งเฉลี่ย 4 สัปดาห์ {avg4} กม./สัปดาห์ · สัปดาห์นี้ถึงตอนนี้ {weeks[0]['km']} กม.")
    names = {"outdoor": "ถนน", "treadmill": "ลู่"}
    for sf, it in pace_at_hr.items():
        if "change_pct" in it:
            word = "ดีขึ้น" if it["change_pct"] >= 1 else ("แย่ลง" if it["change_pct"] <= -1 else "ทรงตัว")
            h.append(f"เพซที่ HR เท่ากัน ({names.get(sf, sf)} · HR {it['at_hr']}): {it['pace_prior']} → {it['pace_recent']} "
                     f"({'+' if it['change_pct'] > 0 else ''}{it['change_pct']}% · {word}) เทียบ 4 สัปดาห์ก่อน")
        else:
            h.append(f"เพซที่ HR เท่ากัน ({names.get(sf, sf)}): ข้อมูลยังไม่พอเทียบ (ต้องมีวิ่ง ≥2 กม. อย่างน้อย 2 ครั้งในแต่ละช่วง 4 สัปดาห์)")
    if long_days:
        h.append(f"long run ล่าสุด {long_days[-1]} ({out['days_since_long_run']} วันก่อน)")
    else:
        h.append("ไม่มี long run (≥60 นาที หรือ ≥8 กม.) ใน 8 สัปดาห์")
    if vo2 and vo2[0][1] != vo2[-1][1]:
        h.append(f"VO2max {vo2[0][1]} → {vo2[-1][1]}")
    out["headline"] = h
    return out



@mcp.tool()
def analyze_activity(activity_id: str = "") -> dict:
    """Full post-workout analysis bundle in ONE call: session summary, per-lap splits (pace/HR/maxHR/cadence), HR zones, aerobic decoupling (steady sessions >=25 min), `pacing` (runs >=15 min: walk/pause detection, true running pace excluding walks, walk seconds per km, first-vs-second-half fade — the overall pace can lie; this shows why), the previous SAME-type session PLUS `same_type_history` (last 8 same-type sessions, compact pace@HR — for a real trend, not just vs the last one), the pre-workout fuel (what was eaten in the 4h before the start — timing-aware, flags fasted), the last-3-day training load (cumulative fatigue), day-before carbs, and **`sleep_before`** (the night before the run: score/HRV/RHR/hours). `pre_workout_fuel` now includes full macros (p/c/f) and hours-before the last pre-run meal. Default = latest activity. Coach: compare pace at equal HR vs previous, max 3 ranked causes — do NOT re-fetch the raw data behind this."""
    from datetime import date as _d, timedelta as _td

    def f(g):
        res = {}
        # `meta` must stay the FLAT activity-list shape the whole analysis reads (typeKey/duration/
        # startTimeLocal/averageHR...). `get_activity()` is NESTED (summaryDTO/activityTypeDTO), so it is
        # used ONLY as `detail` to enrich subjective RPE/feel — never as canonical metadata.
        if activity_id:
            aid = activity_id
            detail = g.get_activity(aid) or {}
            _sd = detail.get("summaryDTO") or {}
            _day = str(detail.get("startTimeLocal") or _sd.get("startTimeLocal") or "")[:10]
            meta = None
            if _day:  # recover the flat list item for this activity
                for _a in (g.get_activities_by_date(_day, _day) or []):
                    if str(_a.get("activityId")) == str(aid):
                        meta = _a; break
            meta = meta or detail  # fallback: partial detail beats nothing
        else:
            latest = (g.get_activities(0, 1) or [{}])[0]
            aid = str(latest.get("activityId", ""))
            meta = latest  # known-good flat metadata — do NOT swap for full detail
            detail = (g.get_activity(aid) if aid else None) or {}
        if not aid:
            return {"error": "no activity found"}
        tkey = ((meta.get("activityType") or {}).get("typeKey")) or ""
        res["session"] = {k: meta.get(k) for k in _ACT_KEEP if meta.get(k) is not None}
        res["session"]["typeKey"] = tkey
        _sum = detail.get("summaryDTO") or {}
        for _k in ("directWorkoutRpe", "directWorkoutFeel"):  # subjective — tolerant of nesting, only if present, never fabricated
            _v = detail.get(_k)
            if _v is None:
                _v = _sum.get(_k)
            if _v is not None:
                res["session"][_k] = _v
        start_local = str(meta.get("startTimeLocal") or "")[:10]
        try:
            laps = (g.get_activity_splits(aid) or {}).get("lapDTOs") or []
            res["splits"] = [{"km": round((l.get("distance") or 0) / 1000, 2),
                              "min": round((l.get("duration") or 0) / 60, 2),
                              "pace": _fmt_pace(l.get("movingDuration") or l.get("duration"),
                                                (l.get("distance") or 0) / 1000) or None,
                              "avgHR": l.get("averageHR"), "maxHR": l.get("maxHR"),
                              "cad": l.get("averageRunCadence")} for l in laps]
        except Exception as e:
            res["splits_error"] = str(e)
        try:
            res["hr_zones"] = g.get_activity_hr_in_timezones(aid)
        except Exception as e:
            res["hr_zones_error"] = str(e)
        recs = None
        try:
            if (meta.get("duration") or 0) >= 900:
                recs = _fit_records(aid)
        except Exception as e:
            res["fit_error"] = str(e)
        try:
            if (meta.get("duration") or 0) < 1500:
                res["decoupling"] = "skipped (<25 min)"
            elif recs:
                res["decoupling"] = _decoupling_calc(recs)
        except Exception as e:
            res["decoupling_error"] = str(e)
        try:
            if recs and ("run" in tkey or "walk" in tkey or "hik" in tkey):
                res["pacing"] = _pacing_calc(recs)
        except Exception as e:
            res["pacing_error"] = str(e)
        try:
            if start_local and tkey:
                back = (_d.fromisoformat(start_local) - _td(days=60)).isoformat()
                prev = [a for a in (g.get_activities_by_date(back, start_local, tkey) or [])
                        if str(a.get("activityId")) != str(aid)
                        and str(a.get("startTimeLocal", "")) < str(meta.get("startTimeLocal", ""))]
                # Garmin's type filter is by PARENT type: asking for `running` also returns
                # treadmill_running. Pace@HR on a belt and on the road are not comparable (D247: a
                # road run was called "worse" against a treadmill run it actually beat on like-for-like).
                _surf = lambda k: "treadmill" if ("treadmill" in k or "indoor" in k) else "outdoor"
                _tk = lambda a: ((a.get("activityType") or {}).get("typeKey") or "").lower()
                if "run" in tkey or "walk" in tkey:
                    other = [a for a in prev if _surf(_tk(a)) != _surf(tkey.lower())]
                    prev = [a for a in prev if _surf(_tk(a)) == _surf(tkey.lower())]
                    res["surface"] = _surf(tkey.lower())
                    res["comparison_note"] = (f"previous_same_type / same_type_history are {_surf(tkey.lower())}-only "
                                              f"({len(other)} session(s) on the other surface left out) — never "
                                              "compare pace@HR across treadmill and road.")
                    if not prev and other:
                        res["comparison_note"] += " No earlier session on this surface in 60 days: say there is no like-for-like baseline yet."
                prev_sorted = sorted(prev, key=lambda a: str(a.get("startTimeLocal", "")))
                if prev_sorted:
                    # the comparator must be a real session, not the warm-up jog logged 6 minutes
                    # earlier: take the latest one at least half as long as this one (else the latest)
                    _d0, _t0 = meta.get("distance") or 0, meta.get("duration") or 0
                    _real = [a for a in prev_sorted
                             if str(a.get("startTimeLocal", ""))[:10] != start_local  # same-day = warm-up of THIS session (D291)
                             and ((_d0 and (a.get("distance") or 0) >= 0.5 * _d0)
                                  or (not _d0 and (a.get("duration") or 0) >= 0.5 * _t0))]
                    p = (_real or prev_sorted)[-1]
                    res["previous_same_type"] = {k: p.get(k) for k in _ACT_KEEP if p.get(k) is not None}

                    # trend history: last up to 8 same-type sessions, compact pace@HR —
                    # granularity so the coach sees WHICH days ran well/badly across time,
                    # not just vs the immediately previous session.
                    def _hist(a):
                        dur = a.get("duration") or 0
                        dist = (a.get("distance") or 0) / 1000.0
                        return {"date": str(a.get("startTimeLocal", ""))[:10],
                                "time": str(a.get("startTimeLocal", ""))[11:16],
                                "km": round(dist, 2) if dist else None,
                                "pace": _fmt_pace(dur, dist) if dist else None,
                                "avgHR": a.get("averageHR"), "maxHR": a.get("maxHR"),
                                "TE_aer": a.get("aerobicTrainingEffect"),
                                "cad": a.get("averageRunningCadenceInStepsPerMinute")}
                    res["same_type_history"] = [_hist(a) for a in prev_sorted[-8:]]
                else:
                    res["previous_same_type"] = None
                    res["same_type_history"] = []
        except Exception as e:
            res["previous_error"] = str(e)
        try:
            back3 = (_d.fromisoformat(start_local) - _td(days=3)).isoformat()
            recent = [a for a in (g.get_activities_by_date(back3, start_local) or [])
                      if str(a.get("activityId")) != str(aid)]
            res["recent_load_3d"] = {"sessions": len(_group_activities(recent)),
                                     "raw_activities": len(recent),
                                     "total_min": round(sum((a.get("duration") or 0) for a in recent) / 60)}
        except Exception as e:
            res["recent_load_error"] = str(e)
        # sleep the night BEFORE this run (Garmin sleep on the run's date = that night) —
        # one of the two biggest levers on how a run goes; always include it.
        try:
            if start_local:
                s = g.get_sleep_data(start_local) or {}
                dto = s.get("dailySleepDTO") or {}
                res["sleep_before"] = {
                    "score": ((dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
                    "hours": round((dto.get("sleepTimeSeconds") or 0) / 3600, 1),
                    "avgOvernightHrv": s.get("avgOvernightHrv"),
                    "hrvStatus": s.get("hrvStatus"),
                    "restingHeartRate": s.get("restingHeartRate")}
        except Exception as e:
            res["sleep_before_error"] = str(e)
        try:
            if start_local and ("run" in tkey):
                back56 = (_d.fromisoformat(start_local) - _td(days=56)).isoformat()
                res["progress"] = _run_progress(g.get_activities_by_date(back56, start_local, "running") or [],
                                                start_local, get_config())
        except Exception as e:
            res["progress_error"] = str(e)
        res["_date"] = start_local
        res["_start"] = str(meta.get("startTimeLocal") or "")
        return res

    r = call(lambda g: lambda: f(g))
    if isinstance(r, dict) and r.get("_date"):
        sdate = r.pop("_date", "")
        start_full = r.pop("_start", "")
        try:
            prev_day = (_d.fromisoformat(sdate) - _td(days=1)).isoformat()
            rows = foodlog_get_range(prev_day, prev_day)
            r["day_before_carbs_g"] = rows[0].get("c") if isinstance(rows, list) and rows else None
        except Exception:
            pass
        # timing-aware pre-workout fuel: meals eaten in the 4h before the session start
        try:
            stime = start_full[11:16]
            dayrow = foodlog_get(sdate)
            if isinstance(dayrow, dict) and dayrow.get("error"):
                r["pre_workout_fuel_error"] = dayrow["error"]  # FoodLog read FAILED -> UNKNOWN, never infer fasted
                meals = None
            else:
                meals = dayrow.get("meals") or [] if isinstance(dayrow, dict) else []
            if stime and meals is not None:
                start_min = int(stime[:2]) * 60 + int(stime[3:5])
                pre = []
                for m in meals:
                    t = str(m[0])
                    try:
                        mmin = int(t[:2]) * 60 + int(t[3:5])
                    except Exception:
                        continue
                    if 0 <= (start_min - mmin) <= 240:
                        pre.append(m)
                last = max(pre, key=lambda m: str(m[0])) if pre else None
                hrs_before = None
                if last:
                    lmin = int(str(last[0])[:2]) * 60 + int(str(last[0])[3:5])
                    hrs_before = round((start_min - lmin) / 60, 1)
                r["pre_workout_fuel"] = {
                    "window": "4h before start",
                    "kcal": round(sum(m[2] for m in pre)),
                    "carbs_g": round(sum(m[4] for m in pre)),
                    "protein_g": round(sum(m[3] for m in pre)),
                    "fat_g": round(sum(m[5] for m in pre)),
                    "fasted": len(pre) == 0,
                    "last_meal_before": (f"{last[0]} {last[1]}" if last else None),
                    "hours_before_last_meal": hrs_before}
        except Exception:
            pass
    return r


def _body_scans():
    """Body-composition scans with fatMass, sorted oldest->newest: date/fatMass/leanMass/w/source."""
    if not BODYMETRICS_DS:
        return []
    try:
        rows = _notion_query_all(BODYMETRICS_DS)
    except Exception as e:
        raise RuntimeError(f"bodymetrics-read-failed: {e}")
    out = []
    for row in rows:
        p = row.get("properties", {})

        def num(k):
            return (p.get(k) or {}).get("number")

        dt = ((p.get("date") or {}).get("date") or {}).get("start")
        src = (((p.get("source") or {}).get("select")) or {}).get("name")
        cond = (((p.get("condition") or {}).get("select")) or {}).get("name")
        fm = num("fatMass")
        if dt and fm is not None:
            out.append({"date": dt, "fatMass": fm, "leanMass": num("leanMass"),
                        "w": num("w"), "source": src, "condition": cond,
                        "visceral": num("visceral"), "smm": num("smm"), "score": num("score")})
    out.sort(key=lambda x: x["date"])
    return out


@mcp.tool()
def calibrate_report(days: int = 14) -> dict:
    """Everything the 'calibrate' routine needs in ONE call: logging coverage, cumulative deficit, weigh-in trend, expected vs actual weight change, and the estimation bias (kcal/day). Coach: check coverage_ok, announce the bias, write it to the CALIBRATION line in Config."""
    from datetime import date as _d, timedelta as _td

    def _cum_deficit(s, e):
        rows = foodlog_get_range(s, e)
        if isinstance(rows, dict):
            return None, None, None
        # coverage for CALIBRATION = days that actually have a usable deficit_actual (a kcal-only day
        # with no TDEE contributes 0 to the sum, so it must not count as covered).
        defs = [r.get("deficit_actual") for r in rows if r.get("deficit_actual") is not None]
        return round(sum(defs)), len(defs), rows

    # --- Preferred: InBody/body-scan fat-mass calibration (same source, latest pair) ---
    try:
        scans = _body_scans()
    except Exception as e:
        return {"error": str(e), "note": "body-scan read failed — cannot calibrate from InBody; not falling back silently (READ unknown != empty)"}

    def _clean(s):
        # untagged (old scans) or morning-fasted = trustworthy for a trend line
        return s.get("condition") in (None, "", "morning-fasted")

    if len(scans) >= 2:
        # prefer the latest CLEAN scan, paired with the latest prior clean same-source scan
        pool = [s for s in scans if _clean(s)]
        latest = pool[-1] if len(pool) >= 2 else scans[-1]
        prior = next((s for s in reversed([x for x in (pool if len(pool) >= 2 else scans)[:-1]
                                           if x["date"] < latest["date"]])
                      if s["source"] == latest["source"]), None)
        if prior:
            s0, s1 = prior["date"], latest["date"]
            span = max(1, (_d.fromisoformat(s1) - _d.fromisoformat(s0)).days)
            # a morning-fasted scan on s1 reflects energy balance THROUGH the day before s1
            # (s1's own food/TDEE happens after the scan) — exclude s1 from the deficit window.
            e_def = (_d.fromisoformat(s1) - _td(days=1)).isoformat()
            cum, nlog, _ = _cum_deficit(s0, e_def)
            if cum is not None:
                need = max(1, round(span * 0.8))
                pred_fat = round(-cum / 7700, 2)
                actual_fat = round(latest["fatMass"] - prior["fatMass"], 2)
                lean = (round(latest["leanMass"] - prior["leanMass"], 2)
                        if latest.get("leanMass") is not None and prior.get("leanMass") is not None else None)
                _both_clean = _clean(latest) and _clean(prior)
                out = {"method": f"body-composition ({latest['source']}) fat-mass — most reliable",
                       "conditions": [prior.get("condition"), latest.get("condition")],
                       "condition_note": ("both morning-fasted/clean — trust this" if _both_clean
                                          else "scans taken under different/unknown conditions — treat bias as approximate; standardize to morning-fasted"),
                       "visceral_change": (round(latest["visceral"] - prior["visceral"], 1)
                                           if latest.get("visceral") is not None and prior.get("visceral") is not None else None),
                       "window": f"{s0}..{s1}", "span_days": span,
                       "days_with_deficit": nlog, "days_required": need,
                       "coverage_ok": nlog >= need,
                       "cumulative_deficit_kcal": cum,
                       "predicted_fat_loss_kg": pred_fat,
                       "actual_fat_loss_kg": actual_fat,
                       "lean_mass_change_kg": lean,
                       "bias_kcal_per_day": round((actual_fat - pred_fat) * 7700 / span),
                       "bias_meaning": "positive = real intake ~that many kcal/day HIGHER than logged (or TDEE lower); add to future estimates. Near 0 = logging accurate.",
                       "muscle_note": ("lean mass preserved/gained — good" if (lean is None or lean >= -0.3)
                                       else "lean mass dropping — deficit may be too aggressive; eat more / more protein")}
                return out

    # --- Fallback: scale weigh-ins over the last `days` (noisier: water/glycogen) ---
    today = _today_local()
    start = (today - _td(days=days - 1)).isoformat()
    end = today.isoformat()
    cum, nlog, rows = _cum_deficit(start, end)
    if cum is None:
        return {"error": "could not read FoodLog"}
    out = {"method": "scale weigh-ins — approximate (weight includes water/glycogen; use an InBody scan for a reliable read)",
           "window": f"{start}..{end}",
           "days_with_deficit": nlog, "days_required": max(1, round(days * 0.8)),
           "coverage_ok": nlog >= round(days * 0.8),
           "cumulative_deficit_kcal": cum,
           "expected_weight_change_kg": round(-cum / 7700, 2)}

    def f(g):
        return {"points": _weights_kg(g.get_weigh_ins(start, end))}

    r = call(lambda g: lambda: f(g))
    pts = r.get("points", []) if isinstance(r, dict) else []
    half = len(pts) // 2 if len(pts) >= 2 else 0
    if half:
        first, last = _avg([p[1] for p in pts[:half]]), _avg([p[1] for p in pts[half:]])
        actual = round(last - first, 2)
        out["weight"] = {"points": len(pts), "first_half_avg": first,
                         "last_half_avg": last, "actual_change_kg": actual}
        out["bias_kcal_per_day"] = round((actual - out["expected_weight_change_kg"]) * 7700 / days)
        out["bias_meaning"] = "positive = real intake ~that many kcal/day HIGHER than logged; add to future estimates. NOTE: scale is noisy — confirm with an InBody scan before trusting a large bias."
    else:
        out["weight"] = {"points": len(pts), "note": "not enough weigh-ins for a trend"}
    return out


@mcp.tool()
def get_today() -> dict:
    """The server's CURRENT date + time in the user's timezone. ALWAYS call this to anchor any dated
    action — logging a meal/workout, resolving 'today/yesterday/Monday', a weekly range — and NEVER
    assume today's date from chat memory (it drifts, so meals get filed to the wrong day). Returns
    the date, the D[N] program-day label, weekday, and local time."""
    from datetime import datetime, date as _date
    from zoneinfo import ZoneInfo
    tz = os.environ.get("TZ_NAME", "Asia/Bangkok")
    now = datetime.now(ZoneInfo(tz))
    d = now.date()
    label = d.isoformat()
    d1 = os.environ.get("D1_DATE", "")
    if d1:
        try:
            label = f"D{(d - _date.fromisoformat(d1)).days + 1} | {d.isoformat()}"
        except Exception:
            pass
    return {"date": d.isoformat(), "day_label": label,
            "weekday": now.strftime("%A"), "time": now.strftime("%H:%M"), "tz": tz}


@mcp.tool()
def get_config() -> str:
    """The user's Config page (profile, kcal/macro targets, carb tiers, calibration, common labels, training phase) as plain text — served fast from this server with a 10-min cache. Use this instead of fetching Config through the Notion connector."""
    pid = os.environ.get("CONFIG_PAGE_ID", "")
    if not pid:
        return "CONFIG_PAGE_ID is not set on this server — fetch the Config page via the Notion connector instead."
    c = _cget(("config",))
    if c is not None:
        _bump("get_config", c)[2] += 1
        return c
    try:
        r = _notion("GET", f"/blocks/{pid}/children?page_size=100", None, "2022-06-28")
        lines = []
        for b in r.get("results", []):
            t = b.get("type", "")
            rt = (b.get(t) or {}).get("rich_text") or []
            txt = "".join(x.get("plain_text", "") for x in rt)
            if txt:
                lines.append(txt)
        out = "\n".join(lines) or "(Config page is empty)"
    except Exception as e:
        return f"config fetch failed: {e}"
    _cput(("config",), out, 600)
    _bump("get_config", out)
    return out


def _foodlib_all():
    """All FoodLib entries (small table) as dicts incl. page_id — for smart in-code matching + dedup."""
    ds = os.environ.get("NOTION_FOODLIB_DS", "")
    if not ds:
        return None
    rows = _notion_query_all(ds)
    out = []
    for row in rows:
        p = row.get("properties", {})

        def num(k):
            return (p.get(k) or {}).get("number")

        def txt(k):
            rt = (p.get(k) or {}).get("rich_text") or []
            return "".join(t.get("plain_text", "") for t in rt) or None

        title = (p.get("name") or {}).get("title") or []
        out.append({"page_id": row["id"],
                    "name": "".join(t.get("plain_text", "") for t in title),
                    "serving": txt("serving"), "kcal": num("kcal"), "p": num("p"),
                    "c": num("c"), "f": num("f"), "notes": txt("notes")})
    return out


def _fl_tokens(s):
    for ch in ("\u2014", "-", "/", "(", ")", ","):
        s = s.replace(ch, " ")
    return [t for t in s.lower().split() if len(t) >= 2]


def _fl_score(name, ql, qtokens):
    n = (name or "").lower()
    if n == ql:
        return 100
    s = 0
    if ql and ql in n:
        s += 50
    if n and n in ql:
        s += 40
    for t in qtokens:
        if t in n:
            s += 10
    return s


@mcp.tool()
def foodlib_find(query: str) -> list | dict:
    """Search the user's FoodLib (personal food database) — smart, case-insensitive, cross-language
    ranked match (exact > contains > shared words), max 10, each with its `page_id`. Returns stored
    serving/kcal/macros to reuse for a repeated food. ALWAYS call this before saving a food, then pass
    the matched `page_id` to `foodlib_upsert` to UPDATE it instead of creating a duplicate. Empty list =
    not in the library yet."""
    ds = os.environ.get("NOTION_FOODLIB_DS", "")
    if not ds:
        return {"error": "NOTION_FOODLIB_DS is not set on this server — search FoodLib via the Notion connector instead."}
    q = (query or "").strip()
    ql = q.lower()
    ck = ("foodlib", ql)
    c = _cget(ck)
    if c is not None:
        _bump("foodlib_find", c)[2] += 1
        return c
    try:
        allf = _foodlib_all()
    except Exception:
        return {"error": "FoodLib query failed"}
    if allf is None:
        return {"error": "NOTION_FOODLIB_DS is not set on this server — search FoodLib via the Notion connector instead."}
    qtokens = _fl_tokens(q)
    scored = sorted(((e, _fl_score(e["name"], ql, qtokens)) for e in allf), key=lambda x: x[1], reverse=True)
    out = [dict(e) for e, sc in scored if sc > 0][:10]
    _cput(ck, out, 600)
    _bump("foodlib_find", out)
    return out


@mcp.tool()
def foodlib_upsert(name: str, kcal: float | None = None, p: float | None = None,
                   c: float | None = None, f: float | None = None,
                   serving: str = "", notes: str = "", page_id: str = "") -> dict:
    """Add or UPDATE a FoodLib entry, deduped by name so the library never gets duplicate foods. Pass
    `page_id` (from foodlib_find) to update a specific entry precisely; otherwise the server matches an
    existing entry by EXACT name (case-insensitive) and updates it, or creates a new one if none exists.
    Naming standard: '<brand> <product> <size>' for packaged, '<dish> \u2014 <place/\u0e17\u0e31\u0e48\u0e27\u0e44\u0e1b>' for dishes (core
    name first so search finds it). Only provided fields are written. On CREATE the response includes
    `similar_existing` (near-name matches) so you can reuse one instead of duplicating."""
    ds = os.environ.get("NOTION_FOODLIB_DS", "")
    if not ds:
        return {"error": "NOTION_FOODLIB_DS is not set on this server"}
    name = (name or "").strip()
    if not name:
        return {"error": "name required"}
    props = {"name": {"title": [{"text": {"content": name[:200]}}]}}
    for k, v in (("kcal", kcal), ("p", p), ("c", c), ("f", f)):
        if v is not None:
            props[k] = {"number": v}
    if serving:
        props["serving"] = {"rich_text": [{"text": {"content": serving[:300]}}]}
    if notes:
        props["notes"] = {"rich_text": [{"text": {"content": notes[:1500]}}]}
    try:
        allf = _foodlib_all() or []
    except Exception as e:
        return {"error": f"FoodLib read failed: {e}"}
    nl = name.lower()
    target = page_id or None
    similar = []
    if not target:
        for e in allf:
            if (e["name"] or "").strip().lower() == nl:
                target = e["page_id"]
                break
        similar = [e["name"] for e in allf
                   if e["page_id"] != target and e["name"]
                   and (nl in e["name"].lower() or e["name"].lower() in nl)][:5]
    try:
        if target:
            _notion_write("PATCH", "/pages/" + target, {"properties": props})
            res = {"status": "updated", "name": name, "page_id": target}
        else:
            try:
                r = _notion("POST", "/pages", {"parent": {"database_id": ds}, "properties": props}, "2022-06-28")
            except Exception:
                r = _notion("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds}, "properties": props}, "2025-09-03")
            res = {"status": "created", "name": name, "page_id": r.get("id")}
            if similar:
                res["similar_existing"] = similar
    except Exception as e:
        return {"error": str(e)}
    for _k in [k for k in list(_call_cache) if isinstance(k, tuple) and k and k[0] == "foodlib"]:
        _call_cache.pop(_k, None)
    return res


@mcp.tool()
def exercise_find(query: str) -> list | dict:
    """Search the user's ExerciseLib by exercise/machine name (contains match, max 10). Returns the
    canonical name + muscle_group + default_load + notes, so a loose spoken name ("เครื่องดันอก")
    resolves to a known exercise and its muscle group when logging weights. Empty list = not saved yet."""
    ds = os.environ.get("NOTION_EXERCISELIB_DS", "")
    if not ds:
        return {"error": "NOTION_EXERCISELIB_DS is not set on this server — search ExerciseLib via the Notion connector instead."}
    q = query.strip()
    ck = ("exlib", q.lower())
    c = _cget(ck)
    if c is not None:
        _bump("exercise_find", c)[2] += 1
        return c

    def _q(term):
        flt = {"filter": {"property": "name", "title": {"contains": term}}, "page_size": 10}
        try:
            try:
                return _notion("POST", f"/databases/{ds}/query", flt, "2022-06-28")
            except Exception:
                return _notion("POST", f"/data_sources/{ds}/query", flt, "2025-09-03")
        except Exception:
            return None
    r = _q(q)
    if r is None:
        return {"error": "ExerciseLib query failed"}
    if not r.get("results"):
        for w in sorted((w for w in q.split() if len(w) >= 3), key=len, reverse=True):
            rr = _q(w)
            if rr and rr.get("results"):
                r = rr
                break
    out = []
    for row in r.get("results", []):
        p = row.get("properties", {})

        def num(k):
            return (p.get(k) or {}).get("number")

        def txt(k):
            rt = (p.get(k) or {}).get("rich_text") or []
            return "".join(t.get("plain_text", "") for t in rt) or None

        def sel(k):
            return (((p.get(k) or {}).get("select")) or {}).get("name")

        title = (p.get("name") or {}).get("title") or []
        out.append({"name": "".join(t.get("plain_text", "") for t in title),
                    "muscle_group": sel("muscle_group"), "default_load": num("default_load"),
                    "notes": txt("notes")})
    _cput(ck, out, 600)
    _bump("exercise_find", out)
    return out


_playbook_cache = {"text": "", "ts": 0.0}


_PB_ONDEMAND = ("post-workout", "weekly summary", "body scans", "alcohol", "injury", "exercise", "weight training", "training plan", "personal baselines", "coach me today", "progress check", "coaching brain")


def _pb_fetch():
    import time
    import urllib.request as _u
    url = os.environ.get("PLAYBOOK_URL", "")
    if not url:
        return "No PLAYBOOK_URL configured on the server."
    now = time.time()
    if _playbook_cache["text"] and now - _playbook_cache["ts"] < 900:
        return _playbook_cache["text"]
    try:
        with _u.urlopen(url, timeout=10) as r:
            t = r.read().decode("utf-8")
        _playbook_cache["text"] = t
        _playbook_cache["ts"] = now
        return t
    except Exception as e:
        return _playbook_cache["text"] or f"playbook fetch failed: {e}"


@mcp.tool()
def get_playbook(section: str = "") -> str:
    """The latest coaching rules. Call once (no args) at the start of any food/training/coaching conversation: returns the core rules plus a list of on-demand sections. The moment on-demand topics come up, call again with section="<name>" (or several at once: section="post-workout, coaching brain") to get those rules in one call."""
    text = _pb_fetch()
    if "\n## " not in text:
        return text
    head, *parts = text.split("\n## ")
    secs = []
    for pt in parts:
        h, _, b = pt.partition("\n")
        secs.append((h.strip(), b))
    if section:
        # accept ONE or MANY sections (comma-separated) in a single call — fewer round-trips
        wanted = [x.strip().lower() for x in section.split(",") if x.strip()]
        out = []
        for w in wanted:
            for h, b in secs:
                if w in h.lower():
                    out.append(f"## {h}\n{b}")
                    break
        if out:
            return "\n\n".join(out)
        return "Section(s) not found. Available: " + " | ".join(h for h, _ in secs)
    core = [head]
    skipped = []
    for h, b in secs:
        if any(k in h.lower() for k in _PB_ONDEMAND):
            skipped.append(h.split(" (")[0])
        else:
            core.append(f"## {h}\n{b}")
    core.append('## On-demand sections (not included above)\nThe moment one of these topics comes up, call get_playbook(section="<name>") and follow it: '
                + " · ".join(skipped))
    return "\n".join(core)


# ---- HTTP wiring -----------------------------------------------------------
SECRET = os.environ.get("MCP_SECRET")
if not SECRET:
    raise RuntimeError("MCP_SECRET must be set — refusing to start with a default secret")

import contextlib


@contextlib.asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        yield


def _widget_targets():
    """kcal_daily + protein floor parsed from the Config text (the coach-side numbers). None if absent."""
    import re as _re
    t = get_config() or ""
    k = _re.search(r"kcal_daily=(\d+)", t)
    pr = _re.search(r"\bp=(\d+)", t)
    return (int(k.group(1)) if k else None, int(pr.group(1)) if pr else None)


def _today_payload(r, kt, pt):
    """Pure: shape one FoodLog day (foodlog_get result) into the widget JSON."""
    kcal = r.get("kcal") or 0
    return {"date": r.get("date"), "day": r.get("day"), "logged": r.get("status") != "no-row",
            "kcal": kcal, "p": r.get("p") or 0, "c": r.get("c") or 0, "f": r.get("f") or 0,
            "kcal_target": kt, "p_target": pt,
            "remaining": (kt - kcal) if kt is not None else None,
            "tdee_est": r.get("tdee_est")}


async def today_widget(request):
    """Read-only today summary for the phone/watch widget (kcal, p, c, f vs target). Behind the WIDGET_KEY path."""
    from starlette.responses import JSONResponse
    r = foodlog_get(day(""))
    if "error" in r:
        return JSONResponse({"error": r["error"]}, status_code=502)
    kt, pt = _widget_targets()
    return JSONResponse(_today_payload(r, kt, pt), headers={"Cache-Control": "no-store"})


_routes = [
        Route("/", lambda r: PlainTextResponse("ok")),
        Route(f"/{SECRET}/closeday", closeday),
        Route(f"/{SECRET}/health", health),
        Route(f"/{SECRET}/stats", lambda r: __import__("starlette.responses", fromlist=["JSONResponse"]).JSONResponse(
            {t: {"calls": v[0], "chars": v[1], "cache_hits": v[2]} for t, v in sorted(_usage.items())})),
        Mount(f"/{SECRET}", app=mcp.streamable_http_app()),
]
if WIDGET_KEY:  # opt-in: only exposed when a separate read-only key is configured
    _routes.append(Route(f"/{WIDGET_KEY}/today", today_widget))
root = Starlette(routes=_routes, lifespan=lifespan)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(root, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
