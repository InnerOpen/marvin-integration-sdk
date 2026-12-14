"""The AI provider contract: a model vendor (OpenAI, Anthropic, Ollama…) as a site-wide plugin.

An AI provider plugin is a package the platform operator installs, never a workspace. It exposes one
``AIProviderPlugin`` per vendor API through a ``marvin.ai_providers`` entry point. Every workspace can
then pick that provider in its AI settings, with the platform's credentials or its own.

A provider is a subclass of ``AIProvider``. It declares:

- **credentials** (``Credential``): what it needs to connect (``api_key``, ``base_url``, or an option
  such as Azure's ``api_version``). Marvin fills them from the platform's settings (``<SLUG>_<KEY>``,
  e.g. ``OPENAI_API_KEY``) or from a workspace's secret and provider row, masks secrets wherever it
  shows them, and builds the provider with ``from_credentials``.
- **capabilities**: ``supports_vision``, ``supports_structured_output``, ``supports_embeddings``,
  ``supports_tool_calls``, ``supports_model_pull``. Marvin only offers what the flags say.
- **prices** (``ModelPrice`` per model id) and ``self_hosted``: how Marvin estimates what a run cost.
  A dated snapshot (``gpt-4o-2024-08-06``) takes the price of the id it extends.
- **models**: ``default_model``, ``suggested_models`` for the AI settings' model picker, and
  ``default_embedding_model``.

Messages, tool calls and results use the vendor-neutral types below; the provider translates them to
its own API. Run the conformance kit (``marvin_integration_sdk.ai.testing``) against your provider over
a fake transport: Marvin runs the same kit against its reference fake.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ..base import ContentBlueprint

__all__ = [
    "API_KEY",
    "BASE_URL",
    "CAPABILITIES",
    "ENTRY_POINT_GROUP",
    "AIConfigError",
    "AIProvider",
    "AIProviderPlugin",
    "CompletionOptions",
    "CompletionResult",
    "Credential",
    "ImagePart",
    "Message",
    "ModelPrice",
    "ToolCall",
    "ToolDefinition",
    "cache_priced",
    "deserialize_messages",
    "masked_credentials",
    "price_for",
    "read_credentials",
    "serialize_messages",
]

ENTRY_POINT_GROUP = "marvin.ai_providers"
"""The entry-point group Marvin discovers AI provider plugins from."""

_SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
MASK = "****"


class AIConfigError(ValueError):
    """A provider isn't installed or can't be built from its credentials. The message never carries a secret."""


# --------------------------------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """One value a provider needs to connect.

    ``api_key`` comes from a secret (the platform's ``<SLUG>_API_KEY``, or the workspace secret its AI
    settings name); ``base_url`` from ``<SLUG>_BASE_URL`` or the workspace's provider row; any other key
    is an option, read from ``<SLUG>_<KEY>`` or the provider row's metadata.
    """

    key: str
    label: str = ""
    secret: bool = False
    """Masked wherever Marvin shows the value (admin pages, logs)."""
    required: bool = False
    default: str | None = None
    help: str = ""

    def env(self, slug: str) -> str:
        """The platform setting Marvin reads this from, e.g. ``OPENAI_API_KEY``."""
        return f"{slug}_{self.key}".upper().replace("-", "_")


API_KEY = Credential("api_key", "API key", secret=True, required=True)
"""The usual credential: a vendor API key, kept in a secret."""
BASE_URL = Credential("base_url", "Base URL", help="Leave empty for the vendor's own endpoint.")
"""An optional endpoint override (a proxy, a compatible server)."""


def read_credentials(credentials: Iterable[Credential], source: Mapping[str, Any], *, require: bool = True) -> dict[str, Any]:
    """The declared credentials' values from ``source`` (keyed by ``Credential.key``), defaults filled
    in. With ``require``, raises ``AIConfigError`` naming every required credential that has no value."""
    values: dict[str, Any] = {}
    missing: list[str] = []
    for c in credentials:
        value = source.get(c.key)
        if value is None or value == "":
            value = c.default
        if c.required and (value is None or value == ""):
            missing.append(c.key)
        values[c.key] = value
    if require and missing:
        raise AIConfigError(f"missing credential(s): {', '.join(missing)}")
    return values


def masked_credentials(credentials: Iterable[Credential], values: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` safe to show: a secret that is set reads ``****``."""
    secret = {c.key for c in credentials if c.secret}
    return {k: (MASK if k in secret and v not in (None, "") else v) for k, v in values.items()}


