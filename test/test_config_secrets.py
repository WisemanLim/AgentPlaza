"""local 외 환경은 공개된 기본 시크릿으로 기동하지 않는다."""
import pytest
from pydantic import ValidationError

from app.core.config import Settings

GOOD = {"jwt_secret": "x" * 40, "runtime_token": "y" * 40, "secrets_master_key": "", "agent_key_secret": ""}


def test_local_allows_defaults():
    assert Settings(app_env="local", jwt_secret="CHANGE_ME").jwt_secret == "CHANGE_ME"


def test_prod_accepts_injected_secrets():
    assert Settings(app_env="prod", **GOOD).app_env == "prod"


@pytest.mark.parametrize("override", [
    {"jwt_secret": "CHANGE_ME"},
    {"jwt_secret": ""},
    {"jwt_secret": "local-anything"},
    {"runtime_token": "CHANGE_ME"},
    {"secrets_master_key": "CHANGE_ME"},
])
@pytest.mark.parametrize("env", ["prod", "staging"])
def test_non_local_refuses_public_defaults(env, override):
    with pytest.raises(ValidationError) as e:
        Settings(app_env=env, **{**GOOD, **override})
    assert next(iter(override)).upper() in str(e.value)
