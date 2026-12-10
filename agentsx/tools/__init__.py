"""Tool registry and built-in tools.

Usage::

    registry = ToolRegistry()
    registry.register(read_tool)
    registry.call("read", path="/tmp/foo.txt")

Toolset support (inspired by Hermes-Agent's toolset composition):
    Tools can be grouped into named toolsets for enable/disable::

        @tool(description="Read a file", toolset="read")
        def read(path: str) -> str: ...

        registry.enable_toolset("read")
        registry.disable_toolset("write")
"""

import inspect
import json
import re
import sys
import types
import typing
from collections.abc import Callable
from contextvars import ContextVar, Token
from enum import Enum
from typing import Any, TypeVar

from agentsx.protocol.errors import ToolError
from agentsx.protocol.messages import ToolResult, ToolResultStatus

_F = TypeVar("_F", bound=Callable[..., Any])

# ── Predefined toolset names ────────────────────────────────

TOOLSET_READ = "read"
"""Read-only file and data inspection tools."""

TOOLSET_WRITE = "write"
"""File modification and creation tools."""

TOOLSET_EXEC = "exec"
"""Shell/command execution tools."""

TOOLSET_WEB = "web"
"""Web search and fetch tools."""

TOOLSET_ORCHESTRATION = "orchestration"
"""Sub-agent and delegation tools."""

TOOLSET_VISION = "vision"
"""Image analysis tools."""

TOOLSET_MCP = "mcp"
"""External MCP server tool calls."""

ALL_TOOLSETS = frozenset(
    {
        TOOLSET_READ,
        TOOLSET_WRITE,
        TOOLSET_EXEC,
        TOOLSET_WEB,
        TOOLSET_ORCHESTRATION,
        TOOLSET_VISION,
        TOOLSET_MCP,
    }
)


class ToolSpec:
    """Describes a tool that an LLM can invoke."""

    def __init__(
        self,
        name: str,
        description: str,
        fn: Callable[..., Any],
        parameters: dict[str, object] | None = None,
        check_fn: Callable[[], bool] | None = None,
        toolset: str = "",
    ) -> None:
        self.name = name
        self.description = description
        self.fn = fn
        self.parameters = parameters or _json_schema(fn)
        self.check_fn = check_fn or (lambda: True)
        self.toolset = toolset

    def to_openai_format(self) -> dict[str, object]:
        """Return an OpenAI-compatible tool definition dict."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_anthropic_format(self) -> dict[str, object]:
        """Return an Anthropic-compatible tool definition dict."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }

    async def call(self, **kwargs: object) -> ToolResult:
        """Execute the tool and return a structured ToolResult."""
        try:
            coerced = _coerce_tool_arguments(self.fn, dict(kwargs))
            result = self.fn(**coerced)
            if inspect.iscoroutine(result):
                result = await result
            return ToolResult(
                tool_call_id="",
                status=ToolResultStatus.SUCCESS,
                content=str(result),
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_call_id="",
                status=ToolResultStatus.ERROR,
                content=str(exc),
                error=exc,
            )

    def __call__(self, *args: object, **kwargs: object) -> Any:
        """Forward direct invocation to the underlying callable."""
        return self.fn(*args, **kwargs)


