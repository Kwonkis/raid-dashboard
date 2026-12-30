"""설정(config.yaml), 규칙(rules.yaml), 비밀값(.env) 읽기."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
OUT_DIR = ROOT / "out"

DEFAULTS = {
    "guild": {"id": 0, "name": "", "faction": "", "region": "kr", "server_slug": "pvp"},
    "wcl": {"host": "forever.warcraftlogs.com", "site_host": "ko.forever.warcraftlogs.com"},
    "collect": {"since": "2026-12-01", "zones": [], "fights_per_request": 5},
    "week": {"start_weekday": "thu", "start_hour": 8, "utc_offset_hours": 9},
    "thresholds": {
        "active_pct_min": {"dps": 85, "healer": 60, "tank": 70},
        "early_death_pct": 50,
        "wipe_death_cutoff": 3,
        "avoid_hits_max": 2,
        "min_fight_seconds": 60,
    },
    "roster_overrides": {},
    "roster": {"forg_url": "", "members": [], "bench": [], "size": None},       # 고정 인원 명단 (forg.gg 공유 주소 + 직접 적은 예비 명단)
    "encounter_names": {},                           # 네임드 한글 이름을 고치거나 추가할 때: {네임드 ID: 이름}
    "outputs": {"site_dir": "site", "site_url": ""},
    "sheets": {"enabled": False, "spreadsheet_id": "", "notes_tab": "운영진메모"},
    "publish": {"enabled": False, "repo_dir": "", "branch": "main", "subdir": ""},
    "discord": {"enabled": True, "quiet_minutes": 45},
}



def use_demo() -> None:
    """데모(가짜 데이터) 모드: 실제 데이터와 섞이지 않게 폴더를 따로 쓴다."""
    global DATA_DIR, RAW_DIR, OUT_DIR
    DATA_DIR = ROOT / "data_demo"
    RAW_DIR = DATA_DIR / "raw"
    OUT_DIR = ROOT / "out_demo"


RULE_GROUPS = ("consumables", "casts", "avoidable", "must_interrupt", "mechanics")


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def load_env(path: Path | None = None) -> None:
    """.env 파일의 KEY=VALUE 줄을 환경변수로 올린다(이미 있는 값은 건드리지 않음)."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.yaml"
    if not path.exists():
        raise SystemExit(
            "config.yaml 이 없습니다. config.example.yaml 을 config.yaml 로 복사한 뒤 값을 확인하세요."
        )
    user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return _merge(DEFAULTS, user)


# 개인별 판정 점수(공대 현황)의 배점과 감점 단가. rules.yaml 의 scoring 에 적은 값이 이 기본값을 덮어쓴다
SCORING_DEFAULT = {
    "tactics": 50, "log": 20, "ready": 30,      # 배점: 택틱 준수, 로그 점수, 준비도
    "item_top": 3.0, "item_step": 0.15,         # 택틱 항목 하나에서 1위가 받는 점수와, 한 순위마다 줄어드는 점수(잘한 점은 +, 실수는 −)
    "rank_step": 2.0,                           # 택틱 순위 한 칸마다 낮아지는 점수(1위 tactics 점, 2위 tactics − rank_step 점 …)
    "mistake_dispeller": 0.3,                   # '본진에서 풀림'에서 해제한 사람으로 잡힌 1건을 몇 건으로 셀지(해제를 많이 할수록 불리해서 낮게)
    "shared": 0.1, "shared_cap": 1.5,           # 공동 귀책: 그 디버프·버프를 가장 적게 지운 귀책자만, 1건당 / 항목당 상한
    "min_tries_pct": 50,                        # 그 주 트라이의 이 비율(%) 이상 뛴 사람만 순위에 올린다
    # 항목별 점수 패턴(2026-12-29)
    "plus_average": 1,                          # 1 = 가점을 '대상 항목 평균 × plus_scale'로, 0 = 대상 항목 점수를 그대로 더함
    "plus_scale": 10.0, "plus_min_items": 3,    # 평균에 곱하는 값 / 대상 항목이 이보다 적으면 공대 평균을 준다
    "tank_adds": 1,                             # 1 = 쫄 딜 가점을 탱커끼리 따로 순위, 0 = 탱커는 쫄 딜 가점 대상이 아님
    "bonus": 0.5, "bonus_cap": 2.0,             # 일부 직업만 할 수 있는 일(차단 등): 한 항목에 주는 점수 / 한 주 상한
    "once": 0.3333, "twice": 0.6667,            # 실수 감점에 곱하는 값: 1회뿐일 때 / 2회일 때(3회 이상은 그대로)
    "flat": 1.0, "flat_cap": 3.0,               # 정액 감점: 건당 / 항목당 상한
    "rate_min": 2,                              # 성공률로 순위를 매길 때 필요한 최소 기회 수
    # 합계 점수가 이 값 이하이면 줄 색을 바꾸고 딱지를 붙인다(0 으로 두면 표시하지 않음)
    "warn_below": 50, "warn_label": "보완 필요",
    "alert_below": 20, "alert_label": "기준 미달",
}


