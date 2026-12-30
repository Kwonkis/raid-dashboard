"""원본(raw) → 대시보드용 데이터셋(dataset.json) 과 CSV."""
from __future__ import annotations

import csv
import json
import math
import re
import statistics
from datetime import datetime, timedelta, timezone

from . import config as C

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ROLE_KO = {"tank": "탱커", "healer": "힐러", "dps": "딜러"}


def load_raw() -> list[dict]:
    if not C.RAW_DIR.exists():
        return []
    raws = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(C.RAW_DIR.glob("*.json"))]
    # 길드 로그 목록에서 빠진 리포트(삭제했거나 길드 밖으로 옮긴 로그 — 예: 길드에 잠깐 올라왔던 다른 파티의 로그)는 집계하지 않는다.
    # 목록은 수집할 때마다 data/state.json 의 guild_codes 에 적힌다. 아직 없거나 비어 있으면 받아 둔 리포트를 모두 쓴다
    lst = C.DATA_DIR / "state.json"
    try:
        keep = set(json.loads(lst.read_text(encoding="utf-8")).get("guild_codes") or []) if lst.exists() else set()
    except (ValueError, OSError, AttributeError):
        keep = set()
    if keep:
        gone = [r["base"].get("code") for r in raws if r["base"].get("code") not in keep and r.get("rules_hash") != "demo"]
        if gone and not getattr(load_raw, "_told", False):
            print(f"  길드 로그 목록에 없는 리포트 {len(gone)}개는 집계하지 않습니다: {', '.join(map(str, gone))}")
            load_raw._told = True
        raws = [r for r in raws if r["base"].get("code") in keep or r.get("rules_hash") == "demo"]
    return sorted(raws, key=lambda r: r["base"]["startTime"])


def roster_and_zones() -> tuple[list[str], list[int]]:
    names, zones = set(), set()
    for raw in load_raw():
        z = (raw["base"].get("zone") or {}).get("id")
        if z:
            zones.add(z)
        for f in raw["base"].get("fights") or []:           # 다른 공격대 로그에 섞여 올라온 공격대(오닉시아)도 순위 조회 대상
            if f.get("encounterID"):
                fz = encounter_zone(f["encounterID"], raw["base"].get("zone") or {}, f.get("name"))[0]
                if fz:
                    zones.add(fz)
        for a in (raw["base"].get("masterData") or {}).get("actors") or []:
            names.add(a["name"])
    return sorted(names), sorted(zones)


def zone_roles(wk: dict, overrides: dict | None = None) -> dict[str, dict[int, dict]]:
    """{이름: {공격대: {"now": 역할, "all": {뛰어 본 역할들}}}} — now 는 그 공격대를 마지막으로 간 주에 더 많이 뛴 역할.
    개인 올스타를 받을 때 딜 기준(dps)·치유 기준(hps)을 고르는 데 쓴다(collect._extras)."""
    acc: dict = {}
    for raw in load_raw():
        base = raw["base"]
        actors = {a["id"]: a["name"] for a in (base.get("masterData") or {}).get("actors") or []}
        for f in base.get("fights") or []:
            if not f.get("encounterID"):
                continue
            z = encounter_zone(f["encounterID"], base.get("zone") or {}, f.get("name"))[0]
            tables = (raw.get("fights") or {}).get(str(f["id"])) or {}
            if not z or not isinstance(tables, dict):
                continue
            week = week_of((base.get("startTime") or 0) + (f.get("startTime") or 0), wk)[0]
            for aid, (role, _spec) in _roles(tables.get("pd")).items():
                name = actors.get(aid)
                if name:
                    role = (overrides or {}).get(name) or role
                    w = acc.setdefault(name, {}).setdefault(z, {}).setdefault(week, {})
                    w[role] = w.get(role, 0) + 1
    out: dict = {}
    for name, zs in acc.items():
        for z, weeks in zs.items():
            last = weeks[max(weeks)]
            out.setdefault(name, {})[z] = {"now": max(last, key=last.get), "all": {r for w in weeks.values() for r in w}}
    return out


def week_of(ms: float, wk: dict) -> tuple[str, str]:
    """주간 초기화 기준 주차. (정렬용 키, 표시 이름)"""
    tz = timezone(timedelta(hours=wk["utc_offset_hours"]))
    local = datetime.fromtimestamp(ms / 1000, tz) - timedelta(hours=wk["start_hour"])
    back = (local.weekday() - WEEKDAYS.index(wk["start_weekday"])) % 7
    start = (local - timedelta(days=back)).date()
    return start.isoformat(), f"{start.month}/{start.day} 주"


def _entries(table) -> list[dict]:
    if not isinstance(table, dict):
        return []
    data = table.get("data", table)
    return (data or {}).get("entries") or []


def _roles(pd) -> dict[int, tuple[str, str]]:
    """playerDetails → {actor id: (역할, 전문화)}"""
    if not isinstance(pd, dict):
        return {}
    d = pd.get("data", pd) or {}
    d = d.get("playerDetails", d) or {}
    out = {}
    for key, role in (("tanks", "tank"), ("healers", "healer"), ("dps", "dps")):
        for p in d.get(key) or []:
            specs = p.get("specs") or []
            spec = (specs[0].get("spec") if specs and isinstance(specs[0], dict) else "") or ""
            out[p.get("id")] = (role, spec)
    return out


# 네임드가 실제로 속한 공격대. 리포트에 붙은 공격대 이름만 믿으면, 하이잘 로그에 섞여 올라온
# 지하 심굴 네임드나 던전 전투가 하이잘로 집계된다(와우로그 --list-zones 기준 목록).
# 여기 적힌 공격대만 집계한다. 던전(존 3000 'Dungeons')이나 공격대 로그에 섞인 던전 전투는 집계하지 않는다.
# 새 공격대가 나오면 여기에 추가하거나, config.yaml 의 collect.zones 에 존 ID 를 적는다.
ZONE_ENCOUNTERS = {
    3002: ("Hyjal Summit", set(range(3337, 3350))),
    3003: ("Barrow Deeps", {3483, 3484, 3485, 3486, 3487, 3488, 3489, 3490, 3491}),
    3001: ("Onyxia", {251084}),     # 하이잘 로그에 이어서 올라온 오닉시아 전투(2026-12-26)에서 확인한 ID
}
# 네임드 ID 가 달라져도 놓치지 않게: 네임드 영문 이름에 이 낱말이 들어 있으면 그 공격대로 본다(다른 공격대 로그에 섞여 있어도)
ZONE_NAME_MATCH = {3001: ("onyxia",)}
# 영문 이름으로 붙이는 한글 이름(ID 를 모르는 네임드)
NAME_KO = {"onyxia": "오닉시아"}
EXTRA_ZONES: set[int] = set()       # config.yaml collect.zones 에 적은 존(위 목록에 없는 공격대를 리포트 단위로 집계)


def name_ko(name) -> str | None:
    low = str(name or "").casefold()
    return next((ko for key, ko in NAME_KO.items() if key in low), None)


# 네임드 한글 이름. 하이잘 정상은 운영진이 확인한 표기, 지하 심굴은 번역 추정(인게임 표기와 다르면
# config.yaml 의 encounter_names 에 {ID: 이름} 으로 적어 고친다).
ENCOUNTER_KO = {
    3337: "정상 수호자 반달라르", 3338: "늙은 암울잠복자", 3339: "잃어버린 시간의 대대", 3340: "실베스트리스 더스크송",
    3341: "월식의 여사제", 3342: "장로 민데렐", 3343: "추적자 스틸윈드", 3344: "부패의 고대정령",
    3345: "심연의 가랄리스", 3346: "카스리스", 3347: "가시의 의회", 3348: "꿈에 속박된 나이서스", 3349: "야생왕",
    3489: "칼락스", 3486: "얽힌발톱", 3491: "한기포효", 3483: "슬픔의 샘", 3484: "아메스렉스",
    3487: "델라나르 송우드", 3485: "리부스와 달리샤", 3490: "소냐 다크할로우",
    3488: "움브리노스",       # Umbrinoth — 번역 추정
}


# 한글 이름이 아직 없는 네임드의 영문 이름. 로그에 한 번도 나오지 않은 네임드를 진행표에 적을 때 쓴다.
ENCOUNTER_EN = {3485: "Ravus and Darlissa", 3487: "Del'lynar Songwood", 3490: "Sonya Darkhollow"}


def settle_roles(players: dict, pf: list[dict], overrides: dict) -> None:
    """화면에 표시할 역할·특성을 정한다: 그 사람이 마지막으로 참여한 주에 더 많이 뛴 역할.

    전투마다 특성을 바꾸는 사람(힐↔딜, 탱↔딜)이 '마지막 전투' 하나로 분류되지 않게 한다.
    전투 수가 같으면 가장 최근 전투의 역할을 따른다. 전투별 판정(지수·물약 등)은 그 전투의 역할 그대로다."""
    by_name: dict[str, list] = {}
    for r in pf:
        by_name.setdefault(r["name"], []).append(r)
    for name, p in players.items():
        rows = by_name.get(name) or []
        if not rows:
            continue
        last_week = max(r["week"] for r in rows)
        recent = [r for r in rows if r["week"] == last_week]        # pf 는 시간순이라 뒤쪽이 최근 전투
        count: dict[str, int] = {}
        for r in recent:
            count[r["role"]] = count.get(r["role"], 0) + 1
        top = max(count.values())
        role = next(r["role"] for r in reversed(recent) if count[r["role"]] == top)
        role = overrides.get(name) or role
        specs: dict[str, int] = {}
        for r in recent:
            if r["role"] == role and r.get("spec"):
                specs[r["spec"]] = specs.get(r["spec"], 0) + 1
        p["role"] = role
        if specs:
            best = max(specs.values())
            p["spec"] = next(r["spec"] for r in reversed(recent)
                             if r["role"] == role and specs.get(r.get("spec")) == best)


def duplicate_fights(raws: list[dict]) -> set:
    """같은 전투를 두 사람이 따로 올린 경우(같은 네임드, 시간이 거의 겹침) 한쪽만 남긴다.
    남기는 쪽: 전투가 더 많이 담긴 리포트. 돌려주는 값은 버릴 (리포트 코드, 전투 ID)."""
    rows = []
    for raw in raws:
        b = raw["base"]
        fs = [f for f in b.get("fights") or [] if f.get("encounterID")]
        for f in fs:
            rows.append((b["startTime"] + f["startTime"], b["startTime"] + f["endTime"], f["encounterID"],
                         len(fs), b["code"], f["id"]))
    rows.sort()
    drop = set()
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if b[0] > a[1]:
                break
            if a[2] != b[2] or a[4] == b[4] or (a[4], a[5]) in drop or (b[4], b[5]) in drop:
                continue
            overlap = min(a[1], b[1]) - max(a[0], b[0])
            if overlap >= 0.8 * min(a[1] - a[0], b[1] - b[0]):
                loser = b if (a[3], b[4]) >= (b[3], a[4]) else a       # 전투 수가 많은 리포트를 남긴다
                drop.add((loser[4], loser[5]))
    return drop


def encounter_zone(enc: int, report_zone: dict, name: str | None = None) -> tuple:
    """네임드 ID → (공격대 ID, 이름). 집계하지 않는 전투(던전, 목록에 없는 공격대)는 (0, '기타').
    1) 네임드 목록에 있으면 그 공격대  2) 이름으로 가리는 공격대(오닉시아)는 네임드 이름이 맞으면 그 공격대
    3) config.yaml collect.zones 에 따로 적은 존의 리포트는 리포트에 적힌 존을 따른다."""
    for zid, (zname, ids) in ZONE_ENCOUNTERS.items():
        if enc in ids:
            return zid, zname
    low = str(name or "").casefold()
    for zid, keys in ZONE_NAME_MATCH.items():
        if low and any(k in low for k in keys):
            return zid, ZONE_ENCOUNTERS[zid][0]
    rz = report_zone.get("id")
    if rz in ZONE_ENCOUNTERS:
        return 0, "기타"
    if rz in EXTRA_ZONES:
        return rz, report_zone.get("name")
    return 0, "기타"


POTION_KEY = "potion_use"     # 물약·룬 준수 여부를 담는 도핑 항목 키


def _mech_dispels(rule: dict, f: dict, deb_events: list, dmg_events: list, dispels: list, pos_events: list,
                  actors: dict, death_ts: dict | None = None) -> list[dict]:
    """'디버프에 걸린 사람이 본진에서 빠진 뒤 해제받아야 하는 기믹'을 해제 한 번씩 정리한다.

    해제 순간, 걸린 사람의 반경(radius) 안에 그 디버프가 없는 생존 공대원이 min_near 명 이상 있었으면
    '본진에서 풀림'으로 본다. 누구 탓인지는 정하지 않고 걸린 사람과 해제한 사람을 함께 남긴다.
    위치: 걸린 사람은 디버프 피해 기록(1초마다), 나머지는 시전 기록에 딸린 위치(앞뒤 2.5초 안 가장 가까운 것).
    """
    import bisect
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    open_at: dict[int, float] = {}
    spans: dict[int, list] = {}
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        pid, typ = e["targetID"], e.get("type")
        if typ == "applydebuff":
            open_at[pid] = ts(e)
        elif typ == "removedebuff" and pid in open_at:
            spans.setdefault(pid, []).append((open_at.pop(pid), ts(e)))
    track: dict[int, list] = {}
    for e in pos_events:
        if e.get("x") is not None and e.get("resourceActor") in (None, 1) and e.get("sourceID") in actors:
            track.setdefault(e["sourceID"], []).append((ts(e), e["x"], e["y"]))
    for e in dmg_events:
        if e.get("x") is None:
            continue
        who = e.get("sourceID") if e.get("resourceActor") == 1 else e.get("targetID")
        if who in actors:
            track.setdefault(who, []).append((ts(e), e["x"], e["y"]))
    for v in track.values():
        v.sort()

    def pos(pid, t, tol):
        tr = track.get(pid) or []
        i = bisect.bisect_left(tr, (t,))
        best = min((tr[j] for j in (i - 1, i) if 0 <= j < len(tr)), key=lambda p: abs(p[0] - t), default=None)
        return (best[1], best[2]) if best and abs(best[0] - t) <= tol else None

    by: dict[int, list] = {}
    for e in dispels:
        if e.get("extraAbilityGameID") in rule["debuff_ids"]:
            by.setdefault(e.get("targetID"), []).append((ts(e), e.get("sourceID")))
    alive = lambda p, t: not any(d <= t for d in (death_ts or {}).get(p, []))
    holding = lambda p, t: any(s0 <= t <= t1 for s0, t1 in spans.get(p, [])) or (p in open_at and open_at[p] <= t)
    radius = (rule["radius"] or 8) * 100
    out = []
    for pid, ss in spans.items():
        for s0, t in ss:
            who = [src for d, src in by.get(pid, []) if abs(d - t) <= 300]
            if not who:
                continue                                # 해제가 아니라 사망·면역 등으로 풀린 경우는 다루지 않는다
            p = pos(pid, t, 1200)
            near = None
            if p:
                near = sorted(o for o in actors if o != pid and alive(o, t) and not holding(o, t - 100)
                              for q in [pos(o, t, 2500)] if q and math.hypot(p[0] - q[0], p[1] - q[1]) <= radius)
            out.append({"t": round((t - t_start) / 1000.0, 1), "holder": pid, "by": who[0] if who[0] in actors else None,
                        "near": near, "dur": round((t - s0) / 1000.0, 1)})
    return sorted(out, key=lambda x: x["t"])


