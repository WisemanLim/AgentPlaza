"""시크릿 저장소 (D9-04): AES-256-GCM 암호문만 DB 에 둔다. 원문은 응답·원장·로그에 남기지 않는다.

- 마스터 키: SECRETS_MASTER_KEY(base64 32바이트). 비우면 JWT_SECRET 에서 HKDF 로 파생(로컬 전용 — 운영은 주입).
- AAD = "scope/name" — 암호문을 다른 이름으로 옮겨 붙여도 복호화되지 않는다.
- 에이전트는 시크릿을 파일·env 로 받지 않고, 실행 중 플랫폼에서 자기 키로 꺼내 간다(pull, /api/agent/secrets).
  read_only 컨테이너 + runtime 서비스(docker-in-docker) 구조에서는 compose file/environment 시크릿을 쓸 수 없다.
- 로그 마스킹: 복호화·저장한 값과 잘 알려진 키 형식(ap_sk_·ak_·sk-·JWT·PEM 비밀키)을 [REDACTED] 로 바꾸는 logging.Filter.
"""
import base64
import logging
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db import utcnow
from app.models import Secret

NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
SCOPE = re.compile(r"^(global|market|notify|agent:[a-z][a-z0-9-]{0,62}|link:[a-z][a-z0-9-]{0,62}|registry:[a-z0-9][a-z0-9-]{0,39}"
                   r"|channel:[a-z0-9][a-z0-9-]{0,39})$")
PATTERNS = [re.compile(p) for p in (
    r"ap_sk_[A-Za-z0-9_\-]{8,}", r"\bak_[0-9a-f]{40}\b", r"\bsk-[A-Za-z0-9_\-]{16,}",
    r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")]
_known: set[str] = set()  # 마스킹 대상 원문(프로세스 메모리, 4자 이상)


class SecretError(ValueError):
    pass


def _key() -> bytes:
    """base64 32바이트면 그대로, 아니면(빈 값·임의 문자열) HKDF 로 파생한다."""
    seed = (settings.secrets_master_key or settings.jwt_secret).encode()
    try:
        raw = base64.b64decode(seed, validate=True)
        if len(raw) == 32:
            return raw
    except ValueError:
        pass
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"agentplaza-secrets", info=b"v1").derive(seed)


def remember(value: str) -> None:
    if value and len(value) >= 4:
        _known.add(value)


def redact(text: str) -> str:
    if not text:
        return text
    for v in sorted(_known, key=len, reverse=True):
        if v in text:
            text = text.replace(v, "[REDACTED]")
    for p in PATTERNS:
        text = p.sub("[REDACTED]", text)
    return text


def encrypt(scope: str, name: str, value: str) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, value.encode(), f"{scope}/{name}".encode())
    return base64.b64encode(nonce + ct).decode()


def decrypt(scope: str, name: str, token: str) -> str:
    raw = base64.b64decode(token)
    value = AESGCM(_key()).decrypt(raw[:12], raw[12:], f"{scope}/{name}".encode()).decode()
    remember(value)
    return value


def put(db: Session, scope: str, name: str, value: str, actor: str, *, commit: bool = True) -> Secret:
    if not SCOPE.match(scope) or not NAME.match(name):
        raise SecretError("scope ∈ global|agent:<id>|link:<id>, name = 대문자·숫자·_ / invalid scope or name")
    if not value:
        raise SecretError("빈 값 / empty value")
    row = db.execute(select(Secret).where(Secret.scope == scope, Secret.name == name)).scalar_one_or_none()
    if row is None:
        row = Secret(scope=scope, name=name, version=0, created_by=actor)
        db.add(row)
    row.ciphertext = encrypt(scope, name, value)
    row.version = (row.version or 0) + 1
    row.updated_at = utcnow()
    remember(value)
    if commit:
        db.commit()
    return row


def get(db: Session, scope: str, name: str) -> str | None:
    row = db.execute(select(Secret).where(Secret.scope == scope, Secret.name == name)).scalar_one_or_none()
    return decrypt(scope, name, row.ciphertext) if row else None


def values(db: Session, scope: str, names: list[str] | None = None) -> dict[str, str]:
    q = select(Secret).where(Secret.scope == scope)
    if names is not None:
        q = q.where(Secret.name.in_(names))
    return {r.name: decrypt(r.scope, r.name, r.ciphertext) for r in db.execute(q).scalars()}


def names(db: Session, scope: str) -> set[str]:
    return set(db.execute(select(Secret.name).where(Secret.scope == scope)).scalars())


def delete(db: Session, scope: str, name: str | None = None, *, commit: bool = True) -> int:
    q = select(Secret).where(Secret.scope == scope)
    if name:
        q = q.where(Secret.name == name)
    rows = list(db.execute(q).scalars())
    for r in rows:
        db.delete(r)
    if commit:
        db.commit()
    return len(rows)


def meta(r: Secret) -> dict:
    """목록·응답용 — 원문·암호문을 내보내지 않는다."""
    return {"scope": r.scope, "name": r.name, "version": r.version, "created_by": r.created_by,
            "created_at": r.created_at, "updated_at": r.updated_at}


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except (TypeError, ValueError):
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def install_log_filter() -> None:
    """루트·uvicorn 로거의 모든 핸들러에 마스킹 필터를 단다(중복 설치 방지)."""
    f = RedactFilter()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "app"):
        lg = logging.getLogger(name)
        for h in lg.handlers:
            if not any(isinstance(x, RedactFilter) for x in h.filters):
                h.addFilter(f)
        if not any(isinstance(x, RedactFilter) for x in lg.filters):
            lg.addFilter(f)