def load_scoring(path: Path | None = None) -> dict:
    path = path or ROOT / "rules.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    out = dict(SCORING_DEFAULT)
    for k, v in ((raw or {}).get("scoring") or {}).items():
        if k in ("warn_label", "alert_label"):
            if str(v or "").strip():
                out[k] = str(v).strip()[:12]
        elif k in out and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = float(v)
    # 공격대별로 다르게 줄 값(scoring.zones: {존 ID: {tactics: 40, log: 30, ...}}) — 적은 것만 바꾸고 나머지는 위 값을 따른다
    zones = {}
    for zid, vals in (((raw or {}).get("scoring") or {}).get("zones") or {}).items():
        try:
            zid = int(zid)
        except (TypeError, ValueError):
            continue
        ok = {k: float(v) for k, v in (vals or {}).items()
              if k in SCORING_DEFAULT and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0}
        if ok:
            zones[str(zid)] = ok
    out["zones"] = zones
    return out


def load_rules(path: Path | None = None) -> dict:
    path = path or ROOT / "rules.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return normalize_rules(raw)


def normalize_rules(raw: dict | None) -> dict:
    rules = {}
    for group in RULE_GROUPS:
        items = []
        for r in (raw or {}).get(group) or []:
            ids = [int(x) for x in (r.get("spell_ids") or [])]
            # 묶음별 기준 (예: 영약 1개 또는 비약 2개 이상)
            groups = []
            for gname, g in (r.get("groups") or {}).items():
                gids = [int(x) for x in ((g or {}).get("spell_ids") or [])]
                groups.append({"name": str(gname), "spell_ids": gids, "need": int((g or {}).get("need") or 1)})
                ids.extend(i for i in gids if i not in ids)
            # 기믹 규칙(mechanics): 디버프 ID 와 그 디버프가 터질 때의 피해 ID
            debuff_ids = [int(x) for x in (r.get("debuff_ids") or [])]
            damage_ids = [int(x) for x in (r.get("damage_ids") or [])]
            ids.extend(i for i in debuff_ids + damage_ids if i not in ids)
            # 적에게 걸리는 버프(보호막 등): '걸리면 바로 쳐야 하는' 기믹의 시작 신호
            enemy_buff_ids = [int(x) for x in (r.get("enemy_buff_ids") or [])]
            shield_buff_ids = [int(x) for x in (r.get("shield_buff_ids") or [])]
            mtype = str(r.get("type") or "")
            # 이름으로 판정하는 규칙(음식처럼 같은 이름의 버프가 여러 ID로 찍히는 경우)과
            # 장비 기록의 임시 마법부여로 판정하는 규칙(무기 강화)은 주문 ID 없이도 '설정됨'이다
            names = [str(n).strip() for n in (r.get("names") or []) if str(n).strip()]
            source = str(r.get("source") or "cast").lower()
            items.append({
                "debuff_ids": debuff_ids, "damage_ids": damage_ids,
                "type": mtype, "mistake": str(r.get("mistake") or "실수"),
                "window": float(r.get("window_seconds") or 2), "radius": float(r.get("radius") or 0),
                "min_near": int(r.get("min_near") or 3),
                # 이동 판정(type: move_after): slow 초가 지나도 제자리면 실수, quick 초 안에 움직였으면 잘한 점
                "enemy_buff_ids": enemy_buff_ids, "shield_buff_ids": shield_buff_ids,
                "quick": float(r.get("quick_seconds") or 0), "slow": float(r.get("slow_seconds") or 0),
                "trigger": "first_hit" if str(r.get("trigger") or "").lower() == "first_hit" else "debuff",
                "praise": str(r.get("praise") or "빠른 이동"),
                "good": bool(r.get("good", False)),      # hit_count: 맞은 횟수를 실수가 아니라 잘한 점으로 본다(대신 맞아 주는 탱커)
                "min_move": float(r.get("min_move") or 3),              # 이 거리(m) 이상 벗어나야 '이동'
                "run_speed": float(r.get("run_speed") or 7.5),          # 달리기 속도(m/초) — 출발 시각 역산용
                "tolerance": float(r.get("tolerance_seconds", 0.3)),    # 기록 간격(약 1초) 때문에 두는 여유
                "exclude_key": str(r.get("exclude_mistakes_of") or ""),
                # 이동 판정 보조 설정
                "burst_check": bool(r.get("burst_check", True)),        # damage_ids 를 '끝날 때의 폭발'로 볼지
                "exit_on_remove": bool(r.get("exit_on_remove", False)),  # 디버프가 풀린 것을 '구역을 벗어남'으로 볼지
                "min_exposure": float(r.get("min_exposure_seconds", 0.5)),  # 이보다 짧게 스친 경우는 집계하지 않음
                "clear": float(r.get("clear_seconds") or 0),             # type: debuff_clear — 이 시간 안에 디버프를 없앰
                # 잘한 점 탭: 몇 위까지 보여 줄지 / 쫄 딜(type: add_damage)에서 넴드로 볼 대상
                "top": int(r.get("top") or 3),
                # 실수 탭의 '낮은 순위'(type: add_damage): 아래에서 몇 위까지, 어떤 역할끼리 비교할지
                # 귀책 판정(type: tick_over, enemy_buff_hold): 몇 틱/몇 초를 넘기면 실수인지, 누구 책임인지
                "min_ticks": int(r.get("min_ticks") or 0), "hold": float(r.get("hold_seconds") or 0),
                "tick_heal_ids": [int(x) for x in (r.get("tick_heal_ids") or [])],
                "blame_names": [str(n).strip() for n in (r.get("blame_names") or []) if str(n).strip()],
                "blame_classes": [str(c) for c in (r.get("blame_classes") or [])],
                "blame_specs": [str(c) for c in (r.get("blame_specs") or [])],
                "unverified": bool(r.get("unverified", False)),         # 실제 기록으로 검증하기 전(인원별 합계에 넣지 않음)
                # 여러 명이 함께 책임지는 항목은 기본으로 인원별 '기믹 실수' 합계에 넣지 않는다(true 로 두면 넣는다)
                "personal_total": bool(r.get("personal_total", False)),
                # hit_count: 한 번의 시전이 피해 기록 여러 개로 찍히는 기술은 이 시간(초) 안에 이어진 기록을 한 번으로 센다
                "merge": float(r.get("merge_seconds") or 0),
                "only_bosses": bool(r.get("only_bosses", False)),      # enemy_buff_hold: 넴드에게 걸린 것만 본다(쫄 제외)
                # add_damage·heal_target: 로그의 영어 이름으로 대상을 지정한다(예: ["Wild Spirit"])
                "target_names": [str(n).strip() for n in (r.get("target_names") or []) if str(n).strip()],
                # 이름의 일부만 적어 고르기(정확한 영문 이름을 모를 때): 적 이름에 이 낱말이 들어 있으면 대상
                "target_match": [str(n).strip().casefold() for n in (r.get("target_match") or []) if str(n).strip()],
                "skip_first": float(r.get("skip_first_seconds") or 0),     # hit_count: 전투 시작 뒤 이 시간 안의 타격은 세지 않는다
                # swap_target: 이 특성(로그의 영어 이름)은 보호막이 걸린 뒤 들어간 도트 틱도 공격으로 인정한다
                "tick_specs": [str(c) for c in (r.get("tick_specs") or [])],
                # move_after: 제자리였더라도 같은 디버프에 걸린 다른 사람과 이만큼(m) 이상 떨어져 있었으면 실수로 보지 않는다
                "safe_apart": float(r.get("safe_apart_m") or 0),
                # add_damage + target_names: 그 적 안에 갇혀 딜을 할 수 없던 사람(적의 위치 = 그 사람의 위치)에게
                # 그 회차에 갇히지 않은 같은 역할의 평균 딜을 넣어 준다
                "credit_trapped": bool(r.get("credit_trapped", False)),
                "bottom_exclude_melee": bool(r.get("bottom_exclude_melee", False)),   # 낮은 순위 비교에서 근접 딜러 제외
                # 낮은 순위 비교에서 뺄 특성(그 전투의 특성, 로그의 영어 이름. 예: [Feral, Subtlety]) — 잘한 점 순위에는 영향 없음
                "bottom_exclude_specs": [str(c) for c in (r.get("bottom_exclude_specs") or [])],
                # ally_target: 실수 판정에서만 뺄 특성(그 전투의 특성, 로그의 영어 이름) — 준 피해(잘한 점 순위)에는 그대로 센다
                "mistake_exclude_specs": [str(c) for c in (r.get("mistake_exclude_specs") or [])],
                # cooldown_use: '시작하자마자 사용'(실수) 판정에서만 뺄 기술 ID — 등장 때 사용(잘한 점)에는 그대로 센다
                "early_exclude_ids": [int(x) for x in (r.get("early_exclude_ids") or [])],
                "bottom": int(r.get("bottom") or 0),
                "bottom_roles": [str(x).lower() for x in (r.get("bottom_roles") or ["dps"])],
                "boss_names": [str(n).strip() for n in (r.get("boss_names") or []) if str(n).strip()],
                # 대상 전환·딜 순서(type: target_switch / target_priority): 먼저 쳐야 하는 순서대로 적은 적 이름(로그의 영어 이름),
                # 새 묶음이 나오는 시각을 알려 주는 적의 시전 ID
                "priority_names": [str(n).strip() for n in (r.get("priority_names") or []) if str(n).strip()],
                "wave_cast_ids": [int(x) for x in (r.get("wave_cast_ids") or [])],
                # 시전당 맞은 횟수(type: hits_per_cast): chain_gap 초 안에 이어진 타격은 한 번의 시전, min_hits 회 이상이면 실수
                "chain_gap": float(r.get("chain_gap_seconds") or 15), "min_hits": int(r.get("min_hits") or 2),
                "count_ticks": bool(r.get("count_ticks", False)),       # 지속 피해(틱)로만 찍히는 기술이면 틱도 센다
                # 디버프가 터질 때 다른 사람을 맞게 함(type: debuff_splash): 터지는 시점 = 풀릴 때(remove) / 걸린 직후(apply)
                "splash_at": "apply" if str(r.get("splash_at") or "").lower() == "apply" else "remove",
                "melee_only": bool(r.get("melee_only", False)),          # move_after: 근접 딜러만 판정
                "boss_ids": [int(x) for x in (r.get("boss_ids") or [])],
                "boss_count": int(r.get("boss_count") or 1),
                # 쿨기 사용 시점(type: cooldown_use): 전투 시작 early 초 안에 쓰면 실수,
                # after_target(적 이름 일부)이 등장한 뒤 after 초 안에(등장 before 초 전부터) 쓰면 잘한 점
                "early": float(r.get("early_seconds") or 0),
                "after_target": str(r.get("after_target") or "").strip(),
                "after": float(r.get("after_seconds") or 10), "before": float(r.get("before_seconds", 2)),
                "spell_labels": {int(k): str(v) for k, v in (r.get("spell_labels") or {}).items()},
                # 개인별 판정 점수의 항목별 패턴(비워 두면 유형에 따른 기본값 — rules.yaml 의 scoring 설명 참고)
                #  score_minus: count(횟수 비례) / median(중앙값 초과분만) / group_median(직군 중앙값 초과분만) / flat(정액) / rank(순위 그대로) / none
                #  score_groups: group_median 의 직군 구분 — melee(근접 딜러와 그 외) / ranged(원거리 딜러·힐러와 그 외) / healer(힐러와 그 외)
                #  score_plus: target(대상자끼리 순위) / bonus(순위 없이 보너스) / rate(성공률 순위) / rank(순위 그대로) / none
                #  score_target: target 의 대상 역할, score_exclude_classes·score_exclude_specs: 가점 대상에서 뺄 직업·특성(로그의 영어 이름)
                "score_minus": str(r.get("score_minus") or "").lower(), "score_groups": str(r.get("score_groups") or "").lower(),
                "score_plus": str(r.get("score_plus") or "").lower(),
                "score_target": [str(x).lower() for x in (r.get("score_target") or [])],
                "score_exclude_classes": [str(c) for c in (r.get("score_exclude_classes") or [])],
                "score_exclude_specs": [str(c) for c in (r.get("score_exclude_specs") or [])],
                "key": str(r.get("key")),
                "label": str(r.get("label") or r.get("key")),
                "spell_ids": ids,
                "roles": r.get("roles") or ["tank", "healer", "dps"],
                "encounter_id": int(r.get("encounter_id") or 0),
                "category": r.get("category") or "",
                "required": bool(r.get("required", group == "consumables")),
                # disabled: true 인 규칙은 화면(실수·잘한 점 탭)과 점수에서 뺀다. 주문 ID 는 그대로 두므로 다시 수집하지 않는다
                "off": bool(r.get("disabled")),
                "configured": not r.get("disabled") and (
                              bool(ids) or bool(names) or source == "temp_enchant" or bool(enemy_buff_ids)
                              or mtype in ("dispel_count", "add_damage", "interrupt_count")
                              or (mtype == "heal_target" and bool(r.get("target_names")))
                              or (mtype in ("target_switch", "target_priority") and bool(r.get("priority_names")))),
                "names": names,
                "groups": groups,
                "match": "all" if str(r.get("match") or "any").lower() == "all" else "any",
                # 사용 여부를 어디서 읽는가: cast(시전 기록) / buff(버프가 걸린 기록) / resource(자원 획득 기록)
                "source": source,
                "classes": [str(c) for c in (r.get("classes") or [])],
                "specs_exclude": [str(c) for c in (r.get("specs_exclude") or [])],
                "compliance": bool(r.get("compliance", False)),
                # 판정 범위: all = 모든 트라이, kill = 처치한 전투만
                "scope": "kill" if str(r.get("scope") or "all").lower() == "kill" else "all",
            })
        rules[group] = items
    return rules


