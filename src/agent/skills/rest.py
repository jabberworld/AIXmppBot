"""Declarative read-only REST skills (SPEC §28).

A REST skill is defined entirely in configuration; it never executes generated
code. Only ``GET`` is supported for now (write methods stay staged until they
can require confirmations). The definition declares its network hosts and
credentials, and all outbound calls still pass through ``SafeFetcher`` (SSRF
protection, redirect re-validation and size limits).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

from agent.errors import AgentError, ConfigError
from agent.net.fetch import SafeFetcher
from agent.security.capabilities import normalize_network_target
from agent.security.injection import wrap_untrusted
from agent.security.network_guard import network_target_for_url
from agent.skills.base import BaseSkill, SkillContext, SkillResult

_ID = re.compile(r"[A-Za-z0-9_-]+")
_HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")
_PLACEHOLDER = re.compile(r"\$\{(param|credential):([A-Za-z0-9_.-]+)\}")
_PARAM_TYPES = {"string", "integer", "boolean"}
_DEFAULT_MAX_CHARS = 12000


@dataclass(frozen=True)
class RestParameter:
    name: str
    type: str = "string"
    required: bool = False
    default: Any = None
    max_length: int = 200


@dataclass(frozen=True)
class RestDefinition:
    id: str
    name: str
    description: str
    url: str
    query: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    network: tuple[str, ...] = ()
    credentials: tuple[str, ...] = ()
    credential_placeholders: tuple[str, ...] = ()
    parameters: tuple[RestParameter, ...] = ()
    response_format: str = "json"
    extract: str = ""
    max_chars: int = _DEFAULT_MAX_CHARS

    @property
    def skill_name(self) -> str:
        return f"rest_{self.id}"

    def parameters_schema(self) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for parameter in self.parameters:
            prop: dict[str, Any] = {"type": parameter.type}
            if parameter.type == "string":
                prop["maxLength"] = parameter.max_length
            if parameter.default is not None:
                prop["default"] = parameter.default
            properties[parameter.name] = prop
            if parameter.required:
                required.append(parameter.name)
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }


class RestSkill(BaseSkill):
    """A skill backed by one declarative, read-only HTTP GET request."""

    def __init__(self, definition: RestDefinition, fetcher: SafeFetcher) -> None:
        self.definition = definition
        self.fetcher = fetcher
        self.skill_name = definition.skill_name
        self.skill_description = definition.description or definition.name
        self.schema = definition.parameters_schema()
        self.required_capabilities = [
            "network",
            *(["credential"] if definition.credentials else []),
        ]

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        definition = self.definition
        try:
            params = self._arguments(arguments)
        except ValueError as exc:
            return SkillResult.failure(str(exc))
        try:
            context.ensure_network(definition.url)
            credentials = {
                name: context.credential(name) for name in definition.credential_placeholders
            }
            query = {
                key: rendered
                for key, template in definition.query.items()
                if (rendered := _render(template, params, credentials)) is not None
            }
            headers = {
                key: rendered
                for key, template in definition.headers.items()
                if (rendered := _render(template, params, credentials)) is not None
            }
            _reject_header_injection(headers)
        except AgentError as exc:
            return SkillResult.failure(f"REST request denied: {exc}")
        url = definition.url
        if query:
            url = f"{url}?{urlencode(query)}"
        try:
            result = await self.fetcher.fetch(url, headers=headers)
        except AgentError as exc:
            return SkillResult.failure(f"REST request failed: {exc}")

        if result.status_code >= 400:
            detail = result.body.decode("utf-8", errors="replace")[:300]
            return SkillResult.failure(
                f"REST endpoint returned HTTP {result.status_code}: {detail}"
            )

        raw = result.body.decode("utf-8", errors="replace")
        if definition.response_format == "json":
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return SkillResult.failure("REST endpoint returned a non-JSON response.")
            if definition.extract:
                data = _extract(data, definition.extract)
            rendered = json.dumps(data, ensure_ascii=False, indent=2)
        else:
            rendered = raw
        if len(rendered) > definition.max_chars:
            rendered = rendered[: definition.max_chars] + "\n… [truncated]"
        fenced = wrap_untrusted(rendered, source=f"rest:{definition.id}")
        return SkillResult.success(
            fenced,
            action=definition.id,
            status_code=result.status_code,
            url=result.url,
        )

    def _arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for parameter in self.definition.parameters:
            value = arguments.get(parameter.name, parameter.default)
            if value is None:
                if parameter.required:
                    raise ValueError(f"Missing required parameter: {parameter.name}")
                continue
            if parameter.type == "integer":
                value = int(value)
            elif parameter.type == "boolean":
                value = bool(value)
            else:
                value = str(value)
                if len(value) > parameter.max_length:
                    raise ValueError(f"Parameter {parameter.name} is too long")
            values[parameter.name] = value
        return values


def _render(
    template: str,
    params: dict[str, Any],
    credentials: dict[str, str | None],
) -> str | None:
    if template.startswith("${") and template.endswith("}") and template.count("${") == 1:
        kind, name = _parse_placeholder(template)
        value = params.get(name) if kind == "param" else credentials.get(name)
        return _value(value)
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        kind, name = match.group(1), match.group(2)
        value = params.get(name) if kind == "param" else credentials.get(name)
        if value is None:
            missing = True
            return ""
        return _value(value) or ""

    rendered = _PLACEHOLDER.sub(replace, template)
    return None if missing else rendered


def _value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_placeholder(value: str) -> tuple[str, str]:
    match = _PLACEHOLDER.fullmatch(value)
    assert match is not None
    return match.group(1), match.group(2)


def _placeholders(value: str) -> list[tuple[str, str]]:
    return [(match.group(1), match.group(2)) for match in _PLACEHOLDER.finditer(value)]


def _extract(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None
        if current is None:
            return None
    return current


def _reject_header_injection(headers: dict[str, str]) -> None:
    for name, value in headers.items():
        if not _HEADER_NAME.fullmatch(name) or "\r" in value or "\n" in value:
            raise AgentError(f"Unsafe REST header: {name!r}")


def load_rest_definitions(config: dict[str, Any]) -> list[RestDefinition]:
    """Parse and validate ``[skills.rest.<id>]`` definitions."""
    definitions: list[RestDefinition] = []
    for raw_id, raw in sorted(config.items()):
        if not isinstance(raw, dict):
            raise ConfigError(f"REST skill {raw_id!r} must be a table")
        try:
            definitions.append(_parse_definition(str(raw_id), raw))
        except ValueError as exc:
            raise ConfigError(f"Invalid REST skill {raw_id!r}: {exc}") from exc
    return definitions


def _parse_definition(raw_id: str, raw: dict[str, Any]) -> RestDefinition:
    if not _ID.fullmatch(raw_id):
        raise ValueError("id may contain only letters, digits, '_' and '-'")
    method = str(raw.get("method", "GET")).upper()
    if method != "GET":
        raise ValueError("only GET is supported (write methods are staged)")
    url = str(raw.get("url", "")).strip()
    if "${" in url:
        raise ValueError("url must be fixed; use query/headers for placeholders")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("url must be an absolute http(s) URL")
    if parts.username or parts.password:
        raise ValueError("url must not embed credentials")

    network = raw.get("network")
    if not isinstance(network, list) or not network:
        raise ValueError("network must be a non-empty list of host:port targets")
    normalized_network = tuple(
        normalize_network_target(str(target)) for target in network if str(target).strip()
    )
    if not normalized_network:
        raise ValueError("network must contain at least one target")
    if normalize_network_target(network_target_for_url(url)) not in normalized_network:
        raise ValueError("url host must be listed in network")

    credentials = raw.get("credential", [])
    if not isinstance(credentials, list):
        raise ValueError("credential must be a list of credential names")
    credential_names = tuple(str(name).strip().lower() for name in credentials if str(name).strip())

    query = _string_map(raw.get("query", {}), "query")
    headers = _string_map(raw.get("headers", {}), "headers")
    for name in headers:
        if not _HEADER_NAME.fullmatch(name):
            raise ValueError(f"invalid header name: {name!r}")

    parameters = _parameters(raw.get("parameters", {}))
    declared = {parameter.name for parameter in parameters}
    credential_placeholders: set[str] = set()
    for template in query.values():
        for kind, name in _placeholders(template):
            if kind == "credential":
                raise ValueError("credential placeholders are only allowed in headers")
            _require_param(name, declared, parameters)
    for template in headers.values():
        for kind, name in _placeholders(template):
            if kind == "credential":
                if name not in credential_names:
                    raise ValueError(f"undeclared credential placeholder: {name}")
                credential_placeholders.add(name)
            else:
                _require_param(name, declared, parameters)

    response_format = str(raw.get("response_format", "json")).lower()
    if response_format not in {"json", "text"}:
        raise ValueError("response_format must be 'json' or 'text'")
    extract = str(raw.get("extract", "")).strip()
    max_chars = int(raw.get("max_chars", _DEFAULT_MAX_CHARS))
    if not 500 <= max_chars <= 60000:
        raise ValueError("max_chars must be between 500 and 60000")

    return RestDefinition(
        id=raw_id,
        name=str(raw.get("name", raw_id)),
        description=str(raw.get("description", "")),
        url=url,
        query=query,
        headers=headers,
        network=normalized_network,
        credentials=credential_names,
        credential_placeholders=tuple(sorted(credential_placeholders)),
        parameters=tuple(parameters),
        response_format=response_format,
        extract=extract,
        max_chars=max_chars,
    )


def _string_map(raw: Any, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a table")
    result: dict[str, str] = {}
    for key, value in raw.items():
        text = str(value)
        if "\r" in text or "\n" in text:
            raise ValueError(f"{label} value for {key!r} must be single-line")
        result[str(key)] = text
    return result


def _parameters(raw: Any) -> list[RestParameter]:
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise ValueError("parameters must be a table")
    result: list[RestParameter] = []
    for name, spec in raw.items():
        if not _PLACEHOLDER.fullmatch(f"${{param:{name}}}"):
            raise ValueError(f"invalid parameter name: {name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"parameter {name!r} must be a table")
        type_name = str(spec.get("type", "string")).lower()
        if type_name not in _PARAM_TYPES:
            raise ValueError(f"parameter {name!r} has unsupported type {type_name!r}")
        required = bool(spec.get("required", False))
        default = spec.get("default")
        if default is not None and not _default_matches(type_name, default):
            raise ValueError(f"parameter {name!r} default does not match its type")
        max_length = int(spec.get("max_length", 200))
        if not 1 <= max_length <= 2000:
            raise ValueError(f"parameter {name!r} max_length must be 1..2000")
        result.append(
            RestParameter(
                name=str(name),
                type=type_name,
                required=required,
                default=default,
                max_length=max_length,
            )
        )
    return result


def _default_matches(type_name: str, value: Any) -> bool:
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, bool)


def _require_param(
    name: str,
    declared: set[str],
    parameters: list[RestParameter],
) -> None:
    if name not in declared:
        raise ValueError(f"undeclared parameter placeholder: {name}")
    parameter = next(item for item in parameters if item.name == name)
    if not parameter.required and parameter.default is None:
        raise ValueError(
            f"parameter {name!r} is used in the definition but is optional without a default"
        )
