"""데이터셋을 한 장짜리 정적 HTML(site/index.html)로 만든다. 외부 라이브러리나 CDN을 쓰지 않는다."""
from __future__ import annotations

import json
from pathlib import Path

from . import config as C


def build_site(ds: dict, site_dir: str) -> Path:
    out = C.ROOT / site_dir
    out.mkdir(parents=True, exist_ok=True)
    tpl = (Path(__file__).parent / "template.html").read_text(encoding="utf-8")
    cand = ds.get("candidates")
    main = {k: v for k, v in ds.items() if k != "candidates"}       # 규칙 후보는 별도 화면(rules.html)으로
    payload = json.dumps(main, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = tpl.replace("/*__DATA__*/null", payload)
    path = out / "index.html"
    path.write_text(html, encoding="utf-8")
    (out / ".nojekyll").touch()
    from .metrics import write_csv
    write_csv(ds, out / "data", excel=False)                     # site/data/*.csv
    (out / "data" / "dataset.json").write_text(payload, encoding="utf-8")
    if cand is not None:
        page = (Path(__file__).parent / "rules_page.html").read_text(encoding="utf-8")
        cjson = json.dumps(cand, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        (out / "rules.html").write_text(page.replace("/*__CAND__*/null", cjson), encoding="utf-8")
    return path