def rule_ids(rules: dict, group: str, source: str | None = None) -> list[int]:
    return sorted({i for r in rules.get(group, []) for i in r["spell_ids"]
                   if source is None or r.get("source", "cast") == source})


def position_encounters(rules: dict) -> list[int]:
    """공대원 전체의 위치 기록(시전 기록의 위치)이 필요한 네임드 ID. '빠져서 해제' 판정에 쓴다."""
    return sorted({r["encounter_id"] for r in rules.get("mechanics", [])
                   if r["type"] == "dispel_out" and r["configured"] and r["encounter_id"]})


def scout_encounters(rules: dict) -> list[int]:
    """자료 수집(type: scout)으로 지정된 네임드 ID."""
    return sorted({r["encounter_id"] for r in rules.get("mechanics", []) if r["type"] == "scout" and r["encounter_id"]})


def track_plan(rules: dict) -> dict:
    """위치·공격 기록을 따로 받아야 하는 기믹: {"move": 이동 판정 네임드, "swap": 대상 전환 판정 네임드}"""
    mech = [r for r in rules.get("mechanics", []) if r["configured"] and r["encounter_id"]]
    return {"move": sorted({r["encounter_id"] for r in mech if r["type"] == "move_after"}),
            "swap": sorted({r["encounter_id"] for r in mech if r["type"] == "swap_target"}),
            # 대상별 피해: 쫄 딜 순위, 그리고 '어떤 적이 등장한 시각'(그 적이 처음 맞은 시각)을 쓰는 쿨기 판정
            "adds": sorted({r["encounter_id"] for r in mech if r["type"] == "add_damage"
                            or (r["type"] == "cooldown_use" and r["after_target"])}),
            # 아군 NPC 가 받은 치유: 지정한 대상을 누가 얼마나 치유했는지(type: heal_target)
            "heals": sorted({r["encounter_id"] for r in mech if r["type"] == "heal_target"}),
            # 적 이름·분류만 필요한 네임드: '넴드에게 걸린 버프만 본다'(only_bosses)
            "names": sorted({r["encounter_id"] for r in mech if r["type"] == "enemy_buff_hold" and r["only_bosses"]}),
            # 적 안에 갇힌 사람을 가려야 하는 네임드(credit_trapped): 그 적이 맞은 기록과 공대원 위치를 따로 받는다
            "traps": sorted({r["encounter_id"] for r in mech if r["type"] == "add_damage" and r["credit_trapped"]
                             and r["target_names"]})}


