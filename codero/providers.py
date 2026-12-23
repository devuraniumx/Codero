"""LLM providers — stdlib ``urllib`` only, no SDKs.

Supported:
  * ``openai`` / ``ollama`` / ``lmstudio`` / any OpenAI-compatible API
    (streaming SSE included — works with local models, which keeps RAM
    and money down when you run a local model on a phone).
  * ``anthropic`` (native Messages API).
  * ``mock`` — a scripted provider for demos and tests, no key needed.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class ProviderError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict = field(default_factory=dict)


@dataclass
class Response:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


# Internal message shapes used by the agent:
#   {"role": "system"|"user"|"assistant", "content": str,
#    "tool_calls": [ToolCall-like dicts] (assistant only)}
#   {"role": "tool", "tool_call_id": str, "content": str}


def _post_json(url: str, payload: dict, api_key: str = "", timeout: int = 180) -> dict:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {api_key}"} if api_key else {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as handle:
            return json.loads(handle.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:600]
        raise ProviderError(f"HTTP {exc.code} from {url}: {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"could not reach {url}: {exc}") from exc


class OpenAICompatProvider:
    name = "openai-compatible"

    def __init__(self, model: str, base_url: str, api_key: str = "", timeout: int = 180):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    # -- translation ----------------------------------------------------
    def _to_api_messages(self, messages: list[dict]) -> list[dict]:
        out = []
        for msg in messages:
            if msg["role"] == "assistant" and msg.get("tool_calls"):
                out.append({
                    "role": "assistant",
                    "content": msg.get("content") or None,
                    "tool_calls": [
                        {"id": tc["id"], "type": "function",
                         "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])}}
                        for tc in msg["tool_calls"]
                    ],
                })
            elif msg["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": msg["tool_call_id"],
                            "content": msg["content"]})
            else:
                out.append({"role": msg["role"], "content": msg.get("content", "")})
        return out

    def chat(self, messages, tools, on_token=None, **kwargs) -> Response:
        payload = {
            "model": self.model,
            "messages": self._to_api_messages(messages),
            "temperature": kwargs.get("temperature", 0.2),
            "max_tokens": kwargs.get("max_tokens", 4096),
            "stream": bool(on_token),
        }
        if tools:
            payload["tools"] = tools
        if on_token:
            return self._chat_stream(payload, on_token)
        data = _post_json(f"{self.base_url}/chat/completions", payload, self.api_key, self.timeout)
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"unexpected API response: {str(data)[:400]}") from exc
        calls = []
        for raw in message.get("tool_calls") or []:
            try:
                args = json.loads(raw["function"]["arguments"] or "{}")
            except (KeyError, json.JSONDecodeError):
                args = {}
            calls.append(ToolCall(id=raw.get("id", ""), name=raw["function"]["name"], arguments=args))
        return Response(text=message.get("content") or "", tool_calls=calls,
                        usage=data.get("usage", {}))

    def _chat_stream(self, payload: dict, on_token) -> Response:
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})},
        )
        text_parts: list[str] = []
        tool_acc: dict[int, dict] = {}
        usage: dict = {}
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as handle:
                for raw_line in handle:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if chunk == "[DONE]":
                        break
                    try:
                        data = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    if data.get("usage"):
                        usage = data["usage"]
                    try:
                        delta = data["choices"][0]["delta"]
                    except (KeyError, IndexError, TypeError):
                        continue
                    if delta.get("content"):
                        text_parts.append(delta["content"])
                        on_token(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        slot = tool_acc.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if tc.get("function", {}).get("name"):
                            slot["name"] += tc["function"]["name"]
                        if tc.get("function", {}).get("arguments"):
                            slot["arguments"] += tc["function"]["arguments"]
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:600]
            raise ProviderError(f"HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(f"stream interrupted: {exc}") from exc
        calls = []
        for index in sorted(tool_acc):
            slot = tool_acc[index]
            try:
                args = json.loads(slot["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=slot["id"], name=slot["name"], arguments=args))
        return Response(text="".join(text_parts), tool_calls=calls, usage=usage)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str, base_url: str = "https://api.anthropic.com",
                 api_key: str = "", timeout: int = 180):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def chat(self, messages, tools, on_token=None, **kwargs) -> Response:
        system = ""
        blocks: list[dict] = []
        for msg in messages:
            if msg["role"] == "system":
                system = msg.get("content", "")
            elif msg["role"] == "assistant" and msg.get("tool_calls"):
                content: list[dict] = []
                if msg.get("content"):
                    content.append({"type": "text", "text": msg["content"]})
                for tc in msg["tool_calls"]:
                    content.append({"type": "tool_use", "id": tc["id"],
                                    "name": tc["name"], "input": tc["arguments"]})
                blocks.append({"role": "assistant", "content": content})
            elif msg["role"] == "tool":
                blocks.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": msg["tool_call_id"],
                     "content": msg["content"]}]})
            else:
                blocks.append({"role": msg["role"], "content": msg.get("content", "")})
        payload: dict = {
            "model": self.model, "max_tokens": kwargs.get("max_tokens", 4096),
            "temperature": kwargs.get("temperature", 0.2), "messages": blocks,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {"name": t["function"]["name"], "description": t["function"]["description"],
                 "input_schema": t["function"]["parameters"]}
                for t in tools
            ]
        data = _post_json(
            f"{self.base_url}/v1/messages", payload, self.api_key, self.timeout,
            extra_headers={"x-api-key": self.api_key,
                           "anthropic-version": "2022-11-07"},
        )
        text_parts, calls = [], []
        for block in data.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append(ToolCall(id=block.get("id", ""), name=block["name"],
                                      arguments=block.get("input", {}) or {}))
        return Response(text="".join(text_parts), tool_calls=calls, usage=data.get("usage", {}))


class MockProvider:
    """Scripted provider for ``--demo`` and tests. No network, no key.

    Phase machine: first call lists the project, then (if the user asked
    to write something) writes a file, then answers in prose.
    """

    name = "mock"

    def __init__(self, model: str = "codero-mock", **_kwargs):
        self.model = model
        self.phase = 0

    def chat(self, messages, tools, on_token=None, **kwargs) -> Response:
        user_text = next((m.get("content", "") for m in reversed(messages)
                          if m["role"] == "user"), "")
        has_tool_result = any(m["role"] == "tool" for m in messages)
        if not has_tool_result:
            self.phase = 0
        if self.phase == 0:
            self.phase = 1
            return Response(tool_calls=[ToolCall(id="mock-1", name="list_dir", arguments={"path": "."})])
        if self.phase == 1 and any(w in user_text.lower() for w in ("write", "create", "make", "demo")):
            self.phase = 2
            return Response(tool_calls=[ToolCall(
                id="mock-2", name="write_file",
                arguments={"path": "CODERO_DEMO.md",
                           "content": "# Codero demo\n\nThis file was written by the agent using the mock provider.\n"})])
        self.phase = 0
        if on_token:
            on_token("Hello from Codero! (demo mode — no API key needed)")
        return Response(text="Hello from Codero! (demo mode — no API key needed)\n\n"
                             "I explored the project with `list_dir` and I can write, "
                             "edit, search, run commands and use git. Point Codero "
                             "at a real model with `--model` / `CODERO_API_KEY`, "
                             "or run a local model with `--provider ollama`.")


def create_provider(cfg, cli: dict | None = None):
    """Build a provider from config (+ optional CLI overrides)."""
    overrides = {**cfg, **(cli or {})}
    provider = str(overrides.get("provider", "openai")).lower()
    model = overrides.get("model", "gpt-4o-mini")
    base_url = overrides.get("base_url", "https://api.openai.com/v1")
    api_key = overrides.get("api_key") or cfg.resolved_api_key()
    if provider == "mock":
        return MockProvider(model)
    if provider == "anthropic":
        return AnthropicProvider(model, base_url if "anthropic" in base_url else "https://api.anthropic.com", api_key)
    if provider == "ollama":
        return OpenAICompatProvider(model, base_url or "http://localhost:11434/v1", api_key)
    return OpenAICompatProvider(model, base_url, api_key)
