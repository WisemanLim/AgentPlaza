"""애드온 신뢰 경계 회귀: 자격 증명 전달 · 이미지 라벨 · forwardAuth · 게이트웨이 우회 · 예약 환경변수 · 공급망 강제 · 롤백 키."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db as appdb
from app.agentspec import generator as gen
from app.agentspec.validate import validate_manifest
from app.core.config import settings
from app.main import app as platform
from app.models import ApiKey, Setting
from app.orchestrator import executor
from app.registry import pipeline
from app.services import registry
from app.supplychain import trust
from helpers import PROXY, auth, load_template_app, make_user
from test_e6_registry import agent_zip, install, rt, serve  # noqa: F401 — rt 는 픽스처

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def agents(tmp_path, monkeypatch):
    """플랫폼에 설치된 것처럼(PLAZA_API_URL 주입) 띄운 app·hitl 에이전트."""
    monkeypatch.setenv("PLAZA_API_URL", "http://api:8000")
    apps = {}
    for aid, type_ in (("board", "app"), ("ops", "hitl")):
        apps[aid], m = load_template_app(tmp_path, type_, aid, monkeypatch, registry.agent_key(aid))
        with appdb.SessionLocal() as s:
            registry.register(s, m, endpoint=f"http://{aid}.test", status="healthy")
        executor.register_app(f"http://{aid}.test", apps[aid])
    yield apps
    executor.clear_apps()


@pytest.fixture
def runtime_service(monkeypatch):
    monkeypatch.setenv("RUNTIME_TOKEN", "runtime-own-token")
    monkeypatch.syspath_prepend(str(ROOT / "app" / "runtime"))
    spec = importlib.util.spec_from_file_location("runtime_service", ROOT / "runtime" / "service.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("lint", None)


# ---------------- 1 세션 쿠키 ----------------

def test_proxy_strips_user_credentials_before_agent(client, sup_token, agents):
    """Traefik 은 authResponseHeaders 에 있고 인증 응답에 없는 헤더를 요청에서 지운다 — 두 조건을 함께 고정한다."""
    labels = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["api"]["labels"]
    mw = "traefik.http.middlewares."
    assert labels[mw + "plaza-auth.chain.middlewares"] == "plaza-forward-token,plaza-forward"
    assert {"Cookie", "Authorization"} <= set(labels[mw + "plaza-forward.forwardauth.authResponseHeaders"].split(","))
    assert labels[mw + "plaza-forward.forwardauth.authResponseHeadersRegex"] == "^X-Plaza-"
    res = client.get("/api/auth/forward", headers={"X-Forwarded-Uri": "/a/board/ui/", **PROXY, **auth(sup_token)})
    assert res.status_code == 200
    assert not {"cookie", "authorization", "x-plaza-forward-token"} & set(res.headers)


# ---------------- 2 이미지 라벨 ----------------

@pytest.mark.parametrize("label", ["traefik.http.routers.x.rule", "Traefik.enable", "agentplaza.project"])
def test_reserved_image_labels_rejected(runtime_service, tmp_path, monkeypatch, label):
    w = tmp_path / "installed" / "board" / "1.0.0"
    w.mkdir(parents=True)
    (w / "compose.plaza.yaml").write_text("{}")
    doc = gen.compose_for(gen.build_manifest("board", "Board", "service"), federated=True, network="n")
    labels, calls = {"org.opencontainers.image.title": "ok"}, []

    def sh(*args, timeout=900):
        calls.append(args)
        if args[:3] == ("docker", "image", "inspect"):
            return json.dumps(labels)
        return json.dumps(doc) if "config" in args else ""
    monkeypatch.setattr(runtime_service, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runtime_service, "sh", sh)
    body = {"agent_id": "board", "version": "1.0.0"}
    assert runtime_service.do_build(body)["ok"] and runtime_service.do_up(body)["ok"]
    labels[label] = "x"
    calls.clear()
    for op in (runtime_service.do_build, runtime_service.do_up):
        with pytest.raises(runtime_service.Fail, match="reserved image label"):
            op(body)
    assert not any("up" in c for c in calls)  # 기동 전에 거부


def test_up_rebuilds_missing_image_before_label_check(runtime_service, tmp_path, monkeypatch):
    """롤백: down --rmi 가 이전 버전 이미지를 지웠어도 다시 빌드하고, 검사를 거친 뒤 기동한다."""
    w = tmp_path / "installed" / "board" / "1.0.0"
    w.mkdir(parents=True)
    (w / "compose.plaza.yaml").write_text("{}")
    doc = gen.compose_for(gen.build_manifest("board", "Board", "service"), federated=True, network="n")
    ops = []

    def sh(*args, timeout=900):
        ops.extend(op for op in ("inspect", "build", "up") if op in args and args[1] != "network")
        if args[:3] == ("docker", "image", "inspect"):
            if "build" not in ops:
                raise runtime_service.Fail("No such image", 500)
            return "null"
        return json.dumps(doc) if "config" in args else ""
    monkeypatch.setattr(runtime_service, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runtime_service, "sh", sh)
    assert runtime_service.do_up({"agent_id": "board", "version": "1.0.0"})["ok"]
    assert ops == ["inspect", "build", "inspect", "up"]


def test_platform_router_name_reserved(client, sup_token, rt):  # noqa: F811
    assert "예약된 내장 id" in install(client, sup_token, agent_zip("plaza"))["error"]


# ---------------- 3 forwardAuth ----------------

def test_forward_auth_only_for_proxy(client, sup_token, agents, monkeypatch):
    uri = {"X-Forwarded-Uri": "/a/board/ui/", **auth(sup_token)}
    for extra in ({}, {"X-Plaza-Forward-Token": "wrong"}):
        res = client.get("/api/auth/forward", headers=uri | extra)
        assert res.status_code == 403 and "x-api-key" not in res.headers
    res = client.get("/api/auth/forward", headers=uri | PROXY)
    assert res.status_code == 200 and res.headers["x-api-key"] == registry.agent_key("board")
    monkeypatch.setattr(settings, "forward_auth_token", "")
    assert client.get("/api/auth/forward", headers=uri | {"X-Plaza-Forward-Token": ""}).status_code == 403


# ---------------- 4 게이트웨이 우회 ----------------

@pytest.mark.parametrize("path", ["/a/ops/api/invoke/execute_action", "/a/ops/ui/api/invoke/execute_action",
                                  "/a/ops//api/%69nvoke/execute_action", "/a/ops/x/../api/invoke/execute_action"])
def test_forward_auth_refuses_direct_invoke(client, sup_token, agents, path):
    h = {"X-Forwarded-Uri": path, **PROXY, **auth(sup_token)}
    assert client.get("/api/auth/forward", headers=h).status_code == 403
    assert client.get("/api/auth/forward", headers=h | {"X-Forwarded-Uri": "/a/ops/api/capabilities"}).status_code == 200


@pytest.mark.parametrize("prefix", ["/a/{}/api/invoke/", "/a/{}/ui/api/invoke/"])
def test_rest_invoke_is_governed_and_audited(client, sup_token, agents, prefix):
    h = auth(sup_token)
    board, ops = prefix.format("board") + "manage", prefix.format("ops") + "execute_action"
    assert client.post(board, json={"action": "create", "title": "t"}, headers=h).json()["result"]["id"] == 1
    listed = client.post(board, json={"action": "list"})  # 세션 쿠키만(Addon 화면)
    assert listed.status_code == 200 and listed.json()["result"][0]["title"] == "t"
    ev = client.get("/api/audit?action=tool.call", headers=h).json()
    assert ev[0]["agent_id"] == "board" and ev[0]["detail"]["channel"] == "rest"
    res = client.post(ops, json={"action": "restart"}, headers=h | {"x-plaza-approval-id": "made-up"})
    assert res.status_code == 403 and "승인" in res.json()["detail"]
    assert client.get("/api/audit?action=tool.approval_bypass_blocked", headers=h).json()[0]["detail"]["channel"] == "rest"
    client.put("/api/policy", json={"guardrails": {"tool_denylist": ["board.*"]}}, headers=h)
    assert client.post(board, json={"action": "list"}, headers=h).status_code == 403
    client.cookies.clear()
    assert client.post(board, json={"action": "list"}).status_code == 401


def test_rest_invoke_scope_and_errors(client, sup_token, agents):
    h = auth(sup_token)
    key = client.post("/api/api-keys", json={"name": "k", "agents": ["other"]}, headers=h).json()["key"]
    url = "/a/board/api/invoke/"
    assert client.post(url + "manage", json={"action": "list"}, headers={"x-api-key": key}).status_code == 403
    assert client.post(url + "nope", json={}, headers=h).status_code == 404
    assert client.post(url + "manage", json={"action": "nope"}, headers=h).status_code == 422
    assert client.post(url + "manage", json={"action": "get", "id": 9}, headers=h).json() == {"detail": "not found"}
    assert client.post(url + "manage", content=b"[1]", headers=h).status_code == 400


def test_a2a_proxy_applies_approval(client, sup_token, agents):
    """에이전트 코드가 승인 여부를 확인하지 않아도 게이트웨이가 막는다."""
    def send(agent="ops", **msg):
        return client.post(f"/a/{agent}/a2a", headers=auth(sup_token) | {"A2A-Version": "1.0"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {"messageId": "m1", "role": "ROLE_USER", **msg}}})
    call = {"capability": "execute_action", "args": {"action": "restart"}}
    for msg in ({"parts": [{"data": call}]}, {"parts": [{"text": json.dumps(call)}]},
                {"parts": [{"text": "restart"}], "metadata": {"skill": "execute_action"}}):
        res = send(**msg)
        assert res.status_code == 403 and res.json()["error"]["code"] == -32003, res.text
    ok = send("board", parts=[{"data": {"capability": "manage", "args": {"action": "list"}}}])
    assert ok.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert send(parts="x").status_code == 400 and client.post("/a/ops/a2a", content=b"{", headers=auth(sup_token)).status_code == 400


def test_sdk_requires_gateway_proof_on_platform(agents):
    """에이전트 키만으로는(프록시가 주입한 경우) 실행할 수 없고, 증표는 본문·승인 ID·시각에 묶인다."""
    from agentplaza_sdk import proof
    key, c = registry.agent_key("ops"), TestClient(agents["ops"])
    body = b'{"action": "restart"}'
    h = {"x-api-key": key, "x-plaza-approval-id": "ap-1", "content-type": "application/json"}
    post = lambda headers, content=body: c.post("/api/invoke/execute_action", content=content, headers=headers).status_code  # noqa: E731
    assert post(h) == 403
    good = h | {proof.HEADER: proof.sign(key, "execute_action", body, h)}
    assert post(good) == 200
    assert post(good | {"x-plaza-approval-id": "ap-2"}) == 403
    assert post(good, b'{"action": "drop"}') == 403
    assert post(h | {proof.HEADER: proof.sign(key, "execute_action", body, h, ts=1)}) == 403
    assert post(h | {proof.HEADER: "x.y"}) == 403


# ---------------- 5 예약 환경변수 ----------------

@pytest.mark.parametrize("field", ["required", "optional", "secretRefs"])
@pytest.mark.parametrize("name", ["RUNTIME_TOKEN", "AGENT_API_KEY", "LLM_API_KEY", "PLAZA_API_URL"])
def test_reserved_env_names_rejected(field, name):
    m = gen.build_manifest("envx", "Env", "service")
    m["spec"]["env"][field] = ["MY_SETTING", name]
    assert validate_manifest(m) == [f"spec.env: 예약된 환경변수 / reserved: ['{name}']"]


def test_runtime_children_do_not_inherit_token(runtime_service):
    out = runtime_service.sh(sys.executable, "-c", "import os, json; print(json.dumps(dict(os.environ)))")
    assert runtime_service.TOKEN == "runtime-own-token" and "runtime-own-token" not in out


# ---------------- 6 공급망 강제 ----------------

@pytest.mark.parametrize("env", [{"supply_chain_enforce": True}, {"app_env": "prod"}], ids=["default", "prod"])
def test_supply_chain_enforced(client, sup_token, rt, monkeypatch, env):  # noqa: F811
    with appdb.SessionLocal() as s:  # 예전 버전이 저장해 둔 값
        s.merge(Setting(key=trust.POLICY_KEY, value=dict(trust.DEFAULT_POLICY)))
        s.commit()
    for k, v in env.items():
        monkeypatch.setattr(settings, k, v)
    h = auth(sup_token)
    p = client.get("/api/trust/policy", headers=h).json()
    assert p["require_signature"] is True and p["block_unscanned"] is True
    assert client.put("/api/trust/policy", json={"require_signature": False}, headers=h).status_code == 422
    assert client.put("/api/trust/policy", json={"block_severity": "HIGH"}, headers=h).status_code == 200
    monkeypatch.setattr(trust.tools, "syft_sbom", lambda d: {})
    monkeypatch.setattr(trust.tools, "trivy_scan", lambda d: {"status": "unscanned", "reason": "no db", "findings": [],
                                                             **dict.fromkeys(("critical", "high", "medium", "low"), 0)})
    st = install(client, sup_token, agent_zip("unsigned"))
    assert st["status"] == "failed" and st["step"] == 3 and rt.calls == []


def test_supply_chain_default_is_enforced():
    assert type(settings).model_fields["supply_chain_enforce"].default is True


# ---------------- 7 롤백과 게이트웨이 키 ----------------

@pytest.fixture
def scanned(monkeypatch):
    """이 절은 키 수명만 본다 — syft·trivy 실행 파일 없이도 돌게 스캔 결과를 주입한다."""
    monkeypatch.setattr(trust.tools, "syft_sbom", lambda d: {})
    monkeypatch.setattr(trust.tools, "trivy_scan", lambda d: {"status": "scanned", "findings": [],
                                                             **dict.fromkeys(("critical", "high", "medium", "low"), 0)})


def _env_key(aid, ver):
    text = (Path(settings.data_dir) / "installed" / aid / ver / ".env").read_text()
    return next(ln.split("=", 1)[1] for ln in text.splitlines() if ln.startswith("LLM_API_KEY="))


def _active(aid):
    with appdb.SessionLocal() as s:
        return len(list(s.execute(select(ApiKey).where(ApiKey.name == f"agent:{aid}", ApiKey.revoked_at.is_(None))).scalars()))


def _llm_ok(key):
    return TestClient(platform).get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 200


def test_rolled_back_version_keeps_working_llm_key(client, sup_token, rt, scanned, tmp_path, monkeypatch):  # noqa: F811
    serve(tmp_path, monkeypatch, "vk")
    assert install(client, sup_token, agent_zip("vk"))["status"] == "succeeded"
    old = _env_key("vk", "0.1.0")
    healthy = pipeline.wait_healthy
    seen = []

    async def unhealthy(endpoint, timeout):
        seen.append(_env_key("vk", "0.2.0"))
        return False
    monkeypatch.setattr(pipeline, "wait_healthy", unhealthy)
    assert install(client, sup_token, agent_zip("vk", version="0.2.0"))["status"] == "rolled_back"
    assert _env_key("vk", "0.1.0") == old and _llm_ok(old)
    assert not _llm_ok(seen[0]) and _active("vk") == 1  # 실패한 버전의 키는 남지 않는다
    monkeypatch.setattr(pipeline, "wait_healthy", healthy)
    assert install(client, sup_token, agent_zip("vk", version="0.3.0"))["status"] == "succeeded"
    assert not _llm_ok(old) and _llm_ok(_env_key("vk", "0.3.0")) and _active("vk") == 1  # 성공하면 이전 키 폐기


def test_failed_key_rotation_keeps_running_key(client, sup_token, rt, scanned, tmp_path, monkeypatch):  # noqa: F811
    serve(tmp_path, monkeypatch, "rk")
    assert install(client, sup_token, agent_zip("rk"))["status"] == "succeeded"
    old = _env_key("rk", "0.1.0")
    rt.fail.add(("up", "rk"))
    assert client.post("/api/agents/rk/rotate-key", headers=auth(sup_token)).status_code >= 400
    assert _llm_ok(old)
    rt.fail.clear()
    assert client.post("/api/agents/rk/rotate-key", headers=auth(sup_token)).status_code == 200
    assert not _llm_ok(old) and _active("rk") == 1