def track_sig(rules: dict) -> str:
    """위치·공격 기록(mech_track, mech_acts)의 지문. 대상 기믹이 없으면 빈 문자열."""
    plan = track_plan(rules)
    if not any(plan.values()):
        return ""
    ids = lambda xs: ",".join(str(i) for i in sorted(xs))
    mech = [r for r in rules.get("mechanics", []) if r["configured"] and r["type"] in ("move_after", "swap_target")]
    # v2: 대상별 피해(쫄 딜), v4: 적이 맞기 시작한 시각들, v5: NPC 치유, v6: 갇힌 사람 가리기(traps)
    return "v6|m:%s|s:%s|a:%s|h:%s|n:%s|t:%s|d:%s|e:%s|w:%s" % (
        ids(plan["move"]), ids(plan["swap"]), ids(plan["adds"]), ids(plan["heals"]), ids(plan["names"]),
        ";".join(f"{r['encounter_id']}:{','.join(sorted(r['target_names']))}" for r in rules.get("mechanics", [])
                 if r["configured"] and r["type"] == "add_damage" and r["credit_trapped"] and r["target_names"]),
        ids({i for r in mech for i in r["debuff_ids"]}),
        ids({i for r in mech for i in r["enemy_buff_ids"]}),
        ",".join(sorted({f"{r['window']:g}" for r in mech if r["type"] == "swap_target"})))


