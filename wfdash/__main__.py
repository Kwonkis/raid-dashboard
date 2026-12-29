"""사용법:  python -m wfdash <명령>

  check            연결 점검 (API 키, 길드, 존 목록, 리포트 수)
  collect          길드 리포트 수집 (--refresh: 전부 다시 받기)
  spells <코드>    주문 ID 후보 목록 뽑기 (rules.yaml 작성용)
  build            지표 계산 → 웹페이지·CSV 생성
  sheets           구글 시트에 집계 표 기록
  publish          (PC에서 돌릴 때만) 웹페이지를 다른 저장소 폴더로 올리기
  discord          요약 이미지를 디스코드에 게시
  run              collect → build → sheets → discord (켜 둔 것만)
                   --refresh 전부 다시 받기 / --notify 디스코드 강제 게시
  demo             가짜 데이터로 화면 미리 보기 (site_demo/index.html)

GitHub Actions 에서는 .github/workflows/dashboard.yml 이 run 을 주기적으로 실행한다.
"""
from __future__ import annotations

import os
import sys

from . import config as C


def _gh(var: str, text: str) -> None:
    """GitHub Actions 의 출력/요약 파일에 한 줄 덧붙인다(PC에서는 아무 일도 안 함)."""
    path = os.environ.get(var)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _auto_site_url(cfg: dict) -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not cfg["outputs"].get("site_url") and "/" in repo:
        owner, name = repo.split("/", 1)
        host = f"{owner.lower()}.github.io"
        cfg["outputs"]["site_url"] = f"https://{host}/" if name.lower() == host else f"https://{host}/{name}/"


def main(argv: list[str]) -> None:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    from . import metrics, site

    if cmd == "demo":
        from . import mock, notify
        C.use_demo()
        cfg = C._merge(C.DEFAULTS, {"guild": {"id": 836455, "name": "슬기로운 포에버 생활", "faction": "얼라이언스"},
                                    "outputs": {"site_dir": "site_demo"}})
        mock.generate()
        ds = metrics.build_dataset(cfg, C.normalize_rules(mock.DEMO_RULES), demo=True)
        metrics.write_csv(ds)
        print("웹페이지:", site.build_site(ds, "site_demo"))
        C.OUT_DIR.mkdir(parents=True, exist_ok=True)
        notify.render_image(ds, C.OUT_DIR / "summary.png")
        print("요약 이미지:", C.OUT_DIR / "summary.png")
        return

    C.load_env()
    cfg, rules = C.load_config(), C.load_rules()
    _auto_site_url(cfg)
    from . import collect as col
    from . import notify
    hook = bool(os.environ.get("DISCORD_WEBHOOK_URL")) and cfg["discord"]["enabled"]

    def build():
        ds = metrics.build_dataset(cfg, rules)
        metrics.write_csv(ds)
        print("웹페이지:", site.build_site(ds, cfg["outputs"]["site_dir"]))
        unset = [r["label"] for g in rules.values() for r in g if not r["configured"] and not r.get("off")]
        if unset:
            print("  ※ 주문 ID가 비어 있는 규칙:", ", ".join(unset))
        return ds

    if cmd == "check":
        col.check(cfg)
    elif cmd == "collect":
        col.collect(cfg, rules, refresh="--refresh" in args)
    elif cmd == "spells":
        if not args:
            raise SystemExit("리포트 코드를 적어 주세요. 예: python -m wfdash spells aBcD1234")
        col.spells(cfg, args[0])
        _gh("GITHUB_STEP_SUMMARY", "```\n" + (C.OUT_DIR / f"spells_{args[0]}.txt").read_text(encoding="utf-8") + "\n```")
    elif cmd == "build":
        build()
    elif cmd == "sheets":
        from . import sheets
        sheets.push(metrics.build_dataset(cfg, rules), cfg)
    elif cmd == "publish":
        from . import publish
        publish.publish(cfg)
    elif cmd == "discord":
        ds = metrics.build_dataset(cfg, rules)
        fresh, stale = notify.due_reports(ds, cfg)
        notify.post(ds, cfg)
        notify.mark_notified(fresh + stale)
    elif cmd == "run":
        if os.environ.get("GITHUB_EVENT_NAME") == "push" and "--refresh" not in args:
            # 파일을 올려서 시작된 실행: 와우로그는 조회하지 않고(사용량 0) 받아 둔 기록으로 화면만 다시 만든다.
            print("파일 업로드로 시작된 실행 — 수집은 건너뛰고 화면만 다시 만듭니다. "
                  "새 규칙에 필요한 기록은 다음 정시 실행(매시 7분·37분)이나 'Run workflow'에서 받습니다.")
            new = []
        else:
            new = col.collect(cfg, rules, refresh="--refresh" in args)
        from . import roster
        roster.refresh(cfg)            # 고정 인원 명단(forg.gg). 와우로그 사용량과 무관하므로 매번 확인한다
        ds = build()
        if cfg["sheets"]["enabled"]:
            from . import sheets
            try:
                sheets.push(ds, cfg)
            except (Exception, SystemExit) as e:   # 시트 문제로 웹 게시까지 막히지 않게
                print(f"::warning::구글 시트 기록 실패: {e}")
        if cfg["publish"]["enabled"]:
            from . import publish
            publish.publish(cfg)
        fresh, stale = notify.due_reports(ds, cfg)
        notify.mark_notified(stale)                 # 오래된 리포트는 알림 없이 넘김(첫 실행 때 도배 방지)
        want = bool(fresh) or "--notify" in args
        if want and not hook:
            print("  디스코드 웹훅이 설정되지 않아 알림은 건너뜁니다.")
        elif want and "--defer-notify" in args:
            _gh("GITHUB_OUTPUT", "notify=true")     # Actions: 글꼴 설치 뒤 별도 단계에서 게시
        elif want:
            notify.post(ds, cfg)
            notify.mark_notified(fresh)
        _gh("GITHUB_OUTPUT", f"changed={'true' if new else 'false'}")
        _gh("GITHUB_STEP_SUMMARY", f"새로 받은 리포트 {len(new)}개 · 전투 {len(ds['fights'])}개 · "
                                   f"대시보드 {cfg['outputs'].get('site_url') or '(주소 미설정)'}")
    else:
        print(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as e:  # 사용자에게는 긴 오류 추적 대신 한 줄 안내
        from .wcl import WCLError
        if isinstance(e, WCLError):
            raise SystemExit(f"[와우로그] {e}")
        raise
