"""만든 페이지를 GitHub Pages 저장소 폴더로 복사하고 git push 한다."""
from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import config as C


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def publish(cfg: dict) -> None:
    p = cfg["publish"]
    repo = Path(p["repo_dir"]).expanduser()
    if not (repo / ".git").exists():
        raise SystemExit(f"publish.repo_dir 가 git 저장소가 아닙니다: {repo}")
    dest = repo / p["subdir"] if p.get("subdir") else repo
    dest.mkdir(parents=True, exist_ok=True)
    src = C.ROOT / cfg["outputs"]["site_dir"] / "index.html"
    shutil.copy2(src, dest / "index.html")
    (dest / ".nojekyll").touch()
    _git(repo, "add", "-A")
    if not _git(repo, "status", "--porcelain").stdout.strip():
        print("  변경 사항이 없어 올리지 않았습니다.")
        return
    r = _git(repo, "commit", "-m", f"대시보드 갱신 {datetime.now():%Y-%m-%d %H:%M}")
    if r.returncode != 0:
        raise SystemExit("git commit 실패:\n" + r.stderr)
    r = _git(repo, "push", "origin", p["branch"])
    if r.returncode != 0:
        raise SystemExit("git push 실패:\n" + r.stderr)
    print("  업로드 완료. 페이지 반영까지 1~2분 걸릴 수 있습니다.")