class ToolRegistry:
    """Manages a collection of ToolSpecs with toolset support.

    Toolsets allow grouping tools into named categories for
    enable/disable.  Only tools from enabled toolsets are
    exposed to the LLM.

    When no toolsets are explicitly enabled, all tools are
    visible (backward-compatible default).
    """

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._enabled_toolsets: set[str] = set()
        self._toolset_mode: bool = False
        """When True, only tools from enabled toolsets are listed."""

    # ── Registration ─────────────────────────────────────────

    def register(self, tool: ToolSpec) -> None:
        """Register a tool by name."""
        self._tools[tool.name] = tool

    def register_all(self, *tools: ToolSpec) -> None:
        """Register multiple tools at once."""
        for t in tools:
            self.register(t)

    # ── Toolset management ───────────────────────────────────

    def enable_toolset(self, name: str) -> None:
        """Enable a toolset. Activates toolset filtering mode."""
        self._toolset_mode = True
        self._enabled_toolsets.add(name)

    def disable_toolset(self, name: str) -> None:
        """Disable a toolset."""
        self._enabled_toolsets.discard(name)

    def enable_all_toolsets(self) -> None:
        """Enable all known toolsets and disable filtering."""
        self._toolset_mode = False
        self._enabled_toolsets.clear()

    def is_toolset_enabled(self, name: str) -> bool:
        """Check if a toolset is enabled."""
        if not self._toolset_mode:
            return True
        return name in self._enabled_toolsets

    def list_enabled_toolsets(self) -> list[str]:
        """Return names of all enabled toolsets."""
        return sorted(self._enabled_toolsets)

    # ── Lookup and execution ─────────────────────────────────

    def get(self, name: str) -> ToolSpec | None:
        """Look up a tool by name."""
        return self._tools.get(name)

    def __contains__(self, name: str) -> bool:
        """Check if a tool exists in the registry."""
        return name in self._tools

    async def call(self, name: str, /, **kwargs: object) -> ToolResult:
        """Look up and call a tool by name, returning a ToolResult."""
        tool = self.get(name)
        if tool is None:
            return ToolResult(
                tool_call_id="",
                status=ToolResultStatus.ERROR,
                content=f"Unknown tool: '{name}'",
                error=ToolError(f"Unknown tool: '{name}'"),
            )
        return await self._execute_tool_call(tool, **kwargs)

    async def _execute_tool_call(
        self,
        tool: ToolSpec,
        **kwargs: object,
    ) -> ToolResult:
        """Execute *tool* while ensuring this registry is bound in ContextVar."""
        if _CURRENT_REGISTRY_VAR.get() is None:
            token = bind_tool_registry(self)
            try:
                return await tool.call(**kwargs)
            finally:
                reset_tool_registry(token)
        return await tool.call(**kwargs)

    # ── Listing (respects toolset filters) ───────────────────

    def list_tools(self) -> list[ToolSpec]:
        """Return all registered tools, filtered by enabled toolsets."""
        if not self._toolset_mode:
            return list(self._tools.values())
        return [
            t
            for t in self._tools.values()
            if not t.toolset or t.toolset in self._enabled_toolsets
        ]

    def to_openai_tools(self) -> list[dict[str, object]]:
        """Return OpenAI-compatible tool definitions, filtered by check_fn + toolset."""
        return [
            t.to_openai_format()
            for t in self._tools.values()
            if t.check_fn() and self._is_visible(t)
        ]

    def to_anthropic_tools(self) -> list[dict[str, object]]:
        """Anthropic tool definitions, filtered by check_fn + toolset."""
        return [
            t.to_anthropic_format()
            for t in self._tools.values()
            if t.check_fn() and self._is_visible(t)
        ]

    def _is_visible(self, tool: ToolSpec) -> bool:
        """Check if a tool should be visible to the LLM."""
        if not self._toolset_mode:
            return True
        if not tool.toolset:
            return True
        return tool.toolset in self._enabled_toolsets

    # ── Toolset info ─────────────────────────────────────────

    def list_toolsets(self) -> dict[str, list[ToolSpec]]:
        """Return all tools grouped by toolset."""
        groups: dict[str, list[ToolSpec]] = {}
        for t in self._tools.values():
            ts = t.toolset or "_ungrouped"
            groups.setdefault(ts, []).append(t)
        return groups

    def format_toolset_catalog(self) -> str:
        """Describe disabled toolsets when progressive tool loading is active."""
        if not self._toolset_mode:
            return ""
        disabled: list[str] = []
        for name, specs in sorted(self.list_toolsets().items()):
            if name == "_ungrouped" or name in self._enabled_toolsets:
                continue
            names = ", ".join(s.name for s in specs if s.check_fn())
            if names:
                disabled.append(f"- **{name}**: {names}")
        if not disabled:
            return ""
        header = (
            "## Deferred Toolsets (call tool_request_toolset to activate on demand):"
        )
        return "\n".join([header, *disabled])


_CURRENT_REGISTRY_VAR: ContextVar[ToolRegistry | None] = ContextVar(
    "agentsx_current_tool_registry",
    default=None,
)


def bind_tool_registry(registry: ToolRegistry | None) -> Token[ToolRegistry | None]:
    """Bind *registry* to the current async execution context."""
    return _CURRENT_REGISTRY_VAR.set(registry)


def reset_tool_registry(token: Token[ToolRegistry | None]) -> None:
    """Restore a previously bound ToolRegistry context token."""
    _CURRENT_REGISTRY_VAR.reset(token)


def get_current_tool_registry() -> ToolRegistry | None:
    """Return the ToolRegistry bound to the current async context, if any."""
    return _CURRENT_REGISTRY_VAR.get()


def tool(
    name: str | None = None,
    description: str | None = None,
    check_fn: Callable[[], bool] | None = None,
    toolset: str = "",
) -> Callable[[_F], ToolSpec]:
    """Decorator that wraps a function into a ``ToolSpec``.

    Usage::

        @tool(description="Read a file", toolset="read")
        def read(path: str) -> str: ...

        @tool(description="LSP diagnostics", check_fn=lambda: has_lsp())
        def lsp_diagnostics(path: str) -> str: ...
    """

    def decorator(fn: _F) -> ToolSpec:
        tool_name = name if name is not None else fn.__name__
        tool_desc = description if description is not None else (fn.__doc__ or "")
        return ToolSpec(
            name=tool_name,
            description=tool_desc,
            fn=fn,
            check_fn=check_fn,
            toolset=toolset,
        )

    return decorator


# ── Helpers ────────────────────────────────────────────────────────────

_JSON_TYPE_MAP: dict[str, str] = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "None": "null",
    "NoneType": "null",
    "list": "array",
    "dict": "object",
    "set": "array",
    "tuple": "array",
    "frozenset": "array",
}


