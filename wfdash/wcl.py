"""Warcraft Logs v2 (GraphQL) 클라이언트 — 포에버 호스트용.

공개 로그만 다루므로 client-credentials 방식만 쓴다.
"""
from __future__ import annotations

import json
import os
import time

import requests

from .config import ROOT


class WCLError(RuntimeError):
    pass


class WCLPointsError(WCLError):
    """시간당 사용량(포인트) 소진. 1시간 안에 저절로 풀린다."""


class WCL:
    def __init__(self, host: str, client_id: str | None = None, client_secret: str | None = None):
        self.host = host
        self.client_id = client_id or os.environ.get("WCL_CLIENT_ID", "")
        self.client_secret = client_secret or os.environ.get("WCL_CLIENT_SECRET", "")
        if not self.client_id or not self.client_secret:
            raise WCLError(
                ".env 에 WCL_CLIENT_ID / WCL_CLIENT_SECRET 가 없습니다. "
                f"https://{host}/api/clients 에서 클라이언트를 만든 뒤 채워 주세요."
            )
        self._token: str | None = None
        self._token_file = ROOT / ".cache" / "token.json"
        self.session = requests.Session()
        self.points_spent = None

    # ---- 인증 -------------------------------------------------------------
    def token(self, force: bool = False) -> str:
        if self._token and not force:
            return self._token
        if not force and self._token_file.exists():
            try:
                saved = json.loads(self._token_file.read_text())
                if saved.get("host") == self.host and saved.get("expires_at", 0) > time.time() + 300:
                    self._token = saved["access_token"]
                    return self._token
            except (ValueError, KeyError):
                pass
        r = self.session.post(
            f"https://{self.host}/oauth/token",
            data={"grant_type": "client_credentials"},
            auth=(self.client_id, self.client_secret),
            timeout=30,
        )
        if r.status_code != 200:
            raise WCLError(f"토큰 발급 실패 (HTTP {r.status_code}). 클라이언트 ID/시크릿을 확인하세요.")
        body = r.json()
        self._token = body["access_token"]
        self._token_file.parent.mkdir(parents=True, exist_ok=True)
        self._token_file.write_text(json.dumps({
            "host": self.host,
            "access_token": self._token,
            "expires_at": time.time() + int(body.get("expires_in", 3600)),
        }))
        return self._token

    # ---- 질의 -------------------------------------------------------------
    def query(self, q: str, variables: dict | None = None, tolerate: bool = False):
        """GraphQL 질의. (data, errors) 를 돌려준다.

        tolerate=False 이면 errors 가 있을 때 예외를 던진다.
        tolerate=True 이면 부분 실패(예: 랭킹 미제공)를 그대로 돌려준다.
        """
        url = f"https://{self.host}/api/v2/client"
        for attempt in range(4):
            r = self.session.post(
                url,
                json={"query": q, "variables": variables or {}},
                headers={"Authorization": f"Bearer {self.token()}"},
                timeout=90,
            )
            if r.status_code == 401:
                text = r.text[:400]
                if "rate limit" in text.lower():
                    raise WCLError(
                        "API 키가 새 요청 한도에 등록되지 않았습니다. 와우로그(포에버) 프로필의 "
                        "Web API 항목에서 'Use New Limits' 를 누른 뒤 다시 실행하세요.\n서버 응답: " + text
                    )
                if attempt == 0:
                    self.token(force=True)
                    continue
                raise WCLError(f"인증 실패 (HTTP 401): {text}")
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "0")) or 60
                print(f"  요청 한도 초과. {wait}초 대기 후 재시도합니다...")
                time.sleep(min(wait, 900))
                continue
            if r.status_code >= 500:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise WCLError(f"API 오류 (HTTP {r.status_code}): {r.text[:400]}")
            body = r.json()
            errors = body.get("errors") or []
            if errors and not tolerate:
                msgs = "; ".join(str(e.get("message")) for e in errors[:3])
                if "points remaining" in msgs.lower():
                    raise WCLPointsError(f"와우로그 시간당 사용량을 모두 썼습니다: {msgs}")
                raise WCLError(f"GraphQL 오류: {msgs}")
            return body.get("data") or {}, errors
        raise WCLError("API 요청이 반복해서 실패했습니다. 잠시 후 다시 시도하세요.")

    def rate_limit(self) -> dict:
        data, _ = self.query("{ rateLimitData { limitPerHour pointsSpentThisHour pointsResetIn } }")
        return data.get("rateLimitData") or {}

    # ---- 이벤트 페이지 넘김 -------------------------------------------------
    def events(self, code: str, fight_ids: list[int], end_time: float, data_type: str,
               hostility: str = "Friendlies", filter_expr: str | None = None,
               max_pages: int = 40, resources: bool = False) -> list[dict]:
        """리포트의 이벤트를 끝까지 받아 온다. 시간은 리포트 시작 기준 ms."""
        q = """
        query($code:String,$fights:[Int],$start:Float,$end:Float,$filter:String){
          reportData{ report(code:$code){
            events(fightIDs:$fights, startTime:$start, endTime:$end, dataType:%s,
                   hostilityType:%s, filterExpression:$filter%s, limit:10000){
              data nextPageTimestamp
            } } } }""" % (data_type, hostility, ", includeResources:true" if resources else "")
        out: list[dict] = []
        start = 0.0
        for _ in range(max_pages):
            data, _ = self.query(q, {
                "code": code, "fights": fight_ids, "start": start, "end": end_time, "filter": filter_expr,
            })
            ev = (((data.get("reportData") or {}).get("report") or {}).get("events")) or {}
            out.extend(ev.get("data") or [])
            nxt = ev.get("nextPageTimestamp")
            if not nxt:
                break
            start = float(nxt)
        return out