# --------------------------------------------------------------------------------------------------
# Prices
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens, input (prompt) and output (completion) separately. ``cached_input_per_1m`` is what a
    prompt token served from the provider's prompt cache costs and ``cache_write_per_1m`` what writing one into it
    costs (Anthropic bills writes at a premium; OpenAI and Google don't); None for either means the input rate, so an
    unknown cache price never underestimates."""

    input_per_1m: float
    output_per_1m: float
    cached_input_per_1m: float | None = None
    cache_write_per_1m: float | None = None

    def cost(self, prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0, cache_write_tokens: int = 0) -> float:
        """``cached_prompt_tokens`` and ``cache_write_tokens`` are parts of ``prompt_tokens`` (never more than it)."""
        cached = min(max(cached_prompt_tokens, 0), prompt_tokens)
        written = min(max(cache_write_tokens, 0), prompt_tokens - cached)
        plain = prompt_tokens - cached - written
        cached_rate = self.input_per_1m if self.cached_input_per_1m is None else self.cached_input_per_1m
        write_rate = self.input_per_1m if self.cache_write_per_1m is None else self.cache_write_per_1m
        per_1m = plain * self.input_per_1m + cached * cached_rate + written * write_rate + completion_tokens * self.output_per_1m
        return round(per_1m / 1_000_000, 8)


def cache_priced(input_per_1m: float, output_per_1m: float, *, cache_read_ratio: float = 0.1, cache_write_ratio: float | None = None) -> ModelPrice:
    """A ``ModelPrice`` whose prompt-cache rates follow the input rate, as vendors publish them: a cached token costs
    ``cache_read_ratio`` of the input rate, writing one costs ``cache_write_ratio`` of it (None: no write premium)."""
    return ModelPrice(
        input_per_1m=input_per_1m,
        output_per_1m=output_per_1m,
        cached_input_per_1m=round(input_per_1m * cache_read_ratio, 6),
        cache_write_per_1m=None if cache_write_ratio is None else round(input_per_1m * cache_write_ratio, 6),
    )


def price_for(prices: Mapping[str, ModelPrice], model_id: str) -> ModelPrice | None:
    """The exact model id first, then the longest known id it extends with a "-" (dated snapshots like
    ``gpt-4o-2024-08-06``). ``gpt-5.6-luna`` does not fall back to ``gpt-5``. None when unknown."""
    if model_id in prices:
        return prices[model_id]
    extended = [known for known in prices if model_id.startswith(known + "-")]
    return prices[max(extended, key=len)] if extended else None


# --------------------------------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------------------------------


@dataclass
class ImagePart:
    """Provider-agnostic inline image for multimodal messages.

    ``data`` is base64-encoded image bytes; ``mime_type`` is e.g. ``image/png``. A multimodal Message
    carries content = list mixing str (text) and ImagePart; each provider translates ImagePart into its
    own format.
    """

    data: str
    mime_type: str


@dataclass
class ToolDefinition:
    """A tool the model may call. ``input_schema`` is a JSON schema of the tool's arguments; each
    provider translates it into its own tool/function format in ``complete_with_tools``."""

    name: str
    description: str
    input_schema: dict


@dataclass
class ToolCall:
    """A model's request to call a tool. ``id`` correlates the call with its result (echoed back on the
    role="tool" Message); ``arguments`` is the decoded argument object."""

    id: str
    name: str
    arguments: dict
    extra: dict = field(default_factory=dict)
    """What the vendor wants echoed back with this call (e.g. Gemini's thought signature). JSON-safe: it is stored with a
    paused run's transcript. Only the provider that set it reads it."""


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str | list  # str, or list mixing str (text) and ImagePart (image) for multimodal
    # Tool-calling round-trip (both optional; only used on the complete_with_tools path):
    tool_calls: list[ToolCall] | None = None  # role="assistant": tool calls the model requested
    tool_call_id: str | None = None  # role="tool": the ToolCall.id this message answers


def serialize_messages(messages: list[Message]) -> list[dict]:
    """Messages → JSON-safe dicts (so a paused run's transcript can be stored).

    str content stays a str; list content becomes ``[{"type": "text", "text"} | {"type": "image", "data",
    "mime_type"}]``; tool calls and tool_call_id ride along. ``deserialize_messages`` inverts it.
    """
    out: list[dict] = []
    for m in messages:
        if isinstance(m.content, str):
            content: str | list = m.content
        else:
            content = [
                {"type": "image", "data": part.data, "mime_type": part.mime_type}
                if isinstance(part, ImagePart)
                else {"type": "text", "text": str(part)}
                for part in m.content
            ]
        d: dict = {"role": m.role, "content": content}
        if m.tool_calls:
            d["tool_calls"] = [
                {"id": c.id, "name": c.name, "arguments": dict(c.arguments or {}), **({"extra": dict(c.extra)} if c.extra else {})}
                for c in m.tool_calls
            ]
        if m.tool_call_id:
            d["tool_call_id"] = m.tool_call_id
        out.append(d)
    return out


def _tool_call(data: dict) -> ToolCall:
    return ToolCall(
        id=str(data.get("id")), name=str(data.get("name")), arguments=dict(data.get("arguments") or {}), extra=dict(data.get("extra") or {})
    )


def deserialize_messages(data) -> list[Message]:
    out: list[Message] = []
    for d in data or []:
        if not isinstance(d, dict):
            continue
        raw = d.get("content", "")
        if isinstance(raw, list):
            content: str | list = [
                ImagePart(data=str(part.get("data") or ""), mime_type=str(part.get("mime_type") or "image/png"))
                if isinstance(part, dict) and part.get("type") == "image"
                else str(part.get("text", "") if isinstance(part, dict) else part)
                for part in raw
            ]
        else:
            content = "" if raw is None else str(raw)
        calls = d.get("tool_calls") or None
        out.append(
            Message(
                role=str(d.get("role") or "user"),
                content=content,
                tool_calls=[_tool_call(c) for c in calls] if calls else None,
                tool_call_id=d.get("tool_call_id") or None,
            )
        )
    return out


@dataclass
class CompletionOptions:
    max_tokens: int | None = None
    # None = leave it to the model's default. Many models (reasoning ones) refuse anything else.
    temperature: float | None = None
    top_p: float | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class CompletionResult:
    content: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    raw: dict = field(default_factory=dict)
    # Parts of prompt_tokens the provider served from its prompt cache / wrote into it (0 when it has no cache or
    # didn't say). prompt_tokens stays the whole prompt, so a caller that ignores these is merely pessimistic.
    cached_prompt_tokens: int = 0
    cache_write_tokens: int = 0
    # Populated by complete_with_tools when the model asks to call tools instead of answering:
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None


# --------------------------------------------------------------------------------------------------
# The provider
# --------------------------------------------------------------------------------------------------

CAPABILITIES = ("vision", "structured_output", "embeddings", "tool_calls", "model_pull")
"""The capability flags, as ``supports_<name>`` on the provider class."""


class AIProvider(ABC):
    """One vendor API. Marvin builds an instance per use from ``from_credentials``."""

    provider_type: ClassVar[str] = ""
    """The slug workspaces select it by and executions record (``openai``, ``anthropic``…)."""
    display_name: ClassVar[str] = ""
    logo: ClassVar[str] = ""
    """Optional official logo, as ``IntegrationProvider.logo``: an ``.svg`` or ``.png`` in this class's package, read with
    ``load_logo``. Marvin validates it and shows it beside the provider's name."""
    credentials: ClassVar[tuple[Credential, ...]] = ()

    supports_vision: ClassVar[bool] = False
    supports_structured_output: ClassVar[bool] = False
    supports_embeddings: ClassVar[bool] = False
    supports_tool_calls: ClassVar[bool] = False
    supports_model_pull: ClassVar[bool] = False
    """Can download models on demand (Ollama's /api/pull). Hosted APIs can't."""

    self_hosted: ClassVar[bool] = False
    """Runs cost nothing per token (the operator pays for the hardware, not the call)."""
    prices: ClassVar[Mapping[str, ModelPrice]] = {}
    """Model id → price. A model that isn't here (and isn't a dated snapshot of one) has no estimate."""
    default_model: ClassVar[str | None] = None
    suggested_models: ClassVar[tuple[str, ...]] = ()
    """Chat models the AI settings' picker suggests; any other id the vendor accepts still works."""
    default_embedding_model: ClassVar[str | None] = None

    @classmethod
    def from_credentials(cls, values: Mapping[str, Any]) -> AIProvider:
        """Build the provider from its declared credentials (see ``read_credentials``)."""
        raise NotImplementedError(f"{cls.__name__} does not implement from_credentials")

    @classmethod
    def capabilities(cls) -> dict[str, bool]:
        return {name: bool(getattr(cls, f"supports_{name}", False)) for name in CAPABILITIES}

    @classmethod
    def price(cls, model_id: str) -> ModelPrice | None:
        return price_for(cls.prices, model_id)

    @classmethod
    def estimate_cost(
        cls, model_id: str, prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0, cache_write_tokens: int = 0
    ) -> float | None:
        """Estimated USD for a run; 0.0 when self-hosted; None when the model has no price (shown as
        "—", never as a misleading "Free"). The cached and written counts are the parts of the prompt the
        provider's cache served or stored (CompletionResult), priced at the model's cache rates."""
        if cls.self_hosted:
            return 0.0
        price = cls.price(model_id)
        return price.cost(prompt_tokens, completion_tokens, cached_prompt_tokens, cache_write_tokens) if price else None

    def embed(self, texts: list[str], model: str) -> list[list[float]]:
        """One embedding vector per input text. Providers with embeddings override."""
        raise NotImplementedError(f"{self.provider_type} does not support embeddings")

    def pull_model(self, name: str, on_progress=None) -> None:
        """Download a model into the provider; ``on_progress`` gets ``{status, completed, total}`` per
        update. Only local providers that host their own weights (Ollama) override this."""
        raise NotImplementedError(f"{self.provider_type} does not support pulling models")

    def complete_with_tools(
        self,
        messages: list[Message],
        model: str,
        tools: list[ToolDefinition],
        options: CompletionOptions | None = None,
        tool_choice: str = "auto",
    ) -> CompletionResult:
        """Run one tool-calling turn.

        The model either answers (result.content, result.tool_calls empty) or requests tool calls
        (result.tool_calls populated). The caller — the agent loop — runs each requested tool, appends
        an assistant Message carrying result.tool_calls, then one role="tool" Message per result
        (echoing ToolCall.id via tool_call_id), and calls again until no tool calls remain.
        ``tool_choice`` is "auto" (model decides), "required" (must call a tool), or "none". Providers
        with function/tool calling override this.
        """
        raise NotImplementedError(f"{self.provider_type} does not support tool calling")

    @abstractmethod
    def complete(self, messages: list[Message], model: str, options: CompletionOptions | None = None) -> CompletionResult:
        """Send a chat completion request and return the result."""

    def complete_structured(self, messages: list[Message], model: str, output_schema: dict, options: CompletionOptions | None = None) -> dict:
        """Request structured (JSON) output conforming to output_schema.

        The answer of ``execute_operation`` without its usage, so both send the same request. Implement
        ``execute_operation``, not this. Raises ``ValueError`` when the model's answer isn't JSON.
        """
        parsed, result = self.execute_operation(messages, model, output_schema, options)
        if parsed == {"raw": result.content}:  # execute_operation's default for an answer it could not parse
            raise ValueError(f"{model} did not answer with JSON")
        return parsed

    @abstractmethod
    def list_models(self) -> list[str]:
        """Model ids available from this provider."""

    def test_connection(self) -> tuple[bool, str]:
        """Validate the connection and credentials; ``(success, message)``. Never raises.

        Default (0.23.0): ``list_models``. Override it where listing models proves nothing about the credentials, or
        where a working key may not list them.
        """
        try:
            return True, f"Connected — {len(self.list_models())} models available"
        except Exception as e:  # noqa: BLE001 — reported to the admin, never raised
            return False, str(e)

    def execute_operation(
        self,
        messages: list[Message],
        model: str,
        output_schema: dict,
        options: CompletionOptions | None = None,
    ) -> tuple[dict, CompletionResult]:
        """Run a structured-output operation; return ``(parsed_dict, result_with_usage)``.

        Default: ``complete()`` then parse JSON from the content (code fences stripped). Providers with
        native structured output override this to use it while still returning token usage.
        """
        result = self.complete(messages, model, options)
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", result.content.strip())
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = {"raw": result.content}
        return parsed, result


# --------------------------------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AIProviderPlugin:
    """What a ``marvin.ai_providers`` entry point exports (the object, or a callable returning it).

    ``slug`` is the provider's ``provider_type``. Marvin core ships no AI provider of its own; two plugins
    can't share a slug.
    """

    slug: str
    name: str
    provider: type[AIProvider]
    description: str = ""
    playbooks: tuple[ContentBlueprint, ...] = ()
    """System Playbooks this plugin gives every workspace (0.16.0), read-only and updated with the package: build each with
    ``playbook_blueprint(__package__, "playbooks/<name>", scope="system")``; names start with the plugin's slug and a hyphen."""

    def __post_init__(self) -> None:
        if not _SLUG.match(self.slug or ""):
            raise ValueError(f"invalid AI provider slug {self.slug!r} (lower-case letters, digits, '-', '_')")
        if not (isinstance(self.provider, type) and issubclass(self.provider, AIProvider)):
            raise TypeError(f"AI provider plugin {self.slug!r}: provider must be an AIProvider subclass")
        if self.provider.provider_type != self.slug:
            raise ValueError(f"AI provider plugin {self.slug!r}: its provider's provider_type is {self.provider.provider_type!r}")
        keys = [c.key for c in self.provider.credentials]
        if len(keys) != len(set(keys)):
            raise ValueError(f"AI provider plugin {self.slug!r}: a credential is declared twice ({', '.join(keys)})")
