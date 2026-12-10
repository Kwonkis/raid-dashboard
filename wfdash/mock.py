"""데모용 가짜 로그 생성기. 실제 API 응답과 같은 모양으로 raw 파일을 만든다.

화면 구성을 미리 보기 위한 것이며, 수치와 이름은 전부 지어낸 것이다.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

from . import config as C

DEMO_RULES = {
    "consumables": [
        {"key": "flask", "label": "영약", "spell_ids": [9001]},
        {"key": "food", "label": "음식", "spell_ids": [9002]},
        {"key": "weapon", "label": "무기 강화", "spell_ids": [9003], "roles": ["tank", "dps"]},
    ],
    "casts": [
        {"key": "potion", "label": "전투 물약", "category": "potion", "spell_ids": [9101],
         "roles": ["dps", "healer"], "required": True},
        {"key": "healthstone", "label": "생명석·치유 물약", "category": "defensive", "spell_ids": [9102],
         "required": False},
    ],
    "avoidable": [
        {"key": "rain", "label": "불의 비", "spell_ids": [9201]},
        {"key": "cleave", "label": "정면 휩쓸기", "spell_ids": [9202]},
    ],
    "must_interrupt": [{"key": "bolt", "label": "암흑 화살", "spell_ids": [9301]}],
}

ROSTER = [  # (이름, 직업, 전문화, 역할, 실력, 꼼꼼함)
    ("단단한방패", "Warrior", "Protection", "tank", 1.00, 0.95), ("곰돌이탱", "Druid", "Guardian", "tank", 0.95, 0.9),
    ("빛의손길", "Priest", "Holy", "healer", 1.05, 0.95), ("나무그늘", "Druid", "Restoration", "healer", 1.0, 0.9),
    ("물결치유", "Shaman", "Restoration", "healer", 0.9, 0.8), ("성스런망치", "Paladin", "Holy", "healer", 0.97, 0.9),
    ("달빛사제", "Priest", "Discipline", "healer", 0.85, 0.7),
    ("불꽃술사", "Mage", "Fire", "dps", 1.25, 0.95), ("서리마녀", "Mage", "Frost", "dps", 1.1, 0.9),
    ("그림자칼", "Rogue", "Combat", "dps", 1.2, 0.85), ("독바른단검", "Rogue", "Assassination", "dps", 0.95, 0.6),
    ("분노의도끼", "Warrior", "Fury", "dps", 1.3, 0.9), ("양손검사", "Warrior", "Arms", "dps", 1.0, 0.75),
    ("활잡이", "Hunter", "Marksmanship", "dps", 1.15, 0.9), ("야수친구", "Hunter", "Beast Mastery", "dps", 0.9, 0.65),
    ("악마소환", "Warlock", "Demonology", "dps", 1.05, 0.85), ("고통의씨앗", "Warlock", "Affliction", "dps", 1.18, 0.95),
    ("암흑의속삭임", "Priest", "Shadow", "dps", 1.0, 0.8), ("징벌의빛", "Paladin", "Retribution", "dps", 0.92, 0.85),
    ("번개토템", "Shaman", "Elemental", "dps", 0.8, 0.5),
]
BOSSES = [(301001, "격노한 윈터칠"), (301002, "아네테론"), (301003, "카즈로갈"), (301004, "아즈갈로"), (301005, "아키몬드")]
PLAN = [  # 주차별 (네임드 순번, 전멸 횟수, 처치 여부)
    [(0, 1, True), (1, 2, True), (2, 4, True), (3, 5, False)],
    [(0, 0, True), (1, 1, True), (2, 1, True), (3, 3, True), (4, 4, False)],
    [(0, 0, True), (1, 0, True), (2, 1, True), (3, 1, True), (4, 5, True)],
]
KILLERS = ["불의 비", "정면 휩쓸기", "암흑 화살", "근접 공격", "죽음의 손가락", "지옥불 정령"]


def generate() -> None:
    rnd = random.Random(20261219)
    C.RAW_DIR.mkdir(parents=True, exist_ok=True)
    for old in C.RAW_DIR.glob("*.json"):
        old.unlink()
    rank = C.DATA_DIR / "rankings.json"
    if rank.exists():
        rank.unlink()
    kst = timezone(timedelta(hours=9))
    first = datetime(2026, 12, 19, 20, 0, tzinfo=kst)
    actors = [{"id": i + 1, "name": p[0], "type": "Player", "subType": p[1], "server": "PvP"}
              for i, p in enumerate(ROSTER)]
    for w, plan in enumerate(PLAN):
        t0 = (first + timedelta(days=7 * w)).timestamp() * 1000
        growth = 1 + 0.09 * w
        code = f"DEMO{w + 1:02d}"
        fights, tables = [], {}
        ev = {k: [] for k in ("combatant", "interrupts", "dispels", "casts", "avoid", "enemy_casts")}
        clock, fid = 60_000, 0
        for bi, wipes, killed in plan:
            enc, bname = BOSSES[bi]
            pulls = [False] * wipes + ([True] if killed else [])
            for n, kill in enumerate(pulls):
                fid += 1
                dur = rnd.randint(250, 420) if kill else rnd.randint(70, 280)
                left = 0 if kill else round(max(3, 85 - n * rnd.uniform(8, 16) - rnd.uniform(0, 20)), 1)
                start, end = clock, clock + dur * 1000
                clock = end + rnd.randint(120, 300) * 1000
                fights.append({"id": fid, "encounterID": enc, "name": bname, "kill": kill, "startTime": start,
                               "endTime": end, "fightPercentage": left, "bossPercentage": left,
                               "size": 20, "difficulty": 3})
                dd, hl, dt = [], [], []
                pd = {"tanks": [], "healers": [], "dps": []}
                for a, (name, cls, spec, role, skill, care) in zip(actors, ROSTER):
                    pid = a["id"]
                    care_w = min(0.99, care + 0.05 * w)
                    pd[{"tank": "tanks", "healer": "healers", "dps": "dps"}[role]].append(
                        {"id": pid, "name": name, "type": cls, "specs": [{"spec": spec, "count": 1}]})
                    # 사망: 전멸이면 대부분 죽고, 처치여도 덜 꼼꼼한 사람이 가끔 죽는다
                    died_at = None
                    if kill:
                        if rnd.random() < (1 - care_w) * 0.5:
                            died_at = rnd.uniform(0.2, 0.95) * dur
                    else:
                        died_at = rnd.uniform(0.25, 0.9) * dur if rnd.random() < (1 - care_w) * 0.7 \
                            else dur - rnd.uniform(0, 12)
                    alive = (died_at or dur) / dur
                    act = min(0.99, rnd.gauss(0.80 + 0.17 * care_w, 0.04))
                    base = {"tank": 420, "healer": 90, "dps": 1150}[role] * skill * growth * rnd.gauss(1, 0.06)
                    heal = (980 * skill * growth * rnd.gauss(1, 0.07)) if role == "healer" else rnd.uniform(5, 40)
                    dd.append({"id": pid, "name": name, "type": cls, "icon": f"{cls}-{spec}",
                               "total": int(base * dur * alive), "activeTime": int(dur * 1000 * alive * act)})
                    hl.append({"id": pid, "name": name, "type": cls, "icon": f"{cls}-{spec}",
                               "total": int(heal * dur * alive), "activeTime": int(dur * 1000 * alive * act * 0.8)})
                    if died_at is not None:
                        dt.append({"id": pid, "name": name, "type": cls, "timestamp": int(start + died_at * 1000),
                                   "killingBlow": {"name": rnd.choice(KILLERS)}})
                    auras = []
                    for sid, p in ((9001, care_w), (9002, min(0.99, care_w + 0.05)), (9003, care_w - 0.05)):
                        if rnd.random() < p:
                            auras.append({"source": pid, "ability": sid, "stacks": 1})
                    ev["combatant"].append({"timestamp": start, "type": "combatantinfo", "fight": fid,
                                            "sourceID": pid, "auras": auras})
                    if role != "tank" and dur > 60 and rnd.random() < care_w - 0.1:
                        ev["casts"].append({"timestamp": start + 20_000, "type": "cast", "fight": fid,
                                            "sourceID": pid, "abilityGameID": 9101})
                    if rnd.random() < 0.15:
                        ev["casts"].append({"timestamp": start + 60_000, "type": "cast", "fight": fid,
                                            "sourceID": pid, "abilityGameID": 9102})
                    for sid, rate in ((9201, 2.2), (9202, 0.8 if role != "tank" else 0)):
                        hits = sum(rnd.random() < (1 - care_w) * rate * dur / 300 for _ in range(5))
                        for _ in range(hits):
                            ev["avoid"].append({"timestamp": start + rnd.randint(5, dur) * 1000, "type": "damage",
                                                "fight": fid, "targetID": pid, "abilityGameID": sid,
                                                "amount": rnd.randint(900, 2600)})
                    if cls in ("Rogue", "Warrior", "Shaman", "Mage") and role != "healer":
                        for _ in range(sum(rnd.random() < 0.35 * care_w for _ in range(dur // 40))):
                            ev["interrupts"].append({"timestamp": start + rnd.randint(5, dur) * 1000,
                                                     "type": "interrupt", "fight": fid, "sourceID": pid,
                                                     "abilityGameID": 1766, "extraAbilityGameID": 9301})
                    if role == "healer":
                        for _ in range(rnd.randint(0, 4)):
                            ev["dispels"].append({"timestamp": start + rnd.randint(5, dur) * 1000, "type": "dispel",
                                                  "fight": fid, "sourceID": pid, "abilityGameID": 527,
                                                  "extraAbilityGameID": 9401})
                for _ in range(sum(rnd.random() < 0.3 - 0.07 * w for _ in range(dur // 40))):
                    ev["enemy_casts"].append({"timestamp": start + rnd.randint(5, dur) * 1000, "type": "cast",
                                              "fight": fid, "sourceID": 900, "abilityGameID": 9301})
                tables[str(fid)] = {"dd": {"data": {"entries": dd}}, "hl": {"data": {"entries": hl}},
                                    "dt": {"data": {"entries": dt}}, "pd": {"data": {"playerDetails": pd}}}
        raw = {"code": code, "fetched_at": 0, "rules_hash": "demo",
               "base": {"code": code, "title": f"하이잘 정상 {w + 1}주차 (데모)", "startTime": t0,
                        "endTime": t0 + clock, "zone": {"id": 3005, "name": "하이잘 정상"},
                        "fights": fights, "masterData": {"actors": actors}},
               "fights": tables, "events": ev, "rankings": {"available": False}}
        (C.RAW_DIR / f"{code}.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
