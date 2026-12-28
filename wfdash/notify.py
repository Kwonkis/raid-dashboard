"""레이드 요약 이미지를 만들고 디스코드 웹훅으로 올린다."""
from __future__ import annotations

import json
import os

from . import config as C

FONTS = ["Malgun Gothic", "Apple SD Gothic Neo", "AppleGothic", "NanumGothic", "Noto Sans CJK KR", "Noto Sans KR",
         "Noto Sans CJK JP", "Noto Sans CJK SC", "Noto Sans CJK TC"]   # 리눅스에서는 묶음 글꼴이 JP 이름으로만 잡히기도 함
INK, INK2, GRID, BLUE, GOOD, WARN = "#191919", "#666666", "#e7e7e7", "#257de0", "#0aac23", "#fbb315"


def _mmss(t):
    return f"{int(t // 60)}:{int(round(t % 60)):02d}"


ZONE_KO = {3002: "하이잘 정상", 3003: "지하 심굴", 3001: "오닉시아"}


def summary(ds: dict) -> dict:
    """가장 최근 주차의 요약 수치. 공격대(인던)별로 길드 올스타·도핑 준수율과 네임드별 처치 시간(전주 대비)을 담는다.
    지수 1위·최다 향상은 고정 인원(명단에 등록된 사람)만 대상으로 한다(명단이 없으면 전원)."""
    weeks = ds["weeks"]
    if not weeks:
        return {}
    wk = weeks[-1]["key"]
    prev = weeks[-2]["key"] if len(weeks) > 1 else None
    min_s = ds["meta"]["thresholds"]["min_fight_seconds"]
    long_f = {(f["report"], f["fight"]) for f in ds["fights"] if f["dur"] >= min_s}
    fixed = {p["name"] for p in ds["players"] if p.get("roster") or p.get("bench")}
    is_fixed = (lambda n: n in fixed) if fixed else (lambda n: True)

    def idx_avg(week):
        acc: dict[str, list] = {}
        for r in ds["pf"]:
            if r["week"] == week and r["kill"] and r["idx"] is not None and is_fixed(r["name"]):
                acc.setdefault((r["name"], r["role"]), []).append(r["idx"])
        return {k: sum(v) / len(v) for k, v in acc.items()}

    now, before = idx_avg(wk), (idx_avg(prev) if prev else {})
    top = lambda role: max(((v, n) for (n, ro), v in now.items() if ro == role), default=None)
    gains = sorted(((now[k] - before[k], k[0]) for k in now if k in before), reverse=True)

    rk = ds.get("rankings") or {}
    order = [z["id"] for z in ds["meta"].get("raid_zones") or []]
    zone_ids = sorted({e["zone_id"] for e in ds["encounters"]}, key=lambda z: order.index(z) if z in order else 99)
    zones = []
    for zid in zone_ids:
        encs = [e for e in ds["encounters"] if e["zone_id"] == zid]
        ids = {e["id"] for e in encs}
        fights = [f for f in ds["fights"] if f["week"] == wk and f["enc"] in ids]
        if not fights:
            continue                                    # 이번 주에 가지 않은 공격대
        best = lambda week, enc: min((f["dur"] for f in ds["fights"] if f["week"] == week and f["enc"] == enc and f["kill"]), default=None)
        bosses = []
        for e in encs:
            fs = [f for f in fights if f["enc"] == e["id"]]
            if not fs:
                continue
            t = best(wk, e["id"])
            bosses.append({"name": e["name"], "killed": t is not None, "tries": len(fs), "time": t,
                           "prev": best(prev, e["id"]) if prev else None,
                           "best_left": None if t is not None else min((f["left"] if f["left"] is not None else 100) for f in fs)})
        ok = total = 0
        who = set()
        for r in ds["pf"]:
            if r["week"] == wk and r["enc"] in ids:
                who.add(r["name"])
                if (r["report"], r["fight"]) in long_f:
                    for v in r["cons"].values():
                        if v is not None:
                            total += 1
                            ok += 1 if v else 0
        # 길드 올스타 순위·점수: 와우로그 '속도' 올스타(zone/rankings?metric=speed)의 지역(한국) 순위.
        # 점수는 API 가 주는 경우에만 채운다(순위 항목에 점수 같은 값이 있으면 그 값)
        speed = ((rk.get("guild_speed") or {}).get(str(zid)) or {}).get("regionRank") or {}
        # 점수는 API 에 없어서 와우로그 공식으로 계산한다(네임드마다 가장 좋은 처치 한 번):
        #   max(100 × 1위 시간 ÷ 우리 시간, 우리 속도 백분위) + 20 × 1위 시간 ÷ 우리 시간. 1위 시간을 모르는 네임드가 있으면 내지 않는다
        tops, fresh = rk.get("speed_top") or {}, rk.get("speed_best") or {}
        per_boss, missing = {}, False
        mine: dict = {}                                     # 네임드별 우리 기록: 순위 수집 때 다시 받은 값이 있으면 그것, 없으면 로그에 적힌 값
        for f in ds["fights"]:
            if f["enc"] in ids and f["kill"] and f.get("spd") and (f["enc"] not in mine or f["spd"]["ms"] < mine[f["enc"]]["ms"]):
                mine[f["enc"]] = f["spd"]
        for e in ids:
            b = fresh.get(str(e))
            if b and b.get("pct") is not None:
                mine[e] = b
        for e, b in mine.items():
            t1 = tops.get(str(e))
            if not t1:
                missing = True
                continue
            n_ = min(1.0, t1 / b["ms"])
            per_boss[e] = max(100 * n_, b["pct"]) + 20 * n_
        # 와우로그 순위표에 길드가 올라 있는 공격대만 점수를 낸다(순위가 없으면 점수도 비운다)
        points = round(sum(per_boss.values()), 2) if per_boss and not missing and speed.get("number") else None
        zones.append({"id": zid, "name": ZONE_KO.get(zid) or encs[0].get("zone") or str(zid), "bosses": bosses,
                      "killed": sum(b["killed"] for b in bosses), "total": len((ds.get("zone_bosses") or {}).get(str(zid)) or encs),
                      "cons_rate": round(ok / total * 100, 1) if total else None,
                      "star_points": points, "star_bosses": len(per_boss), "rank": speed.get("number")})
    return {
        "week": weeks[-1]["label"], "zones": zones,
        "top_dps": top("dps"), "top_healer": top("healer"), "most_improved": gains[0] if gains else None,
    }