def _mech_bursts(rule: dict, f: dict, deb_events: list, dmg_events: list, actors: dict,
                 death_ts: dict | None = None) -> list[dict]:
    """'디버프에 걸린 사람이 무리에서 빠져야 하는 기믹'의 폭발을 하나씩 정리한다.

    - 주인(owners): 폭발 순간에 디버프가 풀린 사람. 그 사람 자리에서 폭발이 일어난다
    - 대상 외 피해자(outsiders): 디버프가 없는데 폭발 피해를 입은 사람 → 있으면 '실수가 난 폭발'
    - 누구 때문인지:
        1) 폭발 반경(radius)을 알면 → 대상 외 피해자가 그 반경 안에 있던 주인      근거 '위치'
        2) 반경을 모르면           → 대상 외 피해자와 가장 가까이 있던 주인          근거 '위치(추정)'
        3) 위치 기록이 없는 주인이 한 명뿐이면 남은 피해는 그 사람                    근거 '단독 폭발'
        4) 그래도 남으면 정하지 않는다                                              근거 '특정 불가'
      디버프가 사망으로 풀리며 터진 경우는 '안 빠짐'이 아니라 '걸린 채 사망'으로 구분한다.
    위치 값은 와우로그 기준 1/100 미터 단위다.
    """
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    open_at: dict[int, float] = {}
    spans: dict[int, list] = {}
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        pid, typ = e["targetID"], e.get("type")
        if typ in ("applydebuff", "applydebuffstack", "refreshdebuff"):
            open_at.setdefault(pid, ts(e))
        elif typ == "removedebuff":
            spans.setdefault(pid, []).append((open_at.pop(pid, t_start), ts(e), True))
    for pid, s in open_at.items():
        spans.setdefault(pid, []).append((s, t_end, False))

    hits = sorted((e for e in dmg_events if e.get("abilityGameID") in rule["damage_ids"]
                   and e.get("type") == "damage" and e.get("targetID") in actors
                   and (e.get("amount") or 0) + (e.get("absorbed") or 0) > 0), key=ts)   # 면역(무적)은 피해로 치지 않는다
    bursts: list[list] = []
    for e in hits:                      # 1.5초 안에 이어진 피해는 한 번의 폭발로 묶는다
        if bursts and ts(e) - ts(bursts[-1][-1]) <= 1500:
            bursts[-1].append(e)
        else:
            bursts.append([e])
    win = rule["window"] * 1000
    radius = rule["radius"] * 100
    full = max((t - s0 for ss in spans.values() for s0, t, done in ss if done), default=0)
    out = []
    for b in bursts:
        a, z = ts(b[0]), ts(b[-1])
        holders = sorted(p for p, ss in spans.items() if any(s <= z + win and t >= a - win for s, t, _ in ss))
        owners = sorted(p for p, ss in spans.items() if any(done and a - 500 <= t <= z + 500 for _, t, done in ss))
        owners = owners or holders
        victims = sorted({e["targetID"] for e in b})
        outsiders = [p for p in victims if p not in owners]
        blame: dict[int, list] = {}
        basis = None
        if outsiders:
            pos = {e["targetID"]: (e["x"], e["y"]) for e in b
                   if e.get("x") is not None and e.get("y") is not None and e.get("resourceActor") in (None, 2)}
            dist = lambda p, o: math.hypot(pos[p][0] - pos[o][0], pos[p][1] - pos[o][1])
            hp, op = [p for p in owners if p in pos], [p for p in outsiders if p in pos]
            src = sorted({e.get("sourceID") for e in b
                          if e.get("sourceID") in actors and e.get("targetID") != e.get("sourceID")})
            left = list(outsiders)
            if src:
                blame, basis, left = {p: list(outsiders) for p in src}, "피해 출처", []
            elif hp and op and radius > 0:
                for o in op:
                    near = [p for p in hp if dist(p, o) <= radius + 100]        # 1m 여유
                    for p in near:
                        blame.setdefault(p, []).append(o)
                    if near:
                        left.remove(o)
                basis = "위치" if blame else None
            elif hp and op:
                d = {p: min(dist(p, o) for o in op) for p in hp}
                limit = min(d.values()) * 1.5 + 100
                blame, basis, left = {p: list(op) for p, v in d.items() if v <= limit}, "위치(추정)", []
            blind = [p for p in owners if p not in pos]
            if left and len(blind) == 1:                     # 위치 기록이 없는 주인이 한 명뿐 → 남은 피해는 그 사람
                blame.setdefault(blind[0], []).extend(left)
                basis, left = basis or "단독 폭발", []
            if not blame:
                basis = "특정 불가"
        # 디버프가 제 시간(가장 긴 유지 시간)보다 일찍, 사망과 함께 풀렸으면 '걸린 채 사망'
        died = [p for p in blame if any(abs(t - x) <= 1000 for x in (death_ts or {}).get(p, [])
                                        for s0, t, done in spans.get(p, [])
                                        if done and a - 500 <= t <= z + 500 and t - s0 < full - 500)]
        out.append({"t": round((a - t_start) / 1000.0, 1), "holders": holders, "owners": owners, "victims": victims,
                    "outsiders": outsiders, "basis": basis,
                    "blame": {p: len(set(v)) for p, v in blame.items()}, "died": died})
    return out


def move_verdict(samples: list, t: float, dur: float, anchor: tuple | None = None, exit_dt: float | None = None,
                 quick: float = 1.0, slow: float = 3.0, min_move: float = 3.0, speed: float = 7.5,
                 tol: float = 0.3, tail: float = 0.3) -> tuple:
    """기믹이 시작된 뒤 그 사람이 움직였는지를 위치 기록으로 판정한다. → (판정, 초)

    samples: 그 사람의 위치 기록 [(시각 ms, x, y)] (시각순).  t: 기믹 시작 시각(ms).  dur: 기믹이 이어진 시간(초).
    anchor: 시작 시각의 위치를 정확히 알 때 (x, y).  exit_dt: 위험 구역을 벗어난 시각(초, 시작 기준).
    tail: 기믹이 끝난 뒤 몇 초까지의 기록을 '움직였다'는 근거로 쓸지.
    위치는 그 사람의 기록(시전·피해·치유)이 찍힌 순간에만 알 수 있으므로, 확인된 사실만으로 판정한다.
      quick   두 기록 사이에 min_move 이상 움직였고, 달리기 속도로 역산한 '늦어도 출발한 시각'이 quick(+여유) 이하.
              단, 마지막 기록에서 처음 자리로 되돌아와 있으면(제자리 맴돌기) quick 으로 보지 않는다
      still   slow 초가 지난 기록까지 시작 위치에서 min_move 이상 벗어난 적이 없음
      moved   slow 초 안에 움직인 것은 확인되지만 quick 안인지는 알 수 없음
      short   slow 초가 되기 전에 기믹이 끝남(해제·사망 등) → 실수로 보지 않음
      unknown 판정할 위치 기록이 부족함
    """
    D, v = min_move * 100.0, speed * 100.0
    limit = min(dur, 8.0) + tail
    rel = [((s[0] - t) / 1000.0, s[1], s[2]) for s in samples]
    pts = [(0.0, anchor[0], anchor[1])] if anchor else []
    pts += [q for q in rel if -1.0 <= q[0] <= limit and not (anchor and abs(q[0]) < 0.05)]
    pts.sort()
    start_ub = seen = None
    for j in range(1, len(pts)):
        if pts[j][0] <= 0:
            continue
        for i in range(j):
            d = math.hypot(pts[j][1] - pts[i][1], pts[j][2] - pts[i][2])
            if d >= D:
                ub = pts[j][0] - d / v
                start_ub = ub if start_ub is None else min(start_ub, ub)
                seen = pts[j][0] if seen is None else min(seen, pts[j][0])
    if exit_dt is not None:
        after = [q for q in pts if q[0] > exit_dt]
        if not after:                                   # 벗어난 뒤의 위치 기록이 없을 때만 '벗어남' 자체를 근거로 쓴다
            ub = exit_dt - D / v
            start_ub = ub if start_ub is None else min(start_ub, ub)
            seen = exit_dt if seen is None else min(seen, exit_dt)
    first = next((q for q in pts if q[0] >= -1.0), None)
    back = bool(pts) and first is not None and len(pts) > 2 and \
        math.hypot(pts[-1][1] - first[1], pts[-1][2] - first[2]) < D and exit_dt is None
    if quick and start_ub is not None and start_ub <= quick + tol and not back:
        return "quick", round(max(start_ub, 0.0), 1)
    win = slow or 3.0
    if slow and dur >= slow:
        refs = [q for q in rel if -2.5 <= q[0] <= 1.0]
        ref = (0.0, anchor[0], anchor[1]) if anchor else (min(refs, key=lambda q: abs(q[0])) if refs else None)
        late = [q for q in rel if slow - 0.15 <= q[0] <= min(dur, 8.0) + 0.3]
        if ref and late:
            upto = late[0][0]
            if all(math.hypot(q[1] - ref[1], q[2] - ref[2]) < D for q in rel if ref[0] <= q[0] <= upto):
                return "still", round(upto, 1)
    if seen is not None and seen <= win + 0.15:
        return "moved", round(seen, 1)
    if slow and dur < slow:
        return "short", None
    return "unknown", None


def _mech_moves(rule: dict, f: dict, deb_events: list, dmg_events: list, track: list, actors: dict,
                death_ts: dict | None = None) -> list[dict]:
    """'걸리면 움직여야 하는 기믹'을 걸린 사람마다 한 건씩 판정한다(type: move_after).

    trigger=debuff     디버프가 걸린 시각부터 잰다.
    trigger=first_hit  디버프(구역 안에 있는 동안 걸림)가 걸린 뒤 첫 피해를 입은 시각부터 잰다.
                       그 피해 기록의 위치가 기준 위치다. 디버프가 풀린 것은, 그때 다른 사람이 아직 그 디버프를
                       갖고 있었을 때만(구역이 아직 남아 있었을 때만) 구역을 벗어난 것으로 본다.
                       피해를 한 번도 입지 않고 벗어났으면 'clean'.
    trigger=debuff 이고 damage_ids 가 있으면 그것을 '디버프가 끝날 때 걸린 사람 자리에서 터지는 피해'로 본다.
                       제자리였더라도 그 폭발에 다른 사람이 아무도 맞지 않았으면(이미 떨어져 있었음) 'still_safe'.
    """
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    spans: list[tuple] = []
    opened: dict[int, float] = {}
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        pid, typ = e["targetID"], e.get("type")
        if typ == "applydebuff":
            opened.setdefault(pid, ts(e))
        elif typ == "removedebuff" and pid in opened:
            spans.append((pid, opened.pop(pid), ts(e), True))
    spans += [(pid, a, t_end, False) for pid, a in opened.items()]
    pos: dict[int, list] = {}
    for e in track:
        if e.get("p") in actors and e.get("x") is not None:
            pos.setdefault(e["p"], []).append((ts(e), e["x"], e["y"]))
    hits: dict[int, list] = {}
    for e in dmg_events:
        who = e.get("sourceID") if e.get("resourceActor") == 1 else e.get("targetID")
        if e.get("x") is not None and who in actors:
            pos.setdefault(who, []).append((ts(e), e["x"], e["y"]))
        if e.get("abilityGameID") in rule["damage_ids"] and e.get("type") == "damage" and e.get("targetID") in actors:
            hits.setdefault(e["targetID"], []).append(e)
    for k in pos:
        pos[k] = sorted(set(pos[k]))
    died = lambda p, t: any(abs(d - t) <= 600 for d in (death_ts or {}).get(p, []))
    kw = {"quick": rule["quick"], "slow": rule["slow"], "min_move": rule["min_move"], "speed": rule["run_speed"],
          "tol": rule["tolerance"]}
    out = []
    for pid, a, b, closed in sorted(spans, key=lambda x: x[1]):
        t, anchor, exit_dt, n_hit = a, None, None, None
        if rule["trigger"] == "first_hit":
            hs = sorted((e for e in hits.get(pid, []) if a <= ts(e) <= b + 300), key=ts)
            n_hit = len(hs)
            if not hs:
                out.append({"pid": pid, "t": round((a - t_start) / 1000.0, 1), "verdict": "clean", "sec": None,
                            "dur": round((b - a) / 1000.0, 1), "hits": 0})
                continue
            t = ts(hs[0])
            if hs[0].get("x") is not None:
                anchor = (hs[0]["x"], hs[0]["y"])
            alive_area = any(q != pid and a2 <= b + 300 <= b2 for q, a2, b2, _ in spans)
            if closed and not died(pid, b) and alive_area:
                exit_dt = (b - t) / 1000.0                 # 구역이 남아 있는데 디버프가 풀림 = 구역을 벗어남
        elif rule["exit_on_remove"]:                       # 구역형 디버프: 풀림 = 구역을 벗어남(구역이 남아 있을 때만)
            if closed and (b - a) / 1000.0 < rule["min_exposure"]:
                out.append({"pid": pid, "t": round((a - t_start) / 1000.0, 1), "verdict": "clean", "sec": None,
                            "dur": round((b - a) / 1000.0, 1)})
                continue                                   # 잠깐 스친 경우는 집계하지 않는다
            alive_area = any(q != pid and a2 <= b + 300 <= b2 for q, a2, b2, _ in spans)
            if closed and not died(pid, b) and alive_area:
                exit_dt = (b - t) / 1000.0
        dur = max((b - t) / 1000.0, 0.0)
        if closed and died(pid, b) and rule["slow"] and dur < rule["slow"]:
            verdict, sec = "short", None                   # 판정 시간 전에 사망
        else:
            verdict, sec = move_verdict(pos.get(pid, []), t, dur, anchor=anchor, exit_dt=exit_dt,
                                        tail=2.5 if rule["trigger"] == "first_hit" or rule["exit_on_remove"] else 0.3,
                                        **kw)
        row = {"pid": pid, "t": round((t - t_start) / 1000.0, 1), "verdict": verdict, "sec": sec,
               "dur": round(dur, 1)}
        if rule["trigger"] != "first_hit" and rule["damage_ids"] and rule["burst_check"] and closed:
            burst = [e for e in dmg_events if e.get("abilityGameID") in rule["damage_ids"] and e.get("type") == "damage"
                     and b - 300 <= ts(e) <= b + 600 and e.get("targetID") in actors
                     and (e.get("amount") or 0) + (e.get("absorbed") or 0) > 0]
            if any(e.get("sourceID") in actors for e in burst):     # 폭발의 출처가 걸린 사람으로 찍히는 기믹: 자기 폭발만 본다
                burst = [e for e in burst if e.get("sourceID") == pid]
            if burst:                                      # 폭발이 실제로 일어난 경우에만
                row["others"] = len({e["targetID"] for e in burst} - {pid})
                if verdict == "still" and row["others"] == 0:
                    row["verdict"] = "still_safe"
        if n_hit is not None:
            row["hits"] = n_hit
        if rule["safe_apart"] and row["verdict"] == "still":
            # 같은 디버프에 걸려 있던 다른 사람들과의 거리(그 무렵 ±2.5초 안의 가장 가까운 위치 표본으로 잰다).
            # 모두와 safe_apart m 이상 떨어져 있었으면 '적절한 위치'. 위치를 알 수 없는 사람이 있으면 판단하지 않는다
            ref = t + (rule["slow"] or 0) * 1000
            near = lambda q: min((x for x in pos.get(q, []) if abs(x[0] - ref) <= 2500), key=lambda x: abs(x[0] - ref), default=None)
            me, others = near(pid), sorted({q for q, a2, b2, _ in spans if q != pid and a2 <= ref <= b2 + 300})
            dist = [None if me is None or near(q) is None else math.hypot(near(q)[1] - me[1], near(q)[2] - me[2]) / 100.0
                    for q in others]
            if others and all(d is not None for d in dist):
                row["apart"] = round(min(dist), 1)
                if row["apart"] >= rule["safe_apart"]:
                    row["verdict"] = "still_far"
        out.append(row)
    return out


def _mech_clears(rule: dict, f: dict, deb_events: list, actors: dict, death_ts: dict | None = None) -> list[dict]:
    """'걸리면 스스로 없애야 하는 디버프'를 걸린 사람마다 한 건씩 정리한다(type: debuff_clear).
    걸린 뒤 clear 초 안에 풀렸으면 'fast', 더 걸렸으면 'slow'. 사망으로 풀렸거나 전투가 끝나 버린 경우는 세지 않는다."""
    t_start = f["startTime"]
    ts = lambda e: e.get("timestamp") or 0
    opened: dict[int, float] = {}
    out = []
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        pid, typ = e["targetID"], e.get("type")
        if typ == "applydebuff":
            opened.setdefault(pid, ts(e))
        elif typ == "removedebuff" and pid in opened:
            a = opened.pop(pid)
            if any(abs(d - ts(e)) <= 600 for d in (death_ts or {}).get(pid, [])):
                continue
            dur = (ts(e) - a) / 1000.0
            out.append({"pid": pid, "t": round((a - t_start) / 1000.0, 1), "sec": round(dur, 1),
                        "verdict": "fast" if dur <= rule["clear"] + 0.05 else "slow"})
    return out


def _blamed(rule: dict, actors: dict, roles: dict, death_ts: dict | None, t: float) -> list[int]:
    """귀책자: rules.yaml 에 적은 이름(blame_names, 띄어쓰기 무시·앞부분만 적어도 됨)·직업(blame_classes)·
    특성(blame_specs, 그 전투에서의 특성)에 해당하고, 이 전투에 참여했으며, 그 시각에 죽어 있지 않은 사람."""
    key = lambda n: re.sub(r"\s+", "", str(n or "")).casefold()
    names = [key(n) for n in rule["blame_names"]]
    out = []
    for pid, (_role, spec) in roles.items():
        a = actors.get(pid)
        if not a:
            continue
        nm = key(a.get("name"))
        hit = any(nm == n or nm.startswith(n) for n in names) or a.get("subType") in rule["blame_classes"] \
            or (spec and spec in rule["blame_specs"])
        if hit and not any(d <= t for d in (death_ts or {}).get(pid, [])):
            out.append(pid)
    return out


