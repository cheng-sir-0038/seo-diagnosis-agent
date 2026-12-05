from __future__ import annotations

import asyncio
import json
import stat

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, ConnectError, MockTransport, ReadTimeout, Response
from pydantic import SecretStr

from src.api.routes.workspace import sources
from src.core.config import Settings
from src.procurement_agent.taobao import TaobaoAffiliate


@pytest.mark.asyncio
async def test_saved_sources_enable_real_catalog_and_hide_keys(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(path))
    monkeypatch.delenv("TAOBAO_TBK_LOCAL_CATALOG", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.setattr(sources.settings, "taobao_tbk_local_catalog", False)
    app = FastAPI()
    app.include_router(sources.router, prefix="/api/v1")
    root = "/api/v1/workspace/sources"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        loaded = await http.get(root)
        initial = next(row for row in loaded.json() if row["id"] == "local_catalog")
        assert initial["mode"] == "disabled"
        credential = "isolated-test-key"
        saved = await http.patch(root + "/serper", json={"serper_api_key": credential})
        assert saved.status_code == 200 and credential not in saved.text
        invalid = await http.patch(root + "/serper", json={"database_url": credential})
        assert invalid.status_code == 422 and credential not in invalid.text

        saved = await http.patch(root + "/local_catalog", json={"taobao_tbk_local_catalog": True})
        assert saved.status_code == 200
        item = next(row for row in saved.json() if row["id"] == "local_catalog")
        assert item["mode"] == "disabled" and item["restart_required"]
        persisted = json.loads(path.read_text())
        assert persisted == {"taobao_tbk_local_catalog": True, "serper_api_key": credential}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

        restarted = Settings(_env_file=None)
        assert restarted.taobao_tbk_local_catalog is True
        provider = TaobaoAffiliate(
            restarted.taobao_tbk_app_key, restarted.taobao_tbk_app_secret,
            restarted.taobao_tbk_adzone_id, local_catalog=restarted.taobao_tbk_local_catalog,
        )
        result = await provider.search("200ml 纸杯", tmall_only=False)
        assert result["source"] == "local_product_catalog" and result["items"]

        monkeypatch.setenv("TAOBAO_TBK_LOCAL_CATALOG", "false")
        assert Settings(_env_file=None).taobao_tbk_local_catalog is False
        locked = await http.patch(root + "/local_catalog", json={"taobao_tbk_local_catalog": True})
        assert locked.status_code == 409


@pytest.mark.asyncio
async def test_optional_source_field_can_be_cleared_independently(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(path))
    for name in ("TAOBAO_TBK_APP_KEY", "TAOBAO_TBK_APP_SECRET", "TAOBAO_TBK_ADZONE_ID"):
        monkeypatch.delenv(name, raising=False)
    original = {
        "taobao_tbk_app_key": "test-app-key", "taobao_tbk_app_secret": "test-app-secret",
        "taobao_tbk_adzone_id": "test-placement",
    }
    path.write_text(json.dumps(original))
    monkeypatch.setattr(sources, "settings", Settings(_env_file=None))
    app = FastAPI()
    app.include_router(sources.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        result = await http.patch("/workspace/sources/taobao", json={"taobao_tbk_adzone_id": ""})
    assert result.status_code == 200
    source = next(row for row in result.json() if row["id"] == "taobao")
    fields = {field["id"]: field for field in source["fields"]}
    assert not fields["taobao_tbk_adzone_id"]["required"]
    assert not fields["taobao_tbk_adzone_id"]["configured"]
    assert fields["taobao_tbk_app_key"]["configured"] and source["restart_required"]
    assert all(value not in result.text for value in original.values())
    assert json.loads(path.read_text()) == {**original, "taobao_tbk_adzone_id": ""}


@pytest.mark.asyncio
async def test_text_model_status_uses_startup_values_and_reports_saved_selection(tmp_path, monkeypatch):
    source_file = tmp_path / "source-settings.json"
    default_env = tmp_path / ".env"
    local_env = tmp_path / ".env.local"
    deepseek_key = "synthetic-deepseek-for-source-test"
    openai_key = "synthetic-openai-for-source-test"
    default_env.write_text(f"DEEPSEEK_API_KEY={deepseek_key}\nDEEPSEEK_MODEL=default-deepseek\n")
    local_env.write_text("DEEPSEEK_MODEL=local-deepseek\nGEO_OPENAI_MODEL=geo-only-sample\n")
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(source_file))
    monkeypatch.setenv("ENVIRONMENT", "development")
    for key in ("OPENAI_API_KEY", "OPENAI_MODEL", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
                "AGENT_MODEL_PROVIDER", "GEO_OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", (default_env, local_env))
    monkeypatch.setattr(sources, "settings", Settings())
    app = FastAPI()
    app.include_router(sources.router)
    root = "/workspace/sources"
    current = {"provider": "deepseek", "model": "local-deepseek", "configured": True}
    pending = {"provider": "openai", "model": "openai-saved", "configured": True}

    def row(result, source_id="agent_model"):
        assert result.status_code == 200
        assert openai_key not in result.text and deepseek_key not in result.text
        return next(item for item in result.json() if item["id"] == source_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        first = row(await http.get(root))
        assert first["text_model"] == current and not first["restart_required"]
        registered = await http.patch(root + "/openai", json={
            "openai_api_key": openai_key, "openai_model": "openai-saved",
        })
        assert row(registered)["text_model"] == current
        assert row(registered)["pending_text_model"] == pending
        assert row(registered, "openai")["restart_required"]
        assert Settings().geo_openai_model == "geo-only-sample"
        assert (await http.patch(root + "/agent_model", json={"agent_model_provider": "other"})).status_code == 422
        assert (await http.patch(root + "/openai", json={"openai_model": "a b"})).status_code == 422

        explicitly_saved = row(await http.patch(root + "/agent_model", json={"agent_model_provider": "deepseek"}))
        assert explicitly_saved["fields"][0]["value"] == "deepseek"
        assert explicitly_saved["restart_required"]
        assert "pending_text_model" not in explicitly_saved
        monkeypatch.setattr(sources, "settings", Settings())
        assert not row(await http.get(root))["restart_required"]

        monkeypatch.setenv("AGENT_MODEL_PROVIDER", "openai")
        monkeypatch.setenv("OPENAI_MODEL", "server-openai")
        monkeypatch.setattr(sources, "settings", Settings())
        managed = await http.get(root)
        assert row(managed)["text_model"] == {**pending, "model": "server-openai"}
        assert not row(managed)["fields"][0]["editable"]
        assert (await http.patch(root + "/agent_model", json={"agent_model_provider": "auto"})).status_code == 409
        assert (await http.patch(root + "/openai", json={"openai_model": "openai-edit"})).status_code == 409


@pytest.mark.asyncio
async def test_key_presence_and_specialist_assignment_are_independent(tmp_path, monkeypatch):
    source_file, env = tmp_path / "sources.json", tmp_path / ".env.local"
    openai_key, deepseek_key = "synthetic-openai-config-key", "synthetic-deepseek-config-key"
    env.write_text(
        f"OPENAI_API_KEY={openai_key}\nOPENAI_MODEL=\n"
        f"DEEPSEEK_API_KEY={deepseek_key}\n"
        'AGENT_MODEL_OVERRIDES={"seo":"openai/seo-from-dotenv","healthcare":"openai/medical"}\n'
    )
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(source_file))
    for field in ("OPENAI_API_KEY", "OPENAI_MODEL", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
                  "AGENT_MODEL_PROVIDER", "AGENT_MODEL_OVERRIDES", "ENVIRONMENT"):
        monkeypatch.delenv(field, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", (env,))
    monkeypatch.setattr(sources, "settings", Settings())
    app = FastAPI()
    app.include_router(sources.router, prefix="/api/v1")
    root = "/api/v1/workspace/sources"
    seo = "specialist_model:seo"
    learning = "specialist_model:learning"

    def catalogue(response):
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        assert all(key not in response.text for key in (openai_key, deepseek_key, replacement))
        return {item["id"]: item for item in response.json()}

    replacement = "synthetic-openai-rotated-key"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        rows = catalogue(await http.get(root))
        provider = rows["openai"]
        key_field = provider["fields"][0]
        assert key_field["effective_configured"] and key_field["configured"] and "value" not in key_field
        assert provider["model_missing"] == ["model"] and provider["mode"] == "unconfigured"
        assert sum(item.startswith("specialist_model:") for item in rows) == 7
        assert rows[learning]["mode"] == "local" and "model_assignment" not in rows[learning]
        assert (await http.patch(f"{root}/{learning}", json={"model": "deepseek/test"})).status_code == 404

        rows = catalogue(await http.patch(f"{root}/openai", json={"openai_api_key": replacement}))
        key_field = rows["openai"]["fields"][0]
        assert key_field["effective_configured"] and key_field["configured"] and key_field["restart_required"]
        for reference in ("other/model", f"openai/{deepseek_key}", f"deepseek/{replacement}"):
            invalid = await http.patch(f"{root}/{seo}", json={"model": reference})
            assert invalid.status_code == 422
            assert reference not in invalid.text

        rows = catalogue(await http.patch(f"{root}/{seo}", json={"model": "deepseek/seo-editor"}))
        assert rows[seo]["text_model"]["model"] == "seo-from-dotenv"
        assert rows[seo]["pending_text_model"] == {
            "provider": "deepseek", "model": "seo-editor", "configured": True,
        }
        assert rows[seo]["restart_required"]
        assert rows["specialist_model:healthcare"]["text_model"]["model"] == "medical"

        monkeypatch.setattr(sources, "settings", Settings())
        active = catalogue(await http.get(root))[seo]
        assert active["text_model"]["model"] == "seo-editor" and not active["restart_required"]
        pending = catalogue(await http.patch(f"{root}/{seo}", json={"model": ""}))[seo]
        assert not pending["model_assignment"]["inherited"]
        assert pending["model_assignment"]["pending_inherited"]
        assert pending["restart_required"] and json.loads(source_file.read_text())["agent_model_overrides"] == {"seo": None}
        restarted = Settings()
        assert restarted.agent_model_overrides == {"seo": None, "healthcare": "openai/medical"}
        monkeypatch.setattr(sources, "settings", restarted)
        inherited = catalogue(await http.get(root))[seo]
        assert inherited["model_assignment"]["inherited"] and not inherited["restart_required"]

        monkeypatch.setenv("AGENT_MODEL_OVERRIDES", '{"seo":"deepseek/server-assignment"}')
        monkeypatch.setattr(sources, "settings", Settings())
        managed = catalogue(await http.get(root))[seo]
        assert not managed["model_assignment"]["editable"]
        assert managed["text_model"]["model"] == "server-assignment"
        assert (await http.patch(f"{root}/{seo}", json={"model": ""})).status_code == 409


@pytest.mark.asyncio
async def test_provider_model_list_uses_loaded_key_and_omits_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(tmp_path / "sources.json"))
    config = Settings(
        _env_file=None, openai_api_key="synthetic-openai-secret", openai_model="",
        openai_base_url="https://models.invalid/openai/v1/",
        deepseek_api_key="synthetic-deepseek-secret", deepseek_base_url="https://models.invalid/deepseek/",
    )
    monkeypatch.setattr(sources, "settings", config)
    requests = []

    def directory(request):
        requests.append(request.url.path)
        if request.url.path == "/openai/v1/models":
            assert request.headers["Authorization"] == "Bearer synthetic-openai-secret"
            return Response(200, json={"data": [
                {"id": "model-b"}, {"id": "model-a"}, {"id": "model-a"},
                {"id": "text-embedding-3-small"}, {"id": "gpt-image-1"},
                {"id": "debug-synthetic-openai-secret"}, {"id": "sk-not-a-model"}, {},
            ]})
        assert request.url.path == "/deepseek/models"
        assert request.headers["Authorization"] == "Bearer synthetic-deepseek-secret"
        return Response(403, json={"error": "upstream-private-detail"})

    monkeypatch.setattr(sources, "AsyncClient", lambda **kw: AsyncClient(transport=MockTransport(directory), **kw))
    app = FastAPI()
    app.include_router(sources.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        url = "/workspace/sources"
        loaded = await http.get(f"{url}/openai/models")
        assert loaded.headers["cache-control"] == "private, no-store"
        assert loaded.json() == {"status": "loaded", "models": ["model-a", "model-b"]}
        failed = await http.get(f"{url}/deepseek/models")
        assert failed.json() == {"status": "unavailable", "reason": "forbidden", "models": []}
        config.openai_base_url = ""
        unset_url = await http.get(f"{url}/openai/models")
        assert unset_url.json() == {"status": "unavailable", "reason": "invalid_base_url", "models": []}
        config.deepseek_api_key = ""
        assert (await http.get(f"{url}/deepseek/models")).json() == {"status": "missing_key", "models": []}
        assert (await http.get(f"{url}/other/models")).status_code == 422
        assert requests == ["/openai/v1/models", "/deepseek/models"]


@pytest.mark.asyncio
async def test_openai_text_models_are_filtered_and_cached_for_the_loaded_key(monkeypatch):
    config = Settings(
        _env_file=None, openai_api_key="synthetic-first-key",
        openai_base_url="https://api.openai.com/v1",
    )
    monkeypatch.setattr(sources, "settings", config)
    requests = []

    async def directory(request):
        requests.append(request.headers["Authorization"])
        await asyncio.sleep(0)
        return Response(200, json={"data": [
            {"id": "gpt-5.4-mini", "created": 1773705600},
            {"id": "gpt-5.4-mini", "created": 0},
            {"id": "gpt-5.4-mini-2026-03-17", "created": 1773705600},
            {"id": "gpt-4.1", "shutdown_date": "2000-01-01"},
            {"id": "gpt-4o-mini", "created": 1721174400, "shutdown_date": None},
            {"id": "chat-latest"}, {"id": "chatgpt-image-latest"}, {"id": "gpt-4o-mini-tts"},
            {"id": "gpt-4o-mini-transcribe"}, {"id": "gpt-live-1.1"},
            {"id": "text-embedding-3-small"},
            {"id": "gpt-5.4-pro"}, {"id": "gpt-5.6-sol"}, {"id": "gpt-6.2-sol"},
        ]})

    monkeypatch.setattr(
        sources, "AsyncClient", lambda **kw: AsyncClient(transport=MockTransport(directory), **kw),
    )
    app = FastAPI()
    app.include_router(sources.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        path = "/workspace/sources/openai/models"
        first, concurrent = await asyncio.gather(http.get(path), http.get(path))
        expected = ["gpt-5.4-mini", "gpt-5.4-mini-2026-03-17", "gpt-4o-mini", "chat-latest"]
        assert first.json() == concurrent.json() == {"status": "loaded", "models": expected}
        assert (await http.get(path)).json() == first.json()
        assert requests == ["Bearer synthetic-first-key"]

        config.openai_api_key = SecretStr("synthetic-rotated-key")
        assert (await http.get(path)).json() == first.json()
        assert requests == ["Bearer synthetic-first-key", "Bearer synthetic-rotated-key"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("upstream", "reason"), [
    (302, "endpoint"), (401, "authentication"), (404, "endpoint"), (429, "rate_limit"),
    (503, "upstream"), (200, "invalid_response"), (ReadTimeout, "timeout"), (ConnectError, "connection"),
])
async def test_provider_model_list_reports_safe_failure_categories(tmp_path, monkeypatch, upstream, reason):
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(tmp_path / "sources.json"))
    secret = "synthetic-key-for-model-directory"
    config = Settings(_env_file=None, openai_api_key=secret, openai_base_url="https://models.invalid/v1")
    monkeypatch.setattr(sources, "settings", config)
    requests = []

    def directory(request):
        requests.append(request.url.path)
        if not isinstance(upstream, int):
            raise upstream(f"private upstream detail {secret}", request=request)
        return Response(upstream, text=f"private upstream detail {secret}", headers={
            "Location": "https://redirect.invalid/v2/models",
        } if upstream == 302 else None)

    monkeypatch.setattr(sources, "AsyncClient", lambda **kw: AsyncClient(transport=MockTransport(directory), **kw))
    app = FastAPI()
    app.include_router(sources.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        reply = await http.get("/workspace/sources/openai/models")
    assert reply.status_code == 200 and reply.headers["cache-control"] == "private, no-store"
    assert reply.json() == {"status": "unavailable", "reason": reason, "models": []}
    assert requests == ["/v1/models"]


@pytest.mark.asyncio
async def test_provider_model_list_uses_configured_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_SOURCE_CONFIG", str(tmp_path / "sources.json"))
    received = []

    async def proxy(reader, writer):
        try:
            received.append(await reader.readuntil(b"\r\n\r\n"))
            body = b'{"data":[{"id":"via-proxy"}]}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        host = f"http://127.0.0.1:{port}"
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.setenv("HTTP_PROXY", host)
        monkeypatch.setenv("NO_PROXY", "")
        config = Settings(_env_file=None, openai_api_key="synthetic-proxy-key", openai_base_url=f"{host}/v1")
        monkeypatch.setattr(sources, "settings", config)
        app = FastAPI()
        app.include_router(sources.router)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            reply = await http.get("/workspace/sources/openai/models")
    assert reply.json() == {"status": "loaded", "models": ["via-proxy"]}
    assert received[0].startswith(f"GET {host}/v1/models HTTP/1.1\r\n".encode())
    assert b"authorization: bearer synthetic-proxy-key\r\n" in received[0].lower()
