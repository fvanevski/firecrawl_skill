"""Final compatibility-cleanup architecture contract for issue #269."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"


def _module_context(path: Path) -> tuple[str, str] | None:
    try:
        relative = path.relative_to(SRC)
    except ValueError:
        return None
    parts = list(relative.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
        module = ".".join(parts)
        package = module
    else:
        module = ".".join(parts)
        package = ".".join(parts[:-1])
    return module, package


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    context = _module_context(path)
    if context is None:
        return None
    _module, package = context
    parts = package.split(".") if package else []
    ascend = node.level - 1
    if ascend > len(parts):
        return None
    base = parts[: len(parts) - ascend]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _resolved_imported_modules(path: Path, tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = _resolve_import_from(path, node)
            if not module:
                continue
            modules.append(module)
            modules.extend(f"{module}.{alias.name}" for alias in node.names)
    return modules


def test_installed_package_never_imports_top_level_script_modules() -> None:
    script_modules = {
        path.stem
        for path in SCRIPTS.glob("*.py")
        if path.is_file() and not path.name.startswith(".")
    }
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _resolved_imported_modules(path, tree):
            top_level = module.split(".", 1)[0]
            if top_level in script_modules:
                violations.append(
                    f"{path.relative_to(ROOT)} imports scripts/{top_level}.py"
                )
    assert violations == [], "installed package depends on scripts/:\n" + "\n".join(
        violations
    )
