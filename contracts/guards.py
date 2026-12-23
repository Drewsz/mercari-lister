"""Import rules, checked by reading the source. `make check` runs them over the repo and
tests/contracts/test_guards.py proves that they catch violations.

What they enforce:
- Only source_mercari can reach Mercari. Elsewhere there is no networking library, no socket, no
  child process, no dynamic import, and no Mercari host name in a string. Third-party packages
  are an allow-list, so a new HTTP library fails by default.
- The Anthropic SDK appears only in judge/client.py.
- Packages import `contracts` and themselves; only ops imports the others.

What they cannot see: a library that is allowed for one purpose and used for another. telegram may
use httpx in transport.py, so that file must itself refuse any host but Telegram's (see README).
"""

import ast
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

COMMON = frozenset({"pydantic", "pydantic_core", "typing_extensions", "yaml", "PIL"})
TEST_ONLY = frozenset({"pytest", "pytest_asyncio", "hypothesis"})
OURS = frozenset({"contracts", "fakes", "dealfinder", "tests", "eval"})
SOURCE = "source_mercari"
SOURCE_LIBS = frozenset({"httpx", "playwright", "selectolax"})

# Extra third-party packages, allowed in one file only.
FILE_EXTRAS = {
    ("judge", "client.py"): frozenset({"anthropic"}),
    ("telegram", "transport.py"): frozenset({"httpx", "truststore"}),
}
FILE_STDLIB = {("telegram", "transport.py"): ("ssl",)}  # to say whose certificates to trust
TEST_EXTRAS = {
    "contracts": frozenset({"httpx"}),  # to prove that it is blocked
    SOURCE: SOURCE_LIBS,
    "judge": frozenset({"anthropic", "httpx", "httpx2"}),
    "telegram": frozenset({"httpx"}),
    "e2e": frozenset({"httpx", "httpx2"}),  # fake servers under the real HTTP clients
}

# Standard library ways to the network, or around these rules.
BANNED_STDLIB = (
    "socket", "_socket", "ssl", "socketserver", "http.client", "http.server", "urllib.request",
    "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "nntplib", "xmlrpc", "webbrowser",
    "subprocess", "multiprocessing", "pty", "ctypes", "runpy", "importlib.import_module",
    "importlib.util", "importlib.machinery", "asyncio.open_connection", "asyncio.start_server",
    "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "asyncio.subprocess",
    "asyncio.streams", "os.system", "os.popen", "os.fork", "os.posix_spawn", "os.posix_spawnp",
    "os.startfile", "sys.modules", "builtins",
)  # fmt: skip
BANNED_PREFIXES = ("os.exec", "os.spawn")
BANNED_METHODS = frozenset(
    {"create_connection", "create_datagram_endpoint", "sock_connect", "subprocess_exec",
     "subprocess_shell"}
)  # fmt: skip
BANNED_BUILTINS = frozenset({"__import__", "eval", "exec", "compile"})
OPS_MAY = ("subprocess", "asyncio.create_subprocess_exec", "asyncio.subprocess")

BANNED_HOSTS = ("mercari.com", "mercari.jp", "mercdn.net", "mercariapp.com", "api.anthropic.com")


@dataclass(frozen=True)
class Violation:
    path: Path
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


@dataclass(frozen=True)
class _Zone:
    """What one file may do."""

    kind: str  # "package", "root", "contracts", "fakes", "eval" or "tests"
    package: str = ""
    third_party: frozenset[str] = COMMON
    stdlib_exceptions: tuple[str, ...] = ()
    ours: frozenset[str] = field(default_factory=frozenset)  # dotted prefixes
    unrestricted_network: bool = False
    relaxed: bool = False  # tests: run network-blocked, so only imports are checked


def _zone(relative: Path) -> _Zone:
    parts = relative.parts
    if parts[:2] == ("src", "dealfinder"):
        if len(parts) == 3:
            if parts[2] == "__main__.py":  # ops owns it
                ours = frozenset({"contracts", "dealfinder.ops"})
                return _Zone("root", "ops", ours=ours)
            return _Zone("root", ours=frozenset({"contracts"}))
        package = parts[2]
        own = frozenset({"contracts", f"dealfinder.{package}"})
        extras = FILE_EXTRAS.get((package, "/".join(parts[3:])), frozenset())
        if package == SOURCE:
            return _Zone(
                "package", package, COMMON | SOURCE_LIBS, ours=own, unrestricted_network=True
            )
        if package == "ops":
            ours = frozenset({"contracts", "dealfinder"})
            return _Zone("package", package, stdlib_exceptions=OPS_MAY, ours=ours)
        allowed = FILE_STDLIB.get((package, "/".join(parts[3:])), ())
        return _Zone("package", package, COMMON | extras, stdlib_exceptions=allowed, ours=own)
    if parts[0] == "tests":
        package = parts[1] if len(parts) > 2 else ""
        libs = COMMON | TEST_ONLY | TEST_EXTRAS.get(package, frozenset())
        return _Zone("tests", package, libs, ours=OURS, relaxed=True)
    if parts[0] == "eval":
        return _Zone("eval", ours=frozenset({"contracts", "fakes", "eval", "dealfinder"}))
    ours = frozenset({"contracts"} if parts[0] == "contracts" else {"contracts", "fakes"})
    return _Zone(parts[0], ours=ours)


