from __future__ import annotations

import asyncio
import json
import re
import shutil
from datetime import UTC, datetime
from hashlib import sha256

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from httpx import AsyncClient, HTTPError, InvalidURL, TimeoutException, UnsupportedProtocol
from pydantic import SecretStr

from src.agent.workspace.bootstrap import workspace_specialists
from src.agent.workspace.registry import SpecialistDefinition
from src.api.routes.workspace.request_body import read_limited_body
from src.core.cache import cache_manager
from src.core.config import (
    Settings,
    TextModelConfig,
    TextModelProvider,
    parse_model_reference,
    settings,
)
from src.core.source_settings import (
    AGENT_MODEL_OVERRIDES,
    SOURCES,
    SourceDefinition,
    environment_manages,
    save_source_settings,
)
from src.facade.data_facade import facade

router = APIRouter(prefix="/workspace/sources", tags=["Workspace Data Sources"])
_HEADERS = {"Cache-Control": "private, no-store"}
_SPECIALIST_PREFIX = "specialist_model:"
_MODEL_FIELDS = {"openai_model", "deepseek_model"}
_MODEL_DIRECTORY_TIMEOUT = 12.0
_MODEL_DIRECTORY_TTL = 10 * 60
_MODEL_DIRECTORY_LOCKS = {"openai": asyncio.Lock(), "deepseek": asyncio.Lock()}
_MODEL_DIRECTORY_HTTP_ERRORS = {
    401: "authentication", 403: "forbidden", 404: "endpoint", 405: "endpoint",
    407: "connection", 429: "rate_limit", 501: "endpoint",
}
_MODEL_DATE = r"\d{4}-\d{2}-\d{2}"
# The workbench uses Chat Completions with tools and the model's default reasoning setting.
_OPENAI_CHAT_MODELS = {
    "chat-latest",
    "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "gpt-4o", "gpt-4o-mini",
    "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5.1", "gpt-5.2",
    "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "o3", "o3-mini", "o4-mini",
}
_NON_TEXT_MODEL_PREFIXES = (
    "chatgpt-image-", "dall-e-", "gpt-image-", "gpt-live", "gpt-transcribe",
    "whisper-", "tts-", "text-embedding-", "omni-moderation", "text-moderation",
    "gpt-realtime", "gpt-audio", "sora-",
)


def _value(config: Settings, name: str) -> str | bool:
    value = getattr(config, name)
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _editable(field: str) -> bool:
    return not settings.is_production and not environment_manages(field)


def _public_model_id(model: str, saved: Settings) -> str | None:
    return saved.safe_model_id(settings.safe_model_id(model.strip()))


def _public_model(model: TextModelConfig | None, saved: Settings) -> dict | None:
    if model is None:
        return None
    name = _public_model_id(model.model, saved)
    return {"provider": model.provider, "model": name, "configured": model.configured and bool(name)}


def _model_metadata(current: TextModelConfig | None, pending: TextModelConfig | None, saved: Settings) -> dict:
    active, next_model = _public_model(current, saved), _public_model(pending, saved)
    missing = current.missing_fields if current else ()
    if active is not None and not active["model"] and "model" not in missing:
        missing = (*missing, "model")
    metadata = {"text_model": active, "model_missing": missing}
    if next_model != active or (current and pending and current.missing_fields != pending.missing_fields):
        metadata["pending_text_model"] = next_model
    return metadata


def _field_set(config: Settings, name: str) -> bool:
    value = _value(config, name)
    return bool(value.strip()) if isinstance(value, str) else value


def _describe(source: SourceDefinition, saved: Settings, modes: dict[str, str]) -> dict:
    model_metadata = {}
    if source.id in {"agent_model", "openai", "deepseek"}:
        provider = None if source.id == "agent_model" else source.id
        model_metadata = _model_metadata(settings.text_model(provider), saved.text_model(provider), saved)
    configured = all(
        _field_set(settings, field.name) for field in source.fields if field.required
    )
    missing_flyai = source.id == "flyai" and not shutil.which(settings.flyai_executable)
    mode = modes.get(source.id) or (
        "unconfigured" if not configured
        else "missing_client" if missing_flyai
        else "configured" if source.fields
        else "builtin"
    )
    if model_metadata:
        current = model_metadata["text_model"]
        mode = "configured" if current and current["configured"] else "unconfigured"
    elif source.id == "local_catalog":
        mode = "builtin" if settings.taobao_tbk_local_catalog else "disabled"
    return {
        "id": source.id, "name": source.name, "group": source.group,
        "description": source.description, "mode": mode, **model_metadata,
        "restart_required": "pending_text_model" in model_metadata or any(
            _value(saved, field.name) != _value(settings, field.name) for field in source.fields
        ),
        "fields": [{
            "id": field.name, "label": field.label, "kind": field.kind, "required": field.required,
            "editable": _editable(field.name), "configured": _field_set(saved, field.name),
            "effective_configured": _field_set(settings, field.name),
            "restart_required": _value(saved, field.name) != _value(settings, field.name),
            **({
                "options": [{"value": value, "label": label} for value, label in field.choices],
                "value": _value(saved, field.name),
            } if field.choices else {}),
            **({"value": _public_model_id(getattr(saved, field.name), saved)} if field.name in _MODEL_FIELDS else {}),
        } for field in source.fields],
    }


