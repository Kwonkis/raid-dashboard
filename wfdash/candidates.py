"""규칙 후보: rules.yaml 에 무엇을 적을지 운영진이 고를 수 있게, 로그에 실제로 찍힌 것을 수치와 함께 뽑는다.

여기서 뽑은 목록은 '후보'일 뿐이다. 판정에 쓰이는 것은 rules.yaml 에 적힌 것뿐이다.
"""
from __future__ import annotations

import re

HINT = re.compile(r"healthstone|생명석|healing potion|치유 물약|potion|물약|rune|룬|bandage|붕대", re.I)


def _labels(rules: dict) -> dict:
    """주문 ID → 지금 어떤 규칙에 들어 있는지."""
    out = {}
    for group, word in (("consumables", "도핑"), ("casts", "사용"), ("avoidable", "피할 수 있는 피해"),
                        ("must_interrupt", "차단 대상"), ("mechanics", "기믹")):
        for r in rules.get(group) or []:
            for g in r.get("groups") or []:
                for i in g["spell_ids"]:
                    out[i] = f"{word}: {g['name']}"
            for i in r["spell_ids"]:
                out.setdefault(i, f"{word}: {r['label']}")
    return out


def build(raws: list[dict], rules: dict, ko_names: dict, dup: set, generated_at: str) -> dict:
    from .metrics import ZONE_ENCOUNTERS, encounter_zone   # 순환 참조 방지

    label = _labels(rules)
    name_rules = [(r["label"], {n.casefold() for n in r["names"]}) for r in rules.get("consumables") or [] if r["names"]]
    names: dict[int, str] = {}
    aura_cnt: dict[int, int] = {}
    aura_slots = 0
    pcast: dict[int, int] = {}
    bosses: dict[int, dict] = {}
    wpn = {"with": 0, "without": 0, "no_main": 0, "ids": {}}
    errors, probe, with_cat = [], {}, 0

    for raw in raws:
        base, ev, cat = raw["base"], raw.get("events") or {}, raw.get("catalog") or {}
        code = base["code"]
        zone = base.get("zone") or {}
        fights = {f["id"]: f for f in base.get("fights") or []}
        ok_fight = {fid for fid, f in fights.items()
                    if encounter_zone(f.get("encounterID") or 0, zone, f.get("name"))[0] != 0 and (code, fid) not in dup}
        if cat:
            with_cat += 1
        for src in (raw.get("aura_names"), cat.get("names")):
            for k, v in (src or {}).items():
                if str(k).isdigit() and v:
                    names.setdefault(int(k), str(v))
        errors += [f"{code}: {e}" for e in cat.get("errors") or []]
        if not probe and (cat.get("probe") or {}).get("gear_len"):
            probe = {"report": code, **cat["probe"]}
        elif not probe.get("taken_entry") and (cat.get("probe") or {}).get("taken_entry"):
            probe.update({k: v for k, v in cat["probe"].items() if k.endswith("_entry")})

        for e in ev.get("combatant") or []:
            if e.get("fight") not in ok_fight:
                continue
            aura_slots += 1
            for a in e.get("auras") or []:
                if a.get("ability"):
                    aura_cnt[a["ability"]] = aura_cnt.get(a["ability"], 0) + 1
            if "wpn" in e:
                main = next((w for w in e["wpn"] if w.get("s") == 15), None)
                if not main:
                    wpn["no_main"] += 1
                elif main.get("te"):
                    wpn["with"] += 1
                    wpn["ids"][main["te"]] = wpn["ids"].get(main["te"], 0) + 1
                else:
                    wpn["without"] += 1

        for row in cat.get("pcasts") or []:
            pcast[row["id"]] = pcast.get(row["id"], 0) + (row.get("n") or 0)
            names.setdefault(row["id"], row.get("name"))

        def boss(enc: int) -> dict:
            f = next((x for x in fights.values() if x.get("encounterID") == enc), {})
            zid, zname = encounter_zone(enc, zone, f.get("name"))
            return bosses.setdefault(enc, {"id": enc, "name": ko_names.get(enc) or f.get("name") or f"네임드 {enc}",
                                           "zone_id": zid, "zone": zname, "kicks": {}, "taken": {}, "fights": 0})

        for fid in ok_fight:
            boss(fights[fid]["encounterID"])["fights"] += 1
        for e in ev.get("interrupts") or []:
            if e.get("fight") in ok_fight and e.get("extraAbilityGameID"):
                k = boss(fights[e["fight"]]["encounterID"])["kicks"].setdefault(e["extraAbilityGameID"], {"cut": 0, "done": None})
                k["cut"] += 1
        for enc_s, tabs in (cat.get("enc") or {}).items():
            enc = int(enc_s)
            if encounter_zone(enc, zone, next((x.get("name") for x in fights.values() if x.get("encounterID") == enc), None))[0] == 0:
                continue
            b = boss(enc)
            for row in tabs.get("ecasts") or []:
                names.setdefault(row["id"], row.get("name"))
                k = b["kicks"].setdefault(row["id"], {"cut": 0, "done": None})
                k["done"] = (k["done"] or 0) + (row.get("n") or 0)
                k["seen_cast"] = True
            for row in tabs.get("taken") or []:
                names.setdefault(row["id"], row.get("name"))
                t = b["taken"].setdefault(row["id"], {"total": 0, "hits": None})
                t["total"] += row.get("n") or 0
                if row.get("hits") is not None:
                    t["hits"] = (t["hits"] or 0) + row["hits"]

    def cls_of(i: int) -> str:
        if i in label:
            return label[i]
        n = str(names.get(i) or "").strip().casefold()
        for lab, want in name_rules:
            if n in want:
                return f"도핑: {lab} (이름 일치)"
        return ""

    nm = lambda i: names.get(i) or "(이름 없음)"
    auras = [{"id": i, "name": nm(i), "n": c, "pct": round(c / aura_slots * 100, 1) if aura_slots else None,
              "cls": cls_of(i)} for i, c in sorted(aura_cnt.items(), key=lambda x: -x[1])]
    pcasts = [{"id": i, "name": nm(i), "n": c, "cls": cls_of(i), "hint": bool(HINT.search(str(names.get(i) or "")))}
              for i, c in sorted(pcast.items(), key=lambda x: -x[1])]
    order = {z: n for n, z in enumerate(ZONE_ENCOUNTERS)}
    blist = []
    for b in sorted(bosses.values(), key=lambda b: (order.get(b["zone_id"], 99), b["id"])):
        # 차단 후보: 한 번이라도 끊긴 적 있는 적 주문만(끊을 수 있다는 증거). done = 끝까지 시전된 횟수
        kicks = [{"id": i, "name": nm(i), "cut": k["cut"], "done": k["done"], "cls": cls_of(i)}
                 for i, k in sorted(b["kicks"].items(), key=lambda x: -x[1]["cut"]) if k["cut"] > 0]
        total = sum(t["total"] for t in b["taken"].values()) or 1
        taken = [{"id": i, "name": nm(i), "total": t["total"], "hits": t["hits"],
                  "pct": round(t["total"] / total * 100, 1), "cls": cls_of(i)}
                 for i, t in sorted(b["taken"].items(), key=lambda x: -x[1]["total"])][:25]
        blist.append({"id": b["id"], "name": b["name"], "zone": b["zone"], "fights": b["fights"],
                      "kicks": kicks, "taken": taken})
    return {
        "generated_at": generated_at, "reports": len(raws), "with_catalog": with_cat, "errors": errors[:10],
        "probe": probe, "aura_slots": aura_slots, "auras": auras[:250], "pcasts": pcasts[:300],
        "weapon": {"with": wpn["with"], "without": wpn["without"], "no_main": wpn["no_main"],
                   "ids": [{"id": i, "n": c} for i, c in sorted(wpn["ids"].items(), key=lambda x: -x[1])]},
        "bosses": blist,
    }
