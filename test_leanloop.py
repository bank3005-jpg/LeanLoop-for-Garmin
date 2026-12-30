"""LeanLoop focused regression suite (run: python3 test_leanloop.py). Mocks Notion/Garmin. No deps."""
import os
from datetime import datetime, timedelta
os.environ.update(dict(MCP_SECRET="t", GARMINTOKENS_B64="d", NOTION_TOKEN="d", WIDGET_KEY="wk-test",
    NOTION_FOODLOG_DS="fl", NOTION_TRAININGLOG_DS="tl", NOTION_BODYMETRICS_DS="bm",
    NOTION_EXERCISELIB_DS="ex", D1_DATE="2025-01-01", TDEE_BASELINE="2000",
    PROGRESS_PAGE_ID="p", TZ_NAME="Asia/Bangkok", CONFIG_PAGE_ID="c",
    PLAYBOOK_URL="file://"+os.path.abspath("playbook.md")))
import main
_orig_log_training=main._log_training; _orig_replace_table=main._replace_table; _orig_call=main.call
P=[0]; F=[]
def ok(n,c):
    P[0]+= 1 if c else 0
    (F.append(n) if not c else None)
    print(("  ok  " if c else " FAIL ")+n)

ok("day() bangkok", len(main.day(""))==10 and main.day("2026-01-01")=="2026-01-01")

def mock_food(children):
    d,w=[],[]
    def _n(m,p,pl,v):
        if m=="DELETE": d.append(p.split("/")[-1]); return {}
        if "query" in p: return {"results":[{"id":"pg","properties":{"kcal":{"number":1}}}]}
        if p.startswith("/blocks/tbl/children") and m=="GET":
            return {"results":[{"type":"table_row","table_row":{"cells":[[{"plain_text":h}] for h in ["เวลา","รายการ","kcal","p","c","f"]]}}]}
        if p.startswith("/blocks/") and m=="GET": return {"results":children}
        if p=="/pages": return {"id":"pg"}
        return {"results":[]}
    main._notion=_n; main._notion_write=lambda m,p,pl:(w.append(pl),{"id":"x"})[1]
    main._find_row=lambda x:{"id":"pg","properties":{"kcal":{"number":1}}}
    return d,w
ch=[{"id":"tbl","type":"table"},{"id":"note","type":"callout"}]
d,w=mock_food(ch); main.foodlog_upsert(kcal=500)
ok("meals=None no block touch", d==[])
d,w=mock_food(ch); main.foodlog_upsert(meals=[])
ok("meals=[] clears table only", d==["tbl"])
d,w=mock_food(ch); main.foodlog_upsert(meals=[["12:00","rice",500,20,60,10]])
ok("meals=[...] deletes only table + writes", d==["tbl"] and any("table" in str(x) for x in w))
ok("non-table blocks preserved", "note" not in d)

base={"results":[{"properties":{"session":{"title":[{"plain_text":"Run"}]},"distance_km":{"number":5.0},"duration":{"rich_text":[{"plain_text":"30:00"}]},"garmin_activity_id":{"rich_text":[{"plain_text":"111"}]}}}]}
made=[]
def _n2(m,p,pl,v):
    if "query" in p: return base
    if p=="/pages": made.append(1); return {"id":"x"}
    return {"results":[]}
main._notion=_n2
ok("diff activityId+close duration NOT dup", main._log_training("2026-08-10",[{"activityId":222,"activityName":"Weights","activityType":{"typeKey":"strength_training"},"duration":1840,"distance":0,"calories":300}])["created"]==1)
made.clear()
ok("same activityId IS dup", main._log_training("2026-08-10",[{"activityId":111,"activityName":"R2","activityType":{"typeKey":"running"},"duration":1800,"distance":5000,"calories":400}])["created"]==0)
ok("fallback other", main._tl_type({"activityType":{"typeKey":"yoga"}})=="other")
ok("strength->weights", main._tl_type({"activityType":{"typeKey":"strength_training"}})=="weights")

ok("contains_error nested", main._contains_error({"a":{"error":"x"}}) is True)
ok("contains_error clean", main._contains_error({"a":1,"b":[{"c":2}]}) is False)

pages=[{"results":[{"id":1}],"has_more":True,"next_cursor":"c"},{"results":[{"id":2}],"has_more":False}]
i=[0]
main._notion=lambda m,p,pl,v: pages[i.__setitem__(0,i[0]+1) or i[0]-1]
ok("pagination follows has_more", [x["id"] for x in main._notion_query_all("ds")]==[1,2])

main._notion=lambda m,p,pl,v:{"results":[]} if "query" in p else {"id":"w"}
main._notion_write=lambda m,p,pl:{"id":"x"}
ok("weightlog lazy saves", main.weightlog_upsert(session="Pull",lifts=[["Deadlift"]])["status"]=="saved")
ok("weightlog empty=cleared", main.weightlog_upsert(session="Pull",lifts=[])["status"]=="lifts-cleared")
r=main.weightlog_upsert(page_id="exact",session="Push",lifts=[["Bench",60,4,8]])
ok("weightlog page_id + volume", r["page_id"]=="exact" and r["total_volume"]==1920)
_gt=main.get_today()
ok("get_today: date + D-label + weekday + time", isinstance(_gt,dict) and "date" in _gt and _gt["day_label"].startswith("D") and "weekday" in _gt and "time" in _gt)

def _tl(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"w1","properties":{"session":{"title":[{"plain_text":"Push"}]},"type":{"select":{"name":"weights"}},"date":{"date":{"start":"2026-08-10"}}}}],"has_more":False}
    if p.startswith("/blocks/w1") and m=="GET": return {"results":[{"id":"t","type":"table"}]}
    if p.startswith("/blocks/t") and m=="GET": return {"results":[
        {"type":"table_row","table_row":{"cells":[[{"plain_text":"ท่า"}],[{"plain_text":"นน(kg)"}],[{"plain_text":"เซ็ต×ครั้ง"}],[{"plain_text":"volume"}],[{"plain_text":"e1RM"}]]}},
        {"type":"table_row","table_row":{"cells":[[{"plain_text":"Bench"}],[{"plain_text":"60"}],[{"plain_text":"4×8"}],[{"plain_text":"1920"}],[{"plain_text":"76"}]]}}]}
    return {"results":[]}
main._notion=_tl
ok("traininglog_read lift table", main.traininglog_read("2026-08-10",type="weights")[0]["lifts"]==[["Bench",60.0,4.0,8.0,None]])

class G:
    def get_sleep_data(s,d): return {"dailySleepDTO":{"sleepScores":{"overall":{"value":68}},"sleepTimeSeconds":20031},"avgOvernightHrv":51,"restingHeartRate":48,"bodyBatteryChange":56}
    def get_training_readiness(s,d): return [{"score":72}]
main.client=lambda:G()
ok("recovery props non-None", main._recovery_props("2026-08-10")["sleep_score"]=={"number":68})
class Gf:
    def get_sleep_data(s,d): raise RuntimeError("down")
    def get_training_readiness(s,d): raise RuntimeError("down")
main.client=lambda:Gf()
ok("recovery tolerant", main._recovery_props("2026-08-10")=={})

