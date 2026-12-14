from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from .qa_planning_evidence import _extract_added_file_chunks

PYTHON_STDLIB_QA_PROFILE = "python_stdlib_v1"

_MAX_SOURCE_BYTES = 96_000
_SECRET_PATH_RE = re.compile(
    r"(?i)(^|/)(\.env|credentials|secrets?|\.factory/|config/local)"
)
_TEST_PATH_MARKERS = ("/tests/", "/test_", "_test.py", "tests/")

_PARAM_KIND_POSITIONAL_ONLY = "positional_only"
_PARAM_KIND_POSITIONAL_OR_KEYWORD = "positional_or_keyword"
_PARAM_KIND_KEYWORD_ONLY = "keyword_only"


class PythonStdlibApiCatalogError(Exception):
    """Bounded static API inspection failure."""


@dataclass(frozen=True)
class PythonStdlibParameter:
    name: str
    kind: str
    required: bool


@dataclass(frozen=True)
class PythonStdlibPublicMethod:
    name: str
    parameters: tuple[PythonStdlibParameter, ...]
    has_varargs: bool
    has_varkw: bool

    @property
    def positional_arg_count(self) -> int:
        return sum(
            1
            for p in self.parameters
            if p.kind
            in (_PARAM_KIND_POSITIONAL_ONLY, _PARAM_KIND_POSITIONAL_OR_KEYWORD)
        )

    @property
    def keyword_only_parameters(self) -> tuple[PythonStdlibParameter, ...]:
        return tuple(
            p for p in self.parameters if p.kind == _PARAM_KIND_KEYWORD_ONLY
        )


@dataclass(frozen=True)
class PythonStdlibPublicApiCatalog:
    """Authoritative callable surface for guided QA (no runtime import)."""

    import_module: str
    class_name: str
    methods: tuple[PythonStdlibPublicMethod, ...]
    source_path: str

    @property
    def method_names(self) -> frozenset[str]:
        return frozenset(m.name for m in self.methods)


def _path_excluded(path: str) -> bool:
    normalized = path.replace("\\", "/")
    if _SECRET_PATH_RE.search(normalized):
        return True
    lower = normalized.lower()
    if any(marker in lower for marker in _TEST_PATH_MARKERS):
        return True
    base = PurePosixPath(normalized).name
    if base.startswith("_") and base != "__init__.py":
        return True
    return False


def _is_public_method_name(name: str) -> bool:
    return not name.startswith("_")


