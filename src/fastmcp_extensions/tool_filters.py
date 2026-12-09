# Copyright (c) 2025 Airbyte, Inc., all rights reserved.
"""Standard tool filters for MCP servers.

This module provides pre-defined config args and filter functions for common
tool filtering use cases. These can be used individually or together via the
`include_standard_tool_filters=True` parameter on `mcp_server()`.

## Key Components

- **Config Args**: Pre-defined MCPServerConfigArg instances for standard filters
- **Filter Functions**: Public filter functions that can be used individually
- **Constants**: Config names, env vars, headers, URL query params, and annotation keys

## Basic Usage

Use standard filters automatically:

```py
from fastmcp_extensions import mcp_server

app = mcp_server(
    display_name="my-server",
    include_standard_tool_filters=True,
)
```

Or use individual filters:

```py
from fastmcp_extensions import mcp_server, ToolFilterMiddleware
from fastmcp_extensions.tool_filters import (
    readonly_mode_filter,
    READONLY_MODE_CONFIG_ARG,
)

app = mcp_server(
    display_name="my-server",
    server_config_args=[READONLY_MODE_CONFIG_ARG],
)
app.add_middleware(ToolFilterMiddleware(app, tool_filter=readonly_mode_filter))
```
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from fastmcp import FastMCP
from fastmcp.apps import UI_EXTENSION_ID
from fastmcp.server.dependencies import get_http_request
from mcp.types import Tool

from fastmcp_extensions.annotations import (
    DESTRUCTIVE_HINT,
    READ_ONLY_HINT,
    UI_META_KEY,
    standard_annotation_field_names,
)
from fastmcp_extensions.capability_tokens import client_supports_extension
from fastmcp_extensions.server_config import (
    MCPServerConfig,
    MCPServerConfigArg,
    get_mcp_config,
    near_miss_url_param_error,
)
from fastmcp_extensions.tool_traits import Capability, get_tool_traits


class ToolUnavailableError(ValueError):
    """Raised when a tool filter rejects a call to a registered tool.

    A subclass of `ValueError`, which is what earlier releases raised.
    """


ToolFilterFn = Callable[[Tool, FastMCP], bool]
"""Type alias for tool filter functions.

A tool filter function takes a Tool object and the FastMCP app,
and returns True if the tool should be visible, False to hide it.

The FastMCP app is passed so the filter can call get_mcp_config()
to access request-specific configuration values (from HTTP headers, URL query
params, env vars, or defaults).

Example:
    ```python
    def readonly_filter(tool: Tool, app: FastMCP) -> bool:
        if get_mcp_config(app, "readonly_mode") == "1":
            annotations = tool.annotations
            if annotations is None:
                return False
            return getattr(annotations, "read_only_hint", False)
        return True
    ```
"""

logger = logging.getLogger(__name__)

# =============================================================================
# Constants - Config Names
# =============================================================================

CONFIG_READONLY_MODE = "readonly_mode"
"""Config name for read-only mode."""

CONFIG_NO_DESTRUCTIVE_TOOLS = "no_destructive_tools"
"""Config name for hiding destructive tools."""

CONFIG_EXCLUDE_MODULES = "exclude_modules"
"""Config name for excluding tools by module name."""

CONFIG_INCLUDE_MODULES = "include_modules"
"""Config name for including only specific modules."""

CONFIG_EXCLUDE_TOOLS = "exclude_tools"
"""Config name for excluding specific tools by name."""

CONFIG_NO_CLIENT_FILESYSTEM = "no_client_filesystem"
"""Config name for hiding tools that require client filesystem access."""

CONFIG_TRUSTED_EXECUTION = "trusted_execution"
"""Config name for the trusted-execution master gate.

