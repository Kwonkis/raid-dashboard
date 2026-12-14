"""길드 리포트를 받아 data/raw/<코드>.json 으로 저장한다.

원본을 그대로 저장해 두므로, 지표 계산 방식을 바꿔도 API를 다시 부를 필요가 없다.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from . import config as C
from .config import rule_ids, rules_hash, scout_encounters
from .wcl import WCL, WCLError

Q_GUILD = """
query($id:Int){ guildData{ guild(id:$id){
  id name faction{ name } server{ name slug region{ slug compactName } } } } }"""

Q_ZONES = "{ worldData{ expansions{ id name zones{ id name frozen encounters{ id name } } } } }"

Q_REPORTS = """
query($gid:Int,$page:Int,$start:Float){ reportData{
  reports(guildID:$gid, page:$page, limit:25, startTime:$start){
    data{ code title startTime endTime zone{ id name } }
    has_more_pages current_page } } }"""

Q_REPORT = """
query($code:String){ reportData{ report(code:$code){
  code title startTime endTime zone{ id name }
  fights(killType: Encounters){
    id encounterID name kill startTime endTime fightPercentage bossPercentage size difficulty }
  masterData{ actors(type:"Player"){ id name type subType server } }
} } }"""

Q_ABILITIES = """
query($code:String){ reportData{ report(code:$code){
  masterData{ abilities{ gameID name type } } } } }"""


def _ms(date_str: str) -> float:
    d = datetime.strptime(str(date_str), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return d.timestamp() * 1000


def check(cfg: dict) -> None:
    """연결 점검: 인증 → 요청 한도 → 길드 → 존 목록 → 리포트 수."""
    wcl = WCL(cfg["wcl"]["host"])
    print("1) 토큰 발급 ... ", end="")
    wcl.token(force=True)
    print("성공")
    print("2) 요청 한도 ... ", end="")
    rl = wcl.rate_limit()
    print(f"시간당 {rl.get('limitPerHour')}포인트 중 {rl.get('pointsSpentThisHour')} 사용")
    print("3) 길드 조회 ... ", end="")
    data, _ = wcl.query(Q_GUILD, {"id": cfg["guild"]["id"]})
    g = (data.get("guildData") or {}).get("guild")
    if not g:
        print("실패: 길드 ID를 확인하세요.")
    else:
        srv = g.get("server") or {}
        reg = srv.get("region") or {}
        print(f"{g['name']} / 서버 {srv.get('name')} (slug={srv.get('slug')}) / 지역 slug={reg.get('slug')}")
        if srv.get("slug") and srv["slug"] != cfg["guild"]["server_slug"]:
            print(f"   ※ config.yaml 의 server_slug({cfg['guild']['server_slug']}) 와 다릅니다. {srv['slug']} 로 고치세요.")
        if reg.get("slug") and str(reg["slug"]).lower() != str(cfg["guild"]["region"]).lower():
            print(f"   ※ config.yaml 의 region({cfg['guild']['region']}) 과 다릅니다. {reg['slug']} 로 고치세요.")
    print("4) 존 목록")
    data, errs = wcl.query(Q_ZONES, tolerate=True)
    for exp in (data.get("worldData") or {}).get("expansions") or []:
        for z in exp.get("zones") or []:
            n = len(z.get("encounters") or [])
            frozen = " (동결)" if z.get("frozen") else ""
            print(f"   {z['id']:>5}  {z['name']}{frozen}  네임드 {n}")
    if errs:
        print("   일부 조회 실패:", errs[0].get("message"))
    print("5) 길드 리포트 ... ", end="")
    reps = list_reports(wcl, cfg)
    print(f"{len(reps)}개")
    for r in reps[:5]:
        day = datetime.fromtimestamp(r["startTime"] / 1000).strftime("%m/%d")
        print(f"   {day}  {r['code']}  {(r.get('zone') or {}).get('name')}  {r.get('title')}")


def list_reports(wcl: WCL, cfg: dict) -> list[dict]:
    out, page = [], 1
    start = _ms(cfg["collect"]["since"])
    zones = set(cfg["collect"].get("zones") or [])
    while True:
        data, _ = wcl.query(Q_REPORTS, {"gid": cfg["guild"]["id"], "page": page, "start": start})
        block = (data.get("reportData") or {}).get("reports") or {}
        for r in block.get("data") or []:
            if zones and (r.get("zone") or {}).get("id") not in zones:
                continue
            out.append(r)
        if not block.get("has_more_pages"):
            break
        page += 1
    return sorted(out, key=lambda r: r["startTime"])


def _fight_tables(wcl: WCL, code: str, fight_ids: list[int], per_request: int) -> dict:
    """전투별 딜/힐/사망 테이블과 역할 정보를 묶음 요청으로 받는다."""
    out: dict[str, dict] = {}
    for i in range(0, len(fight_ids), per_request):
        chunk = fight_ids[i:i + per_request]
        parts = []
        for f in chunk:
            parts.append(f"dd_{f}: table(fightIDs:[{f}], dataType: DamageDone)")
            parts.append(f"hl_{f}: table(fightIDs:[{f}], dataType: Healing)")
            parts.append(f"dt_{f}: table(fightIDs:[{f}], dataType: Deaths)")
            parts.append(f"pd_{f}: playerDetails(fightIDs:[{f}])")
        q = "query($code:String){ reportData{ report(code:$code){ %s } } }" % "\n".join(parts)
        data, errs = wcl.query(q, {"code": code}, tolerate=True)
        rep = (data.get("reportData") or {}).get("report") or {}
        if errs and not rep:
            raise WCLError("전투 테이블 조회 실패: " + str(errs[0].get("message")))
        for f in chunk:
            out[str(f)] = _slim_tables({k: rep.get(f"{k}_{f}") for k in ("dd", "hl", "dt", "pd")})
    return out


EVENT_KEYS = ("timestamp", "type", "fight", "sourceID", "targetID", "abilityGameID",
              "extraAbilityGameID", "amount", "absorbed", "resourceChange", "waste",
              "x", "y", "resourceActor", "hitType", "tick", "unmitigatedAmount")


def _slim_tables(t: dict) -> dict:
    """저장소에 쌓이는 용량을 줄이려고, 지표 계산에 쓰는 필드만 남긴다."""
    def entries(tbl):
        if not isinstance(tbl, dict):
            return None
        d = tbl.get("data", tbl) or {}
        return d.get("entries") or []

    out = {}
    for key in ("dd", "hl"):
        es = entries(t.get(key))
        out[key] = None if es is None else {"data": {"entries": [
            {k: e[k] for k in ("id", "name", "type", "icon", "total", "activeTime") if k in e} for e in es]}}
    es = entries(t.get("dt"))
    out["dt"] = None if es is None else {"data": {"entries": [
        {"id": e.get("id"), "name": e.get("name"), "timestamp": e.get("timestamp"),
         "killingBlow": {"name": (e.get("killingBlow") or e.get("ability") or {}).get("name")}} for e in es]}}
    pd = t.get("pd")
    if isinstance(pd, dict):
        d = pd.get("data", pd) or {}
        d = d.get("playerDetails", d) or {}
        out["pd"] = {"data": {"playerDetails": {role: [
            {"id": p.get("id"), "name": p.get("name"), "type": p.get("type"),
             "specs": [{"spec": s.get("spec")} for s in (p.get("specs") or [])[:1] if isinstance(s, dict)]}
            for p in d.get(role) or []] for role in ("tanks", "healers", "dps")}}}
    else:
        out["pd"] = None
    return out


def _slim_events(ev: dict) -> dict:
    out = {}
    for key, rows in ev.items():
        if rows is None:              # 조회 실패 표시는 그대로 둔다
            out[key] = None
            continue
        slim = []
        for e in rows or []:
            s = {k: e[k] for k in EVENT_KEYS if k in e}
            if key == "combatant":
                s["auras"] = [{"ability": a.get("ability") or a.get("abilityGameID") or a.get("guid")}
                              for a in e.get("auras") or []]
            slim.append(s)
        out[key] = slim
    return out


def _id_filter(ids: list[int], extra: str = "") -> str:
    return f"ability.id in ({','.join(str(i) for i in ids)})" + (f" and {extra}" if extra else "")


def _rule_events(wcl: WCL, code: str, fight_ids: list[int], end: float, rules: dict) -> dict:
    ev = {}
    # 전투 시작 시점의 버프(도핑) — 규칙이 비어 있어도 받아 둔다. 주문 ID 사전 만들 때 쓴다.
    ev["combatant"] = wcl.events(code, fight_ids, end, "CombatantInfo")
    ev["interrupts"] = wcl.events(code, fight_ids, end, "Interrupts")
    ev["dispels"] = wcl.events(code, fight_ids, end, "Dispels")
    # 물약·룬은 시전 기록으로도 남으므로(실제 로그에서 확인) 모든 규칙의 시전 기록을 기본으로 받는다.
    cast_ids = rule_ids(rules, "casts")
    ev["casts"] = wcl.events(code, fight_ids, end, "Casts", filter_expr=_id_filter(cast_ids, 'type = "cast"')) if cast_ids else []
    # 보조 경로: 버프가 걸린 기록(분노·돌방패·주문 작렬 등), 자원(마나) 획득 기록(룬·마나 물약).
    # 시전 기록과 비교해 큰 쪽을 사용 횟수로 쓴다. 보조 조회가 실패해도 시전 기록으로 판정한다.
    for key, dtype, ids, extra in (
            ("buff_uses", "Buffs", rule_ids(rules, "casts", "buff"), '(type = "applybuff" or type = "refreshbuff")'),
            ("resources", "Resources", rule_ids(rules, "casts", "resource"), "")):
        if not ids:
            ev[key] = []
            continue
        try:
            ev[key] = wcl.events(code, fight_ids, end, dtype, filter_expr=_id_filter(ids, extra))
        except WCLError as e:
            print(f"::warning::{code} {dtype} 기록 조회 실패 — 해당 물약 사용은 '미확인'으로 표시됩니다: {e}")
            ev[key] = None
    # 기믹 수행 판정용: 디버프가 걸리고 풀린 기록, 그 디버프가 터질 때의 피해 기록(위치 포함)
    mech = rules.get("mechanics") or []
    deb_ids = sorted({i for m in mech for i in m["debuff_ids"]})
    dmg_ids = sorted({i for m in mech for i in m["damage_ids"]})
    for key, dtype, ids, res in (("mech_debuffs", "Debuffs", deb_ids, False),
                                 ("mech_damage", "DamageTaken", dmg_ids, True)):
        if not ids:
            ev[key] = []
            continue
        try:
            ev[key] = wcl.events(code, fight_ids, end, dtype, filter_expr=_id_filter(ids), resources=res)
        except WCLError as e:
            print(f"::warning::{code} 기믹 {dtype} 기록 조회 실패 — 해당 기믹은 '미확인'으로 표시됩니다: {e}")
            ev[key] = None
    avoid_ids = rule_ids(rules, "avoidable")
    ev["avoid"] = wcl.events(code, fight_ids, end, "DamageTaken", filter_expr=_id_filter(avoid_ids)) if avoid_ids else []
    kick_ids = rule_ids(rules, "must_interrupt")
    ev["enemy_casts"] = wcl.events(code, fight_ids, end, "Casts", hostility="Enemies",
                                   filter_expr=_id_filter(kick_ids, 'type = "cast"')) if kick_ids else []
    return ev


def _rankings(wcl: WCL, code: str, kill_ids: list[int]) -> dict:
    """파스(%) 정보. 포에버 랭킹이 아직 닫혀 있으면 오류가 나므로 조용히 넘어간다."""
    if not kill_ids:
        return {"available": False}
    q = """query($code:String,$f:[Int]){ reportData{ report(code:$code){
      dps: rankings(fightIDs:$f, playerMetric: dps)
      hps: rankings(fightIDs:$f, playerMetric: hps) } } }"""
    try:
        data, errs = wcl.query(q, {"code": code, "f": kill_ids}, tolerate=True)
    except WCLError as e:
        return {"available": False, "error": str(e)}
    rep = (data.get("reportData") or {}).get("report") or {}
    ok = bool(rep.get("dps") or rep.get("hps"))
    return {"available": ok, "dps": rep.get("dps"), "hps": rep.get("hps"),
            "error": (errs[0].get("message") if errs else None)}


def _scout(wcl: WCL, code: str, fights: list[dict], encounters: list[int]) -> dict:
    """기믹 규칙을 만들기 전 살펴볼 자료: 지정한 네임드 전투의 디버프, 받은 피해(평타 제외), 시전 기록.
    피해·시전 기록에는 위치가 들어 있어 '누가 어디에 서 있었는지'를 확인할 수 있다."""
    ids = [f["id"] for f in fights if f.get("encounterID") in encounters]
    if not ids:
        return {}
    end = max(f["endTime"] for f in fights if f["id"] in ids)
    out: dict = {}
    for key, dtype, flt, res in (("debuffs", "Debuffs", None, False),
                                 ("damage", "DamageTaken", "ability.id != 1", True),
                                 ("casts", "Casts", 'type = "cast"', True)):
        try:
            out[key] = wcl.events(code, ids, end, dtype, filter_expr=flt, resources=res)
        except WCLError as e:
            print(f"::warning::{code} 자료 수집({dtype}) 실패: {e}")
            out[key] = None
    out = _slim_events(out)
    try:
        data, _ = wcl.query(Q_ABILITIES, {"code": code})
        seen = {e.get("abilityGameID") for rows in out.values() for e in rows or []}
        out["names"] = {str(a["gameID"]): a.get("name")
                        for a in (data["reportData"]["report"]["masterData"].get("abilities") or [])
                        if a.get("gameID") in seen}
    except (WCLError, KeyError, TypeError) as e:
        print(f"::warning::{code} 자료 수집(기술 이름) 실패: {e}")
        out["names"] = {}
    return out


def fetch_report(wcl: WCL, cfg: dict, rules: dict, code: str, cached: dict | None = None) -> dict:
    data, _ = wcl.query(Q_REPORT, {"code": code})
    base = (data.get("reportData") or {}).get("report")
    if not base:
        raise WCLError(f"리포트 {code} 를 읽을 수 없습니다(비공개이거나 삭제됨).")
    fights = base.get("fights") or []
    fight_ids = [f["id"] for f in fights]
    raw = {"code": code, "base": base, "fetched_at": time.time(), "rules_hash": rules_hash(rules)}
    if not fight_ids:
        raw.update({"fights": {}, "events": {}, "rankings": {"available": False}})
        return raw
    end = max(f["endTime"] for f in fights)
    same_fights = cached and [f["id"] for f in (cached["base"].get("fights") or [])] == fight_ids
    raw["fights"] = cached["fights"] if same_fights else _fight_tables(
        wcl, code, fight_ids, int(cfg["collect"]["fights_per_request"]))
    raw["events"] = _slim_events(_rule_events(wcl, code, fight_ids, end, rules))
    raw["rankings"] = _rankings(wcl, code, [f["id"] for f in fights if f.get("kill")])
    scout = scout_encounters(rules)
    if scout:
        raw["scout"] = _scout(wcl, code, fights, scout)
    return raw


def collect(cfg: dict, rules: dict, refresh: bool = False) -> list[str]:
    """새 리포트, 내용이 늘어난 리포트(업로드 중), 규칙이 바뀐 리포트만 받는다."""
    wcl = WCL(cfg["wcl"]["host"])
    C.RAW_DIR.mkdir(parents=True, exist_ok=True)
    reports = list_reports(wcl, cfg)
    print(f"길드 리포트 {len(reports)}개 확인")
    h = rules_hash(rules)
    done = []
    for r in reports:
        path = C.RAW_DIR / f"{r['code']}.json"
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        failed = cached and any(v is None for v in (cached.get("events") or {}).values())
        if cached and not refresh and not failed and cached.get("rules_hash") == h \
                and cached["base"].get("endTime") == r["endTime"]:
            continue                  # (조회에 실패한 항목이 있던 리포트는 다음 실행 때 다시 받는다)
        day = datetime.fromtimestamp(r["startTime"] / 1000).strftime("%m/%d")
        print(f"  수집: {day} {r['code']} {r.get('title')}")
        raw = fetch_report(wcl, cfg, rules, r["code"], None if refresh else cached)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        done.append(r["code"])
    rl = wcl.rate_limit()
    print(f"완료: {len(done)}개 갱신 / 이번 시간 사용 포인트 {rl.get('pointsSpentThisHour')}/{rl.get('limitPerHour')}")
    if done:            # 순위·올스타는 새로 받은 리포트가 있을 때만 다시 조회
        _extras(wcl, cfg)
    return done


def _extras(wcl: WCL, cfg: dict) -> None:
    """길드 순위·개인 올스타. 랭킹이 열리기 전에는 비어 있는 것이 정상."""
    from .metrics import roster_and_zones  # 순환 참조 방지
    names, zone_ids = roster_and_zones()
    out = {"fetched_at": time.time(), "guild": {}, "players": {}, "errors": []}
    for z in zone_ids:
        q = """query($id:Int,$z:Int){ guildData{ guild(id:$id){ zoneRanking(zoneId:$z){
          progress{ worldRank{ number } regionRank{ number } serverRank{ number } } } } } }"""
        try:
            data, errs = wcl.query(q, {"id": cfg["guild"]["id"], "z": z}, tolerate=True)
            zr = (((data.get("guildData") or {}).get("guild") or {}).get("zoneRanking")) or {}
            if zr.get("progress"):
                out["guild"][str(z)] = zr["progress"]
            if errs:
                out["errors"].append(str(errs[0].get("message")))
        except WCLError as e:
            out["errors"].append(str(e))
        for i in range(0, len(names), 10):
            chunk = names[i:i + 10]
            parts = [
                f'c{j}: character(name:{json.dumps(n, ensure_ascii=False)}, serverSlug:"{cfg["guild"]["server_slug"]}", '
                f'serverRegion:"{cfg["guild"]["region"]}"){{ zoneRankings(zoneID:{z}) }}'
                for j, n in enumerate(chunk)]
            try:
                data, errs = wcl.query("{ characterData{ %s } }" % "\n".join(parts), tolerate=True)
            except WCLError as e:
                out["errors"].append(str(e))
                break
            cd = data.get("characterData") or {}
            for j, n in enumerate(chunk):
                zr = (cd.get(f"c{j}") or {}).get("zoneRankings")
                if isinstance(zr, dict) and not zr.get("error"):
                    out["players"].setdefault(n, {})[str(z)] = zr
            if errs:
                out["errors"].append(str(errs[0].get("message")))
    out["errors"] = sorted(set(out["errors"]))[:5]
    (C.DATA_DIR / "rankings.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def spells(cfg: dict, code: str) -> None:
    """주문 ID 사전을 만들기 위한 후보 목록을 out/spells_<코드>.txt 로 뽑는다."""
    wcl = WCL(cfg["wcl"]["host"])
    data, _ = wcl.query(Q_REPORT, {"code": code})
    base = data["reportData"]["report"]
    fights = base.get("fights") or []
    if not fights:
        raise SystemExit("이 리포트에는 네임드 전투가 없습니다.")
    ids = [f["id"] for f in fights]
    end = max(f["endTime"] for f in fights)
    data, _ = wcl.query(Q_ABILITIES, {"code": code})
    names = {a["gameID"]: a.get("name") for a in (data["reportData"]["report"]["masterData"].get("abilities") or [])}
    nm = lambda i: names.get(i) or "?"
    lines = [f"# 리포트 {code} — {base.get('title')}", ""]

    lines.append("## 1) 전투 시작 시점에 걸려 있던 버프 (도핑 후보) — [주문ID] 이름 : 보유 인원(누적)")
    cnt: dict[int, int] = {}
    for e in wcl.events(code, ids, end, "CombatantInfo"):
        for a in e.get("auras") or []:
            i = a.get("ability") or a.get("abilityGameID") or a.get("guid")
            if i:
                cnt[i] = cnt.get(i, 0) + 1
                names.setdefault(i, a.get("name"))
    for i, c in sorted(cnt.items(), key=lambda x: -x[1]):
        lines.append(f"[{i}] {nm(i)} : {c}")

    q = """query($code:String,$f:[Int]){ reportData{ report(code:$code){
      taken: table(fightIDs:$f, dataType: DamageTaken, viewBy: Ability)
      pcasts: table(fightIDs:$f, dataType: Casts, viewBy: Ability)
      ecasts: table(fightIDs:$f, dataType: Casts, hostilityType: Enemies, viewBy: Ability) } } }"""
    data, errs = wcl.query(q, {"code": code, "f": ids}, tolerate=True)
    rep = (data.get("reportData") or {}).get("report") or {}
    for key, title in (("taken", "## 2) 공대원이 받은 피해 (피할 수 있는 피해 후보) — [주문ID] 이름 : 총 피해"),
                       ("pcasts", "## 3) 공대원 시전 (물약·생존기 후보) — [주문ID] 이름 : 시전 수"),
                       ("ecasts", "## 4) 적 시전 (차단 대상 후보) — [주문ID] 이름 : 시전 수")):
        lines += ["", title]
        entries = (((rep.get(key) or {}).get("data")) or {}).get("entries") or []
        for e in sorted(entries, key=lambda x: -(x.get("total") or 0)):
            lines.append(f"[{e.get('guid')}] {e.get('name')} : {e.get('total')}")
        if not entries:
            lines.append("(비어 있음 — 응답 형식이 예상과 다를 수 있습니다)")
    if errs:
        lines += ["", "조회 오류: " + str(errs[0].get("message"))]
    C.OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = C.OUT_DIR / f"spells_{code}.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"저장: {path}  (이 목록에서 필요한 주문 ID를 골라 rules.yaml 에 적으세요)")