def _mech_ticks(rule: dict, f: dict, deb_events: list, dmg_events: list, actors: dict) -> tuple:
    """'풀어 줘야 하는 디버프'를 걸린 사람마다 정리한다(type: tick_over). → (걸린 횟수, [넘긴 건], 합계)
    디버프가 걸려 있는 동안 받은 틱 피해가 min_ticks 번 이상이면 한 건. 건마다 {pid(맞은 사람), at(ms, 기준 틱 시각), ticks}.
    합계 {sec, ticks}: 걸린 것 전부(기준을 넘기지 않은 것 포함)의 유지 시간·틱 수 합 — 평균을 낼 때 쓴다."""
    ts = lambda e: e.get("timestamp") or 0
    spans, opened = [], {}
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        pid, typ = e["targetID"], e.get("type")
        if typ == "applydebuff":
            opened.setdefault(pid, ts(e))
        elif typ == "removedebuff" and pid in opened:
            spans.append((pid, opened.pop(pid), ts(e)))
    spans += [(pid, a, f["endTime"]) for pid, a in opened.items()]
    hits = [e for e in dmg_events if e.get("abilityGameID") in rule["damage_ids"] and e.get("type") == "damage"]
    if any(e.get("tick") for e in hits):                    # 첫 타격(틱 아님)이 따로 있는 기술은 틱만 센다
        hits = [e for e in hits if e.get("tick")]
    by: dict[int, list] = {}
    for e in hits:
        by.setdefault(e.get("targetID"), []).append(ts(e))
    out, tot = [], {"sec": 0.0, "ticks": 0}
    for pid, a, b in sorted(spans, key=lambda x: x[1]):
        tt = sorted(t for t in by.get(pid, []) if a <= t <= b + 300)
        tot["sec"] += (b - a) / 1000.0
        tot["ticks"] += len(tt)
        if len(tt) >= max(rule["min_ticks"], 1):
            out.append({"pid": pid, "at": tt[max(rule["min_ticks"], 1) - 1], "ticks": len(tt),
                        "sec": round((b - a) / 1000.0, 1)})
    return len(spans), out, tot


def _mech_holds(rule: dict, f: dict, ebuffs: list, eheal: list, only: set | None = None, names: dict | None = None) -> tuple:
    """'적에게 걸리면 바로 지워야 하는 버프'를 걸린 횟수마다 정리한다(type: enemy_buff_hold). → (걸린 횟수, [넘긴 건], 합계)
    hold 초 이상 유지됐거나(hold_seconds), 지워지기 전에 치유 틱이 min_ticks 번 이상 들어갔으면(tick_heal_ids) 한 건.
    건마다 {at(ms, 기준을 넘긴 시각), sec(유지 시간), ticks, victim(걸린 적 이름)}. only 를 주면 그 적(넴드)에게 걸린 것만 본다.
    합계 {sec, ticks}: 걸린 것 전부의 유지 시간·치유 틱 수 합 — 평균을 낼 때 쓴다."""
    ts = lambda e: e.get("timestamp") or 0
    spans, opened = [], {}
    for e in sorted(ebuffs, key=ts):
        if e.get("abilityGameID") not in rule["enemy_buff_ids"] or (only is not None and e.get("targetID") not in only):
            continue
        k, typ = (e.get("targetID"), e.get("targetInstance")), e.get("type")
        if typ == "applybuff":
            opened.setdefault(k, ts(e))
        elif typ == "removebuff" and k in opened:
            spans.append((k, opened.pop(k), ts(e)))
    spans += [(k, a, f["endTime"]) for k, a in opened.items()]
    heals: dict = {}
    for e in eheal or []:
        if e.get("abilityGameID") in rule["tick_heal_ids"]:
            heals.setdefault((e.get("targetID"), e.get("targetInstance")), []).append(ts(e))
    out, tot = [], {"sec": 0.0, "ticks": 0}
    for k, a, b in sorted(spans, key=lambda x: x[1]):
        sec = (b - a) / 1000.0
        who = ((names or {}).get(k[0]) or {}).get("name")
        tot["sec"] += sec
        if rule["tick_heal_ids"]:
            tt = sorted(t for t in heals.get(k, []) if a <= t <= b + 300)
            tot["ticks"] += len(tt)
            if len(tt) >= max(rule["min_ticks"], 1):
                out.append({"at": tt[max(rule["min_ticks"], 1) - 1], "sec": round(sec, 1), "ticks": len(tt), "victim": who})
        elif rule["hold"] and sec >= rule["hold"]:
            out.append({"at": a + rule["hold"] * 1000, "sec": round(sec, 1), "ticks": None, "victim": who})
    return len(spans), out, tot


def _mech_swaps(rule: dict, f: dict, ebuffs: list, acts: list, actors: dict, roles: dict,
                death_ts: dict | None = None) -> list[dict]:
    """'적에게 보호막이 걸리면 바로 그 적을 쳐야 하는 기믹'을 보호막 한 번씩 정리한다(type: swap_target).

    보호막이 걸린 뒤 window 초 안에 그 적에게 직접 공격(틱이 아닌 피해) 또는 대상 지정 시전(시전 시작 포함)이
    하나도 없는 사람을 'late' 로 본다. 미리 걸어 둔 도트의 틱은 공격으로 치지 않는다
    (단, tick_specs 에 적은 특성 — 고통 흑마법사·암흑 사제 등 — 은 틱도 인정한다).
    보호막(shield_buff_ids)이 window 초 전에 깨졌으면 그 회차는 판정하지 않는다(skipped)."""
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    win = rule["window"] * 1000
    ends = rule["shield_buff_ids"] or rule["enemy_buff_ids"]
    by: dict[tuple, list] = {}
    by_tick: dict[tuple, list] = {}                         # 도트 틱(tick_specs 의 특성만 공격으로 인정)
    for e in acts:
        if e.get("type") in ("cast", "begincast") or (e.get("type") == "damage" and not e.get("tick")):
            by.setdefault((e.get("sourceID"), e.get("targetID")), []).append(ts(e))
        elif e.get("type") == "damage":
            by_tick.setdefault((e.get("sourceID"), e.get("targetID")), []).append(ts(e))
    out = []
    for e in sorted(ebuffs, key=ts):
        if e.get("type") != "applybuff" or e.get("abilityGameID") not in rule["enemy_buff_ids"]:
            continue
        t, tgt = ts(e), e.get("targetID")
        off = min((ts(x) for x in ebuffs if x.get("type") == "removebuff" and x.get("abilityGameID") in ends
                   and x.get("targetID") == tgt and ts(x) >= t), default=t_end)
        inst = {"t": round((t - t_start) / 1000.0, 1), "up": round((off - t) / 1000.0, 1),
                "skipped": off - t < win, "rows": []}
        if not inst["skipped"]:
            for pid, (role, _spec) in roles.items():
                if pid not in actors or role not in rule["roles"]:
                    continue
                if any(d <= t + win for d in (death_ts or {}).get(pid, [])):
                    continue                                # 그 전에(또는 판정 시간 안에) 사망
                first = min((x for x in by.get((pid, tgt), []) if x >= t - 100), default=None)
                dot = False
                if _spec in rule["tick_specs"]:             # 도트 직업: 보호막이 걸린 뒤 들어간 틱도 인정
                    tk = min((x for x in by_tick.get((pid, tgt), []) if x >= t - 100), default=None)
                    if tk is not None and (first is None or tk < first):
                        first, dot = tk, True
                sec = None if first is None else round(max(first - t, 0) / 1000.0, 1)
                inst["rows"].append({"pid": pid, "verdict": "ok" if first is not None and first - t <= win + 100
                                     else "late", "sec": sec, "dot": dot})
        out.append(inst)
    return out


def _mech_touch(rule: dict, f: dict, deb_events: list, dmg_events: list, actors: dict) -> list[dict]:
    """'쫓아오는 적에게 닿으면 터지는 기믹'을 폭발 한 번씩 정리한다(type: fixate_touch).

    폭발 피해(damage_ids)의 출처는 여러 마리 가운데 한 개체(sourceInstance)다. 그 개체가 쫓던 사람
    (debuff_ids 의 주시 디버프를 그 개체에게서 받은 사람)이 닿은 사람이다. 맞은 사람이 여러 명이어도 한 건으로 센다.
    → [{t(초), pid(닿은 사람, 가리지 못하면 None), n(휘말린 인원), basis}]"""
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    inst = lambda e: (e.get("sourceID"), e.get("sourceInstance") or 0)
    spans, opened = [], {}                                  # (적 개체, 걸린 사람, 걸린 시각, 풀린 시각)
    has_src = False                                         # 주시 기록에 '어느 개체가 걸었는지'(개체 번호)가 남아 있는가
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        k = e["targetID"]
        if e.get("type") in ("applydebuff", "refreshdebuff"):
            if k in opened and e.get("type") == "applydebuff":
                spans.append((*opened.pop(k), ts(e)))
            if e.get("sourceID") not in actors and e.get("sourceInstance"):
                has_src = True
            opened[k] = (inst(e), k, ts(e))
        elif e.get("type") == "removedebuff" and k in opened:
            spans.append((*opened.pop(k), ts(e)))
    spans += [(*v, t_end) for v in opened.values()]
    booms: list[dict] = []                                  # 같은 개체의 0.5초 안 피해 기록은 한 번의 폭발
    for e in sorted(dmg_events, key=ts):
        if e.get("abilityGameID") not in rule["damage_ids"] or e.get("type") != "damage" or e.get("targetID") not in actors:
            continue
        b = next((x for x in reversed(booms) if x["inst"] == inst(e) and ts(e) - x["at"] <= 500), None)
        if b is None:
            b = {"inst": inst(e), "at": ts(e), "hit": set()}
            booms.append(b)
        if (e.get("amount") or 0) + (e.get("absorbed") or 0) > 0:
            b["hit"].add(e["targetID"])
    out = []
    for b in booms:
        pid, basis = None, None
        if has_src and b["inst"][1]:                        # 그 개체가 폭발 직전까지 쫓던 사람
            cand = [(a, p) for i, p, a, z in spans if i == b["inst"] and a <= b["at"] + 300 and b["at"] <= z + 1500]
            if cand:
                pid, basis = max(cand)[1], "개체"
        else:                                               # 개체 번호가 없는 기록: 폭발과 동시에 주시가 풀린 사람이 한 명일 때만
            cand = {p for i, p, a, z in spans if abs(z - b["at"]) <= 600}
            if len(cand) == 1:
                pid, basis = next(iter(cand)), "시각"
        out.append({"t": round((b["at"] - t_start) / 1000.0, 1), "pid": pid, "n": len(b["hit"] - {pid}),
                    "basis": basis, "inst": b["inst"][1]})
    return out


def _target_waves(rule: dict, f: dict, kit: dict) -> list[dict]:
    """'새로 나온 적을 정해진 순서로 쳐야 하는 기믹'을 묶음(토템이 한꺼번에 나오는 한 번)마다 사람별로 정리한다
    (type: target_switch / target_priority).

    묶음의 시작 = wave_cast_ids 시전 시각. 적 개체는 처음 맞기 직전에 시작한 묶음에 속하고, 그 묶음의 시작부터
    마지막으로 맞은 시각까지 살아 있던 것으로 본다. late_names 의 적(시전 없이 뒤늦게 나오는 적)은 처음 맞은 시각부터.
    틱(도트) 피해는 보지 않는다.
    → [{t(묶음 시작, 초), pid, sec(처음 우선 대상을 친 시각 − 시작, 없으면 None), boss_after(시작 window 초 뒤에도
        우선 대상을 치기 전에 넴드를 친 횟수), good(순서를 지킨 타격), bad(더 먼저 쳐야 할 적이 살아 있는데 다른 적을 친 타격)}]"""
    fid, t0 = f["id"], f["startTime"]
    ts = lambda e: e.get("timestamp") or 0
    names = {int(k): str(v).casefold() for k, v in (kit.get("npcs") or {}).items()}
    pri = [n.casefold() for n in rule["priority_names"]]
    boss = {n.casefold() for n in rule["boss_names"]}
    late = {n.casefold() for n in rule["target_match"]}
    dmg = [e for e in kit.get("dmg") or [] if e.get("fight") == fid and not e.get("k")]
    casts = sorted(ts(e) for e in kit.get("casts") or [] if e.get("fight") == fid and e.get("abilityGameID") in rule["wave_cast_ids"])
    if not dmg or not casts:
        return []
    inst: dict = {}
    for e in dmg:
        nm = names.get(e["t"])
        if nm in pri:
            w = inst.setdefault((e["t"], e["i"]), {"rank": pri.index(nm), "first": ts(e), "last": ts(e), "late": nm in late})
            w["last"] = ts(e)
    waves = [{"t": c, "end": c, "inst": []} for c in casts]
    for w in inst.values():
        idx = max((i for i, c in enumerate(casts) if c <= w["first"]), default=None)
        if idx is None:
            continue
        w["start"] = w["first"] if w["late"] else casts[idx]
        waves[idx]["inst"].append(w)
        waves[idx]["end"] = max(waves[idx]["end"], w["last"])
    out, win = [], rule["window"] * 1000
    for wv in waves:
        if not wv["inst"]:
            continue
        mine: dict = {}
        for e in dmg:
            if wv["t"] <= ts(e) <= wv["end"] and (names.get(e["t"]) in pri or names.get(e["t"]) in boss):
                mine.setdefault(e["p"], []).append(e)
        for pid, hits in mine.items():
            on_pri = [e for e in hits if names.get(e["t"]) in pri]
            first = ts(on_pri[0]) if on_pri else None
            boss_after = sum(1 for e in hits if names.get(e["t"]) in boss and ts(e) > wv["t"] + win
                             and ts(e) < (first if first is not None else wv["end"]))
            good = bad = 0
            for e in on_pri:
                rk = pri.index(names[e["t"]])
                higher = [w for w in wv["inst"] if w["rank"] < rk and w["start"] <= ts(e) < w["last"]]
                # 범위 공격으로 더 먼저 쳐야 할 적도 함께 쳤으면(1초 안) 순서를 어긴 것이 아니다
                cleave = any(pri.index(names[x["t"]]) < rk and abs(ts(x) - ts(e)) <= 1000 for x in on_pri)
                if higher and not cleave:
                    bad += 1
                else:
                    good += 1
            out.append({"t": round((wv["t"] - t0) / 1000.0, 1), "pid": pid, "boss_after": boss_after, "good": good, "bad": bad,
                        "sec": None if first is None else round((first - wv["t"]) / 1000.0, 1)})
    return out


def _ally_rounds(rule: dict, f: dict, deb_events: list, ff: list, actors: dict) -> list[dict]:
    """'디버프가 걸린 아군을 바로 쳐야 하는 기믹'을 회차마다 정리한다(type: ally_target).
    같은 순간(1초 안)에 걸린 사람들을 한 회차로 묶는다. 디버프가 걸려 있는 동안 공대원이 그 사람에게 준 피해만 센다.
    → [{t(초), dur(가장 짧게 유지된 시간, 초), victims: [pid], by: {친 사람: {sec(처음 친 시각), n(준 피해)}}}]"""
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    spans, opened = [], {}
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        k = (e["targetID"], e["abilityGameID"])
        if e.get("type") == "applydebuff":
            opened[k] = ts(e)
        elif e.get("type") == "removedebuff" and k in opened:
            spans.append((opened.pop(k), ts(e), e["targetID"]))
    spans += [(a, t_end, k[0]) for k, a in opened.items()]
    spans.sort()
    rounds: list[list] = []
    for sp in spans:
        if rounds and sp[0] - rounds[-1][0][0] <= 1000:
            rounds[-1].append(sp)
        else:
            rounds.append([sp])
    out = []
    for rd in rounds:
        a0, victims, by = rd[0][0], {v for _, _, v in rd}, {}
        for e in ff:
            if e.get("fight") != f["id"] or e.get("p") in victims:      # 방금 걸린 도트의 틱도 친 것으로 본다
                continue
            if any(v == e.get("v") and a <= ts(e) <= z for a, z, v in rd):
                x = by.setdefault(e["p"], {"sec": round((ts(e) - a0) / 1000.0, 1), "n": 0})
                x["n"] += e.get("a") or 0
        out.append({"t": round((a0 - t_start) / 1000.0, 1), "dur": round(min(z - a for a, z, _ in rd) / 1000.0, 1),
                    "victims": sorted(victims), "by": by})
    return out


def _debuff_splash(rule: dict, f: dict, deb_events: list, dmg_events: list, actors: dict) -> list[dict]:
    """'디버프가 터질 때 주변 사람도 맞는 기믹'을 걸린 사람마다 정리한다(type: debuff_splash).
    터지는 시점: splash_at=remove 면 디버프가 풀리는 순간(앞뒤 0.5초), apply 면 걸린 뒤 window 초 안.
    같은 순간에 두 사람이 걸리는 기믹은 '디버프를 건 적 = 피해를 준 적'으로 누구의 폭발인지 가린다.
    → [{t(터진 시각, 초), pid(걸린 사람), n(함께 맞은 다른 사람 수), hit(걸린 사람도 맞았는지)}]"""
    t_start, t_end = f["startTime"], f["endTime"]
    ts = lambda e: e.get("timestamp") or 0
    out, opened = [], {}
    booms = [e for e in dmg_events if e.get("abilityGameID") in rule["damage_ids"] and e.get("type") == "damage"
             and e.get("targetID") in actors and (e.get("amount") or 0) + (e.get("absorbed") or 0) > 0]
    for e in sorted(deb_events, key=ts):
        if e.get("abilityGameID") not in rule["debuff_ids"] or e.get("targetID") not in actors:
            continue
        k = (e["targetID"], e["abilityGameID"])
        if e.get("type") == "applydebuff":
            opened[k] = e
        elif e.get("type") == "removedebuff" and k in opened:
            a = opened.pop(k)
            at = ts(e) if rule["splash_at"] == "remove" else ts(a)
            lo, hi = (at - 500, at + 500) if rule["splash_at"] == "remove" else (at, min(at + rule["window"] * 1000, ts(e) + 500))
            src = a.get("sourceID")
            hit = [b for b in booms if lo <= ts(b) <= hi and (src is None or b.get("sourceID") in (None, src))]
            if not hit and rule["splash_at"] == "remove" and ts(e) >= t_end - 500:
                continue                            # 전투가 끝나면서 풀린 것
            when = min((ts(b) for b in hit), default=at)
            out.append({"t": round((when - t_start) / 1000.0, 1), "pid": e["targetID"],
                        "n": len({b["targetID"] for b in hit} - {e["targetID"]}), "hit": any(b["targetID"] == e["targetID"] for b in hit)})
    return out


