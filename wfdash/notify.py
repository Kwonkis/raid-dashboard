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


def summary(ds: dict) -> dict:
    """가장 최근 주차의 요약 수치."""
    weeks = ds["weeks"]
    if not weeks:
        return {}
    wk = weeks[-1]["key"]
    prev = weeks[-2]["key"] if len(weeks) > 1 else None
    fights = [f for f in ds["fights"] if f["week"] == wk]
    min_s = ds["meta"]["thresholds"]["min_fight_seconds"]
    long_f = {(f["report"], f["fight"]) for f in ds["fights"] if f["dur"] >= min_s}
    rows = [r for r in ds["pf"] if r["week"] == wk]
    ok = total = 0
    for r in rows:
        if (r["report"], r["fight"]) in long_f:
            for v in r["cons"].values():
                if v is not None:
                    total += 1
                    ok += 1 if v else 0
    bosses = []
    for e in ds["encounters"]:
        fs = [f for f in fights if f["enc"] == e["id"]]
        if not fs:
            continue
        kills = [f for f in fs if f["kill"]]
        bosses.append({"name": e["name"], "killed": bool(kills), "tries": len(fs),
                       "time": min(f["dur"] for f in kills) if kills else None,
                       "best_left": None if kills else min((f["left"] if f["left"] is not None else 100) for f in fs)})

    def idx_avg(week):
        acc: dict[str, list] = {}
        for r in ds["pf"]:
            if r["week"] == week and r["kill"] and r["idx"] is not None:
                acc.setdefault((r["name"], r["role"]), []).append(r["idx"])
        return {k: sum(v) / len(v) for k, v in acc.items()}

    now, before = idx_avg(wk), (idx_avg(prev) if prev else {})
    top = lambda role: max(((v, n) for (n, ro), v in now.items() if ro == role), default=None)
    gains = sorted(((now[k] - before[k], k[0]) for k in now if k in before), reverse=True)
    return {
        "week": weeks[-1]["label"], "bosses": bosses,
        "killed": sum(b["killed"] for b in bosses), "total": len(ds["encounters"]),
        "wipes": sum(1 for f in fights if not f["kill"]), "deaths": sum(f["deaths"] for f in fights),
        "cons_rate": round(ok / total * 100, 1) if total else None,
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
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.patches import Circle, FancyBboxPatch

    have = {f.name for f in font_manager.fontManager.ttflist}
    fam = [f for f in FONTS if f in have] or ["DejaVu Sans"]
    plt.rcParams["font.family"] = fam
    sm = summary(ds)
    rows = sm["bosses"][:9]
    H = 246 + 36 * max(len(rows), 1) + 28              # 내용 길이에 맞춘 높이 (최대 800x598)
    fig = plt.figure(figsize=(8, H / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 800); ax.set_ylim(H, 0); ax.axis("off")
    title = f"{ds['meta']['guild']} · {sm['week']}" + ("  (데모 · 가짜 데이터)" if ds["meta"].get("demo") else "")
    ax.text(32, 44, title, fontsize=17, fontweight="bold", color=INK, va="center")
    ax.text(32, 74, f"갱신 {ds['meta']['generated_at']} · 자료: Warcraft Logs", fontsize=10, color=INK2, va="center")

    tiles = [("처치 네임드", f"{sm['killed']} / {sm['total']}"), ("전멸 횟수", f"{sm['wipes']}"),
             ("개인 사망", f"{sm['deaths']}"),
             ("도핑 준수율", "미설정" if sm["cons_rate"] is None else f"{sm['cons_rate']:.0f}%")]
    w = (800 - 64 - 3 * 12) / 4
    for i, (label, value) in enumerate(tiles):
        x = 32 + i * (w + 12)
        ax.add_patch(FancyBboxPatch((x, 100), w, 92, boxstyle="round,pad=0,rounding_size=8",
                                    fc="#ffffff", ec=GRID, lw=1))
        ax.text(x + 14, 124, label, fontsize=10, color=INK2, va="center")
        ax.text(x + 14, 162, value, fontsize=24, fontweight="bold", color=INK, va="center")

    ax.text(32, 228, "네임드", fontsize=10, color=INK2, va="center")
    ax.text(470, 228, "결과", fontsize=10, color=INK2, va="center")
    ax.text(768, 228, "트라이", fontsize=10, color=INK2, va="center", ha="right")
    y = 246
    ax.plot([32, 768], [y, y], color=GRID, lw=1)
    step = 36
    for b in rows:
        cy = y + step / 2
        ax.add_patch(Circle((40, cy), 5, color=GOOD if b["killed"] else WARN))
        ax.text(56, cy, b["name"], fontsize=12.5, color=INK, va="center")
        res = f"처치 · {_mmss(b['time'])}" if b["killed"] else f"진행 중 · 남은 체력 {b['best_left']:.0f}%"
        ax.text(470, cy, res, fontsize=12, color=INK, va="center")
        ax.text(768, cy, str(b["tries"]), fontsize=12, color=INK, va="center", ha="right")
        y += step
        ax.plot([32, 768], [y, y], color=GRID, lw=1)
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
             + "\n지수 = 같은 전투·같은 역할의 중앙값을 100으로 둔 값"}
    with open(img, "rb") as fh:
        r = requests.post(url, data={"payload_json": json.dumps({"embeds": [embed]}, ensure_ascii=False)},
                          files={"files[0]": ("summary.png", fh, "image/png")}, timeout=30)
    if r.status_code >= 300:
        raise SystemExit(f"디스코드 게시 실패 (HTTP {r.status_code}): {r.text[:200]}")
    print("  디스코드에 요약을 올렸습니다.")