def _json_schema(fn: Callable[..., Any]) -> dict[str, object]:
    """Derive a minimal JSON schema from a function's signature.

    Handles ``X | Y`` unions (Python 3.10+), ``typing.Union``,
    ``typing.Optional``, ``Literal``, ``Enum``, and generic containers
    (``list[str]``, ``dict[str, int]``).
    """
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return {"type": "object", "properties": {}}

    properties: dict[str, object] = {}
    required: list[str] = []

    for param_name, param in sig.parameters.items():
        if param_name in ("self", "cls"):
            continue

        annotation = param.annotation
        is_optional = False

        if annotation is inspect.Parameter.empty:
            schema: dict[str, object] = {"type": "string"}
        else:
            # Detect Union[X, None] / Optional[X] / X | None
            origin = getattr(annotation, "__origin__", None)
            is_union_type = origin is typing.Union or (
                sys.version_info >= (3, 10) and origin is types.UnionType
            )

            if is_union_type:
                args = typing.get_args(annotation)
                non_none = [a for a in args if a is not type(None)]
                if len(non_none) < len(args):
                    is_optional = True
                if len(non_none) == 1:
                    schema = _build_schema_type(non_none[0])
                elif len(non_none) > 1:
                    schema = _build_schema_type(non_none[0])
                else:
                    schema = {"type": "null"}
            else:
                schema = _build_schema_type(annotation)

        # Parameters with default values or Optional types are not required
        has_default = param.default is not inspect.Parameter.empty
        if not has_default and not is_optional:
            required.append(param_name)

        properties[param_name] = schema

    return {"type": "object", "properties": properties, "required": required}


def _build_schema_type(annotation: type) -> dict[str, object]:
    """Build a JSON Schema fragment for a single Python type."""
    origin = getattr(annotation, "__origin__", None)

    # Literal["a", "b", "c"]
    if origin is typing.Literal:
        values = typing.get_args(annotation)
        return {"type": "string", "enum": list(values)}

    # Enum subclass
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return {"type": "string", "enum": [e.value for e in annotation]}

    # Generic containers
    if origin:
        args = typing.get_args(annotation)
        type_name = origin.__name__
        json_type = _JSON_TYPE_MAP.get(type_name, "string")

        if json_type == "array" and args:
            items_schema = _build_schema_type(args[0])
            return {"type": "array", "items": items_schema}

        if json_type == "object" and len(args) >= 2:
            # dict[str, SomeType] → additionalProperties
            value_schema = _build_schema_type(args[1])
            return {"type": "object", "additionalProperties": value_schema}

        return {"type": json_type}

    # Primitive types
    type_name = getattr(annotation, "__name__", str(annotation))
    return {"type": _JSON_TYPE_MAP.get(type_name, "string")}


_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_STR_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _unwrap_optional(annotation: object) -> object:
    """Return the primary non-None type inside an Optional/Union annotation."""
    origin = getattr(annotation, "__origin__", None)
    is_union = origin is typing.Union or (
        sys.version_info >= (3, 10) and origin is types.UnionType
    )
    if not is_union:
        return annotation
    non_none = [a for a in typing.get_args(annotation) if a is not type(None)]
    return non_none[0] if len(non_none) == 1 else annotation


def _coerce_single_value(value: object, target_type: object) -> object:
    """Coerce stringified LLM tool arguments into their annotated Python types."""
    if not isinstance(value, str):
        if (
            target_type is float
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            return float(value)
        return value

    stripped = value.strip()
    if target_type is int and _INT_STR_RE.match(stripped):
        return int(stripped)
    if target_type is float and _FLOAT_STR_RE.match(stripped):
        return float(stripped)
    if target_type is bool:
        low = stripped.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False

    origin = getattr(target_type, "__origin__", None)
    if origin in (list, tuple, set) and stripped.startswith("["):
        try:
            parsed_seq: object = json.loads(stripped)
            if isinstance(parsed_seq, list):
                if origin is tuple:
                    return tuple(parsed_seq)
                if origin is set:
                    return set(parsed_seq)
                return parsed_seq
        except json.JSONDecodeError:
            return value
    if origin is dict and stripped.startswith("{"):
        try:
            parsed_dict: object = json.loads(stripped)
            if isinstance(parsed_dict, dict):
                return parsed_dict
        except json.JSONDecodeError:
            return value
    return value


def _coerce_tool_arguments(
    fn: Callable[..., Any],
    kwargs: dict[str, object],
) -> dict[str, object]:
    """Conservatively coerce mismatched stringified values against *fn* types."""
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return kwargs

    out = dict(kwargs)
    for name, val in kwargs.items():
        param = sig.parameters.get(name)
        if param is None or param.annotation is inspect.Parameter.empty:
            continue
        target = _unwrap_optional(param.annotation)
        out[name] = _coerce_single_value(val, target)
    return out
