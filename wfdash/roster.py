"""고정 인원 명단. forg.gg 공유 페이지에서 읽고, 실패하면 마지막으로 읽은 명단을 쓴다.

기본은 forg.gg 에 등록된 전원을 한 묶음(명단)으로 본다. 편성표 배치 여부로 본명단/예비를 나누려면
config.yaml 의 roster.split_bench 를 true 로 둔다(본명단 = 편성표에 배치된 인원, 예비 = 등록만 된 인원).
우선순위: ① 방금 forg.gg 에서 읽은 명단 → ② data/state.json 에 보관된 마지막 성공본
        → ③ config.yaml 의 roster.members (직접 적어 둔 명단) → ④ 없음(전원을 고정 인원으로 취급)
forg.gg 는 공식 API 가 아니라 공유 페이지에 실려 오는 데이터를 읽는 것이라, 사이트 구조가 바뀌면 ①이 실패할 수 있다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import requests

from . import config as C
from .notify import _state_file, load_state

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def norm(name: str) -> str:
    """이름 비교용: 띄어쓰기·대소문자 차이는 무시한다(예: '야성적 이야' = '야성 적이야')."""
    return re.sub(r"\s+", "", str(name or "")).casefold()


def parse_forg(html: str) -> dict:
    """공유 페이지 HTML → {"names": 본명단, "bench": 예비, "size": 공대 규모, "title", "updated_at"}

    본명단 = 편성표(파티 칸)에 배치된 인원. 등록만 되어 있고 칸에 배치되지 않은 인원은 예비로 본다.
    편성표가 비어 있으면 등록된 전원을 본명단으로 둔다."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html)
    payload = "".join(json.loads(c) for c in chunks)
    at = payload.find('"raidGroup":')
    if at < 0:
        raise ValueError("페이지에서 공격대 데이터(raidGroup)를 찾지 못했습니다(사이트 구조 변경 가능성)")
    rg, _ = json.JSONDecoder().raw_decode(payload, payload.index("{", at))
    members = {str(m.get("id")): str(m.get("name")).strip()
               for m in (rg.get("data") or {}).get("members") or [] if m.get("name")}
    if not members:
        raise ValueError("공격대 데이터에 등록된 인원이 없습니다")
    presets = sorted(rg.get("presets") or [], key=lambda p: p.get("sortOrder") or 0)
    pdata = (presets[0].get("data") or {}) if presets else {}
    placed_in = lambda size: [members[str(c)] for party in pdata.get(f"raid{size}") or [] for c in party or []
                              if c is not None and str(c) in members]
    size = pdata.get("currentRaidSize")
    placed = placed_in(size) if size else []
    if not placed:                              # 현재 규모 편성표가 비어 있으면 가장 많이 채워진 편성표
        size, placed = max(((n, placed_in(n)) for n in (40, 25, 20, 10, 5)), key=lambda x: len(x[1]))
    all_names = list(dict.fromkeys(members.values()))
    names = list(dict.fromkeys(placed)) or all_names
    return {"names": names, "bench": [n for n in all_names if n not in names], "size": size if placed else None,
            "title": rg.get("name"), "updated_at": rg.get("updatedAt")}


def _view(ros: dict, cfg: dict) -> dict:
    """화면·조회에 쓸 명단. split_bench 가 꺼져 있으면(기본) 예비를 본명단에 합쳐 한 묶음으로 돌려준다.

    보관 파일(state.json)에는 forg.gg 에서 읽은 배치 구분을 그대로 두므로, 설정만 바꾸면 다시 나눌 수 있다.
    편성표에서 어떤 규모(10인/20인) 화면을 보고 저장했는지에 따라 본명단이 바뀌는 문제를 피하려는 것이다."""
    if (cfg.get("roster") or {}).get("split_bench") or not ros.get("names"):
        return ros
    out = dict(ros)
    out["names"] = list(dict.fromkeys(list(ros.get("names") or []) + list(ros.get("bench") or [])))
    out["bench"] = []
    out["size"] = None                          # '몇 인 중 몇 자리 비어 있음' 은 편성표 기준일 때만 뜻이 있다
    return out


def refresh(cfg: dict) -> dict:
    """forg.gg 에서 명단을 읽어 보관한다. 실패해도 예외를 내지 않고 보관본으로 넘어간다."""
    url = ((cfg.get("roster") or {}).get("forg_url") or "").strip()
    if not url:
        return current(cfg)
    try:
        r = requests.get(url, timeout=30, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
        r.raise_for_status()
        got = parse_forg(r.content.decode("utf-8", errors="replace"))
    except Exception as e:                      # 네트워크·차단·구조 변경 무엇이든 보관본으로
        print(f"::warning::forg.gg 명단을 읽지 못했습니다 — 보관된 명단을 씁니다: {e}")
        return current(cfg)
    tz = timezone(timedelta(hours=cfg["week"]["utc_offset_hours"]))
    got.update({"source": "forg", "url": url, "read_at": datetime.now(tz).strftime("%Y-%m-%d %H:%M")})
    st = load_state()
    old = st.get("roster") or {}
    if any(old.get(k) != got[k] for k in ("names", "bench", "updated_at")):
        st["roster"] = got                     # 내용이 바뀌었을 때만 저장(쓸데없는 커밋 방지)
        C.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    view = _view(got, cfg)
    if view["bench"] or (cfg.get("roster") or {}).get("split_bench"):
        print(f"forg.gg 명단: 본명단 {len(view['names'])}명, 예비 {len(view['bench'])}명 확인")
    else:
        print(f"forg.gg 명단: 등록 인원 {len(view['names'])}명 확인 (본명단/예비 구분 없음)")
    return view


def current(cfg: dict) -> dict:
    """지금 쓸 명단(조회 없이). 없으면 {"names": []}."""
    saved = load_state().get("roster") or {}
    if saved.get("names"):
        return _view(saved, cfg)
    clean = lambda xs: [str(n).strip() for n in xs or [] if str(n).strip()]
    members = clean((cfg.get("roster") or {}).get("members"))
    if members:
        return _view({"names": members, "bench": [n for n in clean((cfg.get("roster") or {}).get("bench")) if n not in members],
                      "size": (cfg.get("roster") or {}).get("size"),
                      "source": "config", "url": (cfg.get("roster") or {}).get("forg_url")}, cfg)
    return {"names": [], "bench": []}