When disabled (the default), tools annotated `requiresClientFilesystem=True`
(local connector execution, filesystem reads, cache/SQL, smoke tests) are hidden.
Granular filters such as `no_client_filesystem` layer *under* this gate and can
only further-restrict, never widen.
"""

# =============================================================================
# Constants - Environment Variables
# =============================================================================

ENV_READONLY_MODE = "MCP_READONLY_MODE"
"""Environment variable for read-only mode."""

ENV_NO_DESTRUCTIVE_TOOLS = "MCP_NO_DESTRUCTIVE_TOOLS"
"""Environment variable for hiding destructive tools."""

ENV_EXCLUDE_MODULES = "MCP_EXCLUDE_MODULES"
"""Environment variable for excluding tools by module name."""

ENV_INCLUDE_MODULES = "MCP_INCLUDE_MODULES"
"""Environment variable for including only specific modules."""

ENV_EXCLUDE_TOOLS = "MCP_EXCLUDE_TOOLS"
"""Environment variable for excluding specific tools by name."""

ENV_NO_CLIENT_FILESYSTEM = "MCP_NO_CLIENT_FILESYSTEM"
"""Environment variable for hiding tools that require client filesystem access."""

ENV_TRUSTED_EXECUTION = "MCP_TRUSTED_EXECUTION"
"""Environment variable for the trusted-execution master gate (generic default).

This is the library's generic default env var. A host application may back the
`trusted_execution` config with its own env var by supplying a replacement
`MCPServerConfigArg` named `trusted_execution` (host-supplied config args take
precedence over the standard ones); see `TRUSTED_EXECUTION_CONFIG_ARG`.
"""

# =============================================================================
# Constants - HTTP Headers
# =============================================================================

HEADER_READONLY_MODE = "X-MCP-Readonly-Mode"
"""HTTP header for read-only mode."""

HEADER_NO_DESTRUCTIVE_TOOLS = "X-MCP-No-Destructive-Tools"
"""HTTP header for hiding destructive tools."""

HEADER_EXCLUDE_MODULES = "X-MCP-Exclude-Modules"
"""HTTP header for excluding tools by module name."""

HEADER_INCLUDE_MODULES = "X-MCP-Include-Modules"
"""HTTP header for including only specific modules."""

HEADER_EXCLUDE_TOOLS = "X-MCP-Exclude-Tools"
"""HTTP header for excluding specific tools by name."""

# =============================================================================
# Constants - URL Query Parameters
# =============================================================================

URL_PARAM_READONLY_MODE = "read-only"
"""URL query parameter for read-only mode."""

URL_PARAM_READONLY_MODE_DISALLOWED_KEYS = {
    key: near_miss_url_param_error(key, URL_PARAM_READONLY_MODE)
    for key in (
        "readonly",
        "read_only",
        "readonly-mode",
        "readonly_mode",
        "read-only-mode",
        "read_only_mode",
        "readonlymode",
    )
}
"""Unsupported near-miss spellings for the read-only URL query parameter."""

# NOTE: `no_client_filesystem` and `trusted_execution` deliberately have no HTTP
# header or URL query parameter. They govern the backend host's
# filesystem/execution exposure profile, which must be server-determined and
# never caller-controlled: either source would let a remote caller change the
# security footprint of the deployment.
# Only read-only mode also accepts a URL query parameter. The other
# self-restricting filters remain header- and environment-controlled.

# =============================================================================
# Constants - Annotation Keys
# =============================================================================

ANNOTATION_READ_ONLY_HINT = READ_ONLY_HINT
"""Annotation key for read-only hint (MCP spec)."""

ANNOTATION_DESTRUCTIVE_HINT = DESTRUCTIVE_HINT
"""Annotation key for destructive hint (MCP spec)."""

# =============================================================================
# Standard Config Args
# =============================================================================

READONLY_MODE_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_READONLY_MODE,
    http_header_key=HEADER_READONLY_MODE,
    url_param_key=URL_PARAM_READONLY_MODE,
    disallowed_url_param_keys=URL_PARAM_READONLY_MODE_DISALLOWED_KEYS,
    url_param_allowed_values=("true", "false", "1", "0"),
    env_var=ENV_READONLY_MODE,
    default="0",
    required=False,
)
"""Standard config arg for read-only mode.

When set to "1", only tools with readOnlyHint=True annotation will be visible.
Can be set via the X-MCP-Readonly-Mode header, the `?read-only=true` URL query
param, or the MCP_READONLY_MODE env var. A request can enable read-only mode
but cannot disable it when the server's configured env var enables it.
"""

NO_DESTRUCTIVE_TOOLS_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_NO_DESTRUCTIVE_TOOLS,
    http_header_key=HEADER_NO_DESTRUCTIVE_TOOLS,
    env_var=ENV_NO_DESTRUCTIVE_TOOLS,
    default="0",
    required=False,
)
"""Standard config arg for hiding destructive tools.

