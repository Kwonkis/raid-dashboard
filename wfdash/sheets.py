"""구글 시트에 집계 표를 기록한다.

- 이름이 data_ 로 시작하는 탭만 통째로 덮어쓴다.
- 운영진 메모 탭은 없을 때 한 번 만들기만 하고, 그 뒤로는 절대 건드리지 않는다.
"""
from __future__ import annotations

import os

from . import config as C
from .metrics import tables

NOTES_HEADER = ["주차", "캐릭터", "네임드", "메모", "작성자", "작성일"]


def push(ds: dict, cfg: dict) -> None:
    try:
        import gspread
    except ImportError:
        raise SystemExit("gspread 가 설치되어 있지 않습니다:  pip install gspread")
    key_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    key_file = C.ROOT / os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    if key_json:
        import json
        gc = gspread.service_account_from_dict(json.loads(key_json))
    elif key_file.exists():
        gc = gspread.service_account(filename=str(key_file))
    else:
        raise SystemExit("구글 서비스 계정 키가 없습니다 (비밀값 GOOGLE_SERVICE_ACCOUNT_JSON 또는 service_account.json).")
    sh = gc.open_by_key(cfg["sheets"]["spreadsheet_id"])
    existing = {ws.title: ws for ws in sh.worksheets()}

    notes = cfg["sheets"]["notes_tab"]
    if notes not in existing:
        ws = sh.add_worksheet(title=notes, rows=200, cols=len(NOTES_HEADER))
        ws.update(values=[NOTES_HEADER], range_name="A1")
        ws.freeze(rows=1)
        print(f"  '{notes}' 탭을 만들었습니다. 이 탭은 스크립트가 다시 건드리지 않습니다.")

    for title, rows in tables(ds).items():
        rows = [["" if v is None else v for v in r] for r in rows]
        ws = existing.get(title) or sh.add_worksheet(title=title, rows=len(rows) + 10, cols=len(rows[0]))
        ws.clear()
        ws.resize(rows=len(rows) + 10, cols=len(rows[0]))   # 표가 시트 크기를 넘지 않게
        ws.update(values=rows, range_name="A1")
        ws.freeze(rows=1)
        print(f"  {title}: {len(rows) - 1}행 기록")
