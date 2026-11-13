"""The code boundaries of AGENTS.md section 6, checked from the source.

- Only `adapters/opend_gateway.py` imports the broker SDK.
- `domain/` is pure: no I/O, no clock, no network, and no dependency on outer layers.
- `ports/` depends on `domain/` only.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "mammon"
GATEWAY = SRC / "adapters" / "opend_gateway.py"

# Modules that read the outside world. `domain/` may import none of them.
IMPURE_MODULES = {
    "os",
    "sys",
    "io",
    "pathlib",
    "shutil",
    "tempfile",
    "socket",
    "ssl",
    "http",
    "urllib",
    "subprocess",
    "threading",
    "asyncio",
    "time",
    "random",
    "secrets",
    "sqlite3",
    "logging",
    "httpx",
    "dotenv",
    "discord",
    "moomoo",
    "apscheduler",
    "pydantic_settings",
    "requests",
    "aiohttp",
    "websockets",
    "getpass",
    "platform",
    "uuid",
}
# Calls that read a clock or a file even when their module is otherwise harmless.
IMPURE_CALLS = {"now", "utcnow", "today", "open", "input", "print"}


def _imports(path: Path) -> set[str]:
    """Every module a file imports, as absolute names.

    Relative imports are resolved against the file's own package, and `from x import y`
    also records `x.y`, so `from mammon import adapters` and `from .. import adapters`
    are both seen as `mammon.adapters`.
    """
    package = list(path.relative_to(SRC.parent).with_suffix("").parts[:-1])
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - (node.level - 1)] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def _called_names(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                found.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                found.add(node.func.attr)
    return found


def _files(folder: str) -> list[Path]:
    files = sorted((SRC / folder).rglob("*.py"))
    assert files, f"no files under {folder}: the check would pass without checking anything"
    return files


def _top(module: str) -> str:
    return module.split(".", 1)[0]


def test_only_the_gateway_imports_the_broker_sdk() -> None:
    for path in sorted(SRC.rglob("*.py")):
        if path == GATEWAY:
            continue
        sdk = {name for name in _imports(path) if _top(name) in ("moomoo", "futu")}
        assert not sdk, f"{path.relative_to(SRC)} imports the broker SDK: {sorted(sdk)}"


def test_domain_imports_nothing_that_touches_the_outside_world() -> None:
    for path in _files("domain"):
        impure = {name for name in _imports(path) if _top(name) in IMPURE_MODULES}
        assert not impure, f"{path.relative_to(SRC)} imports {sorted(impure)}"


def test_domain_does_not_depend_on_outer_layers() -> None:
    for path in _files("domain"):
        outer = {
            name
            for name in _imports(path)
            if name.startswith("mammon.") and not name.startswith("mammon.domain")
        }
        assert not outer, f"{path.relative_to(SRC)} imports {sorted(outer)}"


def test_domain_never_reads_a_clock_or_a_file() -> None:
    for path in _files("domain"):
        impure = _called_names(path) & IMPURE_CALLS
        assert not impure, f"{path.relative_to(SRC)} calls {sorted(impure)}"


def test_ports_depend_only_on_domain_and_each_other() -> None:
    for path in _files("ports"):
        outer = {
            name
            for name in _imports(path)
            if name.startswith("mammon.") and not name.startswith(("mammon.domain", "mammon.ports"))
        }
        assert not outer, f"{path.relative_to(SRC)} imports {sorted(outer)}"