When set to "1" or "true", tools with destructiveHint=True annotation will be hidden.
Can be set via the X-MCP-No-Destructive-Tools header or the
MCP_NO_DESTRUCTIVE_TOOLS env var. Either can enable the restriction.
"""

EXCLUDE_MODULES_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_EXCLUDE_MODULES,
    http_header_key=HEADER_EXCLUDE_MODULES,
    env_var=ENV_EXCLUDE_MODULES,
    default="",
    required=False,
)
"""Standard config arg for excluding tools by module name.

Comma-separated list of module names to exclude. Tools from these modules will be hidden.
Can be set via the X-MCP-Exclude-Modules header or the MCP_EXCLUDE_MODULES env var.
Exclusions from both sources apply. Mutually exclusive with include_modules
within the same source.
"""

INCLUDE_MODULES_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_INCLUDE_MODULES,
    http_header_key=HEADER_INCLUDE_MODULES,
    env_var=ENV_INCLUDE_MODULES,
    default="",
    required=False,
)
"""Standard config arg for including only specific modules.

Comma-separated list of module names to include. Only tools from these modules will be visible.
Can be set via the X-MCP-Include-Modules header or the MCP_INCLUDE_MODULES env var.
When both sources specify a list, only modules in both lists are included.
Mutually exclusive with exclude_modules within the same source.
"""

EXCLUDE_TOOLS_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_EXCLUDE_TOOLS,
    http_header_key=HEADER_EXCLUDE_TOOLS,
    env_var=ENV_EXCLUDE_TOOLS,
    default="",
    required=False,
)
"""Standard config arg for excluding specific tools by name.

Comma-separated list of tool names to exclude. These tools will be hidden.
Can be set via the X-MCP-Exclude-Tools header or the MCP_EXCLUDE_TOOLS env var.
Exclusions from both sources apply.
"""

NO_CLIENT_FILESYSTEM_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_NO_CLIENT_FILESYSTEM,
    env_var=ENV_NO_CLIENT_FILESYSTEM,
    default="0",
    required=False,
)
"""Standard config arg for hiding tools that require client filesystem access.

When set to `1` or `true`, tools annotated with `requiresClientFilesystem=True`
will be hidden. Use this in hosted/remote environments where the client has
no local filesystem.

Resolved from the `MCP_NO_CLIENT_FILESYSTEM` env var only. It has no HTTP header
or URL query param source on purpose: it governs the backend host's
filesystem-exposure profile, which must not be caller-controllable.
"""

TRUSTED_EXECUTION_CONFIG_ARG = MCPServerConfigArg(
    name=CONFIG_TRUSTED_EXECUTION,
    env_var=ENV_TRUSTED_EXECUTION,
    default="0",
    required=False,
)
"""Standard config arg for the trusted-execution master gate.

Defaults to `0` (untrusted) on every transport, so a copied stdio registration
grants no filesystem/execution capability until an operator explicitly opts in.
Resolved from the `MCP_TRUSTED_EXECUTION` env var only, with no HTTP header or
URL query param source: the gate widens the tool surface, so it must never be
caller-controlled.

