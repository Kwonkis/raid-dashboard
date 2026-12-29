"""길드 리포트를 받아 data/raw/<코드>.json 으로 저장한다.

원본을 그대로 저장해 두므로, 지표 계산 방식을 바꿔도 API를 다시 부를 필요가 없다.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from . import config as C
from .config import group_sigs, kit_plan, position_encounters, raw_sigs, rule_ids, rules_hash, scout_encounters, track_plan
from .wcl import WCL, WCLError, WCLPointsError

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

# 적(NPC)과 소환수 목록: 쫄 딜 집계에서 넴드와 쫄을 가르고, 소환수의 피해를 주인에게 합치는 데 쓴다
Q_ACTORS = """
query($code:String){ reportData{ report(code:$code){
  masterData{ npcs: actors(type:"NPC"){ id name gameID subType }
              pets: actors(type:"Pet"){ id name petOwner } } } } }"""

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
    from .metrics import ZONE_ENCOUNTERS            # 순환 참조 방지
    # 공격대 리포트만 받는다(던전 리포트는 받지 않는다). config.yaml collect.zones 에 적은 존은 추가로 받는다
    zones = set(ZONE_ENCOUNTERS) | {int(z) for z in cfg["collect"].get("zones") or []}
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


EVENT_KEYS = ("timestamp", "type", "fight", "sourceID", "targetID", "sourceInstance", "targetInstance", "abilityGameID",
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


WEAPON_SLOTS = (15, 16, 17)
RANK_RETRY_SECONDS = 3 * 3600
RANK_REFRESH_HOURS = 6        # 새 전투가 없어도 순위·올스타를 다시 받는 간격(와우로그 순위는 로그를 올린 뒤에도 계속 바뀐다). config.yaml 의 collect.rank_refresh_hours 로 바꿀 수 있고 0 이면 끈다


POS_KEYS = ("timestamp", "fight", "sourceID", "x", "y", "resourceActor")     # 위치 기록은 필요한 값만 남긴다


def _slim_events(ev: dict) -> dict:
    out = {}
    for key, rows in ev.items():
        if rows is None:              # 조회 실패 표시는 그대로 둔다
            out[key] = None
            continue
        slim = []
        for e in rows or []:
            s = {k: e[k] for k in (POS_KEYS if key == "mech_pos" else EVENT_KEYS) if k in e}
            if key == "combatant":
                s["auras"] = [{"ability": a.get("ability") or a.get("abilityGameID") or a.get("guid")}
                              for a in e.get("auras") or []]
                # 무기 칸(주무기 15, 보조 16, 원거리 17)의 아이템과 임시 마법부여(숫돌·오일·독 등)
                gear = e.get("gear") if isinstance(e.get("gear"), list) else []
                s["gear_n"] = len(gear)
                s["wpn"] = [{"s": i, "id": it.get("id"), "te": it.get("temporaryEnchant") or 0}
                            for i in WEAPON_SLOTS if i < len(gear)
                            for it in [gear[i] if isinstance(gear[i], dict) else {}] if it.get("id")]
            slim.append(s)
        out[key] = slim
    return out


def _id_filter(ids: list[int], extra: str = "") -> str:
    return f"ability.id in ({','.join(str(i) for i in ids)})" + (f" and {extra}" if extra else "")


def _rule_events(wcl: WCL, code: str, fight_ids: list[int], end: float, rules: dict,
                 only: set | None = None, fights: list[dict] | None = None) -> dict:
    """규칙에 필요한 이벤트. only 를 주면 그 항목만 받는다(규칙이 바뀐 항목만 다시 받을 때)."""
    ev_ = lambda dtype, ids, extra="", **kw: wcl.events(code, fight_ids, end, dtype,
                                                        filter_expr=_id_filter(ids, extra), **kw)
    cast_ids = rule_ids(rules, "casts")
    mech = rules.get("mechanics") or []
    deb_ids = sorted({i for m in mech for i in m["debuff_ids"]})
    dmg_ids = sorted({i for m in mech for i in m["damage_ids"]})
    eb_ids = sorted({i for m in mech for i in m["enemy_buff_ids"] + m["shield_buff_ids"]})
    mc_ids = sorted({i for m in mech if m["type"] in ("cooldown_use", "cast_missing", "cast_count")
                     for i in m["spell_ids"]})
    eh_ids = sorted({i for m in mech for i in m["tick_heal_ids"]})
    avoid_ids, kick_ids = rule_ids(rules, "avoidable"), rule_ids(rules, "must_interrupt")
    buff_ids, res_ids = rule_ids(rules, "casts", "buff"), rule_ids(rules, "casts", "resource")
    # (항목, 받는 방법, 실패해도 넘어갈지, 실패 시 안내)
    # 위치 기록: '빠져서 해제' 판정이 있는 네임드 전투만, 공대원 시전 기록에 딸린 위치를 받는다
    pos_enc = position_encounters(rules)
    pos_fights = [f for f in fights or [] if f.get("encounterID") in pos_enc]
    pos_ids = [f["id"] for f in pos_fights]
    pos_end = max((f["endTime"] for f in pos_fights), default=0)
    plan = [
        ("mech_pos", lambda: wcl.events(code, pos_ids, pos_end, "Casts", filter_expr='type = "cast"', resources=True)
         if pos_ids else [], "해당 기믹은 '미확인'으로 표시됩니다"),
        # 전투 시작 시점의 버프(도핑) — 규칙이 비어 있어도 받아 둔다. 주문 ID 사전 만들 때 쓴다.
        ("combatant", lambda: wcl.events(code, fight_ids, end, "CombatantInfo"), None),
        ("interrupts", lambda: wcl.events(code, fight_ids, end, "Interrupts"), None),
        ("dispels", lambda: wcl.events(code, fight_ids, end, "Dispels"), None),
        # 물약·룬은 시전 기록으로도 남으므로(실제 로그에서 확인) 모든 규칙의 시전 기록을 기본으로 받는다.
        ("casts", lambda: ev_("Casts", cast_ids, 'type = "cast"') if cast_ids else [], None),
        # 보조 경로: 버프가 걸린 기록(분노·돌방패·주문 작렬 등), 자원(마나) 획득 기록(룬·마나 물약).
        ("buff_uses", lambda: ev_("Buffs", buff_ids, '(type = "applybuff" or type = "refreshbuff")') if buff_ids else [],
         "해당 물약 사용은 '미확인'으로 표시됩니다"),
        ("resources", lambda: ev_("Resources", res_ids) if res_ids else [], "해당 물약 사용은 '미확인'으로 표시됩니다"),
        # 기믹 수행 판정용: 디버프가 걸리고 풀린 기록, 그 디버프가 터질 때의 피해 기록(위치 포함)
        ("mech_debuffs", lambda: ev_("Debuffs", deb_ids) if deb_ids else [], "해당 기믹은 '미확인'으로 표시됩니다"),
        ("mech_damage", lambda: ev_("DamageTaken", dmg_ids, resources=True) if dmg_ids else [],
         "해당 기믹은 '미확인'으로 표시됩니다"),
        # 적에게 걸리고 풀린 버프(보호막 등): '걸리면 바로 쳐야 하는' 기믹의 시작·끝 시각
        ("mech_ebuffs", lambda: ev_("Buffs", eb_ids, hostility="Enemies") if eb_ids else [],
         "해당 기믹은 '미확인'으로 표시됩니다"),
        # 적이 받은 치유: 적에게 걸린 지속 치유(회복 등)가 풀리기 전에 몇 번 틱했는지
        ("mech_eheal", lambda: ev_("Healing", eh_ids, hostility="Enemies") if eh_ids else [],
         "해당 항목은 '미확인'으로 표시됩니다"),
        # 기믹 판정용 공대원 시전: 쿨기를 언제 썼는지, 꼭 써야 하는 기술(덫·토템)을 썼는지
        ("mech_casts", lambda: ev_("Casts", mc_ids, 'type = "cast"') if mc_ids else [],
         "해당 항목은 '미확인'으로 표시됩니다"),
        ("avoid", lambda: ev_("DamageTaken", avoid_ids) if avoid_ids else [], None),
        ("enemy_casts", lambda: ev_("Casts", kick_ids, 'type = "cast"', hostility="Enemies") if kick_ids else [], None),
    ]
    ev = {}
    for key, fetch, soft in plan:
        if only is not None and key not in only:
            continue
        try:
            ev[key] = fetch()
        except WCLPointsError:
            raise
        except WCLError as e:
            if soft is None:
                raise
            print(f"::warning::{code} {key} 기록 조회 실패 — {soft}: {e}")
            ev[key] = None
    return ev


TRACK_PRE, TRACK_POST, TRACK_MAX = 3000, 9000, 15000      # 기믹 시작 앞뒤로 남겨 둘 구간(ms)
ACT_PRE, ACT_POST = 5000, 12000
PHASE_GAP = 15000                                           # 적이 이만큼(ms) 안 맞다가 다시 맞으면 '재등장'으로 본다


def _mech_track(wcl: WCL, code: str, fights: list[dict], rules: dict, events: dict, players: set) -> tuple:
    """이동 판정·대상 전환 판정·쫄 딜 집계에 쓸 기록을 받는다.
    → (위치 기록, 공격 기록, 대상별 피해, 적 목록, 등장 구간, NPC 치유)

    - 위치 기록(mech_track): 디버프에 걸린 사람의, 걸리기 3초 전 ~ 풀린 뒤 3초 사이 위치.
      위치는 '그 사람의 기록이 찍힌 순간'에만 알 수 있어 시전·받은 피해·받은 치유 기록을 모두 모은다.
    - 공격 기록(mech_acts): 적에게 버프(보호막)가 걸린 뒤 그 적을 친 기록과 그 적을 대상으로 한 시전 기록.
    - 대상별 피해(mech_targets): 쫄 딜을 보는 네임드 전투에서 (전투, 사람, 적)별 피해 합계. 소환수의 피해는 주인에게 합친다.
    - 적 목록(npcs): {적 id: {name, gameID, subType}} — subType 이 "Boss" 인 적을 넴드로 본다.
    - 등장 구간(mech_phases): 적마다 실제 피해가 들어가기 시작한 시각들 — '그 적이 등장했을 때 쿨기를 썼는지'에 쓴다.
    - NPC 치유(mech_heals): 공대원이 아닌 대상(아군 NPC)이 받은 치유를 (전투, 치유한 사람, 대상)별로 합친 것.
    전투 전체를 받은 뒤 필요한 구간·합계만 남기므로 저장되는 양은 작다. 필요한 디버프·버프 기록이 없으면 전부 None."""
    plan = track_plan(rules)
    enc_of = {f["id"]: f.get("encounterID") for f in fights}
    move_ids = [f["id"] for f in fights if f.get("encounterID") in plan["move"]]
    swap_ids = [f["id"] for f in fights if f.get("encounterID") in plan["swap"]]
    add_ids = [f["id"] for f in fights if f.get("encounterID") in plan["adds"]]
    heal_ids = [f["id"] for f in fights if f.get("encounterID") in plan["heals"]]
    trap_ids = [f["id"] for f in fights if f.get("encounterID") in plan["traps"]]      # traps 는 adds 에 들어 있다
    name_ids = {f["id"] for f in fights if f.get("encounterID") in plan["names"]}
    if not move_ids and not swap_ids and not add_ids and not heal_ids and not name_ids:
        return [], [], [], {}, [], [], [], []
    deb, ebf = events.get("mech_debuffs"), events.get("mech_ebuffs")
    if (move_ids and deb is None) or ((swap_ids or name_ids) and ebf is None):
        return None, None, None, None, None, None, None, None
    mech = [r for r in rules.get("mechanics") or [] if r["configured"]]
    ts = lambda e: e.get("timestamp") or 0
    end = max(f["endTime"] for f in fights
              if f["id"] in set(move_ids) | set(swap_ids) | set(add_ids) | set(heal_ids) | name_ids)

    # 1) 이동 판정 구간: (전투, 사람) → [(시작, 끝)]
    deb_ids: dict[int, set] = {}
    for r in mech:
        if r["type"] == "move_after":
            deb_ids.setdefault(r["encounter_id"], set()).update(r["debuff_ids"])
    win: dict[tuple, list] = {}
    opened: dict[tuple, float] = {}
    for e in sorted(deb or [], key=ts):
        fid, pid, ab = e.get("fight"), e.get("targetID"), e.get("abilityGameID")
        if pid not in players or ab not in deb_ids.get(enc_of.get(fid), ()):
            continue
        if e.get("type") == "applydebuff":
            opened.setdefault((fid, pid, ab), ts(e))
        elif e.get("type") == "removedebuff" and (fid, pid, ab) in opened:
            a = opened.pop((fid, pid, ab))
            win.setdefault((fid, pid), []).append((a - TRACK_PRE, min(ts(e), a + TRACK_MAX) + 3000))
    for (fid, pid, _), a in opened.items():
        win.setdefault((fid, pid), []).append((a - TRACK_PRE, a + TRACK_POST))

    # 2) 대상 전환 판정 구간: (전투, 버프가 걸린 적) → [(시작, 끝)]
    awin: dict[tuple, list] = {}
    for r in mech:
        if r["type"] != "swap_target":
            continue
        for e in ebf or []:
            if e.get("type") == "applybuff" and e.get("abilityGameID") in r["enemy_buff_ids"] \
                    and enc_of.get(e.get("fight")) == r["encounter_id"]:
                awin.setdefault((e.get("fight"), e.get("targetID")), []).append(
                    (ts(e) - ACT_PRE, ts(e) + r["window"] * 1000 + ACT_POST))

    inside = lambda spans, t: any(a <= t <= b for a, b in spans)
    pos, seen = [], set()
    acts: list[dict] = []
    done_ids = sorted(set(swap_ids if awin else []) | set(add_ids))
    # 갇힌 사람을 가리는 네임드가 있으면 맞은 적의 위치도 함께 받는다(적의 위치 = 그 안에 갇힌 사람의 위치)
    done = wcl.events(code, done_ids, end, "DamageDone", resources=bool(trap_ids)) if done_ids else []
    if win or awin:
        casts = wcl.events(code, sorted(set(move_ids) | set(swap_ids)), end, "Casts", resources=True)
        sources = [casts]
        if win:
            sources.append(wcl.events(code, move_ids, end, "DamageTaken", resources=True))
            try:                                    # 받은 치유 기록: 위치 표본을 늘리는 보조 자료(실패해도 진행)
                sources.append(wcl.events(code, move_ids, end, "Healing", resources=True))
            except WCLPointsError:
                raise
            except WCLError as e:
                print(f"::warning::{code} 위치 기록(치유) 조회 실패 — 시전·피해 기록만으로 판정합니다: {e}")
            for rows in sources:
                for e in rows:
                    if e.get("x") is None or e.get("y") is None or e.get("resourceActor") not in (1, 2):
                        continue
                    who = e.get("sourceID") if e["resourceActor"] == 1 else e.get("targetID")
                    k = (e.get("fight"), who)
                    if k in win and (ts(e), who) not in seen and inside(win[k], ts(e)):
                        seen.add((ts(e), who))
                        pos.append({"timestamp": ts(e), "fight": e.get("fight"), "p": who, "x": e["x"], "y": e["y"]})
        if awin:
            for e in done:
                k = (e.get("fight"), e.get("targetID"))
                if e.get("sourceID") in players and k in awin and inside(awin[k], ts(e)):
                    acts.append({"timestamp": ts(e), "type": "damage", "fight": e.get("fight"),
                                 "sourceID": e["sourceID"], "targetID": e.get("targetID"),
                                 "abilityGameID": e.get("abilityGameID"), "tick": bool(e.get("tick"))})
            for e in casts:
                k = (e.get("fight"), e.get("targetID"))
                if e.get("sourceID") in players and k in awin and inside(awin[k], ts(e)):
                    acts.append({"timestamp": ts(e), "type": e.get("type") or "cast", "fight": e.get("fight"),
                                 "sourceID": e["sourceID"], "targetID": e.get("targetID"),
                                 "abilityGameID": e.get("abilityGameID")})
    pos.sort(key=lambda e: (e["timestamp"], e["p"]))
    acts.sort(key=ts)

    # 3) 대상별 피해 합계(쫄 딜). 적 목록·소환수 주인은 한 번의 질의로 받는다(실패하면 넴드 구분을 피해량 순위로 대신한다)
    targets, npcs, phases, heals = [], {}, [], []
    owner: dict[int, int] = {}
    if add_ids or heal_ids or name_ids:
        try:
            data, _ = wcl.query(Q_ACTORS, {"code": code})
            md = ((data.get("reportData") or {}).get("report") or {}).get("masterData") or {}
            npcs = {str(a["id"]): {"name": a.get("name"), "gameID": a.get("gameID"), "subType": a.get("subType")}
                    for a in md.get("npcs") or [] if a.get("id") is not None}
            owner = {a["id"]: a.get("petOwner") for a in md.get("pets") or [] if a.get("petOwner") in players}
        except WCLPointsError:
            raise
        except (WCLError, KeyError, TypeError) as e:
            print(f"::warning::{code} 적·소환수 목록 조회 실패 — 넴드는 피해량 순위로 가립니다: {e}")
    if add_ids:
        add_set, agg, hits = set(add_ids), {}, {}
        for e in done:
            src = e.get("sourceID")
            pid = src if src in players else owner.get(src)
            tgt = e.get("targetID")
            if e.get("fight") not in add_set or pid is None or tgt is None or tgt in players or tgt in owner:
                continue
            amt = int(e.get("amount") or 0) + int(e.get("absorbed") or 0)
            if amt > 0:
                agg[(e["fight"], pid, tgt)] = agg.get((e["fight"], pid, tgt), 0) + amt
                hits.setdefault((e["fight"], tgt), []).append(ts(e))
        targets = [{"fight": f, "p": pid, "t": tgt, "a": a} for (f, pid, tgt), a in sorted(agg.items())]
        # 적이 맞기 시작한 시각들(등장·재등장): 실제 피해가 PHASE_GAP 이상 끊겼다가 다시 들어오면 새 구간으로 본다.
        # 피해 0(면역·빗나감)은 세지 않는다 — 아직 등장하지 않은 적에게도 0 피해 기록은 찍힌다
        for (f, tgt), tt in sorted(hits.items()):
            tt.sort()
            starts = [t for i, t in enumerate(tt) if i == 0 or t - tt[i - 1] >= PHASE_GAP]
            phases.append({"fight": f, "t": tgt, "starts": starts})
    # 4) 아군 NPC 가 받은 치유 합계(지정한 대상을 누가 얼마나 치유했는지). 초과 치유는 amount 에 들어 있지 않다
    if heal_ids:
        heal_set, hagg = set(heal_ids), {}
        try:
            healed = wcl.events(code, heal_ids, end, "Healing")
        except WCLPointsError:
            raise
        except WCLError as e:                       # 이 항목만 비워 두고(다음 실행에서 다시 받음) 나머지 기록은 살린다
            print(f"::warning::{code} NPC 치유 기록 조회 실패 — 해당 항목은 '미확인'으로 표시됩니다: {e}")
            healed = None
        for e in healed or []:
            src = e.get("sourceID")
            pid = src if src in players else owner.get(src)
            tgt = e.get("targetID")
            if e.get("fight") not in heal_set or pid is None or tgt is None or tgt in players or tgt in owner:
                continue
            amt = int(e.get("amount") or 0)
            if amt > 0:
                hagg[(e["fight"], pid, tgt)] = hagg.get((e["fight"], pid, tgt), 0) + amt
        heals = None if healed is None else \
            [{"fight": f, "p": pid, "t": tgt, "a": a} for (f, pid, tgt), a in sorted(hagg.items())]
    # 5) 갇힌 사람 가리기(credit_trapped): 지정한 적이 맞은 기록(시각·개체·위치)과, 그 무렵 공대원의 위치.
    #    공대원 위치는 그 사람이 피해를 받은 기록에서 얻는다(전투 내내 광역 피해가 들어오므로 표본이 촘촘하다)
    tdmg, tpos = [], []
    if trap_ids:
        mech_r = [r for r in rules.get("mechanics", []) if r["configured"] and r["type"] == "add_damage"
                  and r["credit_trapped"] and r["target_names"]]
        want = {(r["encounter_id"], n.casefold()) for r in mech_r for n in r["target_names"]}
        is_trap = lambda f, t: (enc_of.get(f), str((npcs.get(str(t)) or {}).get("name") or "").casefold()) in want
        trap_set = set(trap_ids)
        for e in done:
            src = e.get("sourceID")
            pid = src if src in players else owner.get(src)
            amt = int(e.get("amount") or 0) + int(e.get("absorbed") or 0)
            if e.get("fight") in trap_set and pid is not None and amt > 0 and is_trap(e.get("fight"), e.get("targetID")):
                tdmg.append({"timestamp": ts(e), "fight": e["fight"], "p": pid, "t": e.get("targetID"),
                             "i": e.get("targetInstance"), "a": amt,
                             # 준 피해 기록의 위치는 맞은 적(resourceActor 2)의 위치다
                             **({"x": e.get("x"), "y": e.get("y")} if e.get("resourceActor") == 2 else {"x": None, "y": None})})
        tdmg.sort(key=ts)
        twin: dict[int, list] = {}                  # 전투별 [적이 맞기 시작한 시각 − 3초, 마지막으로 맞은 시각]
        for e in tdmg:
            w = twin.setdefault(e["fight"], [])
            if w and ts(e) - w[-1][1] <= PHASE_GAP:
                w[-1][1] = ts(e)
            else:
                w.append([ts(e) - 3000, ts(e)])
        if twin:
            try:
                taken = wcl.events(code, sorted(twin), end, "DamageTaken", resources=True)
            except WCLPointsError:
                raise
            except WCLError as e:                   # 이 항목만 비워 두고(다음 실행에서 다시 받음) 나머지 기록은 살린다
                print(f"::warning::{code} 위치 기록 조회 실패 — 갇힌 사람을 가리지 못해 평균 딜을 넣지 않습니다: {e}")
                taken = None
            if taken is None:
                tpos = None
            else:
                seen_p = set()
                for e in taken:
                    who = e.get("targetID")
                    if e.get("x") is None or e.get("resourceActor") != 2 or who not in players or (ts(e), who) in seen_p:
                        continue
                    if inside(twin.get(e.get("fight"), []), ts(e)):
                        seen_p.add((ts(e), who))
                        tpos.append({"timestamp": ts(e), "fight": e["fight"], "p": who, "x": e["x"], "y": e["y"]})
                tpos.sort(key=lambda e: (e["timestamp"], e["p"]))
    used = {str(x["t"]) for x in targets} | {str(x["t"]) for x in heals or []} \
        | {str(e.get("targetID")) for e in ebf or [] if e.get("fight") in name_ids}   # 버프가 걸린 적(넴드인지 가릴 때)
    npcs = {k: v for k, v in npcs.items() if k in used}
    return pos, acts, targets, npcs, phases, heals, tdmg, tpos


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


SCOUT_MAX_FIGHTS = 4          # 자료 수집은 네임드마다 이만큼의 전투만(처치한 전투 먼저, 그다음 긴 순서) — 기록이 커서


def _kit(wcl: WCL, code: str, fights: list[dict], rules: dict, players: set) -> dict | None:
    """전투 전체의 기록이 필요한 기믹용 자료(config.kit_plan).
    - dmg: 지정한 적(토템·넴드)을 공대원이 친 기록 [{timestamp, fight, p(사람, 소환수는 주인), t(적), i(개체 번호), a(피해), k(틱이면 1)}]
    - casts: 묶음이 나오는 시각을 알려 주는 적의 시전 [{timestamp, fight, abilityGameID}]
    - ff: 공대원이 공대원에게 준 피해 [{timestamp, fight, p(친 사람), v(맞은 사람), a, k}]
    - npcs: {적 id: 이름}
    조회에 실패하면 None(다음 실행에서 다시 받는다)."""
    plan = kit_plan(rules)
    enc_of = {f["id"]: f.get("encounterID") for f in fights}
    dmg_f = [f["id"] for f in fights if f.get("encounterID") in plan["dmg"]]
    ff_f = [f["id"] for f in fights if f.get("encounterID") in plan["ff"]]
    out: dict = {"dmg": [], "casts": [], "ff": [], "npcs": {}}
    if not dmg_f and not ff_f:
        return out
    ts = lambda e: e.get("timestamp") or 0
    amt = lambda e: int(e.get("amount") or 0) + int(e.get("absorbed") or 0)
    tick = lambda e: {"k": 1} if e.get("tick") else {}
    try:
        data, _ = wcl.query(Q_ACTORS, {"code": code})
        md = ((data.get("reportData") or {}).get("report") or {}).get("masterData") or {}
        names = {a["id"]: str(a.get("name") or "") for a in md.get("npcs") or [] if a.get("id") is not None}
        owner = {a["id"]: a.get("petOwner") for a in md.get("pets") or [] if a.get("petOwner") in players}
        who = lambda s: s if s in players else owner.get(s)
        if dmg_f:
            end = max(f["endTime"] for f in fights if f["id"] in dmg_f)
            for e in wcl.events(code, dmg_f, end, "DamageDone"):
                pid, tgt = who(e.get("sourceID")), e.get("targetID")
                if e.get("type") != "damage" or pid is None or amt(e) <= 0 \
                        or names.get(tgt, "").casefold() not in plan["dmg"].get(enc_of.get(e.get("fight")), []):
                    continue
                out["dmg"].append({"timestamp": ts(e), "fight": e["fight"], "p": pid, "t": tgt,
                                   "i": e.get("targetInstance") or 0, "a": amt(e), **tick(e)})
                out["npcs"][str(tgt)] = names[tgt]
            want_c = sorted({c for f in dmg_f for c in plan["casts"].get(enc_of[f], [])})
            if want_c:
                flt = 'type = "cast" and ability.id in (' + ",".join(map(str, want_c)) + ")"
                out["casts"] = [{"timestamp": ts(e), "fight": e["fight"], "abilityGameID": e.get("abilityGameID")}
                                for e in wcl.events(code, dmg_f, end, "Casts", hostility="Enemies", filter_expr=flt)
                                if e.get("type") == "cast" and e.get("abilityGameID") in want_c]
        if ff_f:
            end = max(f["endTime"] for f in fights if f["id"] in ff_f)
            for e in wcl.events(code, ff_f, end, "DamageTaken"):
                pid, v = who(e.get("sourceID")), e.get("targetID")
                if e.get("type") != "damage" or pid is None or v not in players or pid == v or amt(e) <= 0:
                    continue
                out["ff"].append({"timestamp": ts(e), "fight": e["fight"], "p": pid, "v": v, "a": amt(e), **tick(e)})
    except WCLPointsError:
        raise
    except (WCLError, KeyError, TypeError) as e:
        print(f"::warning::{code} 기믹 판정용 공격 기록 조회 실패 — 다음 실행에서 다시 받습니다: {e}")
        return None
    for k in ("dmg", "casts", "ff"):
        out[k].sort(key=ts)
    return out


def _scout(wcl: WCL, code: str, fights: list[dict], encounters: list[int], players: set | None = None) -> dict:
    """기믹 규칙을 만들기 전 살펴볼 자료: 지정한 네임드 전투의 디버프, 받은 피해(평타 제외), 시전 기록,
    적에게 걸린 버프(보호막 등), 공대원이 준 피해, 적의 시전, 적이 받은 치유, 아군 NPC 가 받은 치유.
    피해·시전 기록에는 위치가 들어 있어 '누가 어디에 서 있었는지', '언제 누구를 쳤는지'를 확인할 수 있다.
    트라이가 많은 네임드는 기록이 수십 MB 가 되므로 네임드마다 SCOUT_MAX_FIGHTS 개 전투만 받는다."""
    ids = []
    for enc in encounters:
        mine = sorted((f for f in fights if f.get("encounterID") == enc),
                      key=lambda f: (not f.get("kill"), -(f["endTime"] - f["startTime"])))
        ids += [f["id"] for f in mine[:SCOUT_MAX_FIGHTS]]
    ids.sort()
    if not ids:
        return {}
    end = max(f["endTime"] for f in fights if f["id"] in ids)
    out: dict = {"fights": ids}
    for key, dtype, flt, res, host in (("debuffs", "Debuffs", None, False, "Friendlies"),
                                       ("damage", "DamageTaken", "ability.id != 1", True, "Friendlies"),
                                       ("casts", "Casts", 'type = "cast"', True, "Friendlies"),
                                       # 적에게 걸린 버프: '보호막이 걸리면 바로 쳐야 하는' 기믹의 시작 시각
                                       ("ebuffs", "Buffs", None, False, "Enemies"),
                                       # 공대원이 준 피해(위치 포함): 대상 전환이 늦은 사람, 이동 여부 확인
                                       ("done", "DamageDone", None, True, "Friendlies"),
                                       # 적의 시전: 등장·단계 전환 같은 '언제'를 알아내는 데 쓴다
                                       ("ecasts", "Casts", None, False, "Enemies"),
                                       # 적이 받은 치유: 적에게 걸린 지속 치유가 몇 번 틱했는지
                                       ("eheal", "Healing", None, False, "Enemies"),
                                       # 공대원이 한 치유: 아군 NPC 에게 한 것만 남긴다(아래에서 걸러 냄)
                                       ("nheal", "Healing", None, False, "Friendlies")):
        try:
            out[key] = wcl.events(code, ids, end, dtype, hostility=host, filter_expr=flt, resources=res)
        except WCLPointsError:
            raise
        except WCLError as e:
            print(f"::warning::{code} 자료 수집({dtype}) 실패: {e}")
            out[key] = None
    if out.get("nheal") is not None:                # 공대원끼리의 치유는 버리고, 공대원이 아닌 대상에게 한 치유만 남긴다
        out["nheal"] = [e for e in out["nheal"] if e.get("targetID") not in (players or set())
                        and e.get("sourceID") in (players or {e.get("sourceID")})]
    kept_ids = out.pop("fights")
    out = _slim_events(out)
    out["fights"] = kept_ids
    try:                                            # 적 이름(누가 누구인지) — 실패해도 진행
        data, _ = wcl.query(Q_ACTORS, {"code": code})
        md = ((data.get("reportData") or {}).get("report") or {}).get("masterData") or {}
        out["npcs"] = {str(a["id"]): {"name": a.get("name"), "gameID": a.get("gameID"), "subType": a.get("subType")}
                       for a in md.get("npcs") or [] if a.get("id") is not None}
    except WCLPointsError:
        raise
    except (WCLError, KeyError, TypeError) as e:
        print(f"::warning::{code} 자료 수집(적 목록) 실패: {e}")
        out["npcs"] = {}
    try:
        data, _ = wcl.query(Q_ABILITIES, {"code": code})
        seen = {e.get("abilityGameID") for rows in out.values() if isinstance(rows, list) for e in rows if isinstance(e, dict)}
        out["names"] = {str(a["gameID"]): a.get("name")
                        for a in (data["reportData"]["report"]["masterData"].get("abilities") or [])
                        if a.get("gameID") in seen}
    except WCLPointsError:
        raise
    except (WCLError, KeyError, TypeError) as e:
        print(f"::warning::{code} 자료 수집(기술 이름) 실패: {e}")
        out["names"] = {}
    return out


def _rows(table) -> list[dict]:
    if not isinstance(table, dict):
        return []
    d = table.get("data", table)
    return [e for e in ((d or {}).get("entries") or []) if isinstance(e, dict)] if isinstance(d, dict) else []


def _ability_rows(table, with_hits: bool = False, limit: int = 60) -> list[dict]:
    """기술별 표 → [{id, name, n(합계)[, hits]}], 큰 순서로 limit 개."""
    out = []
    for e in _rows(table):
        i = e.get("guid") or e.get("gameID") or e.get("id")
        if not i or not e.get("name"):
            continue
        row = {"id": i, "name": e.get("name"), "n": e.get("total") or 0}
        if with_hits:
            row["hits"] = e.get("hitCount")
        out.append(row)
    return sorted(out, key=lambda r: -(r["n"] or 0))[:limit]


def _catalog(wcl: WCL, code: str, fights: list[dict], events: dict, probe: dict | None) -> dict:
    """규칙 후보를 뽑기 위한 목록. 리포트마다 한 번만 받는다(실패해도 다시 받지 않고 사유를 남긴다).

    names  : 전투 시작 버프·끊긴 주문의 이름 (ID → 이름)
    pcasts : 공대원이 시전한 기술별 횟수 (생명석·물약·생존기 후보)
    enc    : 네임드별 — ecasts 적이 시전을 마친 기술별 횟수(차단 후보), taken 공대가 받은 피해 기술별 합계(피할 수 있는 피해 후보)
    """
    out: dict = {"names": {}, "pcasts": [], "enc": {}, "errors": [], "probe": probe or {}}
    enc_fights: dict[int, list[int]] = {}
    for f in fights:
        if f.get("encounterID"):
            enc_fights.setdefault(f["encounterID"], []).append(f["id"])
    all_ids = [i for ids in enc_fights.values() for i in ids]
    if not all_ids:
        return out

    def ask(q: str, variables: dict, what: str) -> dict:
        try:
            data, errs = wcl.query(q, variables, tolerate=True)
        except WCLPointsError:
            raise
        except WCLError as e:
            out["errors"].append(f"{what}: {e}")
            return {}
        if errs:
            out["errors"].append(f"{what}: {errs[0].get('message')}")
        return (data.get("reportData") or {}).get("report") or {}

    # 1) 이름: 지금 보관 중인 기록에 나오는 ID 만 추린다
    want = {a.get("ability") for e in events.get("combatant") or [] for a in e.get("auras") or []}
    want |= {e.get(k) for e in events.get("interrupts") or [] for k in ("abilityGameID", "extraAbilityGameID")}
    want |= {e.get("extraAbilityGameID") for e in events.get("dispels") or []}
    rep = ask(Q_ABILITIES, {"code": code}, "기술 이름")
    for a in ((rep.get("masterData") or {}).get("abilities") or []):
        if a.get("gameID") in want and a.get("name"):
            out["names"][str(a["gameID"])] = a["name"]
    # 2) 공대원 시전(기술별)
    rep = ask("""query($code:String,$f:[Int]){ reportData{ report(code:$code){
      pcasts: table(fightIDs:$f, dataType: Casts, viewBy: Ability) } } }""", {"code": code, "f": all_ids}, "공대원 시전")
    out["pcasts"] = _ability_rows(rep.get("pcasts"), limit=400)
    if rep.get("pcasts") is not None and not out["probe"].get("pcasts_entry"):
        out["probe"]["pcasts_entry"] = (_rows(rep.get("pcasts")) or [None])[0]
    # 3) 네임드별 적 시전·받은 피해(기술별). 한 번에 네임드 4개씩 묶는다
    encs = sorted(enc_fights)
    for i in range(0, len(encs), 4):
        chunk = encs[i:i + 4]
        parts = []
        for e in chunk:
            ids = ",".join(str(x) for x in enc_fights[e])
            parts.append(f"ec_{e}: table(fightIDs:[{ids}], dataType: Casts, hostilityType: Enemies, viewBy: Ability)")
            parts.append(f"tk_{e}: table(fightIDs:[{ids}], dataType: DamageTaken, viewBy: Ability)")
        rep = ask("query($code:String){ reportData{ report(code:$code){ %s } } }" % "\n".join(parts),
                  {"code": code}, f"네임드별 표({chunk[0]}~{chunk[-1]})")
        for e in chunk:
            out["enc"][str(e)] = {"ecasts": _ability_rows(rep.get(f"ec_{e}")),
                                  "taken": _ability_rows(rep.get(f"tk_{e}"), with_hits=True)}
            for key, alias in (("ecasts_entry", f"ec_{e}"), ("taken_entry", f"tk_{e}")):
                if not out["probe"].get(key) and _rows(rep.get(alias)):
                    out["probe"][key] = _rows(rep.get(alias))[0]
    return out


def _probe(full_events: dict) -> dict:
    """응답 모양 확인용 표본: 첫 전투 정보(CombatantInfo)의 주무기 칸과 버프 한 개를 원본 그대로 남긴다."""
    for e in full_events.get("combatant") or []:
        gear = e.get("gear") if isinstance(e.get("gear"), list) else []
        if gear:
            return {"combatant_keys": sorted(e.keys()), "gear_len": len(gear),
                    "gear_15": gear[15] if len(gear) > 15 else None,
                    "aura_0": (e.get("auras") or [None])[0]}
    first = (full_events.get("combatant") or [None])[0]
    return {"combatant_keys": sorted(first.keys()) if isinstance(first, dict) else None, "gear_len": 0}


EVENT_GROUPS = ("combatant", "interrupts", "dispels", "casts", "buff_uses", "resources",
                "mech_debuffs", "mech_damage", "mech_pos", "avoid", "enemy_casts", "mech_ebuffs", "mech_casts", "mech_eheal")


def stale_groups(cached: dict | None, rules: dict) -> set:
    """받아 둔 리포트에서 다시 받아야 하는 항목: 규칙이 바뀐 항목, 지난번에 조회가 실패한 항목."""
    want = group_sigs(rules)
    if not cached:
        return set(want)
    have, ev = raw_sigs(cached, rules), cached.get("events") or {}
    out = {k for k in EVENT_GROUPS if have.get(k) != want[k] or ev.get(k) is None}
    if have.get("catalog") != want["catalog"] or not isinstance(cached.get("catalog"), dict):
        out.add("catalog")
    # 기믹 전후의 위치·공격 기록: 규칙이 바뀌었거나, 바탕이 되는 디버프·적 버프 기록을 다시 받아야 하면 함께 다시 받는다
    if have.get("mech_track") != want["mech_track"] or ev.get("mech_track") is None or ev.get("mech_acts") is None \
            or ev.get("mech_targets") is None or ev.get("mech_phases") is None or ev.get("mech_heals") is None \
            or ev.get("mech_tdmg") is None or ev.get("mech_tpos") is None \
            or out & {"mech_debuffs", "mech_ebuffs"}:
        out.add("mech_track")
    # 적 이름으로 가리는 항목(대상 지정 딜·NPC 치유·넴드에게 걸린 버프)이 있는데 적 목록이 비어 있으면, 지난번에
    # 적 목록 조회가 실패한 것이므로 다시 받는다
    plan = track_plan(rules)
    if not cached.get("npcs") and (ev.get("mech_targets") or ev.get("mech_heals")
                                   or (plan["names"] and ev.get("mech_ebuffs"))):
        out.add("mech_track")
    if have.get("kit") != want["kit"] or (want["kit"] and cached.get("kit") is None):
        out.add("kit")
    sc = cached.get("scout")
    if have.get("scout") != want["scout"] or (want["scout"] and (sc is None or any(v is None for v in sc.values()))):
        out.add("scout")
    return out


def fetch_report(wcl: WCL, cfg: dict, rules: dict, code: str, cached: dict | None = None) -> dict:
    """리포트 한 개를 받는다. 전투 구성이 그대로면 받아 둔 것을 재사용하고 바뀐 항목만 다시 받는다."""
    data, _ = wcl.query(Q_REPORT, {"code": code})
    base = (data.get("reportData") or {}).get("report")
    if not base:
        raise WCLError(f"리포트 {code} 를 읽을 수 없습니다(비공개이거나 삭제됨).")
    fights = base.get("fights") or []
    fight_ids = [f["id"] for f in fights]
    raw = {"code": code, "base": base, "fetched_at": time.time(), "rules_hash": rules_hash(rules),
           "sigs": group_sigs(rules)}
    if not fight_ids:
        raw.update({"fights": {}, "events": {}, "rankings": {"available": False}})
        return raw
    end = max(f["endTime"] for f in fights)
    same = bool(cached) and [f["id"] for f in (cached["base"].get("fights") or [])] == fight_ids \
        and cached["base"].get("endTime") == base.get("endTime")
    need = stale_groups(cached if same else None, rules)
    raw["fights"] = cached["fights"] if same else _fight_tables(
        wcl, code, fight_ids, int(cfg["collect"]["fights_per_request"]))
    events = dict(cached.get("events") or {}) if same else {}
    todo = need & set(EVENT_GROUPS)
    probe = None
    if todo:
        if same:
            print(f"    바뀐 항목만 다시 받음: {', '.join(sorted(todo))}")
        full = _rule_events(wcl, code, fight_ids, end, rules, todo, fights)
        if full.get("combatant"):
            probe = _probe(full)
            # 전투 시작 버프의 이름. 기술 목록(masterData)에는 음식·영약처럼 전투 전에 걸린 버프가 빠져 있어
            # 전투 정보 기록에 실려 오는 이름을 직접 보관한다
            raw["aura_names"] = {str(a.get("ability")): a["name"] for e in full["combatant"]
                                 for a in e.get("auras") or [] if a.get("ability") and a.get("name")}
        events.update(_slim_events(full))
    if "mech_track" in need:
        players = {a["id"] for a in (base.get("masterData") or {}).get("actors") or [] if a.get("type") == "Player"}
        try:
            events["mech_track"], events["mech_acts"], events["mech_targets"], npcs, events["mech_phases"], \
                events["mech_heals"], events["mech_tdmg"], events["mech_tpos"] = \
                _mech_track(wcl, code, fights, rules, events, players)
            if npcs is not None:
                raw["npcs"] = npcs
        except WCLPointsError:
            raise
        except WCLError as e:
            print(f"::warning::{code} 기믹 위치·공격 기록 조회 실패 — 해당 기믹은 '미확인'으로 표시됩니다: {e}")
            events["mech_track"], events["mech_acts"], events["mech_targets"] = None, None, None
            events["mech_phases"], events["mech_heals"] = None, None
            events["mech_tdmg"], events["mech_tpos"] = None, None
    elif same and cached.get("npcs"):
        raw["npcs"] = cached["npcs"]
    raw["events"] = events
    if "aura_names" not in raw and same and cached.get("aura_names"):
        raw["aura_names"] = cached["aura_names"]
    if "catalog" in need:
        old_probe = ((cached or {}).get("catalog") or {}).get("probe") if same else None
        raw["catalog"] = _catalog(wcl, code, fights, events, probe or old_probe)
        if raw["catalog"]["errors"]:
            print(f"::warning::{code} 규칙 후보 목록 일부 조회 실패: {'; '.join(raw['catalog']['errors'][:3])}")
    else:
        raw["catalog"] = cached.get("catalog") or {}
    if same and (cached.get("rankings") or {}).get("available"):
        raw["rankings"] = cached["rankings"]
    else:
        raw["rankings"] = _rankings(wcl, code, [f["id"] for f in fights if f.get("kill")])
    # 전투 전체의 공격 기록이 필요한 기믹(토템 딜 순서, 아군 대상 딜) — 실패하면 None 으로 두고 다음 실행에서 다시 받는다
    raw["kit"] = _kit(wcl, code, fights, rules, {a["id"] for a in (base.get("masterData") or {}).get("actors") or []
                                                 if a.get("type") == "Player"}) if "kit" in need else cached.get("kit")
    scout = scout_encounters(rules)
    if scout:
        raw["scout"] = _scout(wcl, code, fights, scout, {a["id"] for a in (base.get("masterData") or {}).get("actors") or []
                                                         if a.get("type") == "Player"}) \
            if "scout" in need else cached.get("scout") or {}
    return raw


def collect(cfg: dict, rules: dict, refresh: bool = False) -> list[str]:
    """새 리포트, 내용이 늘어난 리포트(업로드 중), 규칙이 바뀐 항목만 받는다.

    와우로그 시간당 사용량이 떨어지면 오류로 끝내지 않고, 받은 데까지 저장한 뒤 다음 실행에서 이어 받는다."""
    wcl = WCL(cfg["wcl"]["host"])
    C.RAW_DIR.mkdir(parents=True, exist_ok=True)
    done, fresh_data, short = [], False, False
    try:
        rl = wcl.rate_limit()
        print(f"시작 시점 사용 포인트 {rl.get('pointsSpentThisHour')}/{rl.get('limitPerHour')} "
              f"(초기화까지 {round((rl.get('pointsResetIn') or 0) / 60)}분)")
        reports = list_reports(wcl, cfg)
        print(f"길드 리포트 {len(reports)}개 확인")
        # 지금 길드 로그 목록에 있는 리포트. 목록에서 빠진 리포트(삭제했거나 길드 밖으로 옮긴 로그)는 집계에서 뺀다(metrics.load_raw).
        # 저장소에 함께 저장되는 data/state.json 에 적어 둔다(수집 없이 화면만 다시 만들 때도 같은 목록을 쓰도록)
        if reports:
            st_file = C.DATA_DIR / "state.json"
            st = json.loads(st_file.read_text(encoding="utf-8")) if st_file.exists() else {"notified": []}
            st["guild_codes"] = sorted(r["code"] for r in reports)
            st_file.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        for r in reports[::-1]:                     # 최근 리포트부터 (사용량이 모자랄 때 최신 것이 먼저 반영되도록)
            path = C.RAW_DIR / f"{r['code']}.json"
            cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
            grown = not cached or cached["base"].get("endTime") != r["endTime"]
            if not refresh and not grown and not stale_groups(cached, rules):
                if "sigs" not in cached:            # 예전 파일에 항목별 지문만 붙여 둔다(다시 받지 않음)
                    cached["sigs"] = raw_sigs(cached, rules)
                    path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
                continue
            day = datetime.fromtimestamp(r["startTime"] / 1000).strftime("%m/%d")
            print(f"  수집: {day} {r['code']} {r.get('title')}")
            raw = fetch_report(wcl, cfg, rules, r["code"], None if refresh else cached)
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            done.append(r["code"])
            fresh_data = fresh_data or grown or refresh
        rk = C.DATA_DIR / "rankings.json"
        rk_old = json.loads(rk.read_text(encoding="utf-8")) if rk.exists() else {}
        # 사용량 부족으로 못 받은 순위는 3시간 간격으로만 다시 시도한다(30분마다 사용량을 다 쓰지 않도록)
        pending = rk_old.get("pending") and time.time() - (rk_old.get("tried_at") or 0) >= RANK_RETRY_SECONDS
        # 받은 지 오래된 순위는 새 전투가 없어도 다시 받는다: 와우로그의 올스타 점수·순위는 로그를 올린 뒤에도 몇 시간~며칠에 걸쳐 바뀐다
        hours = float((cfg.get("collect") or {}).get("rank_refresh_hours", RANK_REFRESH_HOURS) or 0)
        stale = bool(hours) and not rk_old.get("pending") and time.time() - (rk_old.get("fetched_at") or 0) >= hours * 3600
        if stale:
            print(f"  순위·올스타를 받은 지 {hours:g}시간이 지나 다시 조회합니다")
        if rk_old and "players_alt" not in rk_old and not rk_old.get("pending"):
            stale = True                            # 치유 기준 기록을 받기 전의 파일 → 한 번 다시 받는다
        if fresh_data or pending or stale:   # 순위·올스타는 새 전투가 들어왔을 때, 받은 지 오래됐을 때 다시 조회 (규칙만 바뀐 경우는 건너뜀)
            _extras(wcl, cfg)
        # 길드 올스타(속도) 순위는 따로 받는다: 순위 파일을 새로 썼거나 아직 받은 적이 없을 때
        rk_now = json.loads(rk.read_text(encoding="utf-8")) if rk.exists() else {}
        if "guild_speed_at" not in rk_now or "speed_best" not in rk_now:
            _guild_allstars(wcl, cfg)
    except WCLPointsError as e:
        short = True
        print(f"::warning::{e} — 받은 데까지 저장하고, 나머지는 사용량이 풀린 뒤 다음 실행에서 이어 받습니다.")
    if not short:
        rl = wcl.rate_limit()
        print(f"완료: {len(done)}개 갱신 / 이번 시간 사용 포인트 {rl.get('pointsSpentThisHour')}/{rl.get('limitPerHour')}")
    return done


def _extras(wcl: WCL, cfg: dict) -> None:
    """길드 순위·개인 올스타. 랭킹이 열리기 전에는 비어 있는 것이 정상."""
    from .metrics import ZONE_ENCOUNTERS, roster_and_zones, zone_roles  # 순환 참조 방지
    from . import roster as R
    names, zone_ids = roster_and_zones()
    # 개인 올스타는 딜 기준(dps)과 치유 기준(hps)이 따로다. 그 공격대에서 힐러로 뛴 적이 있는 사람은 치유 기준도 받는다(2026-12-29)
    #  - 힐러로만 뛴 사람: 치유 기준만 / 힐러와 다른 역할을 모두 뛴 사람: 두 기준 모두(화면은 점수가 높은 쪽) / 그 밖: 딜 기준
    roles = zone_roles(cfg.get("week") or {}, cfg.get("roster_overrides") or {})
    # 개인 올스타는 명단(본명단 + 예비)에 있는 사람만 조회한다. 로그에 한 번이라도 나온 전원을 조회하면
    # 시간당 사용량을 다 써 버려 다른 수집까지 막힌다. 명단이 없을 때만 전원을 조회한다
    ros = R.current(cfg)
    keep = {R.norm(n) for n in (ros.get("names") or []) + (ros.get("bench") or [])}
    if keep:
        names = [n for n in names if R.norm(n) in keep]
    zone_ids = [z for z in zone_ids if z in ZONE_ENCOUNTERS] or zone_ids     # 공격대만(던전 제외)
    print(f"  순위·올스타 조회: {len(names)}명 × 공격대 {len(zone_ids)}곳")
    out = {"fetched_at": time.time(), "guild": {}, "players": {}, "players_alt": {}, "errors": []}

    def fetch_stars(z: int, group: list[str], metric: str | None, dest: str) -> bool:
        """group 의 캐릭터 올스타를 metric 기준으로 받아 out[dest] 에 담는다. 사용량 부족 등으로 멈춰야 하면 False"""
        for i in range(0, len(group), 10):
            chunk = group[i:i + 10]

            def ask(m):
                arg = f", metric: {m}" if m else ""
                parts = [
                    f'c{j}: character(name:{json.dumps(n, ensure_ascii=False)}, serverSlug:"{cfg["guild"]["server_slug"]}", '
                    f'serverRegion:"{cfg["guild"]["region"]}"){{ zoneRankings(zoneID:{z}{arg}) }}'
                    for j, n in enumerate(chunk)]
                data, errs = wcl.query("{ characterData{ %s } }" % "\n".join(parts), tolerate=True)
                return (data or {}).get("characterData") or {}, errs
            try:
                cd, errs = ask(metric)
                if metric and errs and not any(cd.values()):
                    print(f"::warning::개인 올스타를 {metric} 기준으로 받지 못해 와우로그 기본값으로 받습니다: {errs[0].get('message')}")
                    cd, errs = ask(None)                # 기준 지정이 통하지 않으면 예전처럼 와우로그 기본값으로 받는다
            except WCLError as e:
                out["errors"].append(str(e))
                return False
            for j, n in enumerate(chunk):
                zr = (cd.get(f"c{j}") or {}).get("zoneRankings")
                if isinstance(zr, dict) and not zr.get("error"):
                    out[dest].setdefault(n, {})[str(z)] = zr
            if errs:
                out["errors"].append(str(errs[0].get("message")))
        return True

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
        played = lambda n: (roles.get(n) or {}).get(z) or {}
        heal_only = [n for n in names if played(n).get("all") == {"healer"}]
        both = [n for n in names if "healer" in (played(n).get("all") or ()) and n not in heal_only]
        rest = [n for n in names if played(n) and n not in heal_only]
        unknown = [n for n in names if not played(n)]       # 우리 로그로 이 공격대를 간 적이 없는 사람: 와우로그 기본값 그대로
        # 사용량이 모자라 멈추면 이 공격대의 나머지 조회는 건너뛴다
        (fetch_stars(z, rest, "dps", "players") and fetch_stars(z, heal_only, "hps", "players")
         and fetch_stars(z, unknown, None, "players") and fetch_stars(z, both, "hps", "players_alt"))
    out["errors"] = sorted(set(out["errors"]))[:5]
    path = C.DATA_DIR / "rankings.json"
    if any("points remaining" in e.lower() for e in out["errors"]):
        # 사용량이 떨어져 일부만 받았다 → 기존 순위를 지우지 않고 '다시 받을 것' 표시만 남긴다
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else out
        old["pending"] = True
        old["tried_at"] = time.time()             # 다시 시도하는 간격을 두기 위한 기록
        path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        raise WCLPointsError("순위·올스타 조회 중 시간당 사용량 소진")
    path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def _guild_allstars(wcl: WCL, cfg: dict) -> None:
    """길드 올스타 순위(와우로그 '속도' 올스타 — zone/rankings?metric=speed 화면의 순위)를 받아 rankings.json 에 더한다.
    - guild_speed: {존: {worldRank: {...}, regionRank: {...}, serverRank: {...}}} — 지역 순위가 '한국 순위'
    - schema: 와우로그 API 가 길드 순위에 어떤 값을 주는지 적어 둔 것(점수를 받을 길이 있는지 확인하는 용도)
    실패해도 다른 수집에는 영향이 없다. 성공했을 때만 guild_speed_at 을 적어 다음 실행에서 다시 받지 않는다."""
    from .metrics import ZONE_ENCOUNTERS            # 순환 참조 방지
    path = C.DATA_DIR / "rankings.json"
    cur = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    sel, pos, schema, ok = "number", ["worldRank", "regionRank", "serverRank"], {}, True
    tname = lambda t: (t or {}).get("name") or ((t or {}).get("ofType") or {}).get("name") or ""
    scalar = lambda t: (t or {}).get("kind") == "SCALAR" or ((t or {}).get("ofType") or {}).get("kind") == "SCALAR"
    try:        # 순위 항목에 어떤 값이 있는지부터 물어본다(점수 같은 값이 있으면 함께 받도록)
        q = """{ gz: __type(name:"GuildZoneRankings"){ fields{ name args{ name } type{ name kind ofType{ name kind } } } }
                 ps: __type(name:"WorldRegionServerRankPositions"){ fields{ name type{ name kind ofType{ name kind } } } }
                 rk: __type(name:"Rank"){ fields{ name type{ name kind ofType{ name kind } } } }
                 gd: __type(name:"Guild"){ fields{ name args{ name } type{ name kind ofType{ name kind } } } }
                 wd: __type(name:"WorldData"){ fields{ name args{ name } type{ name kind ofType{ name kind } } } }
                 zn: __type(name:"Zone"){ fields{ name args{ name } type{ name kind ofType{ name kind } } } }
                 en: __type(name:"Encounter"){ fields{ name args{ name } type{ name kind ofType{ name kind } } } } }"""
        data, _ = wcl.query(q, {}, tolerate=True)
        for k, v in (data or {}).items():
            if v and v.get("fields"):
                schema[k] = [f["name"] + ("(" + ",".join(a["name"] for a in f.get("args") or []) + ")" if f.get("args") else "")
                             + ":" + tname(f.get("type")) for f in v["fields"]]
        rk_f = [f["name"] for f in ((data or {}).get("rk") or {}).get("fields") or [] if scalar(f.get("type"))]
        ps_f = [f["name"] for f in ((data or {}).get("ps") or {}).get("fields") or [] if tname(f.get("type")) == "Rank"]
        if rk_f:
            sel = " ".join(rk_f)
        if ps_f:
            pos = ps_f
    except (WCLError, AttributeError, TypeError, KeyError):
        pass
    speed = {}
    for z in ZONE_ENCOUNTERS:
        for one in dict.fromkeys([sel, "number"]):          # 값을 넓게 받는 질의가 안 되면 순위 숫자만 받는다
            q2 = "query($id:Int,$z:Int){ guildData{ guild(id:$id){ zoneRanking(zoneId:$z){ speed{ " \
                 + " ".join(f"{p}{{ {one} }}" for p in pos) + " } } } } }"
            try:
                d2, errs = wcl.query(q2, {"id": cfg["guild"]["id"], "z": z}, tolerate=True)
                sp = ((((d2 or {}).get("guildData") or {}).get("guild") or {}).get("zoneRanking") or {}).get("speed")
                if sp:
                    speed[str(z)] = sp
                if sp or not errs:
                    break
            except (WCLError, AttributeError, TypeError) as e:
                ok = ok and "points remaining" not in str(e).lower()
    # 네임드별 '가장 빠른 처치 시간'(속도 순위 1위) — 길드 올스타 점수는 API 에 없어서 와우로그 공식으로 직접 계산한다:
    #   네임드 점수 = max(100 × 1위 시간 ÷ 우리 시간, 우리 속도 백분위) + 20 × 1위 시간 ÷ 우리 시간, 공격대 점수 = 네임드 점수의 합
    top, sample, top_err = {}, None, []
    for z, (_, enc_ids) in ZONE_ENCOUNTERS.items():
        if not enc_ids:
            continue
        q3 = "{ worldData{ " + " ".join(f"e{e}: encounter(id:{e}){{ fightRankings(metric: speed, page: 1) }}" for e in sorted(enc_ids)) + " } }"
        try:
            d3, errs = wcl.query(q3, {}, tolerate=True)
            for e in sorted(enc_ids):
                fr = (((d3 or {}).get("worldData") or {}).get(f"e{e}") or {}).get("fightRankings")
                rows = fr.get("rankings") if isinstance(fr, dict) else None
                durs = [r.get("duration") for r in rows or [] if isinstance(r, dict) and r.get("duration")]
                if durs:
                    top[str(e)] = min(durs)
                    if sample is None:              # 응답 모양 확인용으로 한 줄만 남긴다
                        sample = {"keys": sorted(fr.keys()), "first": {k: v for k, v in rows[0].items() if not isinstance(v, (dict, list))}}
                elif isinstance(fr, dict) and fr.get("error"):
                    top_err.append(f"{e}: {fr.get('error')}")
            if errs:
                top_err.append(str(errs[0].get("message"))[:200])
        except (WCLError, AttributeError, TypeError) as ex:
            ok = ok and "points remaining" not in str(ex).lower()
            top_err.append(str(ex)[:200])
    cur["speed_top"], cur["speed_top_sample"], cur["speed_top_errors"] = top, sample, sorted(set(top_err))[:5]
    # 네임드별 우리 길드의 가장 빠른 처치와, 그 처치의 '지금' 속도 백분위(리포트를 받을 때 적어 둔 백분위는 오래돼 맞지 않는다)
    from .metrics import load_raw
    fastest: dict = {}
    for raw in load_raw():
        for f in raw["base"].get("fights") or []:
            e = f.get("encounterID")
            if f.get("kill") and any(e in ids for _, ids in ZONE_ENCOUNTERS.values()):
                ms = f["endTime"] - f["startTime"]
                if str(e) not in fastest or ms < fastest[str(e)]["ms"]:
                    fastest[str(e)] = {"ms": ms, "report": raw["base"]["code"], "fight": f["id"]}
    by_report: dict = {}
    for e, b in fastest.items():
        by_report.setdefault(b["report"], []).append(b["fight"])
    for code, fids in by_report.items():
        res = _rankings(wcl, code, sorted(fids))
        if res.get("error") and "points remaining" in str(res["error"]).lower():
            ok = False
        rows = (res.get("dps") or {}).get("data") if isinstance(res.get("dps"), dict) else None
        for x in rows or []:
            sp = x.get("speed") if isinstance(x, dict) else None
            for b in fastest.values():
                if b["report"] == code and b["fight"] == x.get("fightID") and isinstance(sp, dict) and sp.get("rankPercent") is not None:
                    b["pct"], b["ms"], b["rank"] = sp["rankPercent"], x.get("duration") or b["ms"], sp.get("rank")
    cur["speed_best"] = fastest
    cur["guild_speed"], cur["schema"] = speed, schema
    if ok:
        cur["guild_speed_at"] = time.time()
    path.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    print("  길드 올스타 순위(지역): " + (", ".join(f"{z} {((v.get('regionRank') or {}).get('number'))}위" for z, v in speed.items()) or "아직 없음"))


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