t0=datetime(2026,8,10,7,0,0)
rows=[{"timestamp":t0+timedelta(seconds=s)} for s in [0,1,2,302,303,304,305,306,307,308]]
ok("moving-time split != naive under pause", main._moving_time_split(rows)!=len(rows)//2)

# ---- 2nd-audit fixes ----
main._call_cache.clear()
def _fr(aid):
    tt=datetime(2026,8,10,7,0,0); vv=100 if aid=="A" else 200
    return [{"timestamp":tt+timedelta(seconds=s),"heart_rate":vv} for s in range(300)]
main._fit_records=_fr; main._garmin="x"; main.client=lambda:object()
_rA=main.get_activity_stream("A"); _rB=main.get_activity_stream("B")
ok("cache: stream A != B (no key collision)", _rA["points"][0]["heart_rate"]!=_rB["points"][0]["heart_rate"])
ok("cache: same args = hit", main.get_activity_stream("A")["points"][0]["heart_rate"]==100)
ok("slim keeps downsampled stream (<=40 pts)", len(_rA["points"])<=40 and isinstance(main.slim(_rA)["points"],list))
main._notion=lambda m,p,pl,v:{"results":[]} if "query" in p else {"id":"w"}
main._notion_write=lambda m,p,pl:{"id":"x"}
_seen=[]; main._replace_table=lambda bid,tb,header=None:_seen.append(("clear" if tb is None else "write",header))
ok("weightlog None = table untouched", main.weightlog_upsert(session="P",lifts=None)["status"].startswith("session-row"))
_seen.clear()
ok("weightlog [] = cleared with lift header", main.weightlog_upsert(session="P",lifts=[])["status"]=="lifts-cleared" and _seen==[("clear",main._LIFT_HEADERS)])
ok("body_battery_change (not body_battery) in REC_KEYS", "body_battery_change" in main._REC_KEYS and "body_battery" not in main._REC_KEYS)


# ---- round-3: read-side table ownership + backward-safe ----
def _RR(cells): return {"type":"table_row","table_row":{"cells":[[{"plain_text":str(c)}] for c in cells]}}
def _rd_mock(m,p,pl,v):
    if p.startswith("/blocks/pg/children"): return {"results":[{"id":"tu","type":"table"},{"id":"tm","type":"table"}]}
    if "/tu/" in p: return {"results":[_RR(["date","mood"]),_RR(["1/1","ok"])]}
    if "/tm/" in p: return {"results":[_RR(["เวลา","รายการ","kcal","p","c","f"]),_RR(["12:00","rice",500,20,60,10])]}
    return {"results":[]}
main._notion=_rd_mock
ok("_parse_meals picks meal table by header (skips user table)", main._parse_meals("pg")==[["12:00","rice",500.0,20.0,60.0,10.0]])
main._notion=lambda m,p,pl,v: {"results":[{"id":"tu","type":"table"}]} if p.startswith("/blocks/pg/children") else ({"results":[_RR(["date","mood"])]} if "/tu/" in p else {"results":[]})
ok("_parse_meals returns [] when only a user table exists", main._parse_meals("pg")==[])
# backward-safe: _log_training retries create without garmin_activity_id
_c=[]
def _bt(m,p,pl,v):
    if "query" in p: return {"results":[]}
    if p=="/pages":
        if "garmin_activity_id" in pl.get("properties",{}): raise RuntimeError("400 unknown property")
        _c.append(1); return {"id":"x"}
    return {"results":[]}
main._notion=_bt
ok("training create falls back without garmin_activity_id (old schema)", main._log_training("2026-08-10",[{"activityId":9,"activityName":"R","activityType":{"typeKey":"running"},"duration":1800,"distance":5000,"calories":400}])["created"]==1)
# backward-safe: close-day writes core even if recovery columns missing
_w=[]
def _bw(m,p,pl):
    pr=pl.get("properties",{})
    if any(k in pr for k in ("sleep_score","readiness","hrv")): raise RuntimeError("400 unknown property")
    _w.append([k for k in ("tdee_est","sync") if k in pr]); return {"id":"x"}
main._notion=lambda m,p,pl,v:{"results":[{"id":"pg","properties":{"kcal":{"number":2000}}}]} if "query" in p else {"results":[]}
main._notion_write=_bw
main._find_row=lambda d:{"id":"pg","properties":{"kcal":{"number":2000}}}
main._log_training=lambda d,a:{"created":0,"failed":0}
class _C:
    def get_activities_by_date(s,a,b): return []
    def get_stats(s,d): return {"totalKilocalories":2800}
    def get_sleep_data(s,d): return {"dailySleepDTO":{"sleepScores":{"overall":{"value":70}},"sleepTimeSeconds":25000},"avgOvernightHrv":50,"restingHeartRate":48,"bodyBatteryChange":60}
    def get_training_readiness(s,d): return [{"score":75}]
main.client=lambda:_C()
_r=main._close_one("2026-08-09")
ok("close-day writes core TDEE/sync even if recovery cols missing", _r["status"]=="updated" and _w==[["tdee_est","sync"]])

def _lift_rd(m,p,pl,v):
    if p.startswith("/blocks/pg2/children"): return {"results":[{"id":"tu","type":"table"},{"id":"tl","type":"table"}]}
    if "/tu/" in p: return {"results":[_RR(["date","note"]),_RR(["1/1","x"])]}
    if "/tl/" in p: return {"results":[_RR(["ท่า","นน(kg)","เซ็ต×ครั้ง","volume","e1RM"]),_RR(["Bench","60","4×8","1920","76"])]}
    return {"results":[]}
main._notion=_lift_rd
ok("_parse_lift_table picks lift table by header (skips user table)", main._parse_lift_table("pg2")==[["Bench",60.0,4.0,8.0,None]])

# ---- B: RIR (5th element) round-trip ----
def _lift_rir(m,p,pl,v):
    if p.startswith("/blocks/pgr/children"): return {"results":[{"id":"tl","type":"table"}]}
    if "/tl/" in p: return {"results":[_RR(main._LIFT_HEADER),_RR(["Bench","60","4×8","2","1920","76"])]}
    return {"results":[]}
main._notion=_lift_rir; main._call_cache.clear()
ok("B _parse_lift_table reads RIR from 6-col table", main._parse_lift_table("pgr")==[["Bench",60.0,4.0,8.0,2.0]])
main._notion=lambda mth,p,pl,v:{"results":[]}; main._notion_write=lambda mth,p,pl:{"id":"x"}; main._call_cache.clear()
ok("B weightlog accepts RIR 5th (volume unaffected)", main.weightlog_upsert(page_id="exact",session="Push",lifts=[["Bench",60,4,8,2]])["total_volume"]==1920)


# ================= FINAL Hardening Patch regression =================
# ---- P1-1: training logging must never fail silently ----
def _qfail(m,p,pl,v):
    if "query" in p: raise RuntimeError("boom")
    return {"results":[]}
main._log_training=_orig_log_training
main._notion=_qfail
_r=main._log_training("2026-08-10",[{"activityId":1,"activityName":"R","activityType":{"typeKey":"running"},"duration":1800,"distance":5000,"calories":400}])
ok("P1-1 training query fail = truthful, not 0/0 success", _r["created"]==0 and _r["failed"]==1 and "error" in _r)
def _okq(m,p,pl,v): return {"results":[]}
main._notion=_okq
ok("P1-1 genuine no-activity day still clean 0/0", main._log_training("2026-08-10",[])=={"created":0,"failed":0})

# ---- P1-2: table replacement is data-safe ----
_del=[]
def _af_notion(m,p,pl,v):
    if m=="DELETE": _del.append(p); return {}
    if p.endswith("/children?page_size=100"): return {"results":[{"id":"tbl","type":"table"}]}
    if "/children?page_size=1" in p: return {"results":[_RR(main._MEAL_HEADER)]}
    return {"results":[]}
def _af_write(m,p,pl): raise RuntimeError("append failed")
main._replace_table=_orig_replace_table
main._notion=_af_notion; main._notion_write=_af_write
try:
    main._replace_table("bid", {"object":"block","type":"table","table":{}}, header=main._MEAL_HEADER); _raised=False
except Exception: _raised=True
ok("P1-2 append-fail propagates + old table NOT deleted (data safe)", _raised and _del==[])

def _newest(m,p,pl,v):
    if p.startswith("/blocks/pg/children"): return {"results":[{"id":"tm1","type":"table"},{"id":"tm2","type":"table"}]}
    if "/tm1/" in p: return {"results":[_RR(["เวลา","รายการ","kcal","p","c","f"]),_RR(["08:00","old",100,1,1,1])]}
    if "/tm2/" in p: return {"results":[_RR(["เวลา","รายการ","kcal","p","c","f"]),_RR(["12:00","new",500,20,60,10])]}
    return {"results":[]}
main._notion=_newest
ok("P1-2 _parse_meals prefers NEWEST matching table (stale dup safe)", main._parse_meals("pg")==[["12:00","new",500.0,20.0,60.0,10.0]])

def _rt_fail(bid,tb,header=None): raise RuntimeError("delete failed")
main._replace_table=_rt_fail
main._notion=lambda m,p,pl,v:{"results":[]} if "query" in p else {"id":"w"}
main._notion_write=lambda m,p,pl:{"id":"x"}
_r=main.weightlog_upsert(page_id="x1",session="Pull",lifts=[])
ok("P1-2 lifts=[] delete failure = NOT lifts-cleared", _r["status"]=="clear-failed" and "error" in _r)

# ---- P1-3: calibration correctness ----
main._body_scans=lambda:[]
main.call=lambda *a,**k:{"points":[]}
main.foodlog_get_range=lambda s,e:[{"kcal":1500,"deficit_actual":500},{"kcal":1600,"deficit_actual":400},{"kcal":1400}]
_r=main.calibrate_report(days=14)
ok("P1-3 coverage counts deficit-days not kcal-days", _r["days_with_deficit"]==2)

_rng=[]
def _fgr(s,e): _rng.append((s,e)); return [{"kcal":1,"deficit_actual":-500} for _ in range(14)]
main.foodlog_get_range=_fgr
main._body_scans=lambda:[
  {"date":"2026-08-01","fatMass":20.0,"leanMass":55.0,"w":80.0,"source":"InBody","condition":"morning-fasted","visceral":8,"smm":30,"score":80},
  {"date":"2026-08-15","fatMass":19.0,"leanMass":55.0,"w":79.0,"source":"InBody","condition":"morning-fasted","visceral":8,"smm":30,"score":81}]
_r=main.calibrate_report()
ok("P1-3 scan-pair deficit window excludes s1 (off-by-one)", _r.get("span_days")==14 and bool(_rng) and _rng[-1]==("2026-08-01","2026-08-14"))

# ---- F2: body-scan read failure must fail-visible (READ unknown != empty) ----
def _bs_fail(): raise RuntimeError("bodymetrics down")
main._body_scans=_bs_fail
_r=main.calibrate_report()
ok("F2 body-scan read failure -> error surfaced (no silent scale fallback)", isinstance(_r,dict) and "error" in _r)

# ---- P1-4A: analyze_activity.session carries RPE/feel when present ----
main.call=_orig_call; main._call_cache.clear()
class _GA:
    def get_activities(s,a,b): return [{"activityId":"77","activityType":{"typeKey":"running"},"duration":1800,"distance":5000}]
    def get_activity(s,aid): return {"activityId":"77","activityName":"Run","activityType":{"typeKey":"running"},"duration":1800,"distance":5000,"averageHR":150,"directWorkoutRpe":70,"directWorkoutFeel":75}
    def get_activity_splits(s,aid): return {"lapDTOs":[]}
    def get_activity_hr_in_timezones(s,aid): return []
    def get_activities_by_date(s,*a): return []
main.client=lambda:_GA(); main._fit_records=lambda aid:[]
_r=main.analyze_activity()
ok("P1-4A analyze_activity.session carries RPE/feel when Garmin has them", _r["session"].get("directWorkoutRpe")==70 and _r["session"].get("directWorkoutFeel")==75)

# release-blocker: get_activity() is NESTED — flat list item stays canonical meta, detail only enriches RPE/feel
main.call=_orig_call; main._call_cache.clear()
class _GN:
    def get_activities(s,a,b): return [{"activityId":77,"activityName":"Run","activityType":{"typeKey":"running"},"startTimeLocal":"2026-08-10T07:00:00","duration":1800,"distance":5000,"averageHR":150}]
    def get_activity(s,aid): return {"activityId":77,"activityName":"Run","activityTypeDTO":{"typeKey":"running"},"summaryDTO":{"startTimeLocal":"2026-08-10T07:00:00","duration":1800,"distance":5000,"averageHR":150,"directWorkoutRpe":70,"directWorkoutFeel":75}}
    def get_activity_splits(s,aid): return {"lapDTOs":[]}
    def get_activity_hr_in_timezones(s,aid): return []
    def get_activities_by_date(s,*a): return []
main.client=lambda:_GN(); main._fit_records=lambda aid:[]
_ss=main.analyze_activity()["session"]
ok("blocker: nested get_activity -> flat meta preserved + RPE/feel from summaryDTO",
   _ss.get("activityId")==77 and _ss.get("distance")==5000 and _ss.get("duration")==1800
   and _ss.get("averageHR")==150 and _ss.get("typeKey")=="running"
   and _ss.get("directWorkoutRpe")==70 and _ss.get("directWorkoutFeel")==75)

# ================= FINAL FINAL: table CLEAR truthfulness =================
# Test 1 — Food CLEAR discovery failure -> NOT a false success
main._replace_table=_orig_replace_table
def _clr_fail(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"pg","properties":{"kcal":{"number":1}}}]}
    if m=="GET" and "/children" in p: raise RuntimeError("children read down")
    return {"results":[]}
main._notion=_clr_fail; main._notion_write=lambda m,p,pl:{"id":"x"}
main._find_row=lambda d:{"id":"pg","properties":{"kcal":{"number":1}}}
# an intentional clear now carries allow_remove (the loss-guard owns the un-flagged case);
# what this still proves is that a FAILED clear never reports success.
_r=main.foodlog_upsert(meals=[], allow_remove=True)
ok("FF food CLEAR discovery-fail = top-level error, not cleared", "error" in _r and _r.get("status")=="partial-failure")

# Test 2 — Weight CLEAR discovery failure -> clear-failed (never lifts-cleared)
main._replace_table=_orig_replace_table
def _wclr_fail(m,p,pl,v):
    if "query" in p: return {"results":[]}
    if m=="GET" and "/children" in p: raise RuntimeError("children down")
    if p=="/pages": return {"id":"w1"}
    return {"results":[]}
main._notion=_wclr_fail; main._notion_write=lambda m,p,pl:{"id":"x"}
_r=main.weightlog_upsert(session="Pull",lifts=[])
ok("FF weight CLEAR discovery-fail = clear-failed (not lifts-cleared)", _r["status"]=="clear-failed" and "error" in _r)

# Test 3 — Meal table rebuild (append) fails -> top-level error
main._replace_table=_orig_replace_table
def _rebuild_ok_get(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"pg","properties":{"kcal":{"number":1}}}]}
    if m=="GET" and "/children" in p: return {"results":[]}
    return {"results":[]}
def _rebuild_fail_write(m,p,pl):
    if "/children" in p: raise RuntimeError("append failed")
    return {"id":"x"}
main._notion=_rebuild_ok_get; main._notion_write=_rebuild_fail_write
main._find_row=lambda d:{"id":"pg","properties":{"kcal":{"number":1}}}
_r=main.foodlog_upsert(meals=[["12:00","rice",500,20,60,10]])
ok("FF meal-table rebuild fail = top-level error (not silent updated)", "error" in _r and _r.get("status")=="partial-failure")

# Test 4 — Normal CLEAR still works (verified owned table deleted)
main._replace_table=_orig_replace_table
_deleted=[]
def _clr_ok(m,p,pl,v):
    if "query" in p: return {"results":[]}
    if m=="GET" and p.endswith("/children?page_size=100"): return {"results":[{"id":"tl","type":"table"}]}
    if m=="GET" and "?page_size=1" in p: return {"results":[_RR(main._LIFT_HEADER)]}
    if m=="DELETE": _deleted.append(p); return {}
    if p=="/pages": return {"id":"w1"}
    return {"results":[]}
main._notion=_clr_ok; main._notion_write=lambda m,p,pl:{"id":"x"}
_r=main.weightlog_upsert(session="Pull",lifts=[])
ok("FF normal CLEAR still works (verified table deleted)", _r["status"]=="lifts-cleared" and len(_deleted)==1)

# LAST verification fix: CLEAR header-verify failure must fail closed
main._replace_table=_orig_replace_table
def _hdr_fail(m,p,pl,v):
    if "query" in p: return {"results":[]}
    if m=="GET" and p.endswith("/children?page_size=100"): return {"results":[{"id":"tl","type":"table"}]}
    if m=="GET" and "?page_size=1" in p: raise RuntimeError("header read down")
    if p=="/pages": return {"id":"w1"}
    return {"results":[]}
main._notion=_hdr_fail; main._notion_write=lambda m,p,pl:{"id":"x"}
_r=main.weightlog_upsert(session="Pull",lifts=[])
ok("FF2 CLEAR header-verify fail = clear-failed (ownership unknown, not lifts-cleared)", _r["status"]=="clear-failed" and "error" in _r)

# ================= FINAL P1: READ UNKNOWN != EMPTY =================
def _thr(msg):
    def _f(m,p,pl,v): raise RuntimeError(msg)
    return _f
# T1 meal page-children read fail -> raise (not [])
def _t1(m,p,pl,v):
    if p.startswith("/blocks/pg/children"): raise RuntimeError("children down")
    return {"results":[]}