def _hit_chains(rule: dict, f: dict, dmg_events: list, actors: dict) -> list[dict]:
    """'밟고 있으면 계속 맞는 기술'을 사람마다 한 번 밟은 구간별로 몇 번 맞았는지 정리한다(type: hits_per_cast).
    한 사람의 피해 기록이 chain_gap 초 안에 이어지면 같은 구간(한 번의 시전)으로 본다. 0.3초 안의 기록은 한 번으로 센다.
    count_ticks 가 아니면 틱(지속 피해)은 빼고 직접 피해만 센다.
    → [{t(구간이 시작한 시각, 초), pid, n(맞은 횟수)}]"""
    ts = lambda e: e.get("timestamp") or 0
    runs: dict = {}
    out = []
    for e in sorted(dmg_events, key=ts):
        if e.get("abilityGameID") not in rule["damage_ids"] or e.get("type") != "damage" or e.get("targetID") not in actors \
                or (e.get("tick") and not rule["count_ticks"]) or (e.get("amount") or 0) + (e.get("absorbed") or 0) <= 0:
            continue
        r = runs.get(e["targetID"])
        if r is None or ts(e) - r["last"] > rule["chain_gap"] * 1000:
            r = runs[e["targetID"]] = {"first": ts(e), "last": ts(e), "n": 1, "pid": e["targetID"]}
            out.append(r)
        elif ts(e) - r["last"] > 300:
            r["n"] += 1
        r["last"] = ts(e)
    return [{"t": round((r["first"] - f["startTime"]) / 1000.0, 1), "pid": r["pid"], "n": r["n"]} for r in out]


def _trap_credit(rule: dict, f: dict, tdmg: list, tpos: list | None, actors: dict, roles: dict) -> dict | None:
    """'안에 갇히면 딜을 할 수 없는 적'(비단무덤)의 딜을 회차별로 정리한다(add_damage + credit_trapped).

    회차 = 그 적이 맞은 기록이 15초 넘게 끊기지 않은 한 묶음. 적 하나하나의 위치는 그 안에 갇힌 사람의 위치와 같으므로
    (0.3m 이내, 그 적이 살아 있는 동안 계속), 위치가 일치하는 사람을 갇힌 사람으로 본다.
    갇힌 사람에게는 그 회차에 갇히지 않은 같은 역할 사람들의 평균 딜을 넣는다(본인이 풀려난 뒤 넣은 딜이 더 크면 그 값).
    → {waves: [...], by: {pid: {n(반영한 딜), raw(실제 딜), trapped(갇힌 회차 수)}}}. 기록이 없으면 None."""
    ts = lambda e: e.get("timestamp") or 0
    ev = sorted(tdmg, key=ts)
    if not ev:
        return None
    waves: list[list] = []
    for e in ev:
        if waves and ts(e) - ts(waves[-1][-1]) <= 15000:
            waves[-1].append(e)
        else:
            waves.append([e])
    pos: dict[int, list] = {}
    for e in tpos or []:
        if e.get("p") in actors and e.get("x") is not None:
            pos.setdefault(e["p"], []).append((ts(e), e["x"], e["y"]))
    by = {pid: {"n": 0, "raw": 0, "trapped": 0} for pid in actors if pid in roles}
    out_w = []
    for w in waves:
        dmg: dict[int, int] = {}
        tombs: dict[tuple, dict] = {}                       # 적 하나: 개체 번호가 있으면 그것으로, 없으면 위치로 가른다
        for e in w:
            if e["p"] in actors:
                dmg[e["p"]] = dmg.get(e["p"], 0) + e["a"]
            if e.get("x") is None:
                continue
            k = ("i", e.get("t"), e["i"]) if e.get("i") else ("p", e["x"], e["y"])
            tb = tombs.setdefault(k, {"x": e["x"], "y": e["y"], "a": ts(e), "z": ts(e)})
            tb["z"] = ts(e)
        trapped: dict[int, float] = {}
        for tb in tombs.values():
            best = None
            for pid, sm in pos.items():
                dd = [math.hypot(x - tb["x"], y - tb["y"]) / 100.0 for t, x, y in sm if tb["a"] - 3000 <= t <= tb["z"]]
                if len(dd) >= 2 and max(dd) <= 0.3 and (best is None or sum(dd) / len(dd) < best[0]):
                    best = (sum(dd) / len(dd), pid)
            if best:
                trapped[best[1]] = (tb["z"] - f["startTime"]) / 1000.0
        free = [pid for pid in by if pid not in trapped]
        avg = lambda role: (lambda xs: sum(xs) / len(xs) if xs else None)(
            [dmg.get(q, 0) for q in free if role is None or (roles.get(q) or ("",))[0] == role])
        for pid in by:
            raw = dmg.get(pid, 0)
            by[pid]["raw"] += raw
            if pid in trapped:
                a = avg((roles.get(pid) or ("",))[0])
                a = avg(None) if a is None else a           # 같은 역할이 모두 갇혔으면 갇히지 않은 전원의 평균
                by[pid]["n"] += max(raw, int(round(a or 0)))
                by[pid]["trapped"] += 1
            else:
                by[pid]["n"] += raw
        out_w.append({"t": round((ts(w[0]) - f["startTime"]) / 1000.0, 1), "tombs": len(tombs),
                      "trapped": sorted(trapped), "total": sum(dmg.values())})
    return {"waves": out_w, "by": by, "pos": tpos is not None}


MELEE_CLASSES, MELEE_SPECS = ("Warrior", "Rogue"), ("Enhancement", "Feral", "Retribution")
# 귀책 설명에 쓰는 직업·특성 이름(rules.yaml 에는 로그의 영어 이름으로 적는다)
BLAME_KO = {"Warrior": "전사", "Rogue": "도적", "Hunter": "사냥꾼", "Mage": "마법사", "Warlock": "흑마법사", "Priest": "사제",
            "Paladin": "성기사", "Druid": "드루이드", "Shaman": "주술사", "Balance": "조화 드루이드",
            "Enhancement": "고양 주술사", "Elemental": "정기 주술사", "Shadow": "암흑 사제", "Feral": "야성 드루이드",
            "Affliction": "고통 흑마법사",
            "Subtlety": "잠행 도적", "Restoration": "회복 드루이드·주술사", "Combat": "전투 도적", "Assassination": "암살 도적", "Retribution": "징벌 성기사"}


def _fight_kind(pid: int, actors: dict, roles: dict) -> dict:
    """그 전투에서의 역할과 근접 여부. 딜 순위를 비교할 때 '그 전투에서 딜러였는지'를 가리는 데 쓴다
    (화면에 표시되는 역할은 최근 주 기준이라, 어떤 전투에서는 힐러였던 사람이 딜러로 표시될 수 있다)."""
    role, spec = roles.get(pid) or (None, "")
    return {"role": role, "spec": spec, "melee": (actors.get(pid) or {}).get("subType") in MELEE_CLASSES or spec in MELEE_SPECS}


def _boss_targets(rule: dict, enc: int, mech_tg: dict, enc_of_fight: dict, npcs: dict) -> tuple:
    """쫄 딜 집계에서 '넴드'로 볼 적의 id 집합과 그 근거. 이 리포트의 같은 네임드 전투 전체를 놓고 정한다.

    1) rules.yaml 에 boss_ids(게임 ID)·boss_names(로그의 영어 이름)를 적어 두었으면 그것
    2) 로그가 'Boss' 로 분류한 적
    3) 둘 다 없으면 피해를 가장 많이 받은 적 boss_count 개(추정)"""
    dmg: dict[int, int] = {}
    for fid, rows in mech_tg.items():
        if enc_of_fight.get(fid) == enc:
            for e in rows:
                dmg[e["t"]] = dmg.get(e["t"], 0) + e["a"]
    if not dmg:
        return set(), None
    if rule["boss_ids"] or rule["boss_names"]:
        want = {n.casefold() for n in rule["boss_names"]}
        hit = {t for t in dmg if (npcs.get(t) or {}).get("gameID") in rule["boss_ids"]
               or str((npcs.get(t) or {}).get("name") or "").casefold() in want}
        if hit:
            return hit, "지정"
    hit = {t for t in dmg if str((npcs.get(t) or {}).get("subType") or "").casefold() == "boss"}
    if hit:
        return hit, "로그 분류"
    top = sorted(dmg, key=lambda t: -dmg[t])[: max(rule["boss_count"], 1)]
    return set(top), "피해량 순위(추정)"


def _aura_id(a: dict):
    return a.get("ability") or a.get("abilityGameID") or a.get("guid")


def _parse_lookup(rank_block) -> dict[tuple[int, str], float]:
    """rankings JSON → {(전투 id, 캐릭터명): 파스%}"""
    out = {}
    if not isinstance(rank_block, dict):
        return out
    for row in rank_block.get("data") or []:
        fid = row.get("fightID")
        for role in (row.get("roles") or {}).values():
            for ch in (role or {}).get("characters") or []:
                if ch.get("rankPercent") is not None:
                    out[(fid, ch.get("name"))] = float(ch["rankPercent"])
    return out