def _state_file():
    return C.DATA_DIR / "state.json"


def load_state() -> dict:
    f = _state_file()
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"notified": []}


def due_reports(ds: dict, cfg: dict) -> tuple[list[str], list[str]]:
    """아직 알리지 않은 리포트 중 (지금 알릴 것, 너무 오래돼 조용히 넘길 것).

    마지막 업로드 후 quiet_minutes 가 지나야 '레이드가 끝났다'고 본다(실시간 업로드 중 중복 게시 방지).
    """
    import time
    notified = set(load_state().get("notified", []))
    now = time.time() * 1000
    quiet = float(cfg["discord"].get("quiet_minutes", 45)) * 60_000
    fresh, stale = [], []
    for r in ds["reports"]:
        if r["code"] in notified:
            continue
        age = now - r["end"]
        if age < quiet:
            continue
        (fresh if age < 3 * 86_400_000 else stale).append(r["code"])
    return fresh, stale


def mark_notified(codes: list[str]) -> None:
    if not codes:
        return
    st = load_state()
    st["notified"] = sorted(set(st.get("notified", [])) | set(codes))
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    _state_file().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def render_image(ds: dict, path) -> None:
    import math
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.patches import Circle, FancyBboxPatch

    have = {f.name for f in font_manager.fontManager.ttflist}
    fam = [f for f in FONTS if f in have] or ["DejaVu Sans"]
    plt.rcParams["font.family"] = fam
    sm = summary(ds)
    if not sm:
        return                                              # 집계할 주차가 없으면 그리지 않는다
    zones = sm.get("zones") or []
    STEP, CARD_H = 30, 78
    n_rows = lambda z: max(1, math.ceil(len(z["bosses"]) / 2))          # 네임드 표는 두 줄로 나눠 그린다
    H = 100 + sum(34 + CARD_H + 14 + 24 + STEP * n_rows(z) + 26 for z in zones) + 6
    fig = plt.figure(figsize=(8, H / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 800); ax.set_ylim(H, 0); ax.axis("off")
    title = f"{ds['meta']['guild']} · {sm['week']}" + ("  (데모 · 가짜 데이터)" if ds["meta"].get("demo") else "")
    ax.text(32, 44, title, fontsize=17, fontweight="bold", color=INK, va="center")
    ax.text(32, 74, f"갱신 {ds['meta']['generated_at']} · 자료: Warcraft Logs", fontsize=10, color=INK2, va="center")

    y = 100
    cw = (800 - 64 - 2 * 12) / 3
    for z in zones:
        ax.text(32, y + 14, z["name"], fontsize=14, fontweight="bold", color=INK, va="center")
        ax.text(768, y + 14, f"처치 {z['killed']} / {z['total']}", fontsize=10.5, color=INK2, va="center", ha="right")
        y += 34
        tiles = [("길드 올스타 점수", "–" if z["star_points"] is None else f"{z['star_points']:,.2f}",
                  f"네임드 {z['star_bosses']}개 · 계산값" if z["star_points"] is not None else "점수 자료 없음"),
                 ("길드 올스타 순위 (한국)", "–" if not z["rank"] else f"{z['rank']}위", "" if z["rank"] else "순위 없음"),
                 ("도핑 준수율", "미설정" if z["cons_rate"] is None else f"{z['cons_rate']:.0f}%", "")]
        for i, (label, value, sub) in enumerate(tiles):
            x = 32 + i * (cw + 12)
            ax.add_patch(FancyBboxPatch((x, y), cw, CARD_H, boxstyle="round,pad=0,rounding_size=8", fc="#ffffff", ec=GRID, lw=1))
            ax.text(x + 14, y + 20, label, fontsize=10, color=INK2, va="center")
            ax.text(x + 14, y + 52, value, fontsize=22, fontweight="bold", color=INK, va="center")
            if sub:
                ax.text(x + cw - 12, y + 58, sub, fontsize=8.5, color=INK2, va="center", ha="right")
        y += CARD_H + 14
        rows = n_rows(z)
        for col in range(2 if len(z["bosses"]) > rows else 1):      # 네임드가 한 줄에 다 들어가면 오른쪽 머리글은 그리지 않는다
            x = 32 + col * 384
            ax.text(x, y + 10, "네임드", fontsize=9.5, color=INK2, va="center")
            ax.text(x + 258, y + 10, "처치 시간", fontsize=9.5, color=INK2, va="center", ha="right")
            ax.text(x + 352, y + 10, "전주 대비", fontsize=9.5, color=INK2, va="center", ha="right")
        y += 24
        ax.plot([32, 768], [y, y], color=GRID, lw=1)
        for i, b in enumerate(z["bosses"]):
            x, cy = 32 + (i // rows) * 384, y + (i % rows) * STEP + STEP / 2
            ax.add_patch(Circle((x + 6, cy), 4.5, color=GOOD if b["killed"] else WARN))
            ax.text(x + 20, cy, b["name"], fontsize=11.5, color=INK, va="center")
            if b["killed"]:
                ax.text(x + 258, cy, _mmss(b["time"]), fontsize=11.5, color=INK, va="center", ha="right")
                d = None if b["prev"] is None else b["time"] - b["prev"]
                if d is None or abs(d) < 0.5:
                    ax.text(x + 352, cy, "–" if d is None else "같음", fontsize=11, color=INK2, va="center", ha="right")
                else:                                   # 빨라졌으면 초록 ▼, 느려졌으면 주황 ▲
                    ax.text(x + 352, cy, ("▼ " if d < 0 else "▲ ") + _mmss(abs(d)), fontsize=11, va="center", ha="right",
                            color="#0a8a1f" if d < 0 else "#b26a00")
            else:
                ax.text(x + 258, cy, f"미처치 · {b['best_left']:.0f}%", fontsize=10.5, color=INK2, va="center", ha="right")
                ax.text(x + 352, cy, "–", fontsize=11, color=INK2, va="center", ha="right")
        for r in range(1, rows + 1):
            ax.plot([32, 768], [y + r * STEP, y + r * STEP], color=GRID, lw=1)
        y += STEP * rows + 26
    fig.savefig(path, facecolor="#f9f9f9")
    plt.close(fig)


def post(ds: dict, cfg: dict) -> None:
    import requests
    url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not url:
        raise SystemExit(".env 에 DISCORD_WEBHOOK_URL 이 없습니다.")
    sm = summary(ds)
    if not sm:
        print("  올릴 데이터가 없습니다.")
        return
    C.OUT_DIR.mkdir(parents=True, exist_ok=True)
    img = C.OUT_DIR / "summary.png"
    render_image(ds, img)
    fields = []
    if sm["top_dps"]:
        fields.append({"name": "딜러 지수 1위", "value": f"{sm['top_dps'][1]} ({sm['top_dps'][0]:.0f})", "inline": True})
    if sm["top_healer"]:
        fields.append({"name": "힐러 지수 1위", "value": f"{sm['top_healer'][1]} ({sm['top_healer'][0]:.0f})", "inline": True})
    if sm["most_improved"] and sm["most_improved"][0] > 0:
        fields.append({"name": "지난주 대비 최다 향상", "value": f"{sm['most_improved'][1]} (+{sm['most_improved'][0]:.0f})", "inline": True})
    site = cfg["outputs"].get("site_url") or ""
    embed = {"title": f"{sm['week']} 레이드 요약", "fields": fields, "image": {"url": "attachment://summary.png"},
             "description": (f"[상세 대시보드 열기]({site})" if site else "")
             + "\n지수 = 같은 전투·같은 역할의 중앙값을 100으로 둔 값 (고정 인원만 대상)"}
    with open(img, "rb") as fh:
        r = requests.post(url, data={"payload_json": json.dumps({"embeds": [embed]}, ensure_ascii=False)},
                          files={"files[0]": ("summary.png", fh, "image/png")}, timeout=30)
    if r.status_code >= 300:
        raise SystemExit(f"디스코드 게시 실패 (HTTP {r.status_code}): {r.text[:200]}")
    print("  디스코드에 요약을 올렸습니다.")
