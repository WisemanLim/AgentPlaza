"""게이트웨이 호출 증표: 플랫폼만 만들 수 있는 짧은 수명의 서명. 에이전트 키를 대신 주입하는 프록시 경로와 구분하고,
승인 ID·사용자·본문이 게이트웨이가 보낸 그대로인지 확인한다. 키는 에이전트 내부 키(AGENT_API_KEY)."""
import hashlib
import hmac
import time

HEADER = "x-plaza-proof"
MAX_AGE = 60  # 초


def sign(key: str, verb: str, body: bytes, headers, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    msg = "\n".join([str(ts), verb, hashlib.sha256(body).hexdigest(),
                     *(headers.get(h, "") for h in ("x-plaza-user", "x-plaza-task", "x-plaza-approval-id"))])
    return f"{ts}.{hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()}"


def valid(key: str, verb: str, body: bytes, headers) -> bool:
    ts, given = headers.get(HEADER, "").partition(".")[0], headers.get(HEADER, "")
    return (ts.isascii() and ts.isdigit() and abs(time.time() - int(ts)) <= MAX_AGE
            and hmac.compare_digest(given.encode(), sign(key, verb, body, headers, int(ts)).encode()))