def group_sigs(rules: dict) -> dict:
    """수집 항목별 지문. 규칙이 바뀌면 지문이 달라진 항목만 다시 받는다(전체를 다시 받지 않는다)."""
    ids = lambda xs: ",".join(str(i) for i in sorted(xs))
    mech = rules.get("mechanics", [])
    return {"combatant": "v3",                       # v2: 무기 임시 마법부여 보관, v3: 버프 이름 보관
            "catalog": "v1",                          # 규칙 후보용 목록(기술 이름, 시전·받은 피해 집계)
            "interrupts": "-", "dispels": "-",        # 규칙과 무관한 항목
            "casts": ids(rule_ids(rules, "casts")),
            "buff_uses": ids(rule_ids(rules, "casts", "buff")),
            "resources": ids(rule_ids(rules, "casts", "resource")),
            # v2: 적 개체 번호(sourceInstance)를 함께 보관 — 여러 마리인 적 가운데 어느 개체인지 가릴 때 쓴다
            "mech_debuffs": "v2|" + ids({i for r in mech for i in r["debuff_ids"]}),
            "mech_damage": "v2|" + ids({i for r in mech for i in r["damage_ids"]}),
            "avoid": ids(rule_ids(rules, "avoidable")),
            "enemy_casts": ids(rule_ids(rules, "must_interrupt")),
            "mech_pos": ids(position_encounters(rules)),
            # 적에게 걸린 버프(오색 아이기스 등)와, 기믹 전후의 위치·공격 기록
            "mech_ebuffs": ids({i for r in mech for i in r["enemy_buff_ids"] + r["shield_buff_ids"]}),
            "mech_track": track_sig(rules),
            # 적이 받은 치유(적에게 걸린 지속 치유가 몇 번 틱했는지)
            "mech_eheal": ids({i for r in mech for i in r["tick_heal_ids"]}),
            # 기믹 판정에 쓰는 공대원 시전(쿨기 사용 시점, 꼭 써야 하는 기술)
            "mech_casts": ids({i for r in mech if r["type"] in ("cooldown_use", "cast_missing", "cast_count")
                               for i in r["spell_ids"]}),
            "scout": ids(scout_encounters(rules)),
            "kit": kit_sig(rules)}