def _describe_specialist(definition: SpecialistDefinition, saved: Settings) -> dict:
    row = {
        "id": f"{_SPECIALIST_PREFIX}{definition.id}", "name": definition.profile.name,
        "group": "专员模型", "fields": [], "restart_required": False,
    }
    if not definition.requires_text_model:
        return {**row, "mode": "local", "description": "自动分派由默认模型处理。"}
    current = settings.agent_model_overrides.get(definition.id)
    pending = saved.agent_model_overrides.get(definition.id)
    active_model = settings.text_model(reference=current)
    saved_model = saved.text_model(reference=pending)
    metadata = _model_metadata(active_model, saved_model, saved)
    return {
        **row, **metadata,
        "description": "",
        "mode": "configured" if metadata["text_model"] and metadata["text_model"]["configured"] else "unconfigured",
        "restart_required": current != pending or "pending_text_model" in metadata,
        "model_assignment": {
            "editable": _editable(AGENT_MODEL_OVERRIDES),
            "inherited": current is None,
            "pending_inherited": pending is None,
            "saved_provider": saved_model.provider if pending and saved_model else None,
            "saved_model": _public_model_id(saved_model.model, saved) if pending and saved_model else None,
        },
    }


def _saved_settings() -> Settings:
    try:
        return Settings()
    except (OSError, ValueError):
        raise HTTPException(503, "暂时无法读取保存的数据源配置。") from None


def _catalogue() -> list[dict]:
    saved = _saved_settings()
    modes = facade.provider_modes()
    return [
        *(_describe(source, saved, modes) for source in SOURCES if source.group == "模型"),
        *(_describe_specialist(definition, saved) for definition in workspace_specialists),
        *(_describe(source, saved, modes) for source in SOURCES if source.group != "模型"),
    ]


async def _request_data(request: Request) -> dict:
    raw = await read_limited_body(request, 16_384, "配置内容超过大小上限。")
    try:
        data = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(422, "数据源配置格式无效。") from None
    if not isinstance(data, dict) or not data:
        raise HTTPException(422, "请选择此数据源支持的配置项。")
    return data


async def _save_specialist_model(specialist_id: str, request: Request) -> JSONResponse:
    definition = workspace_specialists.find(specialist_id)
    if definition is None or not definition.requires_text_model:
        raise HTTPException(404, "此专员没有可修改的模型配置。")
    if not _editable(AGENT_MODEL_OVERRIDES):
        raise HTTPException(409, "专员模型由服务器环境变量管理。")
    data = await _request_data(request)
    reference = data.get("model")
    if set(data) != {"model"} or not isinstance(reference, str) or len(reference) > 209:
        raise HTTPException(422, "请选择继承默认模型，或选择服务和模型。")
    reference = reference.strip()
    if reference:
        parsed = parse_model_reference(reference)
        saved = await asyncio.to_thread(_saved_settings)
        if not parsed or not (settings.safe_model_id(parsed[1]) and saved.safe_model_id(parsed[1])):
            raise HTTPException(422, "请选择 OpenAI 或 DeepSeek 的有效模型。")
    try:
        await asyncio.to_thread(
            save_source_settings, {}, specialist_model=(specialist_id, reference or None),
        )
    except (OSError, ValueError):
        raise HTTPException(503, "暂时无法保存专员模型。") from None
    return JSONResponse(await asyncio.to_thread(_catalogue), headers=_HEADERS)


@router.get("")
async def list_sources() -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(_catalogue), headers=_HEADERS)


def _model_directory_unavailable(reason: str) -> dict:
    return {"status": "unavailable", "reason": reason, "models": []}


def _text_model_ids(rows: list, *, official_openai: bool) -> list[str]:
    today = datetime.now(UTC).date().isoformat()
    models: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict) or (name := settings.safe_model_id(row.get("id"))) is None:
            continue
        shutdown = row.get("shutdown_date")
        if isinstance(shutdown, str) and re.fullmatch(_MODEL_DATE, shutdown) and shutdown <= today:
            continue
        modalities = row.get("output_modalities")
        if isinstance(modalities, list) and "text" not in modalities:
            continue
        base = name.lower()
        if base.startswith("ft:"):
            base = base.split(":", 2)[1]
        if official_openai:
            base = re.sub(rf"-{_MODEL_DATE}$", "", base)
            if base not in _OPENAI_CHAT_MODELS:
                continue
        elif base.startswith(_NON_TEXT_MODEL_PREFIXES) or re.match(
            r"gpt-4o(?:-mini)?-(?:audio|realtime|transcribe|tts)(?:-|$)", base,
        ):
            continue
        created = row.get("created")
        created_at = created if type(created) is int else 0
        models[name] = max(models.get(name, 0), created_at)
    return sorted(models, key=lambda name: (-models[name], name))


