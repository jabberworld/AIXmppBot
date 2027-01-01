"""Static validation for model-generated schemdraw Python sources."""

from __future__ import annotations

import ast

from agent.render.models import RenderError

ALLOWED_IMPORTS = frozenset({"schemdraw", "matplotlib", "math"})
FORBIDDEN_BUILTINS = frozenset(
    {"__import__", "exec", "eval", "compile", "open", "input", "breakpoint", "exit", "quit"}
)
FORBIDDEN_NAMES = FORBIDDEN_BUILTINS | frozenset(
    {"globals", "locals", "vars", "dir", "getattr", "setattr", "delattr"}
)


def validate_schematic_source(source: str, *, max_bytes: int = 200_000) -> ast.Module:
    """Parse and validate user source before it is handed to the sandbox."""
    if not isinstance(source, str) or not source.strip():
        raise RenderError("empty_source")
    encoded = source.encode("utf-8")
    if len(encoded) > max_bytes:
        raise RenderError("source_too_large", bytes=len(encoded), limit=max_bytes)
    try:
        tree = ast.parse(source, filename="<render>", mode="exec")
    except SyntaxError as exc:
        raise RenderError(
            "syntax_error",
            line=exc.lineno or 0,
            detail=(exc.msg or "invalid syntax")[:300],
        ) from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_import(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise RenderError("forbidden_import", name="." * node.level + (node.module or ""))
            _check_import(node.module or "")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            raise RenderError("forbidden_call", name=node.id)
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise RenderError("forbidden_attribute", name=node.attr)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_NAMES:
                raise RenderError("forbidden_call", name=node.func.id)
            if isinstance(node.func, ast.Attribute) and node.func.attr.startswith("__"):
                raise RenderError("forbidden_attribute", name=node.func.attr)
        elif isinstance(node, (ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith, ast.Await)):
            raise RenderError("forbidden_construct", name=type(node).__name__)
    return tree


def _check_import(name: str) -> None:
    root = name.split(".", 1)[0]
    if not root or root not in ALLOWED_IMPORTS:
        raise RenderError("forbidden_import", name=name or "<empty>")