def build_dataset(cfg: dict, rules: dict, demo: bool = False) -> dict:
    th = cfg["thresholds"]
    site_host = cfg["wcl"]["site_host"]
    overrides = cfg.get("roster_overrides") or {}
    fights_out, pf_out, deaths_out, kicks_out, reports_out = [], [], [], [], []
    mech_out: list[dict] = []
    plays_out: list[dict] = []
    weeks: dict[str, str] = {}
    encounters: dict[int, dict] = {}
    players: dict[str, dict] = {}
    rankings_seen = False

    raws = load_raw()
    dup = set() if demo else duplicate_fights(raws)
    ko_names = {**ENCOUNTER_KO, **{int(k): str(v) for k, v in (cfg.get("encounter_names") or {}).items()}}
    EXTRA_ZONES.clear()
    EXTRA_ZONES.update(int(z) for z in (cfg.get("collect") or {}).get("zones") or [] if int(z) not in ZONE_ENCOUNTERS)
    if demo:                                                # 데모 자료는 가짜 공격대 번호를 쓴다
        EXTRA_ZONES.update(int((r["base"].get("zone") or {}).get("id") or 0) for r in raws)
    left_out: dict[str, int] = {}                           # 집계하지 않은 전투(던전 등) — 존 이름별 전투 수
    for raw in raws:
        base = raw["base"]
        code = base["code"]
        t0 = base["startTime"]
        zone = base.get("zone") or {}
        n_enc = [f for f in base.get("fights") or [] if f.get("encounterID")]
        n_out = [f for f in n_enc if encounter_zone(f["encounterID"], zone, f.get("name"))[0] == 0]
        if n_out:
            left_out[zone.get("name") or "?"] = left_out.get(zone.get("name") or "?", 0) + len(n_out)
        if len(n_out) == len(n_enc):
            continue                                        # 공격대 전투가 하나도 없는 리포트(던전)는 통째로 뺀다
        wkey, wlabel = week_of(t0, cfg["week"])
        weeks[wkey] = wlabel
        actors = {a["id"]: a for a in (base.get("masterData") or {}).get("actors") or []}
        fights = base.get("fights") or []
        reports_out.append({
            "code": code, "title": base.get("title"), "start": t0, "end": base.get("endTime") or t0, "week": wkey,
            "zone": zone.get("name"), "url": f"https://{site_host}/reports/{code}",
        })
        ev = raw.get("events") or {}
        fmeta = {f["id"]: f for f in fights}

        def fight_of(e):
            if e.get("fight") in fmeta:
                return e["fight"]
            ts = e.get("timestamp", -1)
            for f in fights:
                if f["startTime"] <= ts <= f["endTime"]:
                    return f["id"]
            return None

        auras: dict[tuple, set] = {}
        for e in ev.get("combatant") or []:
            auras[(fight_of(e), e.get("sourceID"))] = {_aura_id(a) for a in e.get("auras") or []}
        # 무기 강화: 전투 시작 시점 장비 기록의 주무기 임시 마법부여(숫돌·오일·독 등)
        wpn = {(fight_of(e), e.get("sourceID")): e.get("wpn") or [] for e in ev.get("combatant") or [] if "wpn" in e}
        # 안전장치: 이 리포트 어디에도 임시 마법부여가 한 건도 없으면, 로그에 그 정보가 없는 것으로 보고 판정하지 않는다
        wpn_known = any(w.get("te") for ws in wpn.values() for w in ws)
        # 이름으로 판정하는 도핑(음식 등): 이 리포트에서 그 이름으로 찍힌 버프 ID 를 찾는다
        cat_names = {int(k): str(v) for src in ((raw.get("catalog") or {}).get("names"), raw.get("aura_names"))
                     for k, v in (src or {}).items() if str(k).lstrip("-").isdigit()}
        named: dict[str, set] = {}
        named_seen: dict[str, bool] = {}
        for rule in rules["consumables"]:
            if rule["names"]:
                want = {n.casefold() for n in rule["names"]}
                ids_ = {i for i, n in cat_names.items() if n.strip().casefold() in want} | set(rule["spell_ids"])
                named[rule["key"]] = ids_
                # 안전장치: 리포트 전체에서 한 명도 걸려 있지 않으면(이름이 다른 언어로 찍혔을 수 있음) 판정하지 않는다
                named_seen[rule["key"]] = any(ids_ & s for s in auras.values())
        cast_cnt: dict[tuple, int] = {}
        for e in ev.get("casts") or []:
            k = (fight_of(e), e.get("sourceID"), e.get("abilityGameID"))
            cast_cnt[k] = cast_cnt.get(k, 0) + 1
        # 물약 사용을 읽는 세 가지 경로: 시전 기록 / 버프가 걸린 기록 / 자원(마나) 획득 기록
        buff_cnt: dict[tuple, int] = {}
        for e in ev.get("buff_uses") or []:
            k = (fight_of(e), e.get("targetID"), e.get("abilityGameID"))
            buff_cnt[k] = buff_cnt.get(k, 0) + 1
        res_cnt: dict[tuple, int] = {}
        for e in ev.get("resources") or []:
            pid = e.get("targetID") if e.get("targetID") in actors else e.get("sourceID")
            k = (fight_of(e), pid, e.get("abilityGameID"))
            res_cnt[k] = res_cnt.get(k, 0) + 1
        use_cnt = {"cast": cast_cnt, "buff": buff_cnt, "resource": res_cnt}
        # 이 리포트를 받은 뒤 규칙(주문 ID)이 바뀌었거나 조회에 실패했으면 '0회'가 아니라 '미확인'으로 둔다
        # 항목별로 '지금 규칙으로 받은 기록인지' 확인한다(규칙을 바꾼 직후 아직 다시 받지 않은 항목은 미확인)
        sig, cur = C.raw_sigs(raw, rules), C.group_sigs(rules)
        ok = lambda k: sig.get(k) == cur[k] and ev.get(k) is not None
        have_src = {"cast": ok("casts"), "buff": ok("buff_uses"), "resource": ok("resources")}
        # 기믹 기록(전투별). 받은 적이 없거나 조회에 실패했으면 판정하지 않는다
        have_mech = ok("mech_debuffs") and ok("mech_damage")
        kit = raw.get("kit") if isinstance(raw.get("kit"), dict) else {}
        have_kit = sig.get("kit") == cur["kit"] and isinstance(raw.get("kit"), dict)
        have_pos = have_mech and ok("mech_pos") and ok("dispels")
        have_track = have_mech and ok("mech_track")
        have_acts = ok("mech_ebuffs") and ok("mech_track") and ev.get("mech_acts") is not None
        have_tg = ok("mech_track") and ev.get("mech_targets") is not None
        have_heal = ok("mech_track") and ev.get("mech_heals") is not None
        mech_hl: dict = {}
        for e in ev.get("mech_heals") or []:
            mech_hl.setdefault(e.get("fight"), []).append(e)
        npcs = {int(k): v for k, v in (raw.get("npcs") or {}).items() if str(k).lstrip("-").isdigit()}
        mech_tg: dict = {}
        mech_ph: dict = {}
        for e in ev.get("mech_phases") or []:
            mech_ph.setdefault(e.get("fight"), []).append(e)
        for e in ev.get("mech_targets") or []:
            mech_tg.setdefault(e.get("fight"), []).append(e)
        enc_of_fight = {f["id"]: f.get("encounterID") or 0 for f in fights}
        mech_track: dict = {}
        mech_acts: dict = {}
        mech_ebf: dict = {}
        for src_key, bucket in (("mech_track", mech_track), ("mech_acts", mech_acts), ("mech_ebuffs", mech_ebf)):
            for e in ev.get(src_key) or []:
                bucket.setdefault(fight_of(e), []).append(e)
        mech_deb: dict = {}
        mech_dmg: dict = {}
        mech_pos: dict = {}
        mech_disp: dict = {}
        for src_key, bucket in (("mech_debuffs", mech_deb), ("mech_damage", mech_dmg),
                                ("mech_pos", mech_pos), ("dispels", mech_disp)):
            for e in ev.get(src_key) or []:
                bucket.setdefault(fight_of(e), []).append(e)
        avoid: dict[tuple, list] = {}
        for e in ev.get("avoid") or []:
            k = (fight_of(e), e.get("targetID"), e.get("abilityGameID"))
            a = avoid.setdefault(k, [0, 0])
            a[0] += 1
            a[1] += int(e.get("amount") or 0) + int(e.get("absorbed") or 0)
        kicks: dict[tuple, int] = {}
        kicked_spell: dict[tuple, int] = {}
        for e in ev.get("interrupts") or []:
            fid = fight_of(e)
            kicks[(fid, e.get("sourceID"))] = kicks.get((fid, e.get("sourceID")), 0) + 1
            sp = e.get("extraAbilityGameID")
            kicked_spell[(fid, sp)] = kicked_spell.get((fid, sp), 0) + 1
        mech_eh: dict = {}
        for e in ev.get("mech_eheal") or []:
            mech_eh.setdefault(fight_of(e), []).append(e)
        mech_casts: dict = {}
        for e in ev.get("mech_casts") or []:
            mech_casts.setdefault(fight_of(e), []).append(e)
        spell_en = {int(x["id"]): x.get("name") for x in (raw.get("catalog") or {}).get("pcasts") or []
                    if isinstance(x, dict) and x.get("id") is not None}
        ev_kicks: dict = {}
        for e in ev.get("interrupts") or []:
            ev_kicks.setdefault(fight_of(e), []).append(e)
        disp: dict[tuple, int] = {}
        for e in ev.get("dispels") or []:
            k = (fight_of(e), e.get("sourceID"))
            disp[k] = disp.get(k, 0) + 1
        enemy_done: dict[tuple, int] = {}
        for e in ev.get("enemy_casts") or []:
            k = (fight_of(e), e.get("abilityGameID"))
            enemy_done[k] = enemy_done.get(k, 0) + 1

        rk = raw.get("rankings") or {}
        parse_dps = _parse_lookup(rk.get("dps"))
        parse_hps = _parse_lookup(rk.get("hps"))
        rankings_seen = rankings_seen or bool(parse_dps or parse_hps)
        # 처치 전투의 속도 순위(와우로그가 매긴 처치 시간 ms 와 속도 백분위) — 길드 올스타 점수 계산에 쓴다
        speed_of = {}
        for kind_ in ("dps", "hps"):
            for x_ in ((rk.get(kind_) or {}).get("data") or []) if isinstance(rk.get(kind_), dict) else []:
                sp_ = x_.get("speed") if isinstance(x_, dict) else None
                if isinstance(sp_, dict) and sp_.get("rankPercent") is not None and x_.get("duration"):
                    speed_of[x_.get("fightID")] = {"ms": x_["duration"], "pct": sp_["rankPercent"]}

        for f in fights:
            fid = f["id"]
            dur = max((f["endTime"] - f["startTime"]) / 1000.0, 1.0)
            kill = bool(f.get("kill"))
            enc = f.get("encounterID") or 0
            ez_id, ez_name = encounter_zone(enc, zone, f.get("name"))
            if ez_id == 0 or (code, fid) in dup:
                continue        # 공격대가 아닌 전투(던전 등)와 중복으로 올라온 전투는 집계하지 않는다
            encounters.setdefault(enc, {"id": enc, "name": ko_names.get(enc) or name_ko(f.get("name")) or f.get("name"), "name_en": f.get("name"),
                                        "zone": ez_name, "zone_id": ez_id, "first_seen": t0 + f["startTime"]})
            tables = (raw.get("fights") or {}).get(str(fid)) or {}
            dd = {e.get("id"): e for e in _entries(tables.get("dd")) if e.get("id") in actors}
            hl = {e.get("id"): e for e in _entries(tables.get("hl")) if e.get("id") in actors}
            roles = _roles(tables.get("pd"))
            dlist = sorted((e for e in _entries(tables.get("dt")) if e.get("id") in actors),
                           key=lambda e: e.get("timestamp") or 0)
            counted = dlist if kill else dlist[: int(th["wipe_death_cutoff"])]
            death_info: dict[int, dict] = {}
            for order, e in enumerate(dlist, 1):
                kb = e.get("killingBlow") or e.get("ability") or {}
                t_s = round(((e.get("timestamp") or f["startTime"]) - f["startTime"]) / 1000.0, 1)
                is_counted = e in counted
                name = actors[e["id"]]["name"]
                deaths_out.append({"report": code, "fight": fid, "enc": enc, "week": wkey, "name": name,
                                   "t": t_s, "ability": kb.get("name") or "알 수 없음",
                                   "order": order, "counted": is_counted})
                if is_counted and e["id"] not in death_info:
                    death_info[e["id"]] = {"t": t_s, "order": order, "ability": kb.get("name") or "알 수 없음"}

            ids = sorted(set(dd) | set(hl) | {i for i in roles if i in actors})
            rows = []
            for pid in ids:
                a = actors[pid]
                name = a["name"]
                dmg = (dd.get(pid) or {}).get("total") or 0
                heal = (hl.get(pid) or {}).get("total") or 0
                role, spec = roles.get(pid, (None, ""))
                role = overrides.get(name) or role or ("healer" if heal > dmg * 1.5 else "dps")
                src = hl if role == "healer" else dd
                active_ms = (src.get(pid) or {}).get("activeTime")
                rows.append({
                    "report": code, "fight": fid, "enc": enc, "week": wkey, "kill": kill,
                    "name": name, "cls": a.get("subType") or "", "spec": spec, "role": role,
                    "dps": round(dmg / dur, 1), "hps": round(heal / dur, 1),
                    "active": round(min(active_ms / (dur * 1000) * 100, 100), 1) if active_ms is not None else None,
                    "_pid": pid,
                })
                p = players.setdefault(name, {"name": name, "cls": a.get("subType") or "", "role": role, "spec": spec})
                p.update({"role": role, "spec": spec or p.get("spec", "")})

            for role, key in (("dps", "dps"), ("healer", "hps")):
                vals = [r[key] for r in rows if r["role"] == role and r[key] > 0]
                med = statistics.median(vals) if vals else None
                for r in rows:
                    if r["role"] == role:
                        r["idx"] = round(r[key] / med * 100, 1) if med else None
            judge = dur >= th["min_fight_seconds"]
            # 기믹 실수: 이 전투의 폭발을 정리하고, 원인이 특정된 사람에게만 표시를 붙인다
            mech_blame: dict[int, list] = {}
            bad_disp: dict[str, dict] = {}              # 기믹별 '본진에서 풀림'으로 잡힌 해제 수(해제한 사람 기준)
            death_ts: dict[int, list] = {}
            for e in dlist:
                death_ts.setdefault(e.get("id"), []).append(e.get("timestamp") or 0)
            NEW_TYPES = ("move_after", "swap_target", "hit_count", "dispel_count", "add_damage",
                         "interrupt_count", "death_by", "cooldown_use", "cast_missing", "debuff_clear",
                         "cast_count", "tick_over", "enemy_buff_hold", "heal_target", "fixate_touch",
                         "target_switch", "target_priority", "ally_target", "debuff_splash", "hits_per_cast")
            for rule in rules["mechanics"]:
                if not rule["configured"] or rule["encounter_id"] not in (0, enc) or not have_mech \
                        or rule["type"] in NEW_TYPES:
                    continue
                nm = lambda ids: [actors[i]["name"] for i in ids]
                if rule["type"] == "dispel_out":
                    if not have_pos:
                        continue
                    for d in _mech_dispels(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []),
                                           mech_disp.get(fid, []), mech_pos.get(fid, []), actors, death_ts):
                        if d["near"] is None:
                            continue                    # 위치 기록이 없어 판정할 수 없는 해제
                        bad = len(d["near"]) >= rule["min_near"]
                        h_, b_ = d["holder"], d["by"]
                        if not bad:
                            who = []
                        elif b_ in (None, h_):
                            who = [(h_, f"{rule['label']} {rule['mistake']} (직접 해제)")]
                        else:
                            who = [(h_, f"{rule['label']} {rule['mistake']} (걸린 사람)"),
                                   (b_, f"{rule['label']} {rule['mistake']} (해제한 사람)")]
                        mech_out.append({"report": code, "fight": fid, "enc": enc, "week": wkey, "kind": "dispel",
                                         "key": rule["key"], "label": rule["label"], "mistake": rule["mistake"],
                                         "t": d["t"], "holders": nm([h_]), "hit": len(d["near"]),
                                         "outsiders": nm(d["near"]),
                                         "culprits": [{"name": actors[p]["name"], "n": len(d["near"]), "what": w}
                                                      for p, w in who],
                                         "tip": [f"{rule['radius']:g}m 안 {len(d['near'])}명",
                                                 f"걸린 사람: {actors[h_]['name']}",
                                                 f"해제: {actors[b_]['name'] if b_ else '?'} · 걸린 뒤 {d['dur']:g}초"],
                                         "basis": "위치", "ok": not bad})
                        for p, w in who:
                            mech_blame.setdefault(p, []).append(w)
                        if bad and (b_ or h_) in actors:
                            bd = bad_disp.setdefault(rule["key"], {})
                            bd[b_ or h_] = bd.get(b_ or h_, 0) + 1
                    continue
                for b in _mech_bursts(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []), actors, death_ts):
                    who = [{"name": actors[p]["name"], "n": n,
                            "what": f"{rule['label']} " + ("걸린 채 사망" if p in b["died"] else rule["mistake"])}
                           for p, n in sorted(b["blame"].items(), key=lambda x: -x[1])]
                    mech_out.append({"report": code, "fight": fid, "enc": enc, "week": wkey,
                                     "key": rule["key"], "label": rule["label"], "mistake": rule["mistake"],
                                     "t": b["t"], "holders": nm(b["owners"]), "hit": len(b["victims"]),
                                     "outsiders": nm(b["outsiders"]), "culprits": who,
                                     "basis": b["basis"], "ok": not b["outsiders"]})
                    for p, w in zip(sorted(b["blame"], key=lambda x: -b["blame"][x]), who):
                        mech_blame.setdefault(p, []).append(w["what"])
            # 개인 단위 기믹 기록(실수 탭의 추가 항목과 잘한 점 탭): 걸린 뒤 이동, 대상 전환, 맞은 횟수, 해제 횟수
            def play(rule, kind, pid, t, verdict, **kw):
                plays_out.append({"report": code, "fight": fid, "enc": enc, "week": wkey, "key": rule["key"],
                                  "kind": kind, "t": t, "name": actors[pid]["name"] if pid is not None else None,
                                  "verdict": verdict, **kw})
            for rule in rules["mechanics"]:
                if not rule["configured"] or rule["encounter_id"] not in (0, enc) or rule["type"] not in NEW_TYPES:
                    continue
                if rule["type"] == "move_after" and have_track:
                    for m in _mech_moves(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []),
                                         mech_track.get(fid, []), actors, death_ts):
                        if (roles.get(m["pid"]) or ("dps",))[0] not in rule["roles"]:
                            continue                    # 이 기믹의 판정 대상이 아닌 역할(예: 자리를 지켜야 하는 탱커)
                        if rule["melee_only"] and not _fight_kind(m["pid"], actors, roles)["melee"]:
                            continue                    # 근접 딜러만 보는 기믹
                        play(rule, "move", m["pid"], m["t"], m["verdict"], sec=m["sec"], dur=m["dur"],
                             **{k: m[k] for k in ("hits", "others", "apart") if k in m})
                        if m["verdict"] == "still":
                            mech_blame.setdefault(m["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "debuff_clear" and have_mech:
                    for m in _mech_clears(rule, f, mech_deb.get(fid, []), actors, death_ts):
                        play(rule, "clear", m["pid"], m["t"], m["verdict"], sec=m["sec"])
                elif rule["type"] == "swap_target" and have_acts:
                    for inst in _mech_swaps(rule, f, mech_ebf.get(fid, []), mech_acts.get(fid, []), actors, roles,
                                            death_ts):
                        if inst["skipped"]:
                            play(rule, "swap", None, inst["t"], "skip", up=inst["up"])
                        for x in inst["rows"]:
                            play(rule, "swap", x["pid"], inst["t"], x["verdict"], sec=x["sec"], up=inst["up"], dot=x.get("dot") or None)
                            if x["verdict"] == "late":
                                mech_blame.setdefault(x["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "fixate_touch" and have_mech:
                    booms = _mech_touch(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []), actors)
                    play(rule, "touch", None, 0, "info", n=len(booms))
                    for b in booms:
                        if b["pid"] is None or b["basis"] != "개체":
                            # 개체 번호로 가리지 못한 폭발에는 사람을 붙이지 않는다(시각만 맞는 사람은 guess 로만 남겨 대조에 쓴다)
                            play(rule, "touch", None, b["t"], "unknown", n=b["n"],
                                 **({"guess": (actors.get(b["pid"]) or {}).get("name")} if b["pid"] is not None else {}))
                        else:
                            play(rule, "touch", b["pid"], b["t"], "touch", n=b["n"], basis=b["basis"])
                            if not rule["unverified"]:
                                mech_blame.setdefault(b["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] in ("target_switch", "target_priority") and have_kit:
                    wrows = [wv_ for wv_ in _target_waves(rule, f, kit) if wv_["pid"] in actors
                             and (roles.get(wv_["pid"]) or ("dps", ""))[0] in rule["roles"]
                             and (roles.get(wv_["pid"]) or ("dps", ""))[1] not in rule["specs_exclude"]]
                    play(rule, "wave", None, 0, "info", n=len({wv_["t"] for wv_ in wrows}))
                    for wv_ in wrows:
                        if rule["type"] == "target_switch":
                            verdict_ = "late" if wv_["boss_after"] else \
                                "quick" if wv_["sec"] is not None and wv_["sec"] <= rule["window"] else "other"
                            play(rule, "wave", wv_["pid"], wv_["t"], verdict_, sec=wv_["sec"], n=wv_["boss_after"])
                            if verdict_ == "late":
                                mech_blame.setdefault(wv_["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                        elif wv_["good"] + wv_["bad"]:
                            play(rule, "wave", wv_["pid"], wv_["t"], "prio", n=wv_["good"], bad=wv_["bad"])
                elif rule["type"] == "ally_target" and have_mech and have_kit:
                    rounds_ = _ally_rounds(rule, f, mech_deb.get(fid, []), kit.get("ff") or [], actors)
                    rounds_ = [rd_ for rd_ in rounds_ if rd_["by"]]      # 아무도 치지 않은 회차(전투가 끝나 가는 때 등)는 판정하지 않는다
                    play(rule, "ally", None, 0, "info", n=len(rounds_))
                    for rd_ in rounds_:
                        for ap_ in actors:
                            if (roles.get(ap_) or (None, ""))[0] not in rule["roles"] or ap_ in rd_["victims"] \
                                    or any(d_ <= f["startTime"] + rd_["t"] * 1000 for d_ in (death_ts or {}).get(ap_, [])):
                                continue
                            hit_ = rd_["by"].get(ap_)
                            # 디버프가 window 초를 채우기 전에 끝난 회차는 '늦음'을 가리지 않는다
                            verdict_ = "ok" if hit_ and hit_["sec"] <= rule["window"] else "skip" if rd_["dur"] < rule["window"] else "late"
                            # 실수 판정에서 빼기로 한 특성(mistake_exclude_specs)은 늦었는지를 가리지 않는다. 준 피해는 그대로 남겨 잘한 점 순위에 쓴다
                            if _fight_kind(ap_, actors, roles)["spec"] in rule["mistake_exclude_specs"]:
                                verdict_ = "exempt"
                            play(rule, "ally", ap_, rd_["t"], verdict_, sec=hit_["sec"] if hit_ else None, n=hit_["n"] if hit_ else 0)
                            if verdict_ == "late" and not rule["unverified"]:
                                mech_blame.setdefault(ap_, []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "debuff_splash" and have_mech:
                    booms_ = _debuff_splash(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []), actors)
                    play(rule, "splash", None, 0, "info", n=len(booms_))
                    for bm_ in booms_:
                        play(rule, "splash", bm_["pid"], bm_["t"], "splash" if bm_["n"] else "clean", n=bm_["n"])
                        if bm_["n"]:
                            mech_blame.setdefault(bm_["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "hits_per_cast" and have_mech:
                    chains_ = [ch_ for ch_ in _hit_chains(rule, f, mech_dmg.get(fid, []), actors)
                               if (roles.get(ch_["pid"]) or ("dps",))[0] in rule["roles"]]
                    play(rule, "chain", None, 0, "info", n=len(chains_))
                    for ch_ in chains_:
                        play(rule, "chain", ch_["pid"], ch_["t"], "multi" if ch_["n"] >= rule["min_hits"] else "single", n=ch_["n"])
                        if ch_["n"] >= rule["min_hits"] and not rule["unverified"]:
                            mech_blame.setdefault(ch_["pid"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "hit_count" and have_mech:
                    last_hit: dict[int, float] = {}
                    for e in sorted(mech_dmg.get(fid, []), key=lambda e: e.get("timestamp") or 0):
                        if e.get("abilityGameID") in rule["damage_ids"] and e.get("type") == "damage" \
                                and e.get("targetID") in actors and (e.get("amount") or 0) + (e.get("absorbed") or 0) > 0 \
                                and (roles.get(e["targetID"]) or ("dps",))[0] in rule["roles"]:
                            if rule["skip_first"] and (e.get("timestamp") or 0) - f["startTime"] < rule["skip_first"] * 1000:
                                continue                # 전투 초반(자리 잡는 동안)의 타격은 세지 않는다
                            prev = last_hit.get(e["targetID"])
                            last_hit[e["targetID"]] = e.get("timestamp") or 0
                            if rule["merge"] and prev is not None and (e.get("timestamp") or 0) - prev <= rule["merge"] * 1000:
                                continue                # 같은 시전의 이어진 피해 기록
                            play(rule, "hit", e["targetID"], round(((e.get("timestamp") or 0) - f["startTime"]) / 1000.0, 1),
                                 "hit")
                elif rule["type"] == "add_damage" and have_tg and mech_tg.get(fid) and (rule["target_names"] or rule["target_match"]):
                    # 대상을 이름으로 지정한 경우: 그 적에게 준 피해만 센다. 그 적이 나오지 않은 트라이는 세지 않는다
                    want_n = {n.casefold() for n in rule["target_names"]}
                    nm_of = lambda t: str((npcs.get(t) or {}).get("name") or "").casefold()
                    is_t = lambda t: nm_of(t) in want_n or any(k in nm_of(t) for k in rule["target_match"])
                    add_by, all_by = {}, {}
                    for e in mech_tg[fid]:
                        if e.get("p") not in actors:
                            continue
                        all_by[e["p"]] = all_by.get(e["p"], 0) + e["a"]
                        if is_t(e["t"]):
                            add_by[e["p"]] = add_by.get(e["p"], 0) + e["a"]
                    # 그 적 안에 갇혀 딜을 못 한 사람에게는 회차별로 같은 역할의 평균 딜을 넣는다(credit_trapped)
                    credit = None
                    if add_by and rule["credit_trapped"] and ev.get("mech_tdmg") is not None:
                        credit = _trap_credit(rule, f, [e for e in ev["mech_tdmg"] if e.get("fight") == fid and is_t(e.get("t"))],
                                              None if ev.get("mech_tpos") is None else [e for e in ev["mech_tpos"] if e.get("fight") == fid],
                                              actors, roles)
                    if add_by:
                        play(rule, "adds", None, 0, "info", basis="지정", bosses=[],
                             adds=sorted({(npcs.get(e["t"]) or {}).get("name") for e in mech_tg[fid] if is_t(e["t"])}),
                             **({"waves": [{"t": w["t"], "tombs": w["tombs"], "total": w["total"],
                                            "trapped": [actors[q]["name"] for q in w["trapped"] if q in actors]}
                                           for w in credit["waves"]] if credit else None,
                                 "credit": bool(credit and credit["pos"])} if rule["credit_trapped"] else {}))
                        for pid, tot_d in all_by.items():
                            c = (credit or {}).get("by", {}).get(pid)
                            play(rule, "adds", pid, 0, "adds", n=c["n"] if c else add_by.get(pid, 0), total=tot_d,
                                 **({"raw": add_by.get(pid, 0), "trapped": c["trapped"] if c else 0} if rule["credit_trapped"] else {}),
                                 **_fight_kind(pid, actors, roles))
                        if credit:                          # 갇혀 있기만 해서 피해 기록이 전혀 없는 사람
                            for pid, c in credit["by"].items():
                                if pid not in all_by and c["trapped"]:
                                    play(rule, "adds", pid, 0, "adds", n=c["n"], total=0, raw=0, trapped=c["trapped"],
                                         **_fight_kind(pid, actors, roles))
                elif rule["type"] == "heal_target" and have_heal and rule["target_names"]:
                    want_n = {n.casefold() for n in rule["target_names"]}
                    heal_by: dict[int, int] = {}
                    for e in mech_hl.get(fid, []):
                        if e.get("p") in actors and str((npcs.get(e["t"]) or {}).get("name") or "").casefold() in want_n:
                            heal_by[e["p"]] = heal_by.get(e["p"], 0) + e["a"]
                    if heal_by:                             # 대상이 나오지 않은(치유 기록이 없는) 트라이는 세지 않는다
                        play(rule, "heal", None, 0, "info", n=sum(heal_by.values()))
                        for pid, amt in heal_by.items():
                            play(rule, "heal", pid, 0, "heal", n=amt)
                elif rule["type"] == "add_damage" and have_tg and mech_tg.get(fid):
                    bosses, basis = _boss_targets(rule, enc, mech_tg, enc_of_fight, npcs)
                    if bosses:
                        tname = lambda t: (npcs.get(t) or {}).get("name") or f"#{t}"
                        add_by: dict[int, int] = {}
                        all_by: dict[int, int] = {}
                        seen_t: dict[int, int] = {}
                        for e in mech_tg[fid]:
                            if e.get("p") not in actors:
                                continue
                            all_by[e["p"]] = all_by.get(e["p"], 0) + e["a"]
                            seen_t[e["t"]] = seen_t.get(e["t"], 0) + e["a"]
                            if e["t"] not in bosses:
                                add_by[e["p"]] = add_by.get(e["p"], 0) + e["a"]
                        play(rule, "adds", None, 0, "info", basis=basis,
                             bosses=sorted({tname(t) for t in seen_t if t in bosses}),
                             adds=sorted({tname(t) for t in seen_t if t not in bosses}))
                        for pid, tot in all_by.items():
                            play(rule, "adds", pid, 0, "adds", n=add_by.get(pid, 0), total=tot, **_fight_kind(pid, actors, roles))
                elif rule["type"] == "cooldown_use" and ok("mech_casts"):
                    sname = lambda i: rule["spell_labels"].get(i) or spell_en.get(i) or cat_names.get(i) or f"#{i}"
                    mine_c = sorted((e for e in mech_casts.get(fid, []) if e.get("abilityGameID") in rule["spell_ids"]
                                     and e.get("sourceID") in actors), key=lambda e: e.get("timestamp") or 0)
                    # 지정한 적이 등장한 시각들 = 그 적에게 실제 피해가 들어가기 시작한 시각(끊겼다 다시 맞으면 재등장)
                    pops: list = []
                    if rule["after_target"] and have_tg and ev.get("mech_phases") is not None:
                        want_t = rule["after_target"].casefold()
                        pops = sorted(t for e in mech_ph.get(fid, [])
                                      if want_t in str((npcs.get(e.get("t")) or {}).get("name") or "").casefold()
                                      for t in e.get("starts") or [])
                        play(rule, "cd", None, 0, "info", popped=len(pops),
                             pops=[round((t - f["startTime"]) / 1000.0, 1) for t in pops])
                    for e in mine_c:
                        t_s = ((e.get("timestamp") or 0) - f["startTime"]) / 1000.0
                        if rule["early"] and t_s <= rule["early"] and e["abilityGameID"] in rule["early_exclude_ids"]:
                            continue                    # 시작 쿨기 판정에서 뺀 기술(예: 남에게 걸어 주는 마력 주입)
                        if rule["early"] and t_s <= rule["early"]:
                            play(rule, "cd", e["sourceID"], round(t_s, 1), "early", spell=sname(e["abilityGameID"]))
                            mech_blame.setdefault(e["sourceID"], []).append(f"{rule['label']} {rule['mistake']}")
                        else:
                            near = [t for t in pops if -rule["before"] * 1000 <= (e.get("timestamp") or 0) - t <= rule["after"] * 1000]
                            if near:
                                play(rule, "cd", e["sourceID"], round(t_s, 1), "ontime", spell=sname(e["abilityGameID"]),
                                     sec=round(((e.get("timestamp") or 0) - near[0]) / 1000.0, 1))
                elif rule["type"] == "cast_missing" and ok("mech_casts") and judge:
                    used: dict[int, int] = {}
                    for e in mech_casts.get(fid, []):
                        if e.get("abilityGameID") in rule["spell_ids"]:
                            used[e.get("sourceID")] = used.get(e.get("sourceID"), 0) + 1
                    for pid in roles:                         # 이 전투에 참여한 해당 직업 전원
                        if pid in actors and (not rule["classes"] or actors[pid].get("subType") in rule["classes"]):
                            miss = not used.get(pid)
                            play(rule, "nocast", pid, None, "missing" if miss else "ok", n=used.get(pid, 0))
                            if miss:
                                mech_blame.setdefault(pid, []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] in ("tick_over", "enemy_buff_hold"):
                    if rule["type"] == "tick_over":
                        if not have_mech:
                            continue
                        n_app, over, tot = _mech_ticks(rule, f, mech_deb.get(fid, []), mech_dmg.get(fid, []), actors)
                    else:
                        if not ok("mech_ebuffs") or (rule["tick_heal_ids"] and not ok("mech_eheal")):
                            continue
                        only = None
                        if rule["only_bosses"]:           # 넴드에게 걸린 것만: 로그가 'Boss' 로 분류한 적
                            only = {t for t, v in npcs.items() if str(v.get("subType") or "").casefold() == "boss"}
                            if not ok("mech_track") or not only:
                                continue                   # 적 목록을 아직 받지 못했으면 판정하지 않는다
                        n_app, over, tot = _mech_holds(rule, f, mech_ebf.get(fid, []), mech_eh.get(fid, []), only, npcs)
                    play(rule, "blame", None, 0, "info", n=n_app, over=len(over), sec=round(tot["sec"], 1), ticks=tot["ticks"])
                    # 귀책자가 이 전투에서 그 디버프·버프를 지운 횟수(개인별 점수에서 '가장 적게 지운 사람'을 가릴 때 쓴다)
                    rm_ids = set(rule["debuff_ids"]) | set(rule["enemy_buff_ids"])
                    rm_by: dict[int, int] = {}
                    for e in mech_disp.get(fid, []):
                        if e.get("extraAbilityGameID") in rm_ids:
                            rm_by[e.get("sourceID")] = rm_by.get(e.get("sourceID"), 0) + 1
                    for pid in _blamed(rule, actors, roles, None, 0):      # 이 트라이에 참여한 귀책자(트라이당 평균의 분모)
                        play(rule, "blame", pid, None, "present", rm=rm_by.get(pid, 0))
                    for inc in over:
                        t_s = round((inc["at"] - f["startTime"]) / 1000.0, 1)
                        victim = actors[inc["pid"]]["name"] if inc.get("pid") in actors else inc.get("victim")
                        for pid in _blamed(rule, actors, roles, death_ts, inc["at"]):
                            play(rule, "blame", pid, t_s, "late", victim=victim, ticks=inc.get("ticks"), sec=inc.get("sec"))
                            if rule["personal_total"] and not rule["unverified"]:
                                mech_blame.setdefault(pid, []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "cast_count" and ok("mech_casts"):
                    cnt_c: dict[int, int] = {}                # 지정한 기술을 쓴 횟수
                    for e in mech_casts.get(fid, []):
                        if e.get("abilityGameID") in rule["spell_ids"] and e.get("sourceID") in actors:
                            cnt_c[e["sourceID"]] = cnt_c.get(e["sourceID"], 0) + 1
                    for pid, n in cnt_c.items():
                        play(rule, "count", pid, 0, "count", n=n, total=n, excluded=0)
                elif rule["type"] == "interrupt_count" and ok("interrupts"):
                    cnt_k: dict[int, int] = {}                # 지정한 주문을 끊은 횟수(끊은 사람 기준)
                    for e in ev_kicks.get(fid, []):
                        if (not rule["spell_ids"] or e.get("extraAbilityGameID") in rule["spell_ids"]) \
                                and e.get("sourceID") in actors:
                            cnt_k[e["sourceID"]] = cnt_k.get(e["sourceID"], 0) + 1
                    for pid, n in cnt_k.items():
                        play(rule, "count", pid, 0, "count", n=n, total=n, excluded=0)
                elif rule["type"] == "death_by":
                    want_kb = {n.casefold() for n in rule["names"]}
                    for e in counted:                         # 집계 대상 사망(전멸 트라이는 앞쪽 사망만) 중 지정한 기술로 죽은 경우
                        kb = str((e.get("killingBlow") or e.get("ability") or {}).get("name") or "")
                        if kb.casefold() in want_kb:
                            play(rule, "death", e["id"], round(((e.get("timestamp") or f["startTime"]) - f["startTime"]) / 1000.0, 1),
                                 "death", ability=kb)
                            mech_blame.setdefault(e["id"], []).append(f"{rule['label']} {rule['mistake']}")
                elif rule["type"] == "dispel_count" and ok("dispels"):
                    cnt: dict[int, int] = {}
                    for e in mech_disp.get(fid, []):        # 아군에게 걸린 것을 풀어 준 해제만 센다(적 버프 제거는 제외)
                        if e.get("sourceID") in actors and e.get("targetID") in actors:
                            cnt[e["sourceID"]] = cnt.get(e["sourceID"], 0) + 1
                    excl = bad_disp.get(rule["exclude_key"], {})
                    for pid, n in cnt.items():
                        x = min(excl.get(pid, 0), n)
                        play(rule, "count", pid, 0, "count", n=n - x, total=n, excluded=x)
            for r in rows:
                pid = r.pop("_pid")
                name, role = r["name"], r["role"]
                r.setdefault("idx", None)
                r["parse"] = (parse_hps if role == "healer" else parse_dps).get((fid, name))
                d = death_info.get(pid)
                r["died"] = bool(d)
                r["death_t"] = d["t"] if d else None
                r["death_by"] = d["ability"] if d else None
                r["first_death"] = bool(d and d["order"] == 1)
                # 도핑: True/False, 규칙 미설정이거나 정보가 없으면 None
                cons, notes, counts = {}, {}, {}
                have = auras.get((fid, pid))
                for rule in rules["consumables"]:
                    if role not in rule["roles"]:
                        continue
                    if rule["classes"] and r["cls"] not in rule["classes"]:
                        continue                  # 이 직업에는 해당하지 않는 항목
                    if rule["specs_exclude"] and r["spec"] in rule["specs_exclude"]:
                        continue                  # 예: 고양 주술사는 임시 무기 마법부여를 할 수 없다
                    if rule["scope"] == "kill" and not kill:
                        continue                  # 처치한 전투에서만 판정하는 항목
                    if rule["source"] == "temp_enchant":
                        main = next((w for w in wpn.get((fid, pid)) or [] if w.get("s") == 15), None)
                        cons[rule["key"]] = bool(main.get("te")) if (wpn_known and main) else None
                        continue
                    if rule["names"] and not rule["groups"]:
                        cons[rule["key"]] = (any(i in have for i in named[rule["key"]])
                                             if have is not None and named_seen[rule["key"]] else None)
                        continue
                    if not rule["configured"] or have is None:
                        cons[rule["key"]] = None
                    elif rule["groups"]:
                        # 묶음별 개수로 판정 (예: 영약 1개 이상 또는 비약 2개 이상)
                        got = {g["name"]: sum(1 for i in g["spell_ids"] if i in have) for g in rule["groups"]}
                        oks = [got[g["name"]] >= g["need"] for g in rule["groups"]]
                        cons[rule["key"]] = all(oks) if rule["match"] == "all" else any(oks)
                        notes[rule["key"]] = " · ".join(f"{n} {c}" for n, c in got.items())
                        counts[rule["key"]] = got     # 묶음별 개수(준비도 탭의 평균 개수 표시용)
                    else:
                        cons[rule["key"]] = any(i in have for i in rule["spell_ids"])
                r["cons"] = cons
                r["cons_note"] = notes
                r["cons_cnt"] = counts
                uses = {}
                for rule in rules["casts"]:
                    if role not in rule["roles"]:
                        continue
                    if rule["classes"] and r["cls"] not in rule["classes"]:
                        continue                  # 이 직업이 쓸 수 없는 물약
                    if rule["specs_exclude"] and r["spec"] in rule["specs_exclude"]:
                        continue
                    src = rule["source"] if rule["source"] in use_cnt else "cast"
                    if not rule["configured"] or not (have_src["cast"] or have_src[src]):
                        uses[rule["key"]] = None
                        continue
                    # 시전 기록과 보조 기록(버프/자원) 중 큰 쪽
                    n = max(sum(use_cnt[s].get((fid, pid, i), 0) for i in rule["spell_ids"])
                            for s in {"cast", src} if have_src[s])
                    if src == "buff" and have is not None and any(i in have for i in rule["spell_ids"]):
                        n += 1                    # 풀 직전에 마셔서 전투 시작 때 이미 걸려 있던 경우
                    uses[rule["key"]] = n
                r["uses"] = uses
                # 생존 수단(생명석·치유 물약·개인 생존기)을 한 번도 쓰지 않고 죽었는가.
                # 본인에게 해당하는 항목이 설정돼 있고 사용 기록을 받은 경우에만 판정한다
                defs = [uses[x["key"]] for x in rules["casts"] if x["category"] == "defensive" and x["key"] in uses]
                known = [v for v in defs if v is not None]
                r["nodef"] = (not any(v > 0 for v in known)) if (d and judge and known) else None
                # 물약·룬 준수: 처치한 전투에서, 본인 직업에 해당하는 물약·룬 중 하나라도 1회 이상
                comp = [uses[x["key"]] for x in rules["casts"] if x["compliance"] and x["key"] in uses]
                if kill and comp:
                    if any((v or 0) > 0 for v in comp):
                        cons[POTION_KEY] = True
                    elif all(v is not None for v in comp):
                        cons[POTION_KEY] = False
                    else:
                        cons[POTION_KEY] = None
                hits, amount, detail = 0, 0, {}
                for rule in rules["avoidable"]:
                    if not rule["configured"] or rule["encounter_id"] not in (0, enc):
                        continue
                    h = sum(avoid.get((fid, pid, i), [0, 0])[0] for i in rule["spell_ids"])
                    am = sum(avoid.get((fid, pid, i), [0, 0])[1] for i in rule["spell_ids"])
                    if h:
                        detail[rule["label"]] = h
                    hits += h
                    amount += am
                any_avoid = any(x["configured"] for x in rules["avoidable"])
                r["avoid_hits"] = hits if any_avoid else None
                r["avoid_dmg"] = amount if any_avoid else None
                r["avoid_detail"] = detail
                r["kicks"] = kicks.get((fid, pid), 0)
                r["dispels"] = disp.get((fid, pid), 0)

                flags = []
                if judge:
                    required = {x["key"] for x in rules["consumables"] if x["required"]}
                    if any(v is False for k, v in cons.items() if k in required):
                        flags.append("도핑 누락")
                    if cons.get(POTION_KEY) is False:
                        flags.append("물약·룬 미사용")
                    lim = th["active_pct_min"].get(role)
                    if r["active"] is not None and lim and not r["died"] and r["active"] < lim:
                        flags.append("저활동")
                    if r["avoid_hits"] is not None and r["avoid_hits"] > th["avoid_hits_max"]:
                        flags.append("피할 수 있는 피해")
                    if d and d["t"] <= dur * th["early_death_pct"] / 100:
                        flags.append("이른 사망")
                    if r["nodef"]:
                        flags.append("생존 수단 미사용 사망")
                    for rule in rules["casts"]:
                        if rule["required"] and uses.get(rule["key"]) == 0:
                            flags.append(f"{rule['label']} 미사용")
                flags.extend(dict.fromkeys(mech_blame.get(pid, [])))     # 기믹 실수(원인이 특정된 경우만)
                r["mech_miss"] = len(mech_blame.get(pid, []))
                r["flags"] = flags
                pf_out.append(r)

            for rule in rules["must_interrupt"]:
                if not rule["configured"] or rule["encounter_id"] not in (0, enc):
                    continue
                done = sum(enemy_done.get((fid, i), 0) for i in rule["spell_ids"])
                cut = sum(kicked_spell.get((fid, i), 0) for i in rule["spell_ids"])
                if done or cut:
                    kicks_out.append({"report": code, "fight": fid, "enc": enc, "week": wkey,
                                      "label": rule["label"], "missed": done, "cut": cut})

            pct = f.get("fightPercentage")
            if pct is None:
                pct = f.get("bossPercentage")
            fights_out.append({
                "report": code, "fight": fid, "enc": enc, "boss": f.get("name"), "week": wkey,
                "start": t0 + f["startTime"], "dur": round(dur), "kill": kill,
                "left": 0 if kill else (round(float(pct), 1) if pct is not None else None),
                "size": f.get("size"), "raid_dps": round(sum(r["dps"] for r in rows)),
                "deaths": len(counted), "n": len(rows),
                "url": f"https://{site_host}/reports/{code}#fight={fid}",
                **({"spd": speed_of[fid]} if kill and fid in speed_of else {}),
            })

    rank_file = C.DATA_DIR / "rankings.json"
    extras = json.loads(rank_file.read_text(encoding="utf-8")) if rank_file.exists() else {}
    allstars = {}
    alt = extras.get("players_alt") or {}
    for name, zs in (extras.get("players") or {}).items():
        for z, zr in zs.items():
            # 딜 기준과 치유 기준을 모두 받은 사람(힐러와 다른 역할을 모두 뛴 사람)은 올스타 점수가 높은 쪽 기록을 쓴다
            other = (alt.get(name) or {}).get(z)
            top = lambda r: max([a.get("points") or 0 for a in (r or {}).get("allStars") or []] or [0])
            if other and top(other) > top(zr):
                zr = other
            stars = zr.get("allStars") or []
            if stars or zr.get("bestPerformanceAverage") is not None:
                # 특성이 여럿이면 점수가 가장 높은 특성의 기록을 쓴다(와우로그 캐릭터 화면에 먼저 나오는 값)
                s = max(stars, key=lambda a: a.get("points") or 0) if stars else {}
                allstars.setdefault(name, {})[z] = {
                    "spec": s.get("spec"), "metric": zr.get("metric"),
                    "points": s.get("points"), "rank": s.get("rank"), "region_rank": s.get("regionRank"),
                    "server_rank": s.get("serverRank"), "best_avg": zr.get("bestPerformanceAverage")}

    rules_out = {g: [{"key": r["key"], "label": r["label"], "configured": r["configured"],
                      "required": r["required"], "encounter_id": r["encounter_id"]} for r in rules[g]]
                 for g in rules}
    for r_out, r in zip(rules_out["mechanics"], rules["mechanics"]):      # 실수·잘한 점 탭에 보여 줄 기믹별 설명
        # 개인별 판정 점수의 항목별 패턴(웹페이지가 계산에 쓴다)
        r_out.update({k: r[k] for k in ("score_minus", "score_groups", "score_plus", "score_target",
                                         "score_exclude_classes", "score_exclude_specs", "roles") if k in r})
        r_out["type"] = r["type"]
        r_out["top"] = r["top"]
        tol = f"{r['quick'] + r['tolerance']:g}"
        if r["type"] == "dispel_out":
            r_out.update({"unit": "해제", "count": "주변 인원", "desc":
                          f"해제되는 순간 걸린 사람의 {r['radius'] or 8:g}m 안에 이 디버프가 없는 공대원이 {r['min_near']}명 이상 "
                          f"있었으면 '{r['mistake']}'으로 봅니다. 누구 탓인지는 가리지 않고 걸린 사람과 해제한 사람을 함께 표시합니다."})
        elif r["type"] == "move_after":
            since = "첫 피해를 입은" if r["trigger"] == "first_hit" else "디버프가 걸린"
            skip = [ROLE_KO[x] for x in ("tank", "healer", "dps") if x not in r["roles"]]
            who = f" {'·'.join(skip)}는 판정하지 않습니다." if skip else ""
            r_out.update({"mistake": r["mistake"], "praise": r["praise"], "quick": r["quick"], "slow": r["slow"],
                          "trigger": r["trigger"],
                          "desc_bad": f"{since} 뒤 {r['slow']:g}초가 지난 기록까지 처음 위치에서 {r['min_move']:g}m 이상 벗어난 적이 "
                                      f"없으면 '{r['mistake']}'으로 봅니다. {r['slow']:g}초 전에 풀렸거나(해제·사망) 위치 기록이 "
                                      "부족한 경우는 실수로 보지 않습니다."
                                      + (" 제자리였더라도 끝날 때의 폭발에 다른 사람이 아무도 맞지 않았으면(이미 떨어져 "
                                         "있었음) 실수로 보지 않습니다." if r["trigger"] != "first_hit" and r["damage_ids"] and r["burst_check"] else "")
                                      + (f" 또 제자리였더라도 같은 디버프에 걸린 다른 사람 모두와 {r['safe_apart']:g}m 이상 "
                                         "떨어져 있었으면(위치 기록으로 확인된 경우) 적절한 위치로 보고 실수로 세지 않습니다."
                                         if r["safe_apart"] else "")
                                      + who if r["slow"] else "",
                          "safe_apart": r["safe_apart"],
                          "desc_good": f"{since} 뒤 {r['min_move']:g}m 이상 움직인 것이 기록으로 확인되고, 달리기 속도"
                                       f"({r['run_speed']:g}m/초)로 역산한 출발 시각이 늦어도 {tol}초 이내인 경우입니다"
                                       f"(위치 기록 간격이 1초 안팎이라 {r['tolerance']:g}초의 여유를 둡니다). 위치 기록이 부족하면 "
                                       "집계하지 않습니다." + who if r["quick"] else ""})
        elif r["type"] == "swap_target":
            r_out.update({"mistake": r["mistake"], "window": r["window"], "desc_bad":
                          f"적에게 걸린 뒤 {r['window']:g}초 안에 그 적에게 직접 공격(틱이 아닌 피해)도, 그 적을 대상으로 한 "
                          f"시전(시전 시작 포함)도 없으면 '{r['mistake']}'으로 봅니다. 미리 걸어 둔 도트의 틱은 공격으로 치지 "
                          f"않습니다. 보호막이 {r['window']:g}초 전에 깨진 회차와 그 전에 사망한 사람은 판정하지 않습니다."
                          + (f" 다만 {'·'.join(BLAME_KO.get(x, x) for x in r['tick_specs'])}는 보호막이 걸린 뒤 "
                             f"{r['window']:g}초 안에 들어간 도트 틱도 공격으로 인정합니다." if r["tick_specs"] else "")})
        elif r["type"] in ("target_switch", "target_priority"):
            ex = "·".join(BLAME_KO.get(x, x) for x in r["specs_exclude"])
            who_t = "·".join(ROLE_KO[x] for x in r["roles"] if x in ROLE_KO) + (f"({ex} 제외)" if ex else "") + "만 봅니다. 틱(도트) 피해는 보지 않습니다."
            order = " → ".join(r["priority_names"])
            if r["type"] == "target_switch":
                r_out.update({"mistake": r["mistake"], "praise": r["praise"], "window": r["window"],
                              "desc_bad": f"묶음이 나온 시각(넴드의 소환 시전)부터 {r['window']:g}초가 지난 뒤에도, 새로 나온 적({order})을 치기 전에 "
                                          f"넴드를 친 경우입니다. 그 묶음 동안 넴드도 새 적도 치지 않은 사람은 세지 않습니다. " + who_t,
                              "desc_good": f"묶음이 나온 시각부터 {r['window']:g}초 안에 새로 나온 적을 처음 친 비율입니다(빠른 전환 ÷ 참여한 묶음). "
                                           "횟수가 아니라 비율로 순위를 매깁니다. " + who_t})
            else:
                r_out.update({"mistake": r["mistake"], "praise": r["praise"],
                              "desc_bad": f"먼저 쳐야 하는 순서는 {order} 입니다. 더 먼저 쳐야 할 적이 살아 있는데 뒤 순서의 적을 친 타격을 셉니다. "
                                          "범위 공격으로 앞 순서의 적도 함께(1초 안) 쳤으면 어긴 것으로 보지 않습니다. 적이 살아 있던 구간은 "
                                          "묶음이 나온 시각(뒤늦게 나오는 적은 처음 맞은 시각)부터 마지막으로 맞은 시각까지로 봅니다. " + who_t,
                              "desc_good": "이 적들을 친 타격 가운데 순서를 지킨 타격의 비율입니다(횟수가 아니라 비율로 순위를 매깁니다). " + who_t})
        elif r["type"] == "ally_target":
            skip = [ROLE_KO[x] for x in ("tank", "healer", "dps") if x not in r["roles"]]
            r_out.update({"mistake": r["mistake"], "praise": r["praise"], "window": r["window"], "unverified": r["unverified"],
                          "desc_bad": f"디버프가 걸린 아군을 걸린 뒤 {r['window']:g}초 안에 한 번도 치지 않은 경우입니다. 같은 순간에 "
                                      f"여러 명이 걸리면 그중 누구를 쳐도 됩니다. 디버프가 {r['window']:g}초 전에 끝난 회차, 본인이 걸린 회차, "
                                      "그 전에 사망한 사람, 아무도 치지 않은 회차는 판정하지 않습니다." + (f" {'·'.join(skip)}는 세지 않습니다." if skip else "")
                                      + (f" {'·'.join(BLAME_KO.get(x, x) for x in r['mistake_exclude_specs'])}는 바로 딜을 넣기 어려운 특성이라 "
                                         "실수로 세지 않습니다(준 피해는 잘한 점 순위에 그대로 나옵니다)." if r["mistake_exclude_specs"] else "")
                                      + (" ※ 아직 실제 기록으로 확인하지 않은 항목이라 판정 점수에는 넣지 않습니다." if r["unverified"] else ""),
                          "desc_good": "디버프가 걸려 있는 동안 그 아군에게 준 피해의 합계입니다(소환수의 피해는 주인에게 합칩니다)."})
        elif r["type"] == "debuff_splash":
            r_out.update({"mistake": r["mistake"], "praise": r["praise"],
                          "desc_bad": "디버프가 터질 때(" + ("풀리는 순간" if r["splash_at"] == "remove" else f"걸린 뒤 {r['window']:g}초 안") + ") 걸린 사람 말고 "
                                      "다른 사람도 그 피해를 맞은 경우를, 걸린 사람에게 한 건으로 올립니다.",
                          "desc_good": "디버프가 터질 때 다른 사람이 아무도 맞지 않은 횟수입니다."})
        elif r["type"] == "hits_per_cast":
            r_out.update({"mistake": r["mistake"], "praise": r["praise"], "unverified": r["unverified"], "min_hits": r["min_hits"],
                          "desc_bad": ("" if r["count_ticks"] else "틱(지속 피해)은 빼고 직접 피해만 셉니다. ")
                                      + f"한 사람의 피해 기록이 {r['chain_gap']:g}초 안에 이어지면 한 번 밟은 것(한 번의 시전)으로 묶고, "
                                      f"그 안에서 {r['min_hits']}회 이상 맞은 경우입니다(바로 빠져나오지 않음)."
                                      + (" ※ 아직 기믹과 맞는지 확인하지 않은 항목이라 판정 점수에는 넣지 않습니다." if r["unverified"] else ""),
                          "desc_good": "밟았지만 한 번만 맞고 바로 빠져나온 횟수입니다."
                                       + (" ※ 아직 확인하지 않은 항목이라 판정 점수에는 넣지 않습니다." if r["unverified"] else "")})
        elif r["type"] == "fixate_touch":
            r_out.update({"mistake": r["mistake"], "unverified": r["unverified"], "desc_bad":
                          "폭발 한 번을 한 건으로 세고, 그 폭발을 일으킨 개체가 쫓던 사람(그 개체에게서 주시를 받은 사람)에게 "
                          "올립니다. 폭발에 휘말린 다른 사람은 실수로 세지 않습니다. 어느 개체인지, 누구를 쫓았는지 기록으로 "
                          "가리지 못한 폭발(개체 번호가 없는 기록 포함)은 사람을 붙이지 않고 따로 셉니다."
                          + (" ※ 아직 실제 기록으로 검증하지 않은 항목이라 개인별 합계와 판정 점수에는 넣지 않습니다."
                             if r["unverified"] else "")})
        elif r["type"] == "hit_count":
            skip = [ROLE_KO[x] for x in ("tank", "healer", "dps") if x not in r["roles"]]
            merged = f" {r['merge']:g}초 안에 이어서 찍힌 피해 기록은 한 번으로 셉니다." if r["merge"] else ""
            r_out.update({"mistake": r["mistake"], "good": r["good"], **({"praise": r["praise"]} if r["good"] else {}),
                          "desc_bad": "실수 여부는 가리지 않고 맞은 횟수만 셉니다."
                          + merged + (f" {'·'.join(skip)}는 세지 않습니다." if skip else "")
                          + (f" 전투 시작 뒤 {r['skip_first']:g}초 안의 타격은 세지 않습니다." if r["skip_first"] else ""),
                          "desc_good": f"{'·'.join(ROLE_KO[x] for x in r['roles'])}로 뛴 전투에서 맞은 횟수가 많은 순서입니다(대신 맞아 준 횟수)."
                          + merged if r["good"] else ""})
        elif r["type"] in ("tick_over", "enemy_buff_hold"):
            who_b = r["blame_names"] + [BLAME_KO.get(x, x) for x in r["blame_classes"] + r["blame_specs"]]
            tgt_b = "넴드" if r["only_bosses"] else "적"
            if r["type"] == "tick_over":
                cond = f"공대원에게 걸린 뒤 풀리기 전에 틱 피해가 {r['min_ticks']}번 이상 들어가면 한 건으로 봅니다."
            elif r["tick_heal_ids"]:
                cond = f"{tgt_b}에게 걸린 뒤 지워지기 전에 치유 틱이 {r['min_ticks']}번 이상 들어가면 한 건으로 봅니다." \
                       + (" 쫄에게 걸린 것은 세지 않습니다." if r["only_bosses"] else "")
            else:
                cond = f"{tgt_b}에게 걸린 뒤 {r['hold']:g}초 이상 유지되면 한 건으로 봅니다."
            r_out.update({"mistake": r["mistake"], "unverified": r["unverified"],
                          "avg_unit": "틱" if (r["type"] == "tick_over" or r["tick_heal_ids"]) else "초",
                          "desc_bad":
                          cond + f" 귀책({', '.join(who_b)}) 가운데 그 전투에 참여했고 그 시각에 살아 있던 사람 모두에게 한 건씩 올립니다."
                          " 트라이당 평균은 건수를 그 사람이 참여한 트라이 수로 나눈 값입니다."
                          + ("" if r["personal_total"] else " 여러 명이 함께 책임지는 항목이라 인원별 '기믹 실수' 합계에는 넣지 않습니다.")
                          + (" ※ 아직 실제 기록으로 검증하지 않은 항목입니다." if r["unverified"] else "")})
        elif r["type"] == "cast_count":
            r_out.update({"praise": r["praise"], "unit": "시전", "desc_good":
                          "이 네임드 전투에서 이 기술을 쓴 횟수입니다(전멸한 트라이 포함)."})
        elif r["type"] == "add_damage":
            named = bool(r["target_names"] or r["target_match"])
            noun = r["label"] if named else "쫄 딜"
            ex_specs = "·".join(BLAME_KO.get(x, x) for x in r["bottom_exclude_specs"])
            who_cmp = "·".join(ROLE_KO[x] for x in r["bottom_roles"] if x in ROLE_KO) \
                      + ("(근접 딜러 제외)" if r["bottom_exclude_melee"] else f"({ex_specs} 제외)" if ex_specs else "")
            r_out.update({"bottom": r["bottom"], "bottom_roles": r["bottom_roles"], "mistake": r["mistake"],
                          "bottom_exclude_melee": r["bottom_exclude_melee"], "bottom_exclude_specs": r["bottom_exclude_specs"],
                          "noun": noun, "named": named, "desc_bad":
                          f"{who_cmp}끼리 비교한 {noun}의 아래쪽 순위입니다. "
                          "참여한 트라이 수가 다르면 불리하지 않도록 트라이당 평균으로 순위를 매깁니다."
                          + (" 대상이 나오지 않은 트라이는 세지 않습니다." if named else "")
                          + (" 근접 딜러는 전사·도적·고양 주술사·야성 드루이드·징벌 성기사로 봅니다." if r["bottom_exclude_melee"] else "")
                          if r["bottom"] else ""})
            r_out.update({"praise": r["praise"], "desc_good":
                          (f"지정한 적({', '.join(r['target_names'] + ['이름에 ' + repr(k) + ' 가 든 적' for k in r['target_match']])})에게 준 피해의 합계입니다. " if named else
                           "넴드가 아닌 적(쫄)에게 준 피해의 합계입니다. ")
                          + "소환수의 피해는 주인에게 합치고, 보호막에 흡수된 피해도 포함합니다. 전멸한 트라이도 합산합니다."
                          + (" 대상이 나오지 않은 트라이는 세지 않습니다." if named else "")
                          + (" 그 적 안에 갇혀 있던 사람(적의 위치와 그 사람의 위치가 일치)에게는 회차마다 갇히지 않은 같은 "
                             "역할 사람들의 평균 딜을 넣습니다(풀려난 뒤 본인이 넣은 딜이 더 크면 그 값)."
                             if r["credit_trapped"] else "")})
            r_out["credit_trapped"] = r["credit_trapped"]
        elif r["type"] == "heal_target":
            r_out.update({"praise": r["praise"], "desc_good":
                          f"지정한 대상({', '.join(r['target_names'])})에게 들어간 치유량의 합계입니다. 직접 건 치유와 지속 치유를 "
                          "모두 세고, 초과 치유는 뺍니다. 대상이 나오지 않은 트라이는 세지 않습니다."})
        elif r["type"] == "debuff_clear":
            r_out.update({"praise": r["praise"], "clear": r["clear"], "desc_good":
                          f"디버프가 걸린 뒤 {r['clear']:g}초 안에 사라진 횟수입니다(걸린 본인 기준). 사망으로 풀린 경우는 세지 않습니다."})
        elif r["type"] == "cooldown_use":
            n_sp = len(r["spell_ids"])
            r_out.update({"mistake": r["mistake"], "praise": r["praise"], "early": r["early"],
                          "after_target": r["after_target"], "after": r["after"],
                          "spells": [r["spell_labels"].get(i) or f"#{i}" for i in r["spell_ids"]],
                          "desc_bad": f"rules.yaml 에 적어 둔 쿨기 {n_sp}종 가운데 하나라도 전투 시작 {r['early']:g}초 안에 쓰면 "
                                      f"'{r['mistake']}'으로 봅니다. 전투가 시작되기 전에 쓴 것은 로그에 전투 기록으로 남지 않아 "
                                      "잡히지 않습니다."
                                      + (" 이 판정에서 빼는 기술: " + ", ".join(r["spell_labels"].get(i) or f"#{i}"
                                                                         for i in r["early_exclude_ids"]) + "."
                                         if r["early_exclude_ids"] else "") if r["early"] else "",
                          "desc_good": f"대상이 등장한 뒤 {r['after']:g}초 안에(등장 {r['before']:g}초 전부터) 쿨기를 쓴 횟수입니다. "
                                       "등장 시각은 그 적에게 실제 피해가 들어가기 시작한 시각으로 봅니다(한 전투에 여러 번 등장하면 "
                                       "매번 셉니다). 등장 전에 전멸한 트라이는 세지 않습니다."
                                       if r["after_target"] else ""})
        elif r["type"] == "cast_missing":
            r_out.update({"mistake": r["mistake"], "desc_bad":
                          f"이 네임드 전투에서 해당 직업({', '.join(r['classes']) or '전원'})이 이 기술을 한 번도 쓰지 않은 "
                          f"트라이입니다. {th['min_fight_seconds']}초 미만으로 끝난 트라이는 세지 않습니다."})
        elif r["type"] == "interrupt_count":
            r_out.update({"praise": r["praise"], "unit": "차단", "desc_good":
                          ("이 네임드 전투에서 지정한 적 주문을 끊은 횟수입니다" if r["spell_ids"] else
                           "이 네임드 전투에서 적의 시전을 끊은 횟수 전체입니다") + "(끊은 사람 기준, 전멸한 트라이 포함)."})
        elif r["type"] == "death_by":
            r_out.update({"mistake": r["mistake"], "desc_bad":
                          "이 기술이 마지막 타격이 되어 죽은 경우입니다. 전멸한 트라이는 집계 대상 사망(앞쪽 사망)만 봅니다."})
        elif r["type"] == "dispel_count":
            r_out.update({"praise": r["praise"], "unit": "해제", "desc_good":
                          "이 네임드 전투에서 아군에게 걸린 것을 풀어 준 해제 횟수 전체입니다(적의 버프를 지운 것은 제외)."
                          + (" 실수 탭에서 '본진에서 풀림'으로 잡힌 해제는 뺍니다." if r["exclude_key"] else "")})
        elif r["type"] != "scout":
            r_out.update({"unit": "폭발", "count": "휘말린 인원", "desc":
                          "디버프가 없는 사람이 폭발 피해를 입으면 실수로 봅니다. 누구 때문인지는 폭발 순간의 위치로 가립니다"
                          "(대상 외 피해자가 폭발 반경 안에 있던 대상자). 사망으로 일찍 터진 경우는 '걸린 채 사망'으로 구분합니다."})
    if any(r["compliance"] and r["configured"] for r in rules["casts"]):
        # 물약·룬 준수 여부는 도핑 항목처럼 ✓/✗ 로 보여 주고 준수율에 넣는다
        rules_out["consumables"].append({"key": POTION_KEY, "label": "물약·룬 (처치)",
                                         "configured": True, "required": True})
    # 고정 인원 명단: 명단에 있는 사람과 '명단 외'(용병·대타)를 구분한다. 명단이 없으면 전원 고정 인원으로 둔다
    from . import roster as R
    ros = {"names": []} if demo else R.current(cfg)
    rset = {R.norm(n) for n in ros["names"]}
    bset = {R.norm(n) for n in ros.get("bench") or []} - rset
    seen = {R.norm(n) for n in players}
    for p in players.values():
        p["roster"] = R.norm(p["name"]) in rset if rset else True      # 본명단
        p["bench"] = R.norm(p["name"]) in bset                         # 예비
    roster_meta = {"active": bool(rset), "count": len(ros["names"]), "bench": len(ros.get("bench") or []),
                   "size": ros.get("size"), "source": ros.get("source"),
                   "read_at": ros.get("read_at"), "url": ros.get("url"),
                   "missing": [n for n in ros["names"] if R.norm(n) not in seen]}
    used_weeks = {f["week"] for f in fights_out}
    settle_roles(players, pf_out, overrides)
    # 역할 제한이 있는 기믹(예: 화살의 비는 탱커 제외, 오색 아이기스는 딜러만)은 화면에 표시되는 역할로도 한 번 더 거른다.
    # 로그가 그 전투에서 곰 탱커를 '야성 딜러'로 분류하는 경우가 있어, 전투별 분류만으로는 탱커가 섞여 들어온다.
    rule_by_key = {r["key"]: r for r in rules["mechanics"]}
    dropped: dict[tuple, set] = {}
    kept = []
    for p in plays_out:
        rule, who = rule_by_key.get(p["key"]), players.get(p.get("name"))
        if rule and who and rule["type"] in ("move_after", "swap_target", "hit_count") and who["role"] not in rule["roles"]:
            if p["verdict"] in ("still", "late"):
                dropped.setdefault((p["report"], p["fight"], p["name"]), set()).add(f"{rule['label']} {rule['mistake']}")
            continue
        kept.append(p)
    plays_out[:] = kept
    for r in pf_out:
        gone = dropped.get((r["report"], r["fight"], r["name"]))
        if gone:
            r["mech_miss"] = max(r["mech_miss"] - sum(1 for w in r["flags"] if w in gone), 0)
            r["flags"] = [w for w in r["flags"] if w not in gone]
    # 공격대별 전체 네임드 목록(진척도의 분모). 로그에 아직 나오지 않은 네임드도 포함한다
    zone_bosses = {str(zid): [{"id": e, "name": ko_names.get(e) or (encounters.get(e) or {}).get("name_en")
                               or ENCOUNTER_EN.get(e) or f"네임드 {e}"} for e in sorted(ids)]
                   for zid, (_, ids) in ZONE_ENCOUNTERS.items() if ids}
    for zid, keys in ZONE_NAME_MATCH.items():               # 이름으로 가린 네임드: 로그에 나온 것을 따른다
        seen = [e for e in encounters.values() if e["zone_id"] == zid]
        if seen:
            zone_bosses[str(zid)] = [{"id": e["id"], "name": e["name"]} for e in seen]
        else:
            for b in zone_bosses.get(str(zid), []):
                b["name"] = NAME_KO.get(keys[0], b["name"])
    if left_out:
        print("  집계에서 뺀 전투(공격대가 아님): " + ", ".join(f"{k} 리포트 {v}전투" for k, v in sorted(left_out.items())))
    dataset = {
        "meta": {
            "roster": roster_meta,
            "guild": cfg["guild"]["name"], "faction": cfg["guild"]["faction"],
            "region": str(cfg["guild"]["region"]).upper(), "server": cfg["guild"]["server_slug"],
            "generated_at": datetime.now(timezone(timedelta(hours=cfg["week"]["utc_offset_hours"]))).strftime("%Y-%m-%d %H:%M"),
            "guild_url": f"https://{site_host}/guild/id/{cfg['guild']['id']}",
            "raid_zones": [{"id": zid, "name": zname} for zid, (zname, _) in ZONE_ENCOUNTERS.items()],   # 기록이 없어도 탭을 만든다
            "demo": demo, "parses": rankings_seen, "thresholds": th, "scoring": C.load_scoring(),
        },
        "weeks": [{"key": k, "label": v} for k, v in sorted(weeks.items()) if k in used_weeks or not fights_out],
        "encounters": sorted(encounters.values(), key=lambda e: e["first_seen"]),
        "players": sorted(players.values(), key=lambda p: (0 if p["roster"] else 1 if p["bench"] else 2, ["tank", "healer", "dps"].index(p["role"]), p["name"])),
        "reports": reports_out, "fights": fights_out, "pf": pf_out, "deaths": deaths_out, "kicks": kicks_out,
        "rules": rules_out,
        "rankings": {"guild": extras.get("guild") or {}, "guild_speed": extras.get("guild_speed") or {},
                     "speed_top": extras.get("speed_top") or {}, "speed_best": extras.get("speed_best") or {}, "players": allstars,
                     "fetched_at": extras.get("fetched_at")},
        "mech": mech_out,
        "plays": plays_out,
        "zone_bosses": zone_bosses,
    }
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    (C.DATA_DIR / "dataset.json").write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
    # 규칙 후보(운영진용 별도 화면). 본 화면 데이터와 따로 둔다
    from . import candidates
    dataset["candidates"] = candidates.build(raws, rules, ko_names, dup, dataset["meta"]["generated_at"])
    return dataset


# ---- 표(구글 시트·CSV 공용) -------------------------------------------------
def tables(ds: dict) -> dict[str, list[list]]:
    """시트 탭 이름 → 행 목록(첫 행은 머리글)."""
    wl = {w["key"]: w["label"] for w in ds["weeks"]}
    boss = {e["id"]: e["name"] for e in ds["encounters"]}
    yn = lambda v: "" if v is None else ("O" if v else "X")
    cons = [r for r in ds["rules"]["consumables"]]
    casts = [r for r in ds["rules"]["casts"]]

    t_f = [["주차", "리포트", "전투", "네임드", "결과", "남은 체력%", "전투시간(초)", "공대 DPS", "사망 수", "로그"]]
    for f in ds["fights"]:
        t_f.append([wl[f["week"]], f["report"], f["fight"], f["boss"], "처치" if f["kill"] else "전멸",
                    f["left"], f["dur"], f["raid_dps"], f["deaths"], f["url"]])

    t_p = [["주차", "리포트", "전투", "네임드", "결과", "캐릭터", "직업", "역할", "DPS", "HPS", "공대 내 지수",
            "파스%", "활동시간%", "사망", "사망 시점(초)", "사망 원인", "피할 수 있는 피해(회)", "차단", "해제"]
           + [f"도핑:{r['label']}" for r in cons] + [f"사용:{r['label']}" for r in casts] + ["표시 항목"]]
    for r in ds["pf"]:
        t_p.append([wl[r["week"]], r["report"], r["fight"], boss.get(r["enc"]), "처치" if r["kill"] else "전멸",
                    r["name"], r["cls"], ROLE_KO[r["role"]], r["dps"], r["hps"], r["idx"], r["parse"], r["active"],
                    yn(r["died"]) if r["died"] else "", r["death_t"], r["death_by"], r["avoid_hits"],
                    r["kicks"], r["dispels"]]
                   + [yn(r["cons"].get(c["key"])) for c in cons]
                   + [r["uses"].get(c["key"]) for c in casts] + [", ".join(r["flags"])])

    t_d = [["주차", "리포트", "전투", "네임드", "캐릭터", "사망 순서", "사망 시점(초)", "사망 원인", "개인 사망 집계"]]
    for d in ds["deaths"]:
        t_d.append([wl[d["week"]], d["report"], d["fight"], boss.get(d["enc"]), d["name"], d["order"], d["t"],
                    d["ability"], yn(d["counted"])])

    # 주차 × 인원 요약: 처치 전투 기준
    agg: dict[tuple, dict] = {}
    for r in ds["pf"]:
        a = agg.setdefault((r["week"], r["name"]), {"role": r["role"], "idx": [], "parse": [], "active": [],
                                                    "deaths": 0, "fights": 0, "flags": 0})
        a["fights"] += 1
        a["deaths"] += 1 if r["died"] else 0
        a["flags"] += len(r["flags"])
        if r["kill"]:
            for k in ("idx", "parse", "active"):
                if r[k] is not None:
                    a[k].append(r[k])
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    t_w = [["주차", "캐릭터", "역할", "참여 전투", "공대 내 지수(처치 평균)", "파스%(처치 평균)",
            "활동시간%(처치 평균)", "사망", "표시 항목 수"]]
    for (wk, name), a in sorted(agg.items()):
        t_w.append([wl[wk], name, ROLE_KO[a["role"]], a["fights"], avg(a["idx"]), avg(a["parse"]),
                    avg(a["active"]), a["deaths"], a["flags"]])
    return {"data_주차요약": t_w, "data_전투": t_f, "data_인원별전투": t_p, "data_사망": t_d}


CSV_NAMES = {"data_주차요약": "weekly", "data_전투": "fights", "data_인원별전투": "player_fights", "data_사망": "deaths"}


def write_csv(ds: dict, out=None, excel: bool = True) -> None:
    """집계 표를 CSV로. 웹에 같이 올려 구글 시트 IMPORTDATA 로 읽을 수 있게 영문 파일명을 쓴다.

    excel=True 면 엑셀에서 한글이 깨지지 않게 BOM 을 붙인다(웹 게시용은 BOM 없이).
    """
    out = out or C.OUT_DIR / "csv"
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in tables(ds).items():
        with open(out / f"{CSV_NAMES[name]}.csv", "w", newline="", encoding="utf-8-sig" if excel else "utf-8") as fh:
            csv.writer(fh).writerows(rows)