async def _fetch_provider_models(selected: TextModelConfig) -> dict:
    try:
        # Use the backend's proxy and certificate settings. Never redirect a credentialed lookup.
        async with (
            asyncio.timeout(_MODEL_DIRECTORY_TIMEOUT),
            AsyncClient(
                timeout=_MODEL_DIRECTORY_TIMEOUT, trust_env=True, follow_redirects=False,
            ) as client,
        ):
            response = await client.get(
                f"{selected.base_url.rstrip('/')}/models",
                headers={
                    "Authorization": f"Bearer {selected.api_key.get_secret_value()}",
                    "Accept": "application/json",
                },
            )
    except (TimeoutError, TimeoutException):
        return _model_directory_unavailable("timeout")
    except (InvalidURL, UnsupportedProtocol):
        return _model_directory_unavailable("invalid_base_url")
    except (HTTPError, OSError, ValueError):
        return _model_directory_unavailable("connection")
    if not response.is_success:
        reason = "endpoint" if response.is_redirect else _MODEL_DIRECTORY_HTTP_ERRORS.get(
            response.status_code, "upstream",
        )
        return _model_directory_unavailable(reason)
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return _model_directory_unavailable("invalid_response")
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return _model_directory_unavailable("invalid_response")
    official_openai = (
        selected.provider == "openai" and response.request.url.host == "api.openai.com"
    )
    return {"status": "loaded", "models": _text_model_ids(rows, official_openai=official_openai)}


@router.get("/{provider}/models")
async def list_provider_models(provider: TextModelProvider) -> JSONResponse:
    selected = settings.text_model(provider)
    if selected is None or not selected.api_key.get_secret_value():
        return JSONResponse({"status": "missing_key", "models": []}, headers=_HEADERS)
    if not selected.base_url:
        return JSONResponse(_model_directory_unavailable("invalid_base_url"), headers=_HEADERS)

    credentials = f"{selected.base_url}\0{selected.api_key.get_secret_value()}"
    identity = sha256(credentials.encode()).hexdigest()
    cache_key = f"workspace:sources:models:{provider}:{identity}"
    async with _MODEL_DIRECTORY_LOCKS[provider]:
        directory = await cache_manager.get(cache_key)
        if directory is None:
            directory = await _fetch_provider_models(selected)
            if directory["models"]:
                await cache_manager.set(cache_key, directory, ttl=_MODEL_DIRECTORY_TTL)
    return JSONResponse(directory, headers=_HEADERS)


@router.patch("/{source_id}")
async def update_source(source_id: str, request: Request) -> JSONResponse:
    if settings.is_production:
        raise HTTPException(403, "此部署的数据源由服务器环境配置管理。")
    if source_id.startswith(_SPECIALIST_PREFIX):
        return await _save_specialist_model(source_id.removeprefix(_SPECIALIST_PREFIX), request)
    source = next((item for item in SOURCES if item.id == source_id and item.fields), None)
    if source is None:
        raise HTTPException(404, "此数据源没有可修改的配置。")
    data = await _request_data(request)
    fields = {field.name: field for field in source.fields}
    if any(name not in fields for name in data):
        raise HTTPException(422, "请选择此数据源支持的配置项。")
    changes: dict[str, str | bool] = {}
    for name, value in data.items():
        if not _editable(name):
            raise HTTPException(409, "此配置项由服务器环境变量管理。")
        if fields[name].kind == "switch":
            if type(value) is not bool:
                raise HTTPException(422, "开关配置须为布尔值。")
            changes[name] = value
        else:
            if (
                not isinstance(value, str) or len(value) > 4096
                or any(ord(char) < 32 for char in value)
            ):
                raise HTTPException(422, "请提供单行配置值。")
            value = value.strip()
            if fields[name].choices and value not in dict(fields[name].choices):
                raise HTTPException(422, "请选择自动、OpenAI 或 DeepSeek。")
            changes[name] = value
    if model_fields := _MODEL_FIELDS.intersection(changes):
        saved = await asyncio.to_thread(_saved_settings)
        for field in model_fields:
            value = changes[field]
            if not settings.safe_model_id(value) or not saved.safe_model_id(value) or any(
                isinstance(key, str) and key in value for name, key in changes.items()
                if name.endswith("_api_key") and key
            ):
                raise HTTPException(422, "请选择有效的模型。")
    try:
        await asyncio.to_thread(save_source_settings, changes)
    except (OSError, ValueError):
        raise HTTPException(503, "暂时无法保存数据源配置。") from None
    return JSONResponse(await asyncio.to_thread(_catalogue), headers=_HEADERS)