def kit_plan(rules: dict) -> dict:
    """전투 전체의 기록이 필요한 기믹: dmg = {네임드: [기록을 남길 적 이름]}(누가 언제 어느 적을 쳤는지),
    casts = {네임드: [적의 시전 ID]}, ff = [공대원이 공대원에게 준 피해를 남길 네임드]."""
    mech = [r for r in rules.get("mechanics", []) if r["configured"] and r["encounter_id"]]
    dmg: dict = {}
    casts: dict = {}
    for r in mech:
        if r["type"] in ("target_switch", "target_priority"):
            dmg.setdefault(r["encounter_id"], set()).update(n.casefold() for n in r["priority_names"] + r["boss_names"])
            casts.setdefault(r["encounter_id"], set()).update(r["wave_cast_ids"])
    return {"dmg": {k: sorted(v) for k, v in sorted(dmg.items())}, "casts": {k: sorted(v) for k, v in sorted(casts.items())},
            "ff": sorted({r["encounter_id"] for r in mech if r["type"] == "ally_target"})}


def kit_sig(rules: dict) -> str:
    p = kit_plan(rules)
    return "v1|" + json.dumps(p, sort_keys=True, ensure_ascii=False) if p["dmg"] or p["ff"] else ""


def _legacy_hash(rules: dict, with_scout: bool) -> str:
    key = {g: rule_ids(rules, g) for g in ("avoidable", "must_interrupt")}
    key.update({"casts": rule_ids(rules, "casts"), "buffs": rule_ids(rules, "casts", "buff"),
                "resources": rule_ids(rules, "casts", "resource"),
                "mech_debuffs": sorted({i for r in rules.get("mechanics", []) for i in r["debuff_ids"]}),
                "mech_damage": sorted({i for r in rules.get("mechanics", []) for i in r["damage_ids"]})})
    if with_scout:
        key["scout"] = scout_encounters(rules)
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:12]


def rules_hash(rules: dict) -> str:
    """(예전 방식) 규칙 전체의 지문. 예전에 받은 파일을 알아보는 데만 쓴다."""
    return _legacy_hash(rules, True)


def raw_sigs(raw: dict, rules: dict) -> dict:
    """받아 둔 리포트가 항목별로 어떤 규칙으로 수집됐는지. 예전 파일(항목별 지문 없음)은 전체 지문으로 추정한다."""
    if isinstance(raw.get("sigs"), dict):
        return raw["sigs"]
    cur, h = group_sigs(rules), raw.get("rules_hash")
    if h in ("demo", _legacy_hash(rules, True)):
        return cur
    if h == _legacy_hash(rules, False):             # 자료 수집(scout) 도입 전 파일: 나머지 항목은 그대로 유효
        return {**cur, "scout": ""}
    return {}
