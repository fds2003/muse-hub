"""Connectivity checks and unified effective config for OpenAI-compatible LLM endpoints."""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import AppError, NotFoundError
from app.core.security import decrypt_secret
from app.models import Agent
from app.schemas.agent import LlmTestOut, LlmTestRequest
from app.services import notification_service

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})
_MEMBER_KEY_UNBOUND = (
    "已保存的 API Key 缺少绑定地址，未发送到当前端点。"
    "请重新填写 API Key 或清除旧 Key 后重试"
)
_MEMBER_KEY_MISMATCH = (
    "当前端点与已保存 API Key 的绑定地址不一致，旧 Key 未发送。"
    "请重新填写 API Key 绑定新端点，或清除旧 Key 后重试"
)


@dataclass(frozen=True)
class ResolvedLlmConfig:
    """One effective hosted LLM configuration shared by every call path."""

    base_url: str
    chat_url: str
    api_key: str
    model: str
    proxy: str | None
    key_source: str


def normalize_llm_base_url(value: str | None) -> str | None:
    """Strip a base URL and allow only HTTP(S) without control characters."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise AppError("LLM Base URL 不能包含控制字符")
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise AppError("LLM Base URL 只支持 http:// 或 https://")
    return cleaned.rstrip("/")


def canonical_llm_target(value: str | None) -> str | None:
    """Canonicalize a base URL for exact credential-binding comparison."""
    try:
        base = normalize_llm_base_url(value)
    except AppError:
        return None
    if not base:
        return None
    parts = urlsplit(base)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = parts.path.rstrip("/")
    suffix = "/chat/completions"
    if path.endswith(suffix):
        path = path[:-len(suffix)].rstrip("/")
    return f"{scheme}://{host}{path}"


def chat_completions_url(base_url: str) -> str:
    """Append the OpenAI chat-completions path once."""
    clean = base_url.rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def _sanitized_error(status_code: int) -> str:
    """Map upstream statuses to safe, actionable text."""
    if status_code in (401, 402):
        return f"API Key 无效或余额不足 (HTTP {status_code})"
    if status_code == 429:
        return "上游触发限流 (HTTP 429)"
    if status_code >= 500:
        return f"上游服务错误 (HTTP {status_code})"
    return f"上游请求失败 (HTTP {status_code})"


def resolve_llm_proxy(url: str, agent_proxy: str | None = None) -> str | None:
    """Use per-agent or global proxy for remote APIs while bypassing local hosts (e.g. Ollama)."""
    host = (urlsplit(url).hostname or "").lower()
    if host in _LOCAL_HOSTS or host.endswith(".local"):
        return None
    proxy = (agent_proxy or notification_service.get_default_proxy() or settings.muse_default_proxy or "").strip()
    return proxy or None


def _effective_base_url(agent: Agent) -> str:
    """Resolve the agent endpoint, falling back to the instance default."""
    raw = getattr(agent, "llm_base_url", None) or settings.wb2api_base_url
    try:
        base_url = normalize_llm_base_url(raw)
    except AppError as exc:
        raise ValueError(str(exc)) from exc
    if not base_url:
        raise ValueError("未配置 API Base URL")
    return base_url


def _member_key_for_target(agent: Agent, target: str | None) -> tuple[str, str] | None:
    """Return the stored member key only when its binding matches the target."""
    if not getattr(agent, "llm_api_key_enc", None):
        return None
    stored = (decrypt_secret(agent.llm_api_key_enc) or "").strip()
    if not stored:
        return None
    binding = getattr(agent, "llm_api_key_base_url", None)
    if not binding:
        raise ValueError(_MEMBER_KEY_UNBOUND)
    if canonical_llm_target(binding) != target:
        raise ValueError(_MEMBER_KEY_MISMATCH)
    return stored, "agent"


def _instance_key_for_target(target: str | None) -> tuple[str, str]:
    """Use the instance default key only for the exact normalized target it binds."""
    default_key = (settings.wb2api_api_key or "").strip()
    if not default_key:
        return "", "none"
    if canonical_llm_target(settings.wb2api_base_url) == target:
        return default_key, "instance"
    return "", "none"


def _resolve_target_key(agent: Agent | None, target: str | None) -> tuple[str, str]:
    """Resolve credentials by ownership without forwarding keys to new targets."""
    if agent is not None:
        member = _member_key_for_target(agent, target)
        if member is not None:
            return member
    return _instance_key_for_target(target)


def resolve_llm_config(agent: Agent) -> ResolvedLlmConfig:
    """Resolve one hosted agent's effective URL, credentials, model and proxy."""
    base_url = _effective_base_url(agent)
    target = canonical_llm_target(base_url)
    api_key, key_source = _resolve_target_key(agent, target)
    chat_url = chat_completions_url(base_url)
    model = (getattr(agent, "model_id", None) or "default").strip() or "default"
    proxy = resolve_llm_proxy(chat_url, getattr(agent, "muse_proxy_url", None))
    return ResolvedLlmConfig(base_url, chat_url, api_key, model, proxy, key_source)