main._notion=_t1
try: main._parse_meals("pg"); _r=False
except Exception: _r=True
ok("RP-T1 meal page-children read fail = raise (not [])", _r)
# T2 meal table-rows read fail -> raise
def _t2(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tm","type":"table"}]}
    if "/tm/" in p: raise RuntimeError("rows down")
    return {"results":[]}
main._notion=_t2
try: main._parse_meals("pg"); _r=False
except Exception: _r=True
ok("RP-T2 meal table-rows read fail = raise (not [])", _r)
# T3 malformed meal row -> raise (never partial list)
def _t3(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tm","type":"table"}]}
    if "/tm/" in p: return {"results":[_RR(["เวลา","รายการ","kcal","p","c","f"]),_RR(["12:00","rice","BAD","20","60","10"])]}
    return {"results":[]}
main._notion=_t3
try: main._parse_meals("pg"); _r=False
except Exception: _r=True
ok("RP-T3 malformed meal row = raise (never drops a meal)", _r)
# T4 genuine no meal table (user table only) -> []
def _t4(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tu","type":"table"}]}
    if "/tu/" in p: return {"results":[_RR(["date","mood"]),_RR(["1/1","ok"])]}
    return {"results":[]}
main._notion=_t4
ok("RP-T4 verified no meal table = [] (not error)", main._parse_meals("pg")==[])
# T5 lift page-children read fail -> raise
def _t5(m,p,pl,v):
    if p.startswith("/blocks/pg/children"): raise RuntimeError("down")
    return {"results":[]}
main._notion=_t5
try: main._parse_lift_table("pg"); _r=False
except Exception: _r=True
ok("RP-T5 lift page-children read fail = raise (not [])", _r)
# T6 lift table-rows read fail -> raise
def _t6(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tl","type":"table"}]}
    if "/tl/" in p: raise RuntimeError("rows down")
    return {"results":[]}
main._notion=_t6
try: main._parse_lift_table("pg"); _r=False
except Exception: _r=True
ok("RP-T6 lift table-rows read fail = raise (not [])", _r)
# T7 genuine no lift table -> []
def _t7(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tu","type":"table"}]}
    if "/tu/" in p: return {"results":[_RR(["date","note"]),_RR(["1/1","x"])]}
    return {"results":[]}
main._notion=_t7
ok("RP-T7 verified no lift table = [] (not error)", main._parse_lift_table("pg")==[])
# lazy lift row stays valid (not malformed)
def _tlazy(m,p,pl,v):
    if p.startswith("/blocks/pg/children") and "page_size=50" in p: return {"results":[{"id":"tl","type":"table"}]}
    if "/tl/" in p: return {"results":[_RR(main._LIFT_HEADER),_RR(["Deadlift","-","-","-","-","-"])]}
    return {"results":[]}
main._notion=_tlazy
ok("RP lazy lift row ('-') stays valid, not malformed", main._parse_lift_table("pg")==[["Deadlift",None,None,None,None]])
# E2E foodlog_get meal read fail -> top-level error + meals != []
def _e2e_f(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"pg","properties":{"kcal":{"number":1}}}]}
    if p.startswith("/blocks/pg/children"): raise RuntimeError("down")
    return {"results":[]}
main._notion=_e2e_f
main._find_row=lambda d:{"id":"pg","properties":{"kcal":{"number":1}}}
_r=main.foodlog_get("2026-08-10")
ok("RP-E2E foodlog_get meal read fail = top-level error + meals is None", "error" in _r and _r.get("meals") is None)
# E2E traininglog_read weights lift read fail -> error, never lifts=[]
def _e2e_t(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"w1","properties":{"session":{"title":[{"plain_text":"Push"}]},"type":{"select":{"name":"weights"}},"date":{"date":{"start":"2026-08-10"}}}}],"has_more":False}
    if p.startswith("/blocks/w1/children"): raise RuntimeError("down")
    return {"results":[]}
main._notion=_e2e_t
_r=main.traininglog_read("2026-08-10",type="weights")
ok("RP-E2E traininglog_read lift read fail = error (never lifts=[])", isinstance(_r,dict) and "error" in _r)

# ================= P2 micro-fix: FoodLog read fail must NOT infer fasted =================
main.call=_orig_call; main._call_cache.clear()
class _GAf:
    def get_activities(s,a,b): return [{"activityId":"88","activityType":{"typeKey":"running"},"startTimeLocal":"2026-08-10T07:00:00","duration":1800,"distance":5000,"averageHR":150}]
    def get_activity(s,aid): return {"activityId":"88","activityName":"Run","activityType":{"typeKey":"running"},"startTimeLocal":"2026-08-10T07:00:00","duration":1800,"distance":5000,"averageHR":150}
    def get_activity_splits(s,aid): return {"lapDTOs":[]}
    def get_activity_hr_in_timezones(s,aid): return []
    def get_activities_by_date(s,*a): return []
    def get_sleep_data(s,d): return {}
main.client=lambda:_GAf(); main._fit_records=lambda aid:[]
main.foodlog_get_range=lambda a,b:[]
_orig_fg=main.foodlog_get
# read FAILURE -> pre_workout_fuel_error present, pre_workout_fuel absent, no fasted
main.foodlog_get=lambda d="":{"date":d,"meals":None,"error":"meal-table-read-failed: down"}
_r=main.analyze_activity()
ok("P2 foodlog read fail = pre_workout_fuel_error, never fasted",
   "pre_workout_fuel_error" in _r and "pre_workout_fuel" not in _r)
# verified EMPTY -> fasted=True still correct
main.foodlog_get=lambda d="":{"date":d,"meals":[]}
_r2=main.analyze_activity()
ok("P2 verified-empty meals still -> fasted=True",
   isinstance(_r2.get("pre_workout_fuel"),dict) and _r2["pre_workout_fuel"].get("fasted") is True)
main.foodlog_get=_orig_fg

# foodlog_upsert echoes the FULL saved table (coach can't show only the new meal)
_seen=[]
def _fu(m,p,pl,v):
    if "query" in p: return {"results":[{"id":"pg","properties":{"kcal":{"number":1}}}]}
    return {"results":[]}
main._notion=_fu; main._notion_write=lambda m,p,pl:{"id":"x"}
main._find_row=lambda d:{"id":"pg","properties":{"kcal":{"number":1}}}
main._replace_table=lambda bid,tb,header=None:_seen.append(1)
_r=main.foodlog_upsert(meals=[["12:00","rice",500,20,60,10],["08:00","egg",160,12,2,10]])
ok("foodlog_upsert returns FULL saved table (sorted) + totals",
   isinstance(_r.get("meals"),list) and len(_r["meals"])==2 and _r["meals"][0][0]=="08:00"
   and _r.get("totals",{}).get("kcal")==660)

# ================= FoodLib dedup + smart search =================
os.environ["NOTION_FOODLIB_DS"]="flib"
FL=[{"id":"f1","properties":{"name":{"title":[{"plain_text":"Whey Shake 350ml"}]},"kcal":{"number":190},"p":{"number":35}}},
    {"id":"f2","properties":{"name":{"title":[{"plain_text":"ไข่ต้ม 1 ฟอง"}]},"kcal":{"number":70}}}]
def _fln(m,p,pl,v):
    if "query" in p: return {"results":FL,"has_more":False}
    if p=="/pages": return {"id":"newf"}
    return {"results":[]}
main._notion=_fln; main._notion_write=lambda m,p,pl:{"id":"x"}
main._call_cache.clear()
_r=main.foodlib_find("whey")
ok("foodlib_find case-insensitive finds 'Whey' + page_id", bool(_r) and _r[0].get("page_id")=="f1")
main._call_cache.clear()
ok("foodlib_find thai contains match", (lambda r: bool(r) and r[0]["name"].startswith("ไข่ต้ม"))(main.foodlib_find("ไข่ต้ม")))
main._call_cache.clear()
_r=main.foodlib_upsert(name="Whey Shake 350ml", c=9)
ok("foodlib_upsert exact name = UPDATE (no dup)", _r["status"]=="updated" and _r["page_id"]=="f1")
main._call_cache.clear()
_r=main.foodlib_upsert(name="Totally New Snack 50g", kcal=100)
ok("foodlib_upsert new name = create", _r["status"]=="created" and _r["page_id"]=="newf")
main._call_cache.clear()
_r=main.foodlib_upsert(name="Whey Shake", kcal=190)
ok("foodlib_upsert flags similar_existing (near-dup nudge)", _r["status"]=="created" and "similar_existing" in _r and any("350ml" in s for s in _r["similar_existing"]))
main._call_cache.clear()
_r=main.foodlib_upsert(name="Anything", page_id="f2", kcal=75)
ok("foodlib_upsert page_id = precise update", _r["status"]=="updated" and _r["page_id"]=="f2")

# ================= Phase 1: category tag + cardio de-fragmentation =================
ok("category: weights->weight", main._category("weights")=="weight")
ok("category: tempo->cardio", main._category("tempo")=="cardio" and main._category("walk")=="cardio")
ok("category: hyrox->hiit", main._category("hyrox-sim")=="hiit")
ok("category: unknown->other", main._category("yoga")=="other")
ok("category: non-string input (None/int/list) never crashes", all(isinstance(main._category(v),str) for v in [None,123,[],"",0]))
# fragmented run: warmup 16:00(10m) + main 16:15(30m) + cooldown 16:50(5m) = 1 group; evening 20:00 = 2nd
_A=[{"startTimeLocal":"2026-09-01 16:00:00","duration":600},
    {"startTimeLocal":"2026-09-01 16:15:00","duration":1800},
    {"startTimeLocal":"2026-09-01 16:50:00","duration":300},
    {"startTimeLocal":"2026-09-01 20:00:00","duration":1200}]
ok("group_activities: 4 fragmented acts -> 2 real sessions", len(main._group_activities(_A))==2)
ok("group_activities: different day = separate group",
   len(main._group_activities([{"startTimeLocal":"2026-09-01 16:00:00","duration":600},
                               {"startTimeLocal":"2026-09-02 16:05:00","duration":600}]))==2)
ok("group_activities: unparseable start still kept (not dropped)",
   len(main._group_activities([{"startTimeLocal":None,"duration":0}]))==1)

# ========= Phase 1 regression: category write + graceful degrade (schema missing 'category') =========
_sv_notion, _sv_sub, _sv_rt, _sv_ds = main._notion, main._run_subtype, main._replace_table, main.TRAINING_DS
_P1 = {"has": True, "cap": []}
def _p1_notion(method, path, body=None, ver=None):
    if "/query" in path:
        return {"results": []}
    if path == "/pages":
        pr = body["properties"]
        if ("category" in pr) and (not _P1["has"]):
            raise RuntimeError("category is not a property that exists")
        _P1["cap"].append(dict(pr)); return {"id": "row-fake"}
    return {}
main._notion = _p1_notion; main._run_subtype = lambda aid: None
main._replace_table = lambda *a, **k: None; main.TRAINING_DS = "ds-fake"
_frag = [{"activityId":1,"activityName":"Warmup","activityType":{"typeKey":"walking"},"startTimeLocal":"2026-09-01 06:00:00","duration":300,"distance":500,"calories":30},
         {"activityId":2,"activityName":"Run","activityType":{"typeKey":"running"},"startTimeLocal":"2026-09-01 06:07:00","duration":1800,"distance":5000,"calories":350},
         {"activityId":3,"activityName":"Cooldown","activityType":{"typeKey":"walking"},"startTimeLocal":"2026-09-01 06:40:00","duration":300,"distance":400,"calories":25}]
_P1["has"]=True; _P1["cap"]=[]; _r=main._log_training("2026-09-01", _frag)
ok("cron: category schema -> 3 rows created", _r["created"]==3 and _r["failed"]==0)
ok("cron: every cardio row tagged category=cardio", all(p["category"]["select"]["name"]=="cardio" for p in _P1["cap"]))
_P1["has"]=False; _P1["cap"]=[]; _r=main._log_training("2026-09-01", _frag)
ok("cron: schema MISSING category -> still creates all 3 (degrade)", _r["created"]==3 and _r["failed"]==0)
ok("cron: degraded rows carry no category key", all("category" not in p for p in _P1["cap"]))
_P1["has"]=True; _P1["cap"]=[]; _w=main.weightlog_upsert(date="2026-09-02", session="Push", lifts=[["Bench",60,4,8,2]])
ok("weight: saves with category=weight", _w.get("status")=="saved" and _P1["cap"][0]["category"]["select"]["name"]=="weight")
_P1["has"]=False; _P1["cap"]=[]; _w=main.weightlog_upsert(date="2026-09-02", session="Push", lifts=[["Bench",60,4,8,2]])
ok("weight: schema MISSING category -> still saves (degrade)", _w.get("status")=="saved")
_sv_q, _sv_plt = getattr(main, "_notion_query_all", None), main._parse_lift_table
main._notion_query_all = lambda ds, filt: [{"id":"pg1","properties":{
    "session":{"title":[{"plain_text":"Push"}]},"date":{"date":{"start":"2026-09-02"}},
    "type":{"select":{"name":"weights"}},"category":{"select":{"name":"weight"}}}}]
main._parse_lift_table = lambda rid: []; main.TRAINING_DS = "ds"
ok("traininglog_read returns category (coach can use the tag)", main.traininglog_read(date="2026-09-02")[0].get("category")=="weight")
main._notion_query_all, main._parse_lift_table = _sv_q, _sv_plt
main._notion, main._run_subtype, main._replace_table, main.TRAINING_DS = _sv_notion, _sv_sub, _sv_rt, _sv_ds

# ================= PHASE 2: flat Lifts DB (dual-write, replace, history, backfill) =================
import copy as _copy
_p2_sv = (main._notion, main._replace_table, main.LIFTS_DS, main.TRAINING_DS,
          getattr(main, "_notion_query_all", None), main._parse_lift_table)
main.LIFTS_DS = "lifts-ds"; main.TRAINING_DS = "tl-ds"
main._replace_table = lambda *a, **k: None
_P2 = {"rows": {}, "n": 0, "tl": 0, "fail_after": None}
def _p2_read(props):
    p = _copy.deepcopy(props)
    for _k, v in p.items():
        if isinstance(v, dict):
            for key in ("title", "rich_text"):
                if key in v:
                    for e in v[key]:
                        e["plain_text"] = e.get("text", {}).get("content", "")
    return p
def _p2_pt(a): return "".join(t.get("plain_text", "") for t in a)
def _p2_match(pr, filt):
    def one(c):
        if c.get("property") == "session_pid":
            return _p2_pt(pr.get("session_pid", {}).get("rich_text") or []) == c["rich_text"]["equals"]
        if c.get("property") == "lift" and "title" in c:
            return c["title"]["contains"].lower() in _p2_pt(pr.get("lift", {}).get("title") or []).lower()
        if c.get("property") == "date":
            d = (pr.get("date", {}).get("date") or {}).get("start")
            if "on_or_after" in c["date"]: return d >= c["date"]["on_or_after"]
            if "on_or_before" in c["date"]: return d <= c["date"]["on_or_before"]
        return True
    return all(one(c) for c in filt["and"]) if "and" in filt else one(filt)
def _p2_notion(method, path, body=None, ver=None):
    par = (body or {}).get("parent", {})
    if path == "/pages" and (par.get("database_id") == "lifts-ds" or par.get("data_source_id") == "lifts-ds"):
        if _P2["fail_after"] is not None and _P2["n"] >= _P2["fail_after"]: raise RuntimeError("insert boom")
        _P2["n"] += 1; pid = f"L{_P2['n']}"; _P2["rows"][pid] = _p2_read(body["properties"]); return {"id": pid}
    if "lifts-ds/query" in path:
        filt = (body or {}).get("filter", {})
        res = [{"id": pid, "properties": pr} for pid, pr in _P2["rows"].items() if _p2_match(pr, filt)]
        if (body or {}).get("sorts"): res.sort(key=lambda r: (r["properties"].get("date", {}).get("date") or {}).get("start") or "")
        return {"results": res}
    if method == "PATCH" and path.startswith("/pages/") and (body or {}).get("archived"):
        _P2["rows"].pop(path.split("/pages/")[1], None); return {}
    if path == "/pages": _P2["tl"] += 1; return {"id": f"tl-{_P2['tl']}"}
    if "/query" in path: return {"results": []}
    return {}
main._notion = _p2_notion
def _p2_rows(): return list(_P2["rows"].values())
def _p2_lift(pr): return _p2_pt(pr["lift"]["title"])
def _p2_pid(pr): return _p2_pt(pr["session_pid"]["rich_text"])

_r = main.weightlog_upsert(date="2026-09-01", session="Push", lifts=[["Bench", 60, 4, 8, 2], ["OHP", 40, 3, 10]])
ok("P2 dual-write: save reports lift_db_rows=2", _r.get("status") == "saved" and _r.get("lift_db_rows") == 2)
ok("P2 dual-write: 2 rows land in Lifts DB w/ volume 1920",
   len(_p2_rows()) == 2 and any(_p2_lift(p) == "Bench" and p.get("volume", {}).get("number") == 1920 for p in _p2_rows()))
main.weightlog_upsert(date="2026-09-01", session="Push", page_id="tl-1", lifts=[["Bench", 65, 4, 8, 1], ["OHP", 40, 3, 10], ["Fly", 20, 3, 12]])
ok("P2 edit replaces (3 rows, not 5) — no duplicate", len(_p2_rows()) == 3)
ok("P2 edit: Bench replaced to load 65 (single row)",
   sum(1 for p in _p2_rows() if _p2_lift(p) == "Bench") == 1 and any(_p2_lift(p) == "Bench" and p.get("load", {}).get("number") == 65 for p in _p2_rows()))
main.weightlog_upsert(date="2026-09-08", session="Push", page_id="tl-9", lifts=[["Bench", 67.5, 4, 7, 1]])
_h = main.lift_history(exercise="Bench", weeks=8)
ok("P2 lift_history: only Bench, sorted oldest->newest",
   isinstance(_h, list) and all(x["lift"] == "Bench" for x in _h) and [x["date"] for x in _h] == sorted(x["date"] for x in _h))
main.LIFTS_DS = ""
_r = main.weightlog_upsert(date="2026-09-02", session="Pull", page_id="tl-2", lifts=[["Row", 50, 4, 10]])
ok("P2 degrade: no NOTION_LIFTS_DS -> weight still saves", _r.get("status") == "saved" and "lift_db_rows" not in _r)
ok("P2 degrade: lift_history returns error dict (no crash)", isinstance(main.lift_history(exercise="Row"), dict))
main.LIFTS_DS = "lifts-ds"
_P2["rows"].clear(); _P2["n"] = 0
main.weightlog_upsert(date="2026-09-10", session="Legs", page_id="tl-5", lifts=[["Squat", 100, 5, 5, 2]])
_before = len(_p2_rows()); _P2["fail_after"] = _P2["n"]
_r = main.weightlog_upsert(date="2026-09-10", session="Legs", page_id="tl-5", lifts=[["Squat", 105, 5, 5, 1], ["RDL", 80, 3, 8]])
ok("P2 DB insert fails -> status=saved + lift_db fail-visible (page table safe)",
   _r.get("status") == "saved" and "db-sync-failed" in _r.get("lift_db", ""))
ok("P2 insert-first doctrine: old rows NOT lost on failure (no data gap)", len(_p2_rows()) >= _before)
_P2["fail_after"] = None
_P2["rows"].clear(); _P2["n"] = 0
_r = main.weightlog_upsert(date="2026-09-03", session="P", page_id="tl-3", lifts=[["Deadlift"]])
ok("P2 extreme: lazy name-only lift saves (no volume/e1rm crash)", _r.get("status") == "saved" and _r.get("lift_db_rows") == 1)
ok("P2 extreme: unicode names ok",
   main.weightlog_upsert(date="2026-09-04", session="ขา", page_id="tl-4", lifts=[["สควอท", 100, 5, 5, 2]]).get("status") == "saved")
main.weightlog_upsert(date="2026-09-03", session="P", page_id="tl-3", lifts=[])
ok("P2 clear([]) archives that session's DB rows", not any(_p2_pid(p) == "tl-3" for p in _p2_rows()))
_nb = len(_p2_rows()); main.weightlog_upsert(date="2026-09-04", session="ขา", page_id="tl-4", lifts=None)
ok("P2 lifts=None leaves Lifts DB untouched", len(_p2_rows()) == _nb)
# backfill idempotent + fail-visible
_P2["rows"].clear(); _P2["n"] = 0
main._notion_query_all = lambda ds, f: [
    {"id": "tlA", "properties": {"session": {"title": [{"plain_text": "Push"}]}, "date": {"date": {"start": "2026-08-01"}}}},
    {"id": "tlB", "properties": {"session": {"title": [{"plain_text": "Pull"}]}, "date": {"date": {"start": "2026-08-03"}}}}]
main._parse_lift_table = lambda pid: {"tlA": [["Bench", 60, 4, 8, 2], ["OHP", 40, 3, 10, None]], "tlB": [["Row", 50, 4, 10, 1]]}.get(pid, [])
_b1 = main.lift_backfill(); _c1 = len(_p2_rows()); _b2 = main.lift_backfill()
ok("P2 backfill: 2 sessions, 3 lifts", _b1 == {"sessions": 2, "lifts": 3, "errors": []})
ok("P2 backfill idempotent: re-run does NOT duplicate", len(_p2_rows()) == _c1 == 3)
main._parse_lift_table = lambda pid: (_ for _ in ()).throw(RuntimeError("read fail")) if pid == "tlB" else [["Bench", 60, 4, 8, 2]]
_P2["rows"].clear(); _P2["n"] = 0; _b3 = main.lift_backfill()
ok("P2 backfill fail-visible: unreadable page recorded in errors, others still done",
   _b3["sessions"] == 1 and len(_b3["errors"]) == 1)
main._notion, main._replace_table, main.LIFTS_DS, main.TRAINING_DS, main._notion_query_all, main._parse_lift_table = _p2_sv

# ================= /today widget endpoint (phone/watch) =================
_row = {"date":"2026-09-11","day":"D181 | 2026-09-11","kcal":1850,"p":145,"c":180,"f":60,"tdee_est":2900}
_pl = main._today_payload(_row, 2700, 195)
ok("widget payload: kcal/p/c/f pass through", (_pl["kcal"],_pl["p"],_pl["c"],_pl["f"])==(1850,145,180,60))
ok("widget payload: remaining = target - kcal", _pl["remaining"]==850 and _pl["kcal_target"]==2700 and _pl["p_target"]==195)
ok("widget payload: logged=True on a real row", _pl["logged"] is True)
_pl0 = main._today_payload({"date":"2026-09-11","status":"no-row","day":"D181 | 2026-09-11"}, 2700, 195)
ok("widget payload: no-row -> kcal 0, logged False, remaining = full target", _pl0["kcal"]==0 and _pl0["logged"] is False and _pl0["remaining"]==2700)
ok("widget payload: no target -> remaining None (never fake a number)", main._today_payload(_row, None, None)["remaining"] is None)
_sv_cfg = main.get_config
main.get_config = lambda: "GOAL_ACTIVE|kcal_daily=2700 (flat)|p=195-210g [floor]|c=carb_cycle|f=65-80g"
ok("widget targets parsed from Config text (kcal_daily, protein floor)", main._widget_targets()==(2700,195))
main.get_config = lambda: "config fetch failed: boom"
ok("widget targets: unreadable Config -> (None, None), no crash", main._widget_targets()==(None,None))
main.get_config = _sv_cfg
# real route through the app
from starlette.testclient import TestClient as _TC
_sv_fg, _sv_cfg2 = main.foodlog_get, main.get_config
main.foodlog_get = lambda d: dict(_row)
main.get_config = lambda: "kcal_daily=2700|p=195-210g"
with _TC(main.root) as _c:
    _r = _c.get("/wk-test/today")
    ok("GET /<WIDGET_KEY>/today -> 200 JSON with kcal + remaining", _r.status_code==200 and _r.json()["kcal"]==1850 and _r.json()["remaining"]==850)
    ok("widget response is no-store (always fresh)", "no-store" in _r.headers.get("cache-control",""))
    ok("wrong key -> 404 (endpoint not guessable)", _c.get("/wrong-key/today").status_code==404)
    main.foodlog_get = lambda d: {"error":"notion down"}
    ok("FoodLog read failure -> 502 with error (never a fake 0-kcal day)", _c.get("/wk-test/today").status_code==502)
main.foodlog_get, main.get_config = _sv_fg, _sv_cfg2

# ========== FoodLog exercise_type label: cardio + manual weight sessions (burn stays Garmin-only) ==========
_sv_q = main._notion_query_all
main._notion_query_all = lambda ds, f=None: [
    {"properties": {"session": {"title": [{"plain_text": "Legs A"}]}}},
    {"properties": {"session": {"title": [{"plain_text": "Push"}]}}}]
ok("weight sessions for the day are read as labels", main._weight_sessions("2026-09-12") == ["Legs A", "Push"])
main._notion_query_all = lambda ds, f=None: (_ for _ in ()).throw(RuntimeError("notion down"))
ok("TrainingLog read failure -> [] (label is cosmetic, self-heals; never a wrong number)",
   main._weight_sessions("2026-09-12") == [])
_sv_tds = main.TRAINING_DS; main.TRAINING_DS = ""
ok("no TRAINING_DS -> [] (degrades, no crash)", main._weight_sessions("2026-09-12") == [])
main.TRAINING_DS = _sv_tds
main._notion_query_all = _sv_q

# the real label composer: WEIGHTS FIRST, joined by " + "
ok("weight-only day -> just the session", main._compose_label("", ["Push"], []) == "Push")
ok("weights lead, cardio follows", main._compose_label("", ["Pull"], ["Tempo Run 5k"]) == "Pull + Tempo Run 5k")
ok("weight logged after the run is put FIRST, not appended",
   main._compose_label("Treadmill Running", ["Push"], []) == "Push + Treadmill Running")
ok("several cardio pieces all join with +",
   main._compose_label("", ["Pull"], ["Run 10k", "Easy Run 3k"]) == "Pull + Run 10k + Easy Run 3k")
ok("legacy ', ' row already has both -> left untouched (never re-parsed)",
   main._compose_label("Treadmill Running, Push", ["Push"], ["Treadmill Running"]) is None)
ok("a description containing ',' and '+' passes through byte-for-byte (never split)",
   main._compose_label("Tempo run (WU897m+tempo5km@6:40+CD283m), HR162", ["Pull"], [])
   == "Pull + Tempo run (WU897m+tempo5km@6:40+CD283m), HR162")
ok("already correct -> None (no write; idempotent for both callers)",
   main._compose_label("Push + Treadmill Running", ["Push"], ["Treadmill Running"]) is None)
ok("a hand-written note is kept verbatim after the weight session",
   main._compose_label("แบดมินตัน 49 นาที", ["Pull"], []) == "Pull + แบดมินตัน 49 นาที")
ok("slot names are NOT hardcoded — any future PLAN vocabulary works",
   main._compose_label("", ["Upper B"], ["Zone2 40min"]) == "Upper B + Zone2 40min")
ok("nothing trained -> None (no write at all)", main._compose_label("", [], []) is None)
main._notion_query_all = _sv_q

# ========== FoodLog label written at LOG time (not waiting for the nightly close) ==========
_sv_fg, _sv_n, _sv_fds = main.foodlog_get, main._notion, main.FOODLOG_DS
_patched = {}
def _n_spy(method, path, body=None, ver=None):
    if method == "PATCH" and path.startswith("/pages/"):
        _patched["props"] = body["properties"]
        return {}
    return _sv_n(method, path, body, ver)
main._notion = _n_spy; main.FOODLOG_DS = "fl"

main.foodlog_get = lambda d: {"page_id": "fp1", "exercise_type": None}
ok("log time: empty food row gets the session label", main._foodlog_label("2026-09-12", "Push") == "labelled")
ok("log time: label written is exactly the session name",
   "".join(x["text"]["content"] for x in _patched["props"]["exercise_type"]["rich_text"]) == "Push")
main.foodlog_get = lambda d: {"page_id": "fp1", "exercise_type": "Treadmill Running"}
main._foodlog_label("2026-09-12", "Legs B")
ok("log time: weight leads the label, cardio kept after it",
   "".join(x["text"]["content"] for x in _patched["props"]["exercise_type"]["rich_text"]) == "Legs B + Treadmill Running")
main.foodlog_get = lambda d: {"page_id": "fp1", "exercise_type": "Push + Treadmill Running"}
ok("log time: already labelled -> unchanged (no double-add; closer can't duplicate it either)",
   main._foodlog_label("2026-09-12", "Push") == "unchanged")
main.foodlog_get = lambda d: {"date": "2026-09-12", "status": "no-row"}
ok("log time: no FoodLog row yet -> skip (closer will create+label it)",
   main._foodlog_label("2026-09-12", "Push") is None)
main.foodlog_get = lambda d: (_ for _ in ()).throw(RuntimeError("notion down"))
ok("log time: FoodLog failure -> None, weight log must never fail because of a label",
   main._foodlog_label("2026-09-12", "Push") is None)
main.FOODLOG_DS = ""
ok("log time: no FOODLOG_DS -> skip, no crash", main._foodlog_label("2026-09-12", "Push") is None)
main.foodlog_get, main._notion, main.FOODLOG_DS = _sv_fg, _sv_n, _sv_fds

# ========== exercise label naming standard (English, <kind> <amount>, noise stripped) ==========
_sv_rs = main._run_subtype
main._run_subtype = lambda aid: {"t": "tempo", "i": "interval", "rec": "recovery-run"}.get(aid)
def _A(name, tk, dist=0, dur=0, aid=None, st="2026-09-12 06:00:00"):
    return {"activityName": name, "activityType": {"typeKey": tk}, "distance": dist,
            "duration": dur, "activityId": aid, "startTimeLocal": st}
_L = main._activity_label
ok("run: place name dropped, subtype + km kept", _L([_A("Pathum Wan Running", "running", 5000, 1800)]) == "Run 5k")
ok("run: Garmin subtype drives the name (tempo)", _L([_A("x", "running", 6180, 2200, aid="t")]) == "Tempo Run 6.2k")
ok("run: interval subtype", _L([_A("วิ่ง interval (Bang Kapi)", "running", 5000, 1900, aid="i")]) == "Interval Run 5k")
ok("run: treadmill is marked", _L([_A("Treadmill Running", "treadmill_running", 5000, 1800)]) == "Run 5k (Treadmill)")
ok("pace/HR/splits in the Garmin name are dropped",
   _L([_A("Tempo run 6.18km (WU897m+tempo5km@6:40+CD283m), HR162 cadence170.7", "treadmill_running", 6180, 2200, aid="t")])
   == "Tempo Run 6.2k (Treadmill)")
ok("fragmented run -> ONE label with the summed distance",
   _L([_A("Khlong Toei Walking", "walking", 400, 300, st="2026-09-12 06:00:00"),
       _A("Khlong Toei Running", "running", 8000, 2700, st="2026-09-12 06:06:00"),
       _A("Khlong Toei Walking", "walking", 300, 240, st="2026-09-12 06:53:00")]) == "Run 8.7k")
ok("walk logged on the treadmill is a WALK, not a run (name beats typeKey)",
   _L([_A("Incline Walk", "treadmill_running", 2720, 2157)]) == "Incline Walk 2.7k (Treadmill)")
ok("outdoor walk", _L([_A("Bang Phli Walking", "walking", 3000, 2000)]) == "Walk 3k")
ok("ride", _L([_A("Bang Kapi Cycling", "cycling", 15000, 2400)]) == "Ride 15k")
ok("muay thai -> minutes (no distance)", _L([_A("Muay thai", "boxing", 0, 3600)]) == "Muay Thai 60min")
ok("hyrox: the user's own wording + intensity marker is KEPT (50% is data, not noise)",
   _L([_A("Hyrox Sim 50%", "other", 0, 4200)]) == "Hyrox Sim 50%")
ok("hyrox: an unexplained variant is left exactly as written, never reinterpreted",
   _L([_A("HYROX Complete A-F 50min", "other", 0, 3000)]) == "HYROX Complete A-F 50min")
ok("class tapped as generic Cardio -> Cardio + minutes", _L([_A("Cardio", "other", 0, 2940)]) == "Cardio 49min")
ok("a named class keeps its name", _L([_A("Badminton", "other", 0, 3000)]) == "Badminton 50min")
ok("no distance and no duration -> bare kind, never a fake number", _L([_A("Cardio", "other", 0, 0)]) == "Cardio")
ok("km rounding: whole numbers lose the .0", main._amount(5000, 0) == "5k" and main._amount(6180, 0) == "6.2k")
ok("under 100m of GPS drift is not a distance -> falls back to minutes", main._amount(40, 1800) == "30min")
ok("no activities -> empty label", _L([]) == "")
main._run_subtype = _sv_rs

# ========== _run_subtype caching (the close asks twice; Garmin should be hit once) ==========
_sv_cl = main.client
_calls = {"n": 0}
class _G:
    def get_activity(self, aid):
        _calls["n"] += 1
        return {"summaryDTO": {"trainingEffectLabel": "TEMPO"}}
main.client = lambda: _G()
_r = [main._run_subtype("cache-a1") for _ in range(3)]
ok("run subtype resolved correctly", _r == ["tempo", "tempo", "tempo"])
ok("a finished activity is fetched from Garmin ONCE, then cached", _calls["n"] == 1)
class _Boom:
    def get_activity(self, aid):
        _calls["n"] += 1
        raise RuntimeError("garmin down")
main.client = lambda: _Boom()
_calls["n"] = 0
ok("a transient Garmin failure -> None", main._run_subtype("cache-a2") is None)
main._run_subtype("cache-a2")
ok("failure is NOT cached as 'no subtype' — it retries next time", _calls["n"] == 2)
class _NoLabel:
    def get_activity(self, aid):
        _calls["n"] += 1
        return {"summaryDTO": {}}
main.client = lambda: _NoLabel()
_calls["n"] = 0
ok("'Garmin has no label' is a real answer -> None", main._run_subtype("cache-a3") is None)
main._run_subtype("cache-a3")
ok("...and IS cached, so it isn't re-fetched every time", _calls["n"] == 1)
main.client = _sv_cl

# ---------------------------------------------------------------- TrainingLog title standard
# The row title now comes from _activity_label, the same function that builds the FoodLog label.
_sv_cl2, _sv_sub2, _sv_not2, _sv_rt2, _sv_ds2 = (
    main.client, main._run_subtype, main._notion, main._replace_table, main.TRAINING_DS)
_T = {"cap": [], "rows": []}
def _t_notion(method, path, body=None, ver=None):
    if "query" in path:
        return {"results": _T["rows"]}
    if method == "POST" and path == "/pages":
        pr = body.get("properties", {})
        _T["cap"].append("".join(x["text"]["content"] for x in pr["session"]["title"]))
        return {"id": "row-fake"}
    return {}
main._notion = _t_notion
main._replace_table = lambda *a, **k: None
main.TRAINING_DS = "ds-fake"
main._run_subtype = lambda aid: {"9": "tempo", "10": "recovery-run"}.get(str(aid))

_T["cap"], _T["rows"] = [], []
main._log_training("2026-09-01", [
    {"activityId": 9, "activityName": "Khlong Toei Running",
     "activityType": {"typeKey": "running"}, "duration": 1800, "distance": 5000, "calories": 400}])
ok("title: place name stripped -> 'Tempo Run 5k'", _T["cap"] == ["Tempo Run 5k"])

_T["cap"], _T["rows"] = [], []
main._log_training("2026-09-01", [
    {"activityId": 10, "activityName": "Bang Kapi Running", "activityType": {"typeKey": "running"},
     "duration": 180, "distance": 390, "calories": 33},
    {"activityId": 9, "activityName": "Bang Kapi Running", "activityType": {"typeKey": "running"},
     "duration": 1219, "distance": 2800, "calories": 261}])
ok("title: same-day fragments get DISTINCT titles (was 3x identical)",
   sorted(_T["cap"]) == ["Recovery Run 0.4k", "Tempo Run 2.8k"])

# The real data-loss risk of renaming: two identical activities on one day produce the SAME
# label. Both carry a Garmin id, and _is_dup only name-matches rows WITHOUT an id, so the
# second must still be created.
_T["cap"], _T["rows"] = [], []
main._run_subtype = lambda aid: None
_twin = {"activityName": "Treadmill Running", "activityType": {"typeKey": "treadmill_running"},
         "duration": 1800, "distance": 5000, "calories": 400}
main._log_training("2026-09-01", [dict(_twin, activityId=41), dict(_twin, activityId=42)])
ok("title: two identical workouts -> identical labels but BOTH rows created (no data loss)",
   _T["cap"] == ["Run 5k (Treadmill)", "Run 5k (Treadmill)"])

# Renaming history must not make the cron re-create rows it already has: a legacy row still
# titled the old Garmin way (and with no activity id) has to be recognised.
_T["cap"] = []
_T["rows"] = [{"properties": {"session": {"title": [{"plain_text": "Khlong Toei Running"}]},
                              "distance_km": {"number": 5.0},
                              "duration": {"rich_text": [{"plain_text": "30:00"}]},
                              "garmin_activity_id": {"rich_text": []}}}]
main._log_training("2026-09-01", [
    {"activityId": 77, "activityName": "Khlong Toei Running",
     "activityType": {"typeKey": "running"}, "duration": 1800, "distance": 5000, "calories": 400}])
ok("title: legacy OLD-named row still dedups after the rename (no duplicate)", _T["cap"] == [])

main.client, main._run_subtype, main._notion, main._replace_table, main.TRAINING_DS = (
    _sv_cl2, _sv_sub2, _sv_not2, _sv_rt2, _sv_ds2)

# `run` = Garmin gave no intensity label. Unknown must not be dressed up as "Easy".
ok("run: NO Garmin label -> plain `Run`, never `Easy Run` (unknown != easy)",
   main._activity_label([{"activityName": "Bang Kapi Running",
                          "activityType": {"typeKey": "running"},
                          "distance": 3020, "duration": 1158}]).startswith("Run "))

# A permanently-missing Notion property must not degrade SILENTLY forever.
_sv_n3, _sv_rt3, _sv_ds3, _sv_sub3 = (
    main._notion, main._replace_table, main.TRAINING_DS, main._run_subtype)
_D = {"drop": "garmin_activity_id"}
def _d_notion(method, path, body=None, ver=None):
    if "query" in path:
        return {"results": []}
    if method == "POST" and path == "/pages":
        if _D["drop"] in body.get("properties", {}):
            raise RuntimeError("garmin_activity_id is not a property that exists")
        return {"id": "row-fake"}
    return {}
main._notion = _d_notion
main._replace_table = lambda *a, **k: None
main.TRAINING_DS = "ds-fake"
main._run_subtype = lambda aid: None
_act = [{"activityId": 5, "activityName": "R", "activityType": {"typeKey": "running"},
         "duration": 1800, "distance": 5000, "calories": 400}]
_res = main._log_training("2026-09-01", _act)
ok("degrade: row is still created when a property is missing",
   _res["created"] == 1 and _res["failed"] == 0)
ok("degrade: the downgrade is REPORTED, not silent",
   _res.get("degraded") == ["garmin_activity_id"])
_D["drop"] = "__none__"
_res = main._log_training("2026-09-01", _act)
ok("degrade: a healthy schema reports no degradation", "degraded" not in _res)
main._notion, main._replace_table, main.TRAINING_DS, main._run_subtype = (
    _sv_n3, _sv_rt3, _sv_ds3, _sv_sub3)

# ------------------------------------------- foodlog_upsert must not silently drop meals
# Real incident: two chats open on the same day. The second chat held a stale copy and its write
# deleted the meals the first chat had logged.
_sv_fr, _sv_pm, _sv_nw, _sv_rt, _sv_fds = (
    main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS)
_SAVED = [["09:30", "ซาวโดว์", 270, 10, 44, 5],
          ["12:45", "เวย์ 2 scoop", 300, 50, 10, 4],
          ["20:10", "มันเผา", 200, 2.5, 45, 0.3]]
main.FOODLOG_DS = "ds-fake"
main._find_row = lambda d: {"id": "page-fake"}
main._parse_meals = lambda pid: [list(m) for m in _SAVED]
_written = {"n": 0}
def _nw(method, path, body=None, ver=None):
    _written["n"] += 1
    return {}
main._notion_write = _nw
main._replace_table = lambda *a, **k: None

# the stale chat only knows the morning meal, and adds one of its own
_stale = [["09:30", "ซาวโดว์", 270, 10, 44, 5],
          ["21:00", "นม", 180, 30, 12, 1]]
_written["n"] = 0
_r = main.foodlog_upsert(date="2026-09-15", meals=_stale)
ok("meals: a stale list that would delete meals is REJECTED", _r.get("error") == "would-drop-meals")
ok("meals: nothing was written on rejection", _written["n"] == 0)
ok("meals: it names exactly which meals would be lost",
   sorted(m[0] for m in _r.get("dropped", [])) == ["12:45", "20:10"])
ok("meals: the real saved day comes back so the caller can self-heal",
   len(_r.get("current_meals", [])) == 3)

# merging first -> allowed
_merged = [list(m) for m in _SAVED] + [["21:00", "นม", 180, 30, 12, 1]]
_r = main.foodlog_upsert(date="2026-09-15", meals=_merged)
ok("meals: the correctly MERGED list saves fine", _r.get("status") == "updated")

# editing a meal's numbers is not a delete
_edit = [list(m) for m in _SAVED]; _edit[1] = ["12:45", "เวย์ 2 scoop", 150, 25, 5, 2]
_r = main.foodlog_upsert(date="2026-09-15", meals=_edit)
ok("meals: fixing an item's kcal/macros is NOT treated as a removal", _r.get("status") == "updated")

# a real removal needs to be explicit
_rm = [m for m in _SAVED if m[0] != "20:10"]
_r = main.foodlog_upsert(date="2026-09-15", meals=_rm)
ok("meals: a genuine removal is blocked without the flag", _r.get("error") == "would-drop-meals")
_r = main.foodlog_upsert(date="2026-09-15", meals=_rm, allow_remove=True)
ok("meals: ...and goes through WITH allow_remove", _r.get("status") == "updated")
_r = main.foodlog_upsert(date="2026-09-15", meals=[], allow_remove=True)
ok("meals: clearing the day still works when explicit", _r.get("status") == "updated")

# unknown != empty: if the saved table can't be read, refuse rather than overwrite blind
def _boom(pid):
    raise RuntimeError("notion 502")
main._parse_meals = _boom
_written["n"] = 0
_r = main.foodlog_upsert(date="2026-09-15", meals=_stale)
ok("meals: unreadable saved table -> refuse, never overwrite blind",
   "cannot-verify-existing-meals" in str(_r.get("error", "")) and _written["n"] == 0)

main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS = (
    _sv_fr, _sv_pm, _sv_nw, _sv_rt, _sv_fds)

# ---------------------------------------- every meal write carries its own render directive
_sv = (main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS)
main.FOODLOG_DS = "ds-fake"; main._find_row = lambda d: {"id": "pg"}
main._parse_meals = lambda pid: []
main._notion_write = lambda *a, **k: {}
main._replace_table = lambda *a, **k: None
_r = main.foodlog_upsert(date="2026-09-19", meals=[["08:00","a",100,1,1,1],["09:00","b",200,2,2,2]])
ok("meal write ships a render directive back with the result", "render_required" in _r)
ok("...it states the exact row count so a summary can't pass",
   "2 meal row(s)" in _r.get("render_required",""))
ok("...it names the one-liner as a bug", "BUG" in _r.get("render_required",""))
ok("...and says to keep the meal's FULL name (no truncating)",
   "FULL name" in _r.get("render_required",""))
_r = main.foodlog_upsert(date="2026-09-19", kcal=2000)
ok("a non-meal write (kcal only) gets no directive", "render_required" not in _r)
main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS = _sv

# ------------------------------------- a dated write carries the server's real today with it
# The midnight trap: a chat opened last night keeps writing to yesterday's date.
_sv = (main._find_row, main._parse_meals, main._notion_write, main._replace_table,
       main.FOODLOG_DS, main._today_local)
main.FOODLOG_DS = "ds-fake"; main._find_row = lambda d: {"id": "pg"}
main._parse_meals = lambda pid: []
main._notion_write = lambda *a, **k: {}
main._replace_table = lambda *a, **k: None
import datetime as _dt
main._today_local = lambda: _dt.date(2026, 9, 22)

_r = main.foodlog_upsert(date="2026-09-22", meals=[["10:00","whey",150,25,5,2]])
ok("write to TODAY -> server_today reported, no warning",
   "2026-09-22" in _r.get("server_today","") and "date_check" not in _r)

_r = main.foodlog_upsert(date="2026-09-21", meals=[["10:00","whey",150,25,5,2]])
ok("write to a STALE date -> loud date_check", "date_check" in _r)
ok("...it names both dates so the mismatch is unmissable",
   "2026-09-21" in _r["date_check"] and "2026-09-22" in _r["date_check"])
ok("...and calls out the across-midnight case", "midnight" in _r["date_check"])

main._find_row, main._parse_meals, main._notion_write, main._replace_table, \
    main.FOODLOG_DS, main._today_local = _sv

# ------------------------------------------------- Garmin per-set strength import (view=sets + lift_import_garmin)
_sv = (main.client, main._notion, main._parse_lift_table, main._replace_table, main._lift_db_replace,
       main._foodlog_label, main.get_config, main._today_local, main._notion_query_all)
_S = lambda i, cat, reps, w, t: {"setType": "ACTIVE", "exercises": [{"name": None, "category": cat, "probability": 97.0}],
                                  "repetitionCount": reps, "weight": w, "duration": 30.0, "startTime": t, "messageIndex": i}
_R = lambda t: {"setType": "REST", "repetitionCount": None, "weight": -1.0, "duration": 90.0, "startTime": t}
# shaped like the REAL activity: one lift, but the watch guessed 3 different exercises
_SETS = {"activityId": 900000001, "exerciseSets": [
    _S(0, "BENCH_PRESS", 8, 20000.0, "2026-10-27T11:42:00.0"), _R("2026-10-27T11:42:40.0"),
    _S(2, "UNKNOWN", 7, 40000.0, "2026-10-27T11:44:00.0"), _R("2026-10-27T11:44:40.0"),
    _S(4, "BENCH_PRESS", 6, 42500.0, "2026-10-27T11:46:00.0"), _R("2026-10-27T11:46:40.0"),
    _S(6, "TRICEPS_EXTENSION", 6, 42500.0, "2026-10-27T11:48:00.0"),
    _S(8, "BENCH_PRESS", 5, 42500.0, "2026-10-27T11:50:00.0")]}
_DET = {"activityId": 900000001, "activityTypeDTO": {"typeKey": "strength_training"},
        "summaryDTO": {"startTimeLocal": "2026-10-27T18:41:04.0", "duration": 847.6, "calories": 62, "averageHR": 88, "maxHR": 120}}
class _GS:
    def get_activity_exercise_sets(s, aid): return _SETS
    def get_activity(s, aid): return _DET
main.client = lambda: _GS()
_v = main.get_activity("900000001", view="sets")
ok("sets view: 5 ACTIVE sets (REST dropped)", _v["active_sets"] == 5 and len(_v["sets"]) == 5)
ok("sets view: 32 reps total", _v["total_reps"] == 32)
ok("sets view: grams -> kg (40000 -> 40, 42500 -> 42.5)", [x["weight_kg"] for x in _v["sets"]] == [20, 40, 42.5, 42.5, 42.5])
ok("sets view: watch guess shown as a GUESS only (no plan name invented)", "exercise" not in _v["sets"][0] and _v["sets"][1]["watch_guess"] == "Unknown")
ok("sets view: set_no 1..5 in time order", [x["set_no"] for x in _v["sets"]] == [1, 2, 3, 4, 5])
ok("weight: missing / 0 / -1 -> None (never 0)", [main._set_weight_kg(x) for x in (None, 0, -1.0, "")] == [None] * 4)
ok("weight: already-kg value passes through", main._set_weight_kg(60) == 60)
ok("rir: grouped text", main._parse_rir("set1=warmup, set2=1.5, set3-5=0", 5) == ["warmup", 1.5, 0.0, 0.0, 0.0])
ok("rir: list", main._parse_rir([2, 1, 0, 0, "w"], 5) == [2.0, 1.0, 0.0, 0.0, "warmup"])
ok("rir: none -> all None", main._parse_rir(None, 3) == [None, None, None])
for _bad in ([1, 2], "set7=1"):
    try:
        main._parse_rir(_bad, 5); _e = False
    except ValueError:
        _e = True
    ok("rir: bad input refused (%r)" % (_bad,), _e)
ok("assign: ranges", main._parse_ex_assign("set1-2=A, set3=B", 3) == ["A", "A", "B"])
ok("assign: all + list", main._parse_ex_assign("all=X", 2) == ["X", "X"] and main._parse_ex_assign(["A", "", "B"], 3) == ["A", None, "B"])
ok("same lift = exact name only (variation untouched)", main._same_lift("Hip Adduction", " hip adduction ") and not main._same_lift("Hip Adduction (ก้นลอย)", "Hip Adduction"))

main.get_config = lambda: ""
_db = {"rows": [], "table": {}, "patch": [], "archived": []}
def _qa(ds, flt=None):
    return [{"id": r["id"], "properties": {"session": {"title": [{"plain_text": r["title"]}]},
             "garmin_activity_id": {"rich_text": [{"plain_text": r["gid"]}] if r["gid"] else []}}} for r in _db["rows"]]
def _nn(m, p, pl, v):
    if m == "PATCH":
        pid = p.split("/")[-1]
        if pl.get("archived"): _db["archived"].append(pid); _db["rows"] = [r for r in _db["rows"] if r["id"] != pid]
        for r in _db["rows"]:
            if r["id"] == pid:
                pr = pl.get("properties", {})
                if "garmin_activity_id" in pr: r["gid"] = pr["garmin_activity_id"]["rich_text"][0]["text"]["content"]
                if "session" in pr: r["title"] = pr["session"]["title"][0]["text"]["content"]
        _db["patch"].append((pid, pl)); return {}
    return {"results": []}
main._notion = _nn; main._notion_query_all = _qa
main._parse_lift_table = lambda pid: [list(x) for x in _db["table"].get(pid, [])]
main._lift_db_replace = lambda *a: 0; main._foodlog_label = lambda d, n: None
_orig_wl = main.weightlog_upsert
def _wl(date="", session="", lifts=None, page_id=""):
    pid = page_id or next((r["id"] for r in _db["rows"] if r["title"].lower() == session.lower()), None)
    if not pid:
        _db["rows"].append({"id": "new1", "title": session, "gid": ""}); pid = "new1"
    _db["table"][pid] = [list(l) + [None] * (5 - len(l)) for l in lifts]
    return {"status": "saved", "page_id": pid, "date": date}
main.weightlog_upsert = _wl
_db["rows"] = [{"id": "push1", "title": "Push", "gid": ""}, {"id": "cron1", "title": "Strength", "gid": "900000001"}]
_db["table"] = {"push1": [["Cable Lateral Raise", 14.5, 1, 12, 1.5]], "cron1": []}
_r0 = main.lift_import_garmin("900000001", "Push")
ok("import: no lift names -> nothing written (watch guesses never used)", "error" in _r0 and _db["table"]["push1"] == [["Cable Lateral Raise", 14.5, 1, 12, 1.5]])
_r1 = main.lift_import_garmin("900000001", "Push", exercises="set1-5=Incline Barbell Press", rir="set1=warmup, set2=2, set3-5=0")
ok("import: dated by the ACTIVITY", _r1.get("status") == "imported" and _r1["date"] == "2026-10-27")
ok("import: warm-up skipped -> 4 working sets / 24 reps", _r1["working_sets"] == 4 and _r1["total_reps"] == 24 and _r1.get("warmup_sets_skipped") == [1])
ok("import: lift typed in chat earlier is KEPT", any(l[0] == "Cable Lateral Raise" for l in _db["table"]["push1"]))
ok("import: cron's empty Strength row retired", "cron1" in _db["archived"])
ok("import: activity id stamped on the session row", "900000001" in next(r["gid"] for r in _db["rows"] if r["id"] == "push1"))
ok("import: identical consecutive sets collapse, RIR kept",
   [l[1:] for l in _db["table"]["push1"] if l[0] == "Incline Barbell Press"] == [[40, 1, 7, 2.0], [42.5, 2, 6, 0.0], [42.5, 1, 5, 0.0]])
_n1 = len(_db["table"]["push1"])
_r2 = main.lift_import_garmin("900000001", "Push", exercises="set1-5=Incline Barbell Press", rir="set1=warmup, set2=2, set3-5=0")
ok("import twice: same rows (idempotent)", len(_db["table"]["push1"]) == _n1 == 4 and _r2["replaced_rows"] == 3)
ok("import twice: burn not double-added", sum(1 for pid, pl in _db["patch"] if pid == "push1" and "kcal_burn_app" in pl.get("properties", {})) == 1)
ok("import: partial names -> unnamed sets reported, not written",
   main.lift_import_garmin("900000001", "Push", exercises="set1-5=Incline Barbell Press, set5=", rir="set1=w", mode="replace").get("unassigned") == [5])
# guard: watch caught FEWER sets than were typed -> refuse, nothing changes
_db["table"]["push1"] = [["Incline Barbell Press", 42.5, 6, 6, 1]]
_before = [list(x) for x in _db["table"]["push1"]]
_r3 = main.lift_import_garmin("900000001", "Push", exercises="all=Incline Barbell Press")
ok("guard: fewer sets than logged -> refused, table untouched", _r3.get("error") == "would-drop-sets" and _db["table"]["push1"] == _before)
_r4 = main.lift_import_garmin("900000001", "Push", exercises="all=Incline Barbell Press", mode="append")
ok("guard: mode=append keeps both (lift split across activities)", len(_db["table"]["push1"]) == 1 + len(_r4["rows"]))
_r5 = main.lift_import_garmin("900000001", "Push", exercises="all=Incline Barbell Press", mode="replace")
ok("guard: mode=replace = confirmed overwrite", all(l[2] <= 2 for l in _db["table"]["push1"]) and _r5["status"] == "imported")
ok("cron dedup reads a multi-id cell", "900000001" in main._gids("111, 900000001"))
class _GR(_GS):
    def get_activity(s, aid): return dict(_DET, activityTypeDTO={"typeKey": "running"})
main.client = lambda: _GR()
ok("import: non-strength activity refused", "error" in main.lift_import_garmin("1", "Push", exercises="all=X"))
ok("import: session is required", "error" in main.lift_import_garmin("1", "", exercises="all=X"))
main.weightlog_upsert = _orig_wl
(main.client, main._notion, main._parse_lift_table, main._replace_table, main._lift_db_replace,
 main._foodlog_label, main.get_config, main._today_local, main._notion_query_all) = _sv

# cron: a watch Strength activity on a day that ALREADY has a typed session -> attach, no 2nd row
_sv2 = (main._notion,)
_made, _pt = [], []
def _nc(m, p, pl, v):
    if "query" in p:
        return {"results": [{"id": "push9", "properties": {"session": {"title": [{"plain_text": "Push"}]},
                             "type": {"select": {"name": "weights"}}}}]}
    if p == "/pages": _made.append(pl); return {"id": "x"}
    if m == "PATCH": _pt.append((p, pl)); return {}
    return {"results": []}
main._notion = _nc
_cr = main._log_training("2026-10-27", [{"activityId": 555, "activityName": "Strength", "activityType": {"typeKey": "strength_training"},
                                         "duration": 900, "distance": 0, "calories": 60, "averageHR": 90}])
ok("cron: watch strength on a typed-session day -> attached, NO 2nd row", _cr.get("created") == 0 and _cr.get("attached_to_session") == 1 and not _made)
ok("cron: ...only id/burn written to the row (lifts untouched)", _pt and all("properties" in pl and "children" not in pl for _, pl in _pt)
   and "555" in _pt[0][1]["properties"]["garmin_activity_id"]["rich_text"][0]["text"]["content"])
_made.clear()
def _nc2(m, p, pl, v):
    if "query" in p: return {"results": []}
    if p == "/pages": _made.append(pl); return {"id": "x"}
    return {"results": []}
main._notion = _nc2
ok("cron: chat-only days untouched — no activity, no write", main._log_training("2026-10-27", [])["created"] == 0 and not _made)
main._notion = _sv2[0]

# chat log on a day the cron already made a watch "Strength" row -> reuse it (one workout = one row)
_svw = (main._notion, main._foodlog_label)
_mk, _pt = [], []
def _nw(m, p, pl, v):
    if "query" in p:
        return {"results": [{"id": "cronS", "properties": {"session": {"title": [{"plain_text": "Strength"}]}}}]}
    if p == "/pages": _mk.append(pl); return {"id": "newrow"}
    if m == "PATCH": _pt.append((p, pl)); return {}
    return {"results": []}
main._notion = _nw; main._foodlog_label = lambda d, n: None
_rw = main.weightlog_upsert(date="2026-10-27", session="Push", lifts=None)
ok("chat log adopts the cron's Strength row (renamed, no 2nd row)", _rw.get("page_id") == "cronS" and not _mk
   and any("cronS" in p and pl["properties"]["session"]["title"][0]["text"]["content"] == "Push" for p, pl in _pt))
main._notion, main._foodlog_label = _svw

ok("label: same name as weights + activity is NOT doubled", main._compose_label("", ["Strength"], ["Strength"]) == "Strength")

# ------------------------------------------------- lift_plan: one call = every planned lift + last session
_svp = (main.get_config, main._notion_query_all, main.LIFTS_DS, main._today_local, main._notion)
_CFG = ("PLAN|Mon=legs_A(heavy)+corrective|Tue=push+easy_run|Wed=tempo|Thu=pull+easy_run|Fri=legs_B(heavy)|Sat=long_easy_run|Sun=rest\n"
        "EXERCISES (x)|legs_A(quad/squat)=Back/Front Squat 4×5-8(หลัก) · Hip Abduction 3×12-15 · Single-Leg Calf Raise (riser) 3×12-15/ข้าง"
        "|pull=Assisted Chin-up/Lat Pulldown 3-4×6-12 · Incline DB Curl 3×10-12|swap_rule=x\n"
        "MISSES|CoachMisses data_source=collection://36e35bfd-e464-41ac-b7b7-2be0f1f44ea4 (x)")
main.get_config = lambda: _CFG
main.LIFTS_DS = "lf"
import datetime as _dt
main._today_local = lambda: _dt.date(2026, 11, 2)  # a Monday -> legs_A
def _L(d, n, kg, s, r, rir=None, e=None):
    return {"properties": {"lift": {"title": [{"plain_text": n}]}, "date": {"date": {"start": d}},
            "load": {"number": kg}, "sets": {"number": s}, "reps": {"number": r}, "rir": {"number": rir}, "e1rm": {"number": e}}}
main._notion_query_all = lambda ds, f=None: [
    _L("2026-10-19", "Single-Leg Calf Raise (riser)", 10, 2, 15, 0.5, 15), _L("2026-10-26", "Single-Leg Calf Raise (riser)", 12.5, 2, 12, 0, 17.5),
    _L("2026-10-26", "Smith Machine Back Squat", 50, 4, 8, 2, 63.3), _L("2026-09-03", "Assisted Pull-up Machine (กว้าง, set1)", 75, 1, 6, None, 90),
    _L("2026-09-03", "DB Incline Curl (set1)", 7.5, 1, 12, None, 10.5)]
main.TRAINING_DS = "tl"
_lp = main.lift_plan()
ok("lift_plan: recent_sessions come from TrainingLog (chat-logged sessions count)", isinstance(_lp.get("recent_sessions"), list) and "recent_note" in _lp)
ok("lift_plan: Monday -> Legs A from PLAN", _lp.get("session") == "Legs A")
_by = {x["lift"]: x for x in _lp["lifts"]}
ok("lift_plan: calf raise last = 12.5 kg (the real D233 miss)", _by["Single-Leg Calf Raise (riser)"]["last"]["sets"][0]["kg"] == 12.5
   and _by["Single-Leg Calf Raise (riser)"]["last"]["date"] == "2026-10-26")
ok("lift_plan: 'Back/Front Squat' finds the squat history", _by["Back/Front Squat"]["last"]["date"] == "2026-10-26")
ok("lift_plan: lift with no rows -> last None (honest, not invented)", _by["Hip Abduction"]["last"] is None)
ok("lift_plan: progression context (prev best e1RM)", _by["Single-Leg Calf Raise (riser)"].get("prev_best_e1rm") == 15)
_lpp = main.lift_plan(session="Pull")
_bp = {x["lift"]: x for x in _lpp["lifts"]}
ok("lift_plan: Chin-up plan name matches 'Assisted Pull-up Machine' + DB curl synonym",
   _bp["Assisted Chin-up/Lat Pulldown"]["last"] is not None and _bp["Incline DB Curl"]["last"] is not None)
main._today_local = lambda: _dt.date(2026, 11, 4)  # Wednesday = tempo
ok("lift_plan: non-lift day says so (no fake table)", "note" in main.lift_plan())
def _qfail(ds, f=None): raise RuntimeError("down")
main._notion_query_all = _qfail
ok("lift_plan: read failure -> error, never 'no history'", "error" in main.lift_plan(session="Push" if False else "Legs A"))
# log_coach_miss
_mm = []
main._notion = lambda m, p, pl, v: (_mm.append(pl), {"id": "miss1"})[1]
_r = main.log_coach_miss("said no history", "lift-prescription", "มีดิ", "call lift_plan")
ok("log_coach_miss: writes one row to the MISSES data source", _r.get("status") == "logged" and
   _mm[0]["parent"]["data_source_id"] == "36e35bfd-e464-41ac-b7b7-2be0f1f44ea4" and _mm[0]["properties"]["status"]["select"]["name"] == "open")
ok("log_coach_miss: unknown category -> other", (main.log_coach_miss("x", "weird"), _mm[-1]["properties"]["category"]["select"]["name"])[1] == "other")
main.get_config = lambda: "nothing"
ok("log_coach_miss: no MISSES line -> error (not silent)", "error" in main.log_coach_miss("x"))
(main.get_config, main._notion_query_all, main.LIFTS_DS, main._today_local, main._notion) = _svp

# foodlog: editing an already-saved meal nudges the coach to log its own miss
_svf = (main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS)
main.FOODLOG_DS = "ds"; main._find_row = lambda d: {"id": "pg"}
main._parse_meals = lambda pid: [["12:00", "rice", 300, 5, 60, 1]]
main._notion_write = lambda *a, **k: {}; main._replace_table = lambda *a, **k: None
ok("foodlog: changed saved meal -> if_correction nudge", "if_correction" in main.foodlog_upsert(meals=[["12:00", "rice", 200, 4, 44, 1]]))
ok("foodlog: plain add -> no nudge", "if_correction" not in main.foodlog_upsert(meals=[["12:00", "rice", 300, 5, 60, 1], ["13:00", "egg", 70, 6, 0, 5]]))
(main._find_row, main._parse_meals, main._notion_write, main._replace_table, main.FOODLOG_DS) = _svf

_gc_sv = main.get_config

ok("misses id: bare uuid on the MISSES line is found", (setattr(main, "get_config", lambda: "MISSES|CoachMisses ds_id=36e35bfd-e464-41ac-b7b7-2be0f1f44ea4 x"), main._misses_ds())[1] == "36e35bfd-e464-41ac-b7b7-2be0f1f44ea4")
ok("incline walk on the treadmill is not a run", main._tl_type({"activityType": {"typeKey": "treadmill_running"}, "distance": 2270, "duration": 1861}) == "walk")
ok("a slow real easy run stays a run", main._tl_type({"activityType": {"typeKey": "treadmill_running"}, "distance": 3490, "duration": 1801}) == "run")
main.get_config = _gc_sv

# ------------------------------------------------- _lift_suggest: one verdict, computed the same way every time
_R = lambda kg, reps, rir=None, sets=1: {"kg": kg, "sets": sets, "reps": reps, "rir": rir}
_inc = [("2026-10-27", [_R(50, 5), _R(50, 8, None, 2), _R(50, 6), _R(50, 5)]),
        ("2026-11-03", [_R(50, 8, 2.5), _R(50, 10, 1.5), _R(50, 9, 1)]),
        ("2026-11-09", [_R(50, 10, 1), _R(50, 9, 0), _R(50, 8, 0)])]
_s = main._lift_suggest("Incline Barbell Press", "3×8-10(⭐)", _inc)
ok("suggest: real Incline data -> hold 50, chase reps (not a blind +5)", _s["suggest"]["verdict"] == "hold" and _s["suggest"]["kg"] == 50 and _s["suggest"]["reps"] == "10,10,9")
ok("suggest: trend = last sessions in one line each", _s["trend"][-1] == "11-09 50×10,9,8" and len(_s["trend"]) == 3)
_s = main._lift_suggest("Incline Barbell Press", "3×8-10", [("2026-11-16", [_R(50, 10, 1, 3)])])
ok("suggest: all sets at top of range -> increase by the BARBELL step (55, not 52.5)", _s["suggest"]["verdict"] == "increase" and _s["suggest"]["kg"] == 55 and "note" in _s["suggest"])
_s = main._lift_suggest("Single-Arm Cable OH Triceps Ext", "3×10-12", [("2026-11-03", [_R(12, 5, 0), _R(12, 7, 0, 2)])])
ok("suggest: far below the range on 2+ sets -> reduce one machine step", _s["suggest"]["verdict"] == "reduce" and _s["suggest"]["kg"] == 9.7)
_s = main._lift_suggest("Single-Arm Cable OH Triceps Ext", "3×10-12", [("2026-10-20", [_R(12, 5, 0), _R(12, 6, 0), _R(12, 8, 0)]), ("2026-11-09", [_R(8.5, 7, 0), _R(8.5, 8, 0), _R(8.5, 9, 0)])])
ok("suggest: a rep or two shy of the range -> hold, not another cut", _s["suggest"]["verdict"] == "hold" and _s["suggest"]["kg"] == 8.5 and "dropped_from" in _s["suggest"])
ok("suggest: reps shown high->low whatever order the DB returns", _s["trend"][-1] == "11-09 8.5×9,8,7")
_s = main._lift_suggest("Assisted Chin-up/Lat Pulldown", "3-4×6-12", [("2026-11-10", [_R(70.3, 12, 1, 3)])])
ok("suggest: assisted lift progresses by LESS assistance", _s["suggest"]["verdict"] == "increase" and _s["suggest"]["kg"] == 65.6)
_s = main._lift_suggest("Back/Front Squat", "4×5-8(หลัก)", [("2026-10-26", [_R(50, 12), _R(60, 12), _R(70, 8), _R(80, 8, 0.5)])])
ok("suggest: one top set on a pyramid -> hold until all sets are there", _s["suggest"]["verdict"] == "hold" and _s["suggest"]["kg"] == 80 and "4" in _s["suggest"]["reps"])
_st = [("2026-10-01", [_R(40, 9, 0, 3)]), ("2026-10-08", [_R(40, 9, 0, 3)]), ("2026-10-15", [_R(40, 9, 0, 3)])]
ok("suggest: same load 3 sessions, reps flat -> stalled flag", "stalled" in main._lift_suggest("Machine Chest Press", "3×8-12", _st)["suggest"])
ok("suggest: unreadable target -> trend only, no invented verdict", "suggest" not in main._lift_suggest("X", "ตามสบาย", [("2026-10-01", [_R(40, 9)])]))
ok("suggest: no usable rows -> {}", main._lift_suggest("X", "3×8", [("2026-10-01", [_R(None, None)])]) == {})
_gc_sv2 = main.get_config
main.get_config = lambda: "GYM|barbell=2.5|db=2|machine=5 (pin)|assist=5"
ok("gym steps: Config GYM line overrides defaults", main._gym_steps() == {"barbell": 2.5, "db": 2.0, "machine": 5.0, "assist": 5.0})
main.get_config = _gc_sv2

# ------------------------------------------------- D244/D245/D247: checks that ride on the data path
ok("density: baked pumpkin crisps at fresh-pumpkin kcal are flagged", main._density_flags([["15:00", "Clean Paradise ฟักทองอบกรอบ 100g", 75, 2, 15, 1]])[0]["kcal_per_100g"] == 75)
ok("density: a correctly dense crisp is not flagged", main._density_flags([["15:00", "Clean Paradise โปรตีนเกษตรอบกรอบ 25g", 95, 12.5, 10, 0.5]]) == [])
ok("density: fresh food / no grams is never flagged", main._density_flags([["12:00", "ฟักทองผัดไข่ 245g", 227, 6, 21, 13], ["12:00", "ผักเคลกรอบ", 40, 3, 5, 1]]) == [])
_svfl = (main._foodlib_all, main._cget, main._cput)
main._cget = lambda k: None; main._cput = lambda *a, **k: None
main._foodlib_all = lambda: [{"page_id": "x", "name": "ก๋วยเตี๋ยวเรือ — ร้านลุงป้า", "serving": "1 ชาม ~420g", "kcal": 609, "p": 28.9, "c": 70, "f": 22, "notes": None}]
_h = main._foodlib_hints([["12:30", "ก๋วยเตี๋ยวเรือ ร้านลุงป้า 1 ชาม", 480, 22, 60, 15]])
ok("foodlib: a generic estimate next to a weighed library entry -> hint with the library values", _h and _h[0]["foodlib"]["kcal"] == 609)
ok("foodlib: a scaled portion of the library entry is NOT flagged", main._foodlib_hints([["12:30", "ก๋วยเตี๋ยวเรือ ร้านลุงป้า ครึ่งชาม", 304.5, 14.45, 35, 11]]) == [])
ok("foodlib: unrelated food -> no hint", main._foodlib_hints([["08:00", "ไข่ต้ม 2 ฟอง", 140, 12, 1, 10]]) == [])
def _boom(): raise RuntimeError("notion down")
main._foodlib_all = _boom
ok("foodlib: library unreadable -> no hint, never blocks the meal write", main._foodlib_hints([["08:00", "ไข่ต้ม", 70, 6, 0, 5]]) == [])
main._foodlib_all, main._cget, main._cput = _svfl
_T0 = _dt.datetime(2026, 11, 15, 18, 54)
_road = [{"timestamp": _T0 + _dt.timedelta(seconds=i), "heart_rate": 160, "cadence": 84, "distance": 2.55 * i} for i in range(1500)]
ok("fit: a file with no speed field gets speed from the distance counter", abs(main._fill_speed([dict(r) for r in _road])[10]["speed"] - 2.55) < 0.01)
_pc = main._pacing_calc(main._fill_speed([dict(r) for r in _road]))
ok("pacing: a continuous road run is RUN time, not one long pause", _pc.get("run_min", 0) > 24 and _pc.get("pause_min") == 0)
ok("decoupling: road run now has moving data", "decoupling_pct" in main._decoupling_calc(main._fill_speed([dict(r) for r in _road])))
_has = [{"timestamp": _T0, "speed": 3.0, "distance": 0}, {"timestamp": _T0 + _dt.timedelta(seconds=1), "distance": 9}]
ok("fit: files that DO carry speed are left alone", "speed" not in main._fill_speed(_has)[1])
# analyze_activity: road run is compared only with road runs
main.call = _orig_call; main._call_cache.clear()
class _GSf:
    _all = [{"activityId": 1, "activityType": {"typeKey": "treadmill_running"}, "startTimeLocal": "2026-11-04 19:00:00", "duration": 1800, "distance": 4600, "averageHR": 157},
            {"activityId": 2, "activityType": {"typeKey": "running"}, "startTimeLocal": "2026-10-25 18:00:00", "duration": 2010, "distance": 5000, "averageHR": 167},
            {"activityId": 3, "activityType": {"typeKey": "running"}, "startTimeLocal": "2026-11-15 18:54:00", "duration": 1963, "distance": 5013, "averageHR": 164}]
    def get_activities(s, a, b): return [s._all[2]]
    def get_activity(s, aid): return {}
    def get_activity_splits(s, aid): return {"lapDTOs": []}
    def get_activity_hr_in_timezones(s, aid): return []
    def get_activities_by_date(s, *a): return list(s._all)
_sva = (main.client, main._fit_records)
main.client = lambda: _GSf(); main._fit_records = lambda aid: []
_ra = main.analyze_activity()
ok("analyze: road run -> previous_same_type is the ROAD run, treadmill left out", _ra.get("previous_same_type", {}).get("activityId") == 2 and len(_ra.get("same_type_history", [])) == 1 and _ra.get("surface") == "outdoor")
ok("analyze: says how many other-surface sessions were excluded", "1 session" in _ra.get("comparison_note", ""))
_GSf._all.insert(2, {"activityId": 9, "activityType": {"typeKey": "running"}, "startTimeLocal": "2026-11-15 18:48:00", "duration": 180, "distance": 467, "averageHR": 138})
main._call_cache.clear()
ok("analyze: a warm-up fragment is not the comparator (latest REAL same-surface run is)", main.analyze_activity().get("previous_same_type", {}).get("activityId") == 2)
main.client, main._fit_records = _sva

_sp = [("2026-10-20", [_R(37.6, 12, 0), _R(37.6, 9, 0), _R(37.6, 8, 0)]), ("2026-11-03", [_R(37.6, 10, 0), _R(37.6, 9, 0), _R(37.6, 8, 1)]), ("2026-11-09", [_R(37.6, 4, 0), _R(30.6, 9, 0), _R(30.6, 8, 0)])]
_s = main._lift_suggest("Machine Shoulder Press", "3×8-10", _sp)
ok("suggest: one-off drop is NOT the anchor - start from the load he did in range (37.6)", _s["suggest"]["kg"] == 37.6 and "anchor_note" in _s["suggest"])
_lr = [("2026-11-03", [_R(14.5, 10, 0), _R(14.5, 9, 0), _R(14.5, 8, 0)]), ("2026-11-09", [_R(12, 13, 0), _R(12, 12, 2), _R(12, 10, 0)])]
ok("suggest: a drop after falling short of the range IS respected (stays at the lower load)", main._lift_suggest("Cable Lateral Raise", "3-4×10-15", _lr)["suggest"]["kg"] == 12)

# --- bed / wake time on the FoodLog row (isolated from the core close) ---
_svc, _svw, _svf, _svl = main.client, main._notion_write, main._find_row, main._log_training
class _GSl:
    def get_sleep_data(s, d): return {"dailySleepDTO": {"sleepStartTimestampLocal": 1794976806000, "sleepEndTimestampLocal": 1794998046000, "sleepTimeSeconds": 18660, "sleepScores": {"overall": {"value": 68}}}}
    def get_training_readiness(s, d): return [{"score": 60}]
    def get_activities_by_date(s, a, b): return []
    def get_stats(s, d): return {"totalKilocalories": 2800}
main.client = lambda: _GSl()
ok("sleep window: real Garmin sample -> 04:40 / 10:34 local", main._sleep_window("2026-11-18") == {"bed_time": "04:40", "wake_time": "10:34"})
class _GSn(_GSl):
    def get_sleep_data(s, d): return {"dailySleepDTO": {"calendarDate": d}}
main.client = lambda: _GSn()
ok("sleep window: no window yet -> {} (never a guess)", main._sleep_window("2026-11-19") == {})
class _GSx(_GSl):
    def get_sleep_data(s, d): raise RuntimeError("garmin down")
main.client = lambda: _GSx()
ok("sleep window: Garmin error -> {} (never raises)", main._sleep_window("2026-11-19") == {})
main.client = lambda: _GSl()
_sw = []
main._notion_write = lambda m, p, pl: (_sw.append(pl), {"id": "x"})[1]
ok("fill: columns missing in schema -> does nothing", main._fill_sleep_window({"id": "pg", "properties": {"kcal": {"number": 1}}}, "d") is None and _sw == [])
ok("fill: already filled -> never overwrites", main._fill_sleep_window({"id": "pg", "properties": {"bed_time": {"rich_text": [{"plain_text": "23:10"}]}, "wake_time": {"rich_text": []}}}, "d") is None and _sw == [])
_e = {"id": "pg", "properties": {"bed_time": {"rich_text": []}, "wake_time": {"rich_text": []}}}
ok("fill: empty columns -> writes ONLY bed/wake in its own PATCH", main._fill_sleep_window(_e, "d") == "04:40-10:34" and _sw == [{"properties": {"bed_time": {"rich_text": [{"text": {"content": "04:40"}}]}, "wake_time": {"rich_text": [{"text": {"content": "10:34"}}]}}}])
def _wboom(m, p, pl): raise RuntimeError("400 bad")
main._notion_write = _wboom
ok("fill: Notion write error -> note, never raises", main._fill_sleep_window(_e, "d").startswith("error"))
# full nightly close: sleep write failing must not block the TDEE/sync write
_cw = []
def _wsel(m, p, pl):
    if "bed_time" in pl["properties"]: raise RuntimeError("400 sleep col")
    _cw.append(sorted(pl["properties"])); return {"id": "x"}
main._notion_write = _wsel
main._find_row = lambda d: {"id": "pg", "properties": {"kcal": {"number": 2000}, "bed_time": {"rich_text": []}, "wake_time": {"rich_text": []}}}
main._log_training = lambda d, a: {"created": 0, "failed": 0}
_rc = main._close_one("2026-11-18")
ok("close: sleep-column failure leaves the core close intact", _rc["status"] == "updated" and _cw and "tdee_est" in _cw[0] and _rc["sleep_window"].startswith("error"))
main._notion_write = lambda m, p, pl: {"id": "x"}
main._find_row = lambda d: {"id": "pg", "properties": {"kcal": {"number": 2000}, "tdee_est": {"number": 2800}, "sync": {"select": {"name": "synced"}}, "sleep_score": {"number": 68}, "readiness": {"number": 60}, "bed_time": {"rich_text": []}, "wake_time": {"rich_text": []}}}
_rc = main._close_one("2026-11-18")
ok("close: already-synced day still gets its bed/wake filled", _rc["status"] == "already-synced" and _rc.get("sleep_window") == "04:40-10:34")
main.client, main._notion_write, main._find_row, main._log_training = _svc, _svw, _svf, _svl

# --- D262/D263: shoulder-press one-off drop in a MIXED session; partial-day close ---
_R = lambda kg, reps, rir=None, sets=1: {"kg": kg, "sets": sets, "reps": reps, "rir": rir}
_sp2 = [("2026-09-22", [_R(37.6, 10), _R(37.6, 10), _R(37.6, 8)]), ("2026-10-20", [_R(37.6, 12), _R(37.6, 9), _R(37.6, 7)]),
        ("2026-11-03", [_R(37.6, 10), _R(37.6, 9), _R(37.6, 8)]), ("2026-11-17", [_R(37.6, 12), _R(37.6, 8), _R(37.6, 7)]),
        ("2026-11-25", [_R(37.6, 7, 1), _R(33, 10, 1.5), _R(33, 9, 0)])]
_s2 = main._lift_suggest("Machine Shoulder Press", "3×8-10", _sp2)["suggest"]
ok("suggest: mixed session (a set still at 37.6) anchors on 37.6, not the 33 back-off", _s2["kg"] == 37.6 and "anchor_note" in _s2 and "dropped_from" not in _s2)
_sp3 = _sp2[:4] + [("2026-11-25", [_R(33, 10), _R(33, 9), _R(33, 9)])]
ok("suggest: established working load (4 sessions at 37.6) survives a one-off all-33 day", main._lift_suggest("Machine Shoulder Press", "3×8-10", _sp3)["suggest"]["kg"] == 37.6)
ok("partial: data ends 12:35 on D -> partial", main._stats_partial("2026-11-23", {"totalKilocalories": 1971, "wellnessEndTimeLocal": "2026-11-23T12:35:00.0", "durationInMilliseconds": 45300000}))
ok("partial: full day -> not partial", not main._stats_partial("2026-11-28", {"wellnessEndTimeLocal": "2026-11-29T00:00:00.0", "durationInMilliseconds": 86400000}))
ok("partial: no fields -> not partial (old behaviour)", not main._stats_partial("2026-11-28", {"totalKilocalories": 2500}))
_svc2, _svw2, _svf2, _svl2 = main.client, main._notion_write, main._find_row, main._log_training
class _GP:
    def get_activities_by_date(s, a, b): return []
    def get_stats(s, d): return {"totalKilocalories": 1971, "wellnessEndTimeLocal": d + "T12:35:00.0", "durationInMilliseconds": 45300000}
    def get_sleep_data(s, d): return {}
    def get_training_readiness(s, d): return []
_pw = []
main.client = lambda: _GP()
main._notion_write = lambda m, p, pl: (_pw.append(pl["properties"]), {"id": "x"})[1]
main._find_row = lambda d: {"id": "pg", "properties": {"kcal": {"number": 2197}}}
main._log_training = lambda d, a: {"created": 0, "failed": 0}
_pr = main._close_one("2026-11-23")
ok("close: half-day sync -> tag partial + baseline TDEE, never `synced` 1971", _pr.get("tag") == "partial" and _pw and _pw[0]["sync"]["select"]["name"] == "partial" and _pw[0]["tdee_est"]["number"] == 2000)
main.client, main._notion_write, main._find_row, main._log_training = _svc2, _svw2, _svf2, _svl2

import asyncio as _aio
from datetime import date as _dd, timedelta as _tdd
_sv = (main._close_one, main._find_row, main._update_progress, main.client, main._log_training)
_cd = []
main._close_one = lambda d: (_cd.append(d), {"date": d})[1]
_tdy = main._today_local()
_old_est = (_tdy - _tdd(days=5)).isoformat()
_old_ok = (_tdy - _tdd(days=6)).isoformat()
main._find_row = lambda d: {"properties": {"sync": {"select": {"name": "estimated" if d == _old_est else "synced"}}}}
main._update_progress = lambda pid: {"progress": "x"}
class _GT:
    def get_activities_by_date(s, a, b): return []
main.client = lambda: _GT()
main._log_training = lambda d, a: {}
_aio.run(main.closeday(None))
ok("closeday: re-closes an OLD estimated row (5 days back) but not an old synced one", _old_est in _cd and _old_ok not in _cd and len(_cd) == 4)
main._close_one, main._find_row, main._update_progress, main.client, main._log_training = _sv

# --- D291: running progress block ---
def _ra(d, km, mins, hr, tk="running", vo2=None):
    a = {"startTimeLocal": d + " 19:00:00", "distance": km * 1000, "duration": mins * 60, "averageHR": hr,
         "activityType": {"typeKey": tk}, "activityName": "Run"}
    if vo2: a["vO2MaxValue"] = vo2
    return a
_acts = [_ra("2026-11-10", 5, 40, 150, vo2=42), _ra("2026-11-15", 5, 40, 150), _ra("2026-11-20", 5, 40, 150),
         _ra("2026-12-10", 5, 37, 150), _ra("2026-12-20", 5, 37, 150), _ra("2026-12-26", 9, 70, 145, vo2=43),
         _ra("2026-12-28", 5, 37, 150), _ra("2026-12-29", 3, 40, 110),  # 13:20/km = walk on a belt, not a run
         _ra("2026-12-21", 5, 30, 155, "treadmill_running")]
_p = main._run_progress(_acts, "2026-12-30", "ดึงวิ่งกลับ 20-25 กม./สัปดาห์ + long run")
ok("progress: target parsed from Config", _p["target_km"] == [20, 25])
ok("progress: outdoor pace at same HR improves 40->37 min/5k (+8%)", _p["pace_at_same_hr"]["outdoor"]["change_pct"] > 5 and "ดีขึ้น" in " ".join(_p["headline"]))
ok("progress: treadmill kept separate (not enough data -> says so)", "change_pct" not in _p["pace_at_same_hr"]["treadmill"])
ok("progress: walk-pace belt session not counted as running km", _p["weeks"][0]["km"] == 5.0 and _p["weeks"][1]["km"] == 14.0)
ok("progress: long run found + VO2max drift", _p["last_long_run"] == "2026-12-26" and _p["vo2max"]["latest"][1] == 43)

print("\n=== %d passed, %d failed ===" % (P[0], len(F)))
if F: print("FAILURES:", F); raise SystemExit(1)