A host application may back this config with a different env var by supplying its
own `MCPServerConfigArg(name="trusted_execution", env_var="...")` in
`server_config_args`; host-supplied config args take precedence over the standard
ones of the same name.
"""

STANDARD_CONFIG_ARGS: list[MCPServerConfigArg] = [
    READONLY_MODE_CONFIG_ARG,
    NO_DESTRUCTIVE_TOOLS_CONFIG_ARG,
    EXCLUDE_MODULES_CONFIG_ARG,
    INCLUDE_MODULES_CONFIG_ARG,
    EXCLUDE_TOOLS_CONFIG_ARG,
    NO_CLIENT_FILESYSTEM_CONFIG_ARG,
    TRUSTED_EXECUTION_CONFIG_ARG,
]
"""List of all standard config args for tool filtering."""


# =============================================================================
# Helper Functions
# =============================================================================


_ANNOTATION_FIELD_BY_KEY: dict[str, str] = standard_annotation_field_names()
"""Map of accepted annotation keys (field names and camelCase aliases) to field names."""


def get_annotation(
    tool_or_asset: Tool,
    annotation_name: str,
    default: bool | str | None = None,
) -> bool | str | None:
    """Get an annotation value from a tool or asset.

    Standard `ToolAnnotations` fields are read off `tool.annotations` (the
    caller may pass either the snake_case field name or the camelCase wire
    alias, e.g. `readOnlyHint`, which is resolved via the field metadata so
    no deprecation shim is triggered). Custom registration-time keys such as
    `mcp_module` are never on the wire — read them via `get_tool_traits`.

    Args:
        tool_or_asset: The Tool (or other MCP asset) to get the annotation from.
        annotation_name: The name of the annotation to retrieve.
        default: The default value to return if the annotation is not present.

    Returns:
        The annotation value, or the default if not present.
    """
    annotations = tool_or_asset.annotations
    field_name = _ANNOTATION_FIELD_BY_KEY.get(annotation_name)
    if annotations is not None and field_name is not None:
        return getattr(annotations, field_name, default)
    return default


def _parse_csv_config(value: str) -> list[str]:
    """Parse a comma-separated config value into a list of strings.

    Args:
        value: Comma-separated string value.

    Returns:
        List of trimmed, non-empty strings.
    """
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def extension_tool_filter(extension_id: str, meta_key: str) -> ToolFilterFn:
    """Build a filter for tools gated by a client extension.

    Tools without a truthy `meta_key` entry in `tool.meta` remain visible.
    Marked tools are visible only when the client declared `extension_id`.

    This is a rendering-capability gate, not a privilege boundary. Extension
    declarations are unauthenticated client statements — over HTTP they arrive in
    caller-controlled headers that anyone can forge — so gate only tools a client
    could already be trusted to call, such as ones whose output needs a renderer.
    Never gate authority this way; see `TRUSTED_EXECUTION_CONFIG_ARG` for a gate
    that widens the surface and therefore takes no caller-supplied input.
    """

    def filter_tool(tool: Tool, _app: FastMCP) -> bool:
        if not (tool.meta or {}).get(meta_key):
            return True
        return client_supports_extension(extension_id)

    return filter_tool


def available_capabilities(app: FastMCP) -> set[str]:
    """The built-in and deployment-defined capabilities available to this request.

    `Capability.UI` is available when the client declared the
    `io.modelcontextprotocol/ui` extension. `Capability.CLIENT_FILESYSTEM`
    is available when trusted execution is enabled *and* the request is not
    served over HTTP (the gate is permanently incompatible with the HTTP
    transport). Custom capabilities are available only when their configured
    resolver returns truthy; resolver exceptions are logged by type and treated
    as unavailable. A capability with no resolver is unavailable unless it is
    built in.
    """
    available: set[str] = set()
    if client_supports_extension(UI_EXTENSION_ID):
        available.add(Capability.UI)
    if is_trusted_execution_enabled(app) and not _is_http_transport_request():
        available.add(Capability.CLIENT_FILESYSTEM)

    config: MCPServerConfig = app.x_mcp_server_config  # ty: ignore[unresolved-attribute]  # FastMCP does not declare extension configuration attributes.
    for capability_id, resolver in config.capability_resolvers.items():
        try:
            if resolver(app):
                available.add(capability_id)
        except Exception as error:
            logger.warning(
                "Capability resolver for %s raised %s; treating it as unavailable",
                capability_id,
                type(error).__name__,
            )
    return available


def _tool_required_capabilities(tool: Tool, app: FastMCP) -> set[str]:
    """Effective required capabilities: registered traits plus the `_meta.ui` marker."""
    traits = get_tool_traits(app, tool.name)
    required = set(traits.required_capabilities)
    if (tool.meta or {}).get(UI_META_KEY) and not traits.ui_optional:
        required.add(Capability.UI)
    return required


def capability_filter(tool: Tool, app: FastMCP) -> bool:
    """Hide tools whose required capabilities are unavailable.

    Required built-in capabilities are resolved by the library. Custom
    capabilities require a configured resolver; missing resolvers or resolver
    exceptions fail closed and leave the capability unavailable. Tools without
    requirements are visible without invoking any capability resolvers.
    """
    required = _tool_required_capabilities(tool, app)
    if not required:
        return True
    return required <= available_capabilities(app)


def interactive_ui_filter(tool: Tool, _app: FastMCP) -> bool:
    """Hide MCP Apps UI tools from clients that cannot render them.

    Thin wrapper over the capability model: tools requiring `Capability.UI`
    (registered via `app=`/`interactive_ui=`, or carrying the standard
    `_meta.ui` marker) are hidden when the client did not declare
    `io.modelcontextprotocol/ui`. `capability_filter` is the general form.
    This is a rendering-capability gate, not a privilege boundary.
    """
    if Capability.UI not in _tool_required_capabilities(tool, _app):
        return True
    return client_supports_extension(UI_EXTENSION_ID)


# =============================================================================
# Standard Filter Functions
# =============================================================================


def _get_filter_config_layers(app: FastMCP, name: str) -> tuple[str, str]:
    config: MCPServerConfig = app.x_mcp_server_config  # ty: ignore[unresolved-attribute]  # FastMCP does not declare extension configuration attributes.
    return config._get_config_layers(name)


def readonly_mode_filter(tool: Tool, app: FastMCP) -> bool:
    """Filter tools based on readonly_mode config.

    When readonly_mode is "1" or "true", or its configured server env var is
    truthy, only show tools with readOnlyHint=True. A request can enable
    read-only mode but cannot disable it when the server enables it.

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        True if the tool should be visible, False to hide it.
    """
    config_value = get_mcp_config(app, CONFIG_READONLY_MODE).lower()
    config: MCPServerConfig = app.x_mcp_server_config  # ty: ignore[unresolved-attribute]  # FastMCP does not declare extension configuration attributes.
    readonly_mode_arg = next(
        (arg for arg in config.config_args if arg.name == CONFIG_READONLY_MODE),
        None,
    )
    env_var = (
        readonly_mode_arg.env_var
        if readonly_mode_arg is not None
        else ENV_READONLY_MODE
    )
    env_value = os.environ.get(env_var) if env_var else None
    if config_value in ("1", "true") or _is_truthy(env_value):
        return bool(get_annotation(tool, ANNOTATION_READ_ONLY_HINT, False))
    return True


def no_destructive_tools_filter(tool: Tool, app: FastMCP) -> bool:
    """Filter tools based on no_destructive_tools config.

    Hide tools with destructiveHint=True if the operator or caller sets
    no_destructive_tools to "1" or "true".

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        True if the tool should be visible, False to hide it.
    """
    values = _get_filter_config_layers(app, CONFIG_NO_DESTRUCTIVE_TOOLS)
    if any(value.lower() in ("1", "true") for value in values):
        return not bool(get_annotation(tool, ANNOTATION_DESTRUCTIVE_HINT, False))
    return True


def module_filter(tool: Tool, app: FastMCP) -> bool:
    """Filter tools based on exclude_modules and include_modules config.

    Apply the operator and caller restrictions independently: a tool's module
    must be in every configured include list and not in any exclude list.

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        True if the tool should be visible, False to hide it.

    Raises:
        ValueError: If one source sets both exclude_modules and include_modules.
    """
    exclude_values = _get_filter_config_layers(app, CONFIG_EXCLUDE_MODULES)
    include_values = _get_filter_config_layers(app, CONFIG_INCLUDE_MODULES)
    restrictions = [
        (_parse_csv_config(exclude), _parse_csv_config(include))
        for exclude, include in zip(exclude_values, include_values, strict=True)
    ]
    for exclude_modules, include_modules in restrictions:
        if exclude_modules and include_modules:
            raise ValueError(
                "`exclude_modules` and `include_modules` are mutually exclusive "
                "within the same source. Remove one from the server configuration "
                "or request headers, whichever sets both."
            )

    tool_module = get_tool_traits(app, tool.name).mcp_module
    return all(
        tool_module not in exclude_modules
        and (not include_modules or tool_module in include_modules)
        for exclude_modules, include_modules in restrictions
    )


def tool_exclusion_filter(tool: Tool, app: FastMCP) -> bool:
    """Filter tools based on exclude_tools config.

    Hide tools excluded by either the operator or the caller.

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        True if the tool should be visible, False to hide it.
    """
    values = _get_filter_config_layers(app, CONFIG_EXCLUDE_TOOLS)
    return all(tool.name not in _parse_csv_config(value) for value in values)


def no_client_filesystem_filter(tool: Tool, app: FastMCP) -> bool:
    """Filter tools based on `no_client_filesystem` config.

    When `no_client_filesystem` is `1` or `true`, hide tools annotated with
    `requiresClientFilesystem=True`. Use this in hosted/remote environments
    where the MCP client has no local filesystem.

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        `True` if the tool should be visible, `False` to hide it.
    """
    config_value = get_mcp_config(app, CONFIG_NO_CLIENT_FILESYSTEM).lower()
    if config_value in ("1", "true"):
        return (
            Capability.CLIENT_FILESYSTEM
            not in get_tool_traits(app, tool.name).required_capabilities
        )
    return True


def _is_truthy(value: str | None) -> bool:
    """Return whether a config string represents an enabled/true value."""
    return (value or "").strip().lower() in ("1", "true", "yes")


def _is_http_transport_request() -> bool:
    """Return whether the current call is being served over the HTTP transport.

    `get_http_request` raises `RuntimeError` when there is no active HTTP request
    (for example on the stdio transport), which is how we distinguish transports.
    """
    try:
        get_http_request()
    except RuntimeError:
        return False
    return True


def is_trusted_execution_enabled(app: FastMCP) -> bool:
    """Return whether trusted execution is enabled via server configuration.

    Reads the `trusted_execution` config, which resolves from the server
    environment only (there are deliberately no HTTP-header or URL query-param
    sources: the gate *widens* the tool surface, so it must never be caller-controlled). Defaults
    to `False` when unset.
    """
    return _is_truthy(get_mcp_config(app, CONFIG_TRUSTED_EXECUTION))


def trusted_execution_filter(tool: Tool, app: FastMCP) -> bool:
    """Master gate hiding client-filesystem/exec tools unless trusted execution is on.

    Trusted execution defaults to *off* on every transport, so a tool annotated
    `requiresClientFilesystem=True` (local connector execution, filesystem reads,
    cache/SQL, smoke tests) is hidden unless an operator explicitly enables the
    gate via server configuration.

    The gate is *permanently incompatible* with the HTTP transport: when the
    current call is served over HTTP the gate is forced off regardless of
    configuration, so a hosted deployment can never expose the local/exec
    surface even if the env var is set. Granular filters such as
    `no_client_filesystem_filter` layer *under* this gate -- because filters
    compose with logical AND, they can only further-restrict, never widen.

    Args:
        tool: The tool to check.
        app: The FastMCP app instance.

    Returns:
        `True` if the tool should be visible, `False` to hide it.
    """
    if is_trusted_execution_enabled(app) and not _is_http_transport_request():
        return True
    return (
        Capability.CLIENT_FILESYSTEM
        not in get_tool_traits(app, tool.name).required_capabilities
    )


def assert_http_trusted_execution_disabled(app: FastMCP) -> None:
    """Hard-fail when trusted execution is enabled; call from an HTTP entrypoint.

    Invoke this from the HTTP transport entrypoint *before* serving. Trusted
    execution grants local filesystem and connector-execution capability and is
    permanently incompatible with HTTP/hosted access, so an explicit opt-in on an
    HTTP server is a configuration error to surface loudly rather than silently
    ignore. The `trusted_execution_filter` independently forces the gate off
    per-request under HTTP, so this is a defense-in-depth startup guard.

    Args:
        app: The FastMCP app instance.

    Raises:
        RuntimeError: If trusted execution is enabled in the environment.
    """
    if is_trusted_execution_enabled(app):
        raise RuntimeError(
            "Trusted execution is enabled but is permanently incompatible with the "
            "HTTP transport. Trusted execution grants local filesystem and connector "
            "execution capability, which must never be reachable by a remote HTTP "
            "caller. Remediation: unset the trusted-execution environment variable "
            "(or set it to '0') for this HTTP/hosted deployment. Trusted execution is "
            "only available on the stdio transport."
        )


STANDARD_TOOL_FILTERS: list[ToolFilterFn] = [
    capability_filter,
    readonly_mode_filter,
    no_destructive_tools_filter,
    module_filter,
    tool_exclusion_filter,
    no_client_filesystem_filter,
]
"""List of all standard tool filter functions."""
