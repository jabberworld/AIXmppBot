"""Pre-render sanitization and limits for Graphviz DOT sources."""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent.render.models import RenderError

_FORBIDDEN_ATTRS = (
    "image",
    "shapefile",
    "fontpath",
    "fontnames",
    "href",
    "url",
    "target",
    "stylesheet",
)
_FORBIDDEN_ATTR_RE = re.compile(
    r"""(?ix)
    (?:^|[\s,;{\[]|->|--)
    ["']?(?P<attr>image|shapefile|fontpath|fontnames|href|url|target|stylesheet)["']?
    \s*=
    """
)
_DOCTYPE_RE = re.compile(r"(?i)<!\s*(?:doctype|entity)\b")
_SCRIPT_RE = re.compile(r"(?i)<\s*script\b")
_IMG_RE = re.compile(r"(?i)<\s*img\b")
_ANCHOR_RE = re.compile(r"(?i)<\s*a\b")
_EVENT_ATTR_RE = re.compile(r"(?i)(?:^|[\s,;{\[\]])on[a-z]+\s*=")


@dataclass(frozen=True)
class DotStats:
    nodes: int
    edges: int


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    line: int


def sanitize_dot_source(
    source: str,
    *,
    max_input_bytes: int = 200_000,
    max_nodes: int = 300,
    max_edges: int = 600,
) -> DotStats:
    if not isinstance(source, str) or not source.strip():
        raise RenderError("empty_source")
    size = len(source.encode("utf-8"))
    if size > max_input_bytes:
        raise RenderError("source_too_large", bytes=size, limit=max_input_bytes)
    if _DOCTYPE_RE.search(source):
        raise RenderError("forbidden_doctype")
    if _SCRIPT_RE.search(source):
        raise RenderError("forbidden_script")
    if _IMG_RE.search(source):
        raise RenderError("forbidden_html_link")
    if _ANCHOR_RE.search(source):
        raise RenderError("forbidden_html_link")
    if _EVENT_ATTR_RE.search(source):
        raise RenderError("forbidden_event_handler")
    match = _FORBIDDEN_ATTR_RE.search(source)
    if match:
        raise RenderError("forbidden_attribute", name=match.group("attr").lower())

    tokens = _tokenize(source)
    stats = _DotCounter(tokens).count()
    braces = [token for token in tokens if token.value in {"{", "}"}]
    balanced = sum(1 for token in braces if token.value == "{") == sum(
        1 for token in braces if token.value == "}"
    )
    if balanced and stats.nodes == 0 and stats.edges == 0:
        raise RenderError("empty_graph")
    if stats.nodes > max_nodes:
        raise RenderError("too_many_nodes", count=stats.nodes, limit=max_nodes)
    if stats.edges > max_edges:
        raise RenderError("too_many_edges", count=stats.edges, limit=max_edges)
    return stats


def _tokenize(source: str) -> list[_Token]:
    tokens: list[_Token] = []
    index = 0
    line = 1
    size = len(source)
    while index < size:
        ch = source[index]
        if ch in " \t\r":
            index += 1
            continue
        if ch == "\n":
            line += 1
            index += 1
            continue
        if source.startswith("//", index) or ch == "#":
            end = source.find("\n", index)
            index = size if end < 0 else end
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            if end < 0:
                raise RenderError("syntax_error", line=line, detail="unterminated comment")
            line += source[index : end + 2].count("\n")
            index = end + 2
            continue
        if ch in "{}[];=:,+-":
            if source.startswith("->", index) or source.startswith("--", index):
                tokens.append(_Token("edgeop", source[index : index + 2], line))
                index += 2
            else:
                tokens.append(_Token("punct", ch, line))
                index += 1
            continue
        if ch in ("'", '"'):
            value, index, line = _read_quoted(source, index, line)
            tokens.append(_Token("id", value, line))
            continue
        if ch == "<":
            value, index, line = _read_html(source, index, line)
            tokens.append(_Token("id", value, line))
            continue
        match = re.match(r"[A-Za-z_\x80-\xff][A-Za-z0-9_\x80-\xff]*", source[index:])
        if match:
            tokens.append(_Token("id", match.group(0), line))
            index += len(match.group(0))
            continue
        match = re.match(r"-?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)", source[index:])
        if match:
            tokens.append(_Token("id", match.group(0), line))
            index += len(match.group(0))
            continue
        # Unknown punctuation is left for dot's parser to diagnose.
        index += 1
    return tokens