def _inspect_function_parameters(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[tuple[PythonStdlibParameter, ...], bool, bool]:
    args = node.args
    has_varargs = bool(args.vararg)
    has_varkw = bool(args.kwarg)
    params: list[PythonStdlibParameter] = []

    posonly_names = [a.arg for a in args.posonlyargs]
    regular_names = [a.arg for a in args.args]
    if regular_names and regular_names[0] in ("self", "cls"):
        regular_names = regular_names[1:]

    positional_names = posonly_names + regular_names
    positional_defaults = list(args.defaults or [])
    if len(positional_defaults) > len(positional_names):
        raise PythonStdlibApiCatalogError(
            f"too many defaults for parameters in {node.name!r}"
        )
    first_default_idx = len(positional_names) - len(positional_defaults)
    for index, name in enumerate(positional_names):
        kind = (
            _PARAM_KIND_POSITIONAL_ONLY
            if name in posonly_names
            else _PARAM_KIND_POSITIONAL_OR_KEYWORD
        )
        required = index < first_default_idx
        params.append(PythonStdlibParameter(name=name, kind=kind, required=required))

    kwonly_names = [a.arg for a in args.kwonlyargs]
    kw_defaults = list(args.kw_defaults or [])
    if len(kw_defaults) > len(kwonly_names):
        raise PythonStdlibApiCatalogError(
            f"too many keyword-only defaults in {node.name!r}"
        )
    first_kw_default_idx = len(kwonly_names) - len(kw_defaults)
    for index, name in enumerate(kwonly_names):
        required = index < first_kw_default_idx
        params.append(
            PythonStdlibParameter(
                name=name,
                kind=_PARAM_KIND_KEYWORD_ONLY,
                required=required,
            )
        )

    return tuple(params), has_varargs, has_varkw


def _inspect_class_methods(class_node: ast.ClassDef) -> list[PythonStdlibPublicMethod]:
    methods: list[PythonStdlibPublicMethod] = []
    for node in class_node.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_public_method_name(node.name):
            continue
        parameters, has_varargs, has_varkw = _inspect_function_parameters(node)
        methods.append(
            PythonStdlibPublicMethod(
                name=node.name,
                parameters=parameters,
                has_varargs=has_varargs,
                has_varkw=has_varkw,
            )
        )
    return methods


def format_python_stdlib_method_for_prompt(method: PythonStdlibPublicMethod) -> str:
    if not method.parameters:
        return f"  - {method.name}() -> arguments[] must be []"
    parts: list[str] = []
    for param in method.parameters:
        if param.kind == _PARAM_KIND_KEYWORD_ONLY:
            req = "required" if param.required else "optional"
            parts.append(f"{param.name}=… ({req}, keyword-only)")
        elif param.required:
            parts.append(f"{param.name} (positional, required)")
        else:
            parts.append(f"{param.name} (positional, optional)")
    arg_hint = (
        "arguments[] binds positional/optional params in order; "
        "keyword-only params cannot appear in arguments[]"
    )
    return f"  - {method.name}({', '.join(parts)}) — {arg_hint}"


def format_python_stdlib_api_catalog_for_prompt(
    catalog: PythonStdlibPublicApiCatalog,
) -> str:
    lines = [
        f"  import_module={catalog.import_module!r}",
        f"  class_name={catalog.class_name!r}",
    ]
    for method in catalog.methods:
        lines.append(format_python_stdlib_method_for_prompt(method))
    lines.append(
        "  Intent call.arguments[] types: literal_string, binding_ref, "
        "status_filter, null_status_filter. "
        "For a parameter named status on list_tasks, use status_filter or "
        "null_status_filter only (never literal_string)."
    )
    return "\n".join(lines)


def _parse_module(source: str, *, path: str) -> tuple[str, list[PythonStdlibPublicMethod]] | None:
    if len(source.encode("utf-8")) > _MAX_SOURCE_BYTES:
        raise PythonStdlibApiCatalogError(f"source file too large for inspection: {path}")
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise PythonStdlibApiCatalogError(f"syntax error in {path}: {exc}") from exc
    classes: list[tuple[str, list[PythonStdlibPublicMethod]]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = _inspect_class_methods(node)
            if methods:
                classes.append((node.name, methods))
    if not classes:
        return None
    class_name, methods = max(classes, key=lambda item: len(item[1]))
    return class_name, methods


def _module_name_from_path(path: str) -> str:
    p = PurePosixPath(path.replace("\\", "/"))
    if p.suffix == ".py":
        p = p.with_suffix("")
    return ".".join(p.parts).replace("/", ".")


def build_python_stdlib_api_catalog_from_patch(
    patch_bytes: bytes,
    *,
    workspace_entry_hints: tuple[str, ...] = ("tasks.py",),
) -> PythonStdlibPublicApiCatalog:
    """
    Derive the public QA API from trusted patch bytes only (no code execution).
    """
    chunks = _extract_added_file_chunks(patch_bytes)
    candidates: list[tuple[str, str, str, list[PythonStdlibPublicMethod]]] = []
    hint_modules = {
        PurePosixPath(h).stem for h in workspace_entry_hints if h.endswith(".py")
    }
    for path, source in chunks.items():
        if not path.endswith(".py"):
            continue
        if _path_excluded(path):
            continue
        parsed = _parse_module(source, path=path)
        if parsed is None:
            continue
        class_name, methods = parsed
        if not methods:
            continue
        module = _module_name_from_path(path)
        candidates.append((path, module, class_name, methods))

    if not candidates:
        raise PythonStdlibApiCatalogError(
            "no inspectable public Python API found in artifact patch"
        )

    def rank(item: tuple[str, str, str, list[PythonStdlibPublicMethod]]) -> tuple[int, int, int]:
        path, _module, _class, methods = item
        hint_bonus = 1 if PurePosixPath(path).stem in hint_modules else 0
        shallow = 1 if "/" not in path.replace("\\", "/") else 0
        return (hint_bonus, shallow, len(methods))

    path, module, class_name, methods = max(candidates, key=rank)
    if "/" in path.replace("\\", "/") and not hint_modules:
        raise PythonStdlibApiCatalogError(
            "ambiguous API: multiple modules; provide workspace_entry_hints"
        )
    return PythonStdlibPublicApiCatalog(
        import_module=module.split(".")[-1] if "." not in module else module,
        class_name=class_name,
        methods=tuple(methods),
        source_path=path,
    )