def llm_config_available(agent: Agent) -> bool:
    """Report whether a hosted agent resolves without credential-ownership errors."""
    try:
        resolve_llm_config(agent)
    except (ValueError, AppError):
        return False
    return True


def resolve_probe_config(db: Session, payload: LlmTestRequest) -> ResolvedLlmConfig:
    """Resolve a connectivity probe using the same binding, proxy and URL rules."""
    base_url = normalize_llm_base_url(payload.llm_base_url)
    if base_url is None:
        raise AppError("请填写 LLM Base URL")
    target = canonical_llm_target(base_url)
    agent = None
    if payload.agent_id is not None:
        agent = db.get(Agent, payload.agent_id)
        if agent is None:
            raise NotFoundError(f"智能体 {payload.agent_id} 不存在")
    explicit = (payload.llm_api_key or "").strip()
    if explicit:
        api_key, key_source = explicit, "typed"
    else:
        api_key, key_source = _resolve_target_key(agent, target)
    chat_url = chat_completions_url(base_url)
    proxy = resolve_llm_proxy(chat_url, getattr(agent, "muse_proxy_url", None) if agent else None)
    model = (payload.model_id or "default").strip() or "default"
    return ResolvedLlmConfig(base_url, chat_url, api_key, model, proxy, key_source)


def _probe_body(model_id: str) -> dict:
    """Send the smallest useful chat-completions probe."""
    return {
        "model": model_id,
        "messages": [{"role": "user", "content": "Reply with OK"}],
        "max_tokens": 8,
    }


def _reply_preview(response: httpx.Response) -> str:
    """Return a short assistant reply without trusting its shape."""
    try:
        data = response.json()
        choices = data.get("choices") or []
        message = (choices[0].get("message") or {}) if choices else {}
        content = message.get("content", "")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return str(content or "").strip()[:120]
    except Exception:
        return ""


async def test_llm_connection(db: Session, payload: LlmTestRequest) -> LlmTestOut:
    """Probe a chat-completions endpoint and return a sanitized result."""
    started = time.perf_counter()
    try:
        config = resolve_probe_config(db, payload)
    except ValueError as exc:
        return LlmTestOut(ok=False, latency_ms=int((time.perf_counter() - started) * 1000),
                          error=str(exc))
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    client_kwargs: dict = {"timeout": 15.0}
    if config.proxy:
        client_kwargs["proxy"] = config.proxy
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.post(config.chat_url, json=_probe_body(config.model), headers=headers)
        latency_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            return LlmTestOut(ok=False, latency_ms=latency_ms,
                              error=_sanitized_error(response.status_code))
        preview = _reply_preview(response)
        if not preview:
            return LlmTestOut(ok=False, latency_ms=latency_ms,
                              error="上游返回成功 (HTTP 200) 但未包含有效回复")
        return LlmTestOut(ok=True, latency_ms=latency_ms, reply_preview=preview)
    except httpx.TimeoutException:
        return LlmTestOut(ok=False, latency_ms=15000,
                          error="连接超时，请检查 Base URL 或网络")
    except httpx.HTTPError:
        return LlmTestOut(ok=False, latency_ms=int((time.perf_counter() - started) * 1000),
                          error="连接失败，请检查 Base URL 或网络")