def _read_quoted(source: str, index: int, line: int) -> tuple[str, int, int]:
    quote = source[index]
    start_line = line
    index += 1
    chars: list[str] = []
    while index < len(source):
        ch = source[index]
        if ch == "\\" and index + 1 < len(source):
            chars.append(ch)
            chars.append(source[index + 1])
            if source[index + 1] == "\n":
                line += 1
            index += 2
            continue
        if ch == quote:
            if source.startswith(quote * 2, index):
                chars.append(quote * 2)
                index += 2
                continue
            return "".join(chars), index + 1, line
        if ch == "\n":
            line += 1
        chars.append(ch)
        index += 1
    raise RenderError("syntax_error", line=start_line, detail="unterminated string")


def _read_html(source: str, index: int, line: int) -> tuple[str, int, int]:
    start = index
    depth = 0
    while index < len(source):
        ch = source[index]
        if ch == "\n":
            line += 1
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth == 0:
                return source[start : index + 1], index + 1, line
        index += 1
    raise RenderError("syntax_error", line=line, detail="unterminated HTML label")


class _DotCounter:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.index = 0
        self.nodes: set[str] = set()
        self.edges = 0

    def _peek(self, offset: int = 0) -> _Token | None:
        pos = self.index + offset
        return self.tokens[pos] if pos < len(self.tokens) else None

    def _pop(self) -> _Token | None:
        token = self._peek()
        if token is not None:
            self.index += 1
        return token

    def _is(self, value: str, offset: int = 0) -> bool:
        token = self._peek(offset)
        return token is not None and token.value == value

    def _kind(self, kind: str, offset: int = 0) -> bool:
        token = self._peek(offset)
        return token is not None and token.kind == kind

    def count(self) -> DotStats:
        # Tolerant parse: enough structure to count nodes/edges; dot itself
        # reports detailed syntax errors with line numbers.
        while self._peek() is not None:
            self._statement()
        return DotStats(nodes=len(self.nodes), edges=self.edges)

    def _statement(self) -> None:
        token = self._peek()
        if token is None:
            return
        lower = token.value.lower()
        if token.value == "}":
            self._pop()
            return
        if token.value == "{":
            self._pop()
            self._block()
            return
        if token.value == ";":
            self._pop()
            return
        if lower == "strict":
            self._pop()
            return
        if lower in {"graph", "digraph"}:
            self._pop()
            if self._is("["):
                self._attrs()
                if self._is(";"):
                    self._pop()
                return
            if self._kind("id") and not self._is("{"):
                self._pop()
            if self._is("{"):
                self._pop()
                self._block()
            return
        if lower == "subgraph":
            self._pop()
            if self._kind("id"):
                self._pop()
            if self._is("{"):
                self._pop()
                self._block()
            self._attrs()
            if self._is(";"):
                self._pop()
            return
        if lower in {"node", "edge"}:
            self._pop()
            self._attrs()
            if self._is(";"):
                self._pop()
            return
        if token.kind == "id" and self._is("=", 1):
            self._pop()
            self._pop()
            if self._peek() is not None and not self._is(";"):
                self._pop()
            if self._is(";"):
                self._pop()
            return
        node = self._node_id()
        if node is None:
            self._pop()
            return
        if self._kind("edgeop"):
            chain = [node]
            while self._kind("edgeop"):
                self._pop()
                nxt = self._node_id()
                if nxt is None:
                    break
                chain.append(nxt)
                self.edges += 1
            for name in chain:
                if name:
                    self.nodes.add(name)
            self._attrs()
        else:
            self.nodes.add(node)
            self._attrs()
        if self._is(";"):
            self._pop()

    def _block(self) -> None:
        while self._peek() is not None and not self._is("}"):
            self._statement()
        if self._is("}"):
            self._pop()

    def _node_id(self) -> str | None:
        token = self._peek()
        if token is None or token.kind != "id" or token.value in "{}[];=":
            return None
        # A key=value assignment is an attribute statement, not a node.
        if self._is("=", 1):
            return None
        self._pop()
        value = token.value
        if self._is(":"):
            self._pop()
            port = self._pop()
            if port is not None and port.kind == "id":
                value = f"{value}:{port.value}"
        return value

    def _attrs(self) -> None:
        while self._is("["):
            self._pop()
            while self._peek() is not None and not self._is("]"):
                self._pop()
            if self._is("]"):
                self._pop()
