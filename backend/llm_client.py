"""OpenAI-compatible chat-completions client for the Agent layer."""

import os
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from backend.runtime.token_budget import BudgetLimits, TokenBudget, TokenBudgetConfigurationError


PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"


class LLMConfigurationError(RuntimeError):
    """Raised when required LLM environment variables are absent."""


class LLMAPIError(RuntimeError):
    """Raised when the configured model API cannot return a valid response."""


class LLMContextBudgetError(LLMAPIError):
    """The configured input limit or the provider's actual limit was exceeded."""


class LLMClient:
    """Minimal client that only communicates with an OpenAI-compatible API."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 60.0,
        max_tokens: int | None = None,
    ) -> None:
        load_dotenv(ENV_FILE)
        self.api_key = api_key or os.getenv("LLM_API_KEY", "").strip()
        self.base_url = base_url or os.getenv("LLM_BASE_URL", "").strip()
        self.model = model or os.getenv("LLM_MODEL", "").strip()
        self.timeout = timeout

        missing = [
            name
            for name, value in (
                ("LLM_API_KEY", self.api_key),
                ("LLM_BASE_URL", self.base_url),
                ("LLM_MODEL", self.model),
            )
            if not value
        ]
        if missing:
            raise LLMConfigurationError(f"缺少 LLM 配置：{', '.join(missing)}")
        try:
            self.token_budget = TokenBudget(BudgetLimits.from_env(
                model=self.model, base_url=self.base_url, max_tokens=max_tokens,
            ))
        except TokenBudgetConfigurationError as exc:
            raise LLMConfigurationError(str(exc)) from exc

    def _chat_completions_url(self) -> str:
        base_url = self.base_url.rstrip("/")
        if base_url.endswith("/chat/completions"):
            return base_url
        return f"{base_url}/chat/completions"

    async def create_chat_completion(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Request one non-streaming model response."""
        estimated = self.token_budget.estimate_request(messages, tools)
        limits = self.token_budget.limits
        if estimated > limits.max_input_tokens:
            raise LLMContextBudgetError("模型输入超过配置的上下文预算")
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "max_tokens": limits.reserved_output_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self._chat_completions_url(),
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPStatusError as exc:
            if _is_context_limit_error(exc.response):
                raise LLMContextBudgetError("模型服务的实际上下文容量低于当前请求") from exc
            raise LLMAPIError(f"模型 API 返回 HTTP {exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMAPIError("无法连接模型 API 或响应格式无效") from exc

        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMAPIError("模型 API 响应缺少 choices[0].message") from exc
        if not isinstance(message, dict):
            raise LLMAPIError("模型 API 返回了无效消息")
        result = dict(message)
        result["_usage"] = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        result["_model"] = str(body.get("model") or self.model)
        return result


def _is_context_limit_error(response: httpx.Response) -> bool:
    if response.status_code not in (400, 413, 422):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return False
    codes = (
        "context_length_exceeded", "max_context_length_exceeded", "context_window_exceeded",
    )
    return (error.get("code") in codes or error.get("type") in codes
            or "maximum context length" in str(error.get("message") or "").casefold())
