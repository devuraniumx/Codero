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
import os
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
            "stream": bool(on_token),
        }
        max_tokens = kwargs.get("max_tokens", 4096)  # 0/None = provider default
        if max_tokens:
            payload["max_tokens"] = max_tokens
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
            "model": self.model,
            "temperature": kwargs.get("temperature", 0.2), "messages": blocks,
        }
        if kwargs.get("max_tokens", 4096):
            payload["max_tokens"] = kwargs["max_tokens"]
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
        if not tools:  # compaction / summarisation calls use no tools
            return Response(text="Summary: the user asked Codero to explore the project; "
                                 "the agent listed the project files and answered.")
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


# ---------------------------------------------------------------- presets
# Built-in provider presets. Anything here can be overridden or shadowed by
# a user-defined provider of the same id in config["providers"] — and
# completely new providers can be added from the TUI (/providers), no code
# or config-file editing required.
def _preset(provider_id, label, base_url, api_key_env, models, type="openai", local=False):
    return {
        "id": provider_id, "label": label, "type": type,
        "base_url": base_url, "api_key_env": api_key_env,
        "models": models, "default_model": models[0] if models else "",
        "local": local,
    }


PRESETS: dict[str, dict] = {
    "openai": _preset("openai", "OpenAI", "https://api.openai.com/v1", "OPENAI_API_KEY",
                      ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o4-mini"]),
    "anthropic": _preset("anthropic", "Anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY",
                         ["claude-sonnet-4-5", "claude-opus-4-1", "claude-haiku-4-5"], type="anthropic"),
    "ollama": _preset("ollama", "Ollama (local)", "http://localhost:11434/v1", "",
                      ["qwen2.5-coder:7b", "qwen2.5-coder:14b", "llama3.1:8b", "deepseek-coder-v2:16b"], local=True),
    "lmstudio": _preset("lmstudio", "LM Studio (local)", "http://localhost:1234/v1", "",
                       ["local-model"], local=True),
    "groq": _preset("groq", "Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY",
                    ["llama-3.3-70b-versatile", "qwen-qwq-32b", "deepseek-r1-distill-llama-70b"]),
    "openrouter": _preset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
                          ["openai/gpt-4o", "anthropic/claude-sonnet-4.5", "google/gemini-2.5-pro"]),
    "deepseek": _preset("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY",
                        ["deepseek-chat", "deepseek-reasoner"]),
    "mistral": _preset("mistral", "Mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY",
                       ["mistral-large-latest", "mistral-small-latest", "codestral-latest"]),
    "google": _preset("google", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/",
                      "GEMINI_API_KEY", ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"]),
    "xai": _preset("xai", "xAI", "https://api.x.ai/v1", "XAI_API_KEY", ["grok-4", "grok-3", "grok-3-mini"]),
    "together": _preset("together", "Together", "https://api.together.xyz/v1", "TOGETHER_API_KEY",
                        ["meta-llama/Llama-4-Maverick-17B-128E-Instruct", "deepseek-ai/DeepSeek-R1"]),
    "fireworks": _preset("fireworks", "Fireworks", "https://api.fireworks.ai/inference/v1",
                         "FIREWORKS_API_KEY", ["accounts/fireworks/models/llama-v4-17b-instruct"]),
    "perplexity": _preset("perplexity", "Perplexity", "https://api.perplexity.ai", "PERPLEXITY_API_KEY",
                          ["sonar-pro", "sonar"]),
    "cerebras": _preset("cerebras", "Cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY",
                        ["llama-3.3-70b", "qwen-3-235b-a22b"]),
    "mock": _preset("mock", "Demo (mock, no key)", "", "", ["codero-mock"], local=True),
}


def provider_defs(cfg) -> dict[str, dict]:
    """All provider definitions: presets, overridden/shadowed by user entries."""
    defs = {pid: dict(defn) for pid, defn in PRESETS.items()}
    for pid, user_defn in (cfg.get("providers") or {}).items():
        base = dict(defs.get(pid, {}))
        base.update(user_defn or {})
        base["id"] = pid
        base.setdefault("label", pid)
        base.setdefault("type", "openai")
        base.setdefault("base_url", "")
        base.setdefault("api_key_env", "")
        base.setdefault("models", [])
        base.setdefault("default_model", base["models"][0] if base["models"] else "")
        defs[pid] = base
    return defs


def get_provider_def(cfg, provider_id: str) -> dict | None:
    return provider_defs(cfg).get(str(provider_id).lower())


def provider_has_key(cfg, provider_id: str) -> bool:
    """True if the provider is local, or a key is set (stored or via env)."""
    defn = get_provider_def(cfg, provider_id)
    if not defn:
        return False
    if defn.get("local"):
        return True
    if any(host in str(defn.get("base_url", "")).lower() for host in ("localhost", "127.0.0.1", "::1")):
        return True
    if defn.get("api_key"):
        return True
    env_name = defn.get("api_key_env") or ""
    if env_name and os.environ.get(env_name):
        return True
    if provider_id == "openai" and os.environ.get("CODERO_API_KEY"):
        return True
    return False


def create_provider(cfg, cli: dict | None = None):
    """Build a provider from config (+ optional CLI overrides).

    Resolution order for the active provider id: CLI --provider, then
    cfg["provider"]. The definition comes from user providers first,
    then presets. Unknown ids are treated as OpenAI-compatible custom
    providers using cfg base_url / api_key as a fallback.
    """
    overrides = dict(cli or {})
    provider_id = str(overrides.get("provider") or cfg.get("provider", "openai")).lower()
    defn = provider_defs(cfg).get(provider_id, {})
    ptype = defn.get("type", "openai")
    model = overrides.get("model") or defn.get("default_model") or cfg.get("model") or "gpt-4o-mini"
    base_url = overrides.get("base_url") or defn.get("base_url") or cfg.get("base_url", "https://api.openai.com/v1")
    api_key = overrides.get("api_key") or defn.get("api_key") or ""
    if not api_key:
        env_name = defn.get("api_key_env") or cfg.get("api_key_env") or ""
        if env_name and os.environ.get(env_name):
            api_key = os.environ[env_name]
        elif provider_id == "openai" and os.environ.get("CODERO_API_KEY"):
            api_key = os.environ["CODERO_API_KEY"]
        else:
            api_key = cfg.resolved_api_key() if provider_id in ("openai", "anthropic") else ""
    if provider_id == "mock" or ptype == "mock":
        return MockProvider(model)
    if ptype == "anthropic":
        return AnthropicProvider(model, base_url if "anthropic" in base_url else "https://api.anthropic.com", api_key)
    return OpenAICompatProvider(model, base_url, api_key)
