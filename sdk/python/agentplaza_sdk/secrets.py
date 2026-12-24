"""시크릿 조회 (D9-04). 에이전트는 시크릿을 파일·이미지에 두지 않는다.

- 단독 실행(M1): 같은 이름의 환경변수(.env) 를 쓴다.
- 플랫폼 설치(M2·M3): PLAZA_API_URL 의 /api/agent/secrets 에서 자기 키(AGENT_API_KEY)로 꺼낸다. 30초 캐시 —
  콘솔에서 회전하면 재시작 없이 다음 조회부터 새 값이다.
- 꺼낸 값은 이 프로세스 로그에서 [REDACTED] 로 가린다.
"""
import logging
import os
import time

import httpx


class _Mask(logging.Filter):
    def __init__(self, values: set[str]):
        super().__init__()
        self.values = values

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except (TypeError, ValueError):
            return True
        for v in self.values:
            if v and v in msg:
                msg = msg.replace(v, "[REDACTED]")
                record.msg, record.args = msg, ()
        return True


class SecretStore:
    def __init__(self, agent_id: str, ttl: float = 30.0):
        self.agent_id, self.ttl = agent_id, ttl
        self._values: dict[str, str] = {}
        self._at = -1e9
        self._seen: set[str] = set()
        mask = _Mask(self._seen)
        for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).addFilter(mask)

    def _fetch(self) -> None:
        url, key = os.environ.get("PLAZA_API_URL", ""), os.environ.get("AGENT_API_KEY", "")
        self._at = time.monotonic()
        if not url or not key:
            self._values = {}
            return
        res = httpx.get(f"{url.rstrip('/')}/api/agent/secrets", timeout=5,
                        headers={"x-plaza-agent": self.agent_id, "x-api-key": key})
        res.raise_for_status()
        self._values = {k: str(v) for k, v in res.json().items()}
        self._seen.update(v for v in self._values.values() if len(v) >= 4)

    def get(self, name: str, default: str | None = None) -> str | None:
        if os.environ.get(name):
            self._seen.add(os.environ[name])
            return os.environ[name]
        if time.monotonic() - self._at > self.ttl:
            self._fetch()
        return self._values.get(name, default)