def _within(name: str, prefixes: Iterable[str]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _imports(tree: ast.AST, relative: Path) -> Iterator[tuple[int, str]]:
    """Every imported dotted name; `from a import b` gives `a.b`."""
    module_parts = relative.with_suffix("").parts
    if module_parts[0] == "src":
        module_parts = module_parts[1:]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = ".".join(module_parts[: -node.level])
                base = f"{parent}.{base}".strip(".")
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> dotted name it stands for, so `import os as o; o.system` is caught."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                names[a.asname or a.name.split(".")[0]] = (
                    a.name if a.asname else a.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
    return names


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


def _docstrings(tree: ast.AST) -> set[int]:
    kinds = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, kinds) and node.body and isinstance(node.body[0], ast.Expr)
    }


def _banned(name: str, zone: _Zone) -> bool:
    if _within(name, zone.stdlib_exceptions):
        return False
    return _within(name, BANNED_STDLIB) or name.startswith(BANNED_PREFIXES)


def _is_ours_allowed(name: str, zone: _Zone) -> bool:
    if zone.kind == "eval" and _within(name, (f"dealfinder.{SOURCE}",)):
        return False
    if name == "dealfinder.__version__":
        return True
    return _within(name, zone.ours)


def _check_tree(tree: ast.AST, relative: Path) -> Iterator[tuple[int, str]]:
    zone = _zone(relative)
    for line, name in _imports(tree, relative):
        top = name.split(".")[0]
        if top in OURS:
            if not _is_ours_allowed(name, zone):
                yield line, f"may not import {name} (dependency direction, see README)"
        elif top == "anthropic" and top not in zone.third_party:
            yield line, "the Anthropic SDK may be used only in src/dealfinder/judge/client.py"
        elif top not in sys.stdlib_module_names:
            if top not in zone.third_party:
                yield line, f"third-party package {top} is not allowed here"
        elif not zone.relaxed and not zone.unrestricted_network and _banned(name, zone):
            yield line, f"{name} is not allowed: only {SOURCE} may reach the network freely"
    if zone.relaxed:
        return

    aliases = _aliases(tree)
    docstrings = _docstrings(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
            if id(node) in docstrings:
                continue
            text = (
                node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            ).lower()
            for host in BANNED_HOSTS:
                allowed = zone.package == SOURCE and "merc" in host
                if host in text and not allowed and relative.as_posix() != "contracts/guards.py":
                    yield node.lineno, f"host name {host} is not allowed here"
        elif zone.unrestricted_network:
            continue
        elif isinstance(node, ast.Attribute):
            name_or_none = _dotted(node, aliases)
            if name_or_none and _banned(name_or_none, zone):
                yield node.lineno, f"{name_or_none} is not allowed here"
            elif node.attr in BANNED_METHODS:
                yield node.lineno, f".{node.attr} is not allowed here"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in BANNED_BUILTINS
        ):
            yield node.lineno, f"{node.func.id}() is not allowed here"


def check_file(path: Path, root: Path) -> list[Violation]:
    relative = path.relative_to(root)
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except SyntaxError as e:
        return [Violation(relative, e.lineno or 0, "cannot be parsed")]
    return [Violation(relative, line, message) for line, message in _check_tree(tree, relative)]


def check_repo(root: Path) -> list[Violation]:
    """All Python files of the repo's own code, and shell scripts for Mercari host names."""
    found: list[Violation] = []
    for top in ("src", "contracts", "fakes", "tests", "eval"):
        for path in sorted((root / top).rglob("*.py")):
            found += check_file(path, root)
    for top in ("src", "scripts", "deploy"):
        for path in sorted((root / top).rglob("*.sh")):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                found += [
                    Violation(path.relative_to(root), number, f"host name {host} is not allowed")
                    for host in BANNED_HOSTS
                    if host in line.lower()
                ]
    return found
