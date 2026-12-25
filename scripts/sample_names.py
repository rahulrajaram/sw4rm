"""Check the names that JavaScript, Rust, Elixir and Common Lisp samples take from the SDKs.

The SDK sources and the protos are read as text, so no toolchain is needed. This
finds imports, methods and RPCs that do not exist. It does not check arguments or
types: only a compiler can.
"""
from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "sdks/js_sdk/src"
RUST = ROOT / "sdks/rust_sdk/src"
ELIXIR = ROOT / "sdks/ex_sdk/lib"
LISP = ROOT / "sdks/cl_sdk/src/package.lisp"
Problem = tuple[int, str]  # offset in the sample, message


def without_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", lambda match: re.sub(r"[^\n]", " ", match[0]), text, flags=re.DOTALL)


def body_after(text: str, position: int) -> str:
    """The text between the next { and its }."""
    start = text.index("{", position)
    depth = 0
    for index in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[index], 0)
        if not depth:
            return text[start + 1:index]
    raise ValueError("a block never ends")


@lru_cache(maxsize=None)
def protos() -> dict[str, tuple[set[str], dict[str, set[str]]]]:
    """For each package: its messages and enums, and the RPCs of each service."""
    found = {}
    for path in (ROOT / "protos").glob("*.proto"):
        text = without_comments(path.read_text(encoding="utf-8"))
        types = set(re.findall(r"^\s*(?:message|enum) (\w+)", text, re.MULTILINE))
        services = {match[1]: set(re.findall(r"\brpc (\w+)", body_after(text, match.start())))
                    for match in re.finditer(r"^service (\w+)", text, re.MULTILINE)}
        package = re.search(r"^package ([\w.]+);", text, re.MULTILINE)[1]
        known_types, known_services = found.setdefault(package, (set(), {}))  # Files can share one.
        known_types |= types
        known_services |= services
    return found


def rpc_paths(code: str) -> Iterator[Problem]:
    for match in re.finditer(r'"/(sw4rm[\w.]*)\.(\w+)/(\w+)"', code):
        package, service, rpc = match.groups()
        if rpc not in protos().get(package, (set(), {}))[1].get(service, ()):
            yield match.start(), f"{match[0]} is not an RPC in the protos"


# JavaScript and TypeScript

@lru_cache(maxsize=None)
def js_exports(path: Path) -> frozenset[str]:
    text = without_comments(path.read_text(encoding="utf-8"))
    names = set(re.findall(r"^export (?:declare )?(?:abstract )?(?:async )?"
                           r"(?:class|function\*?|const|let|enum|interface|type) (\w+)", text, re.MULTILINE))
    for listed in re.findall(r"^export (?:type )?\{(.*?)\}", text, re.DOTALL | re.MULTILINE):
        names |= {item.split()[-1] for item in listed.split(",") if item.strip()}
    for source in re.findall(r"""^export \* from ['"](.+?)['"]""", text, re.MULTILINE):
        names |= js_exports((path.parent / source).with_suffix(".ts").resolve())
    return frozenset(names)


@lru_cache(maxsize=None)
def js_classes() -> dict[str, tuple[str | None, set[str]]]:
    """For each class: the class it extends, and its members."""
    found = {}
    for path in JS.rglob("*.ts"):
        text = without_comments(path.read_text(encoding="utf-8"))
        for match in re.finditer(r"^export (?:abstract )?class (\w+)(?:<[^{]*?>)?(?: extends (\w+))?", text, re.MULTILINE):
            members = re.findall(r"^  (?:(?:public|static|async|readonly|override|get|set|abstract) )*\*?(\w+)\s*[(<:=?]",
                                 body_after(text, match.end()), re.MULTILINE)
            found[match[1]] = (match[2], set(members))
    return found


def js_has_member(name: str | None, member: str) -> bool:
    while name in js_classes():
        parent, members = js_classes()[name]
        if member in members:
            return True
        name = parent
    return False


def js_problems(code: str) -> Iterator[Problem]:
    code = without_comments(code)
    exported = js_exports(JS / "index.ts")
    for match in re.finditer(r"""import (?:type )?\{(.*?)\} from ['"]@sw4rm/js-sdk['"]""", code, re.DOTALL):
        for item in re.finditer(r"(?:type )?(\w+)(?: as \w+)?\s*(?:,|$)", match[1]):
            if item[1] not in exported:
                yield match.start(1) + item.start(1), f"@sw4rm/js-sdk does not export {item[1]}"
    for variable, name in re.findall(r"\b(\w+)\s*=\s*new (\w+)\(", code):
        if name in exported and name in js_classes():
            for call in re.finditer(rf"(?<![\w.]){variable}\.(\w+)\s*\(", code):
                if not js_has_member(name, call[1]):
                    yield call.start(1), f"{name} has no method {call[1]}"


# Rust

RUST_ITEM = r"^\s*pub (?:async |const |unsafe )*(?:fn|struct|enum|trait|type|const|static|mod) (\w+)"


def use_paths(tree: str) -> list[tuple[str, ...]]:
    """`a::{b, c::d as e}` as ('a', 'b') and ('a', 'c', 'd'); the alias is kept as 'd as e'."""
    tree = tree.strip()
    if not tree.endswith("}"):
        return [tuple(part.strip() for part in tree.split("::"))] if tree else []
    prefix, inner = tree[:-1].split("{", 1)
    head = tuple(part.strip() for part in prefix.split("::") if part.strip())
    parts, depth, start = [], 0, 0
    for index, character in enumerate(inner):
        depth += {"{": 1, "}": -1}.get(character, 0)
        if character == "," and not depth:
            parts.append(inner[start:index])
            start = index + 1
    return [head + path for part in (*parts, inner[start:]) for path in use_paths(part)]


@lru_cache(maxsize=None)
def rust_module(module: tuple[str, ...]) -> frozenset[str] | None:
    """The public names of a module, or None if there is no such module."""
    base = RUST.joinpath(*module)
    path = next((file for file in (base.with_suffix(".rs"), base / "mod.rs", *([RUST / "lib.rs"] if not module else []))
                 if file.is_file()), None)
    if path is None:
        return None
    text = without_comments(path.read_text(encoding="utf-8"))
    names = set(re.findall(RUST_ITEM.replace(r"^\s*", "^"), text, re.MULTILINE))
    for tree in re.findall(r"^pub use (.*?);", text, re.DOTALL | re.MULTILINE):
        for used in use_paths(tree):
            if used[-1] != "*":
                names.add(used[-1].split()[-1])
                continue
            inside = used[1:-1] if used[0] in ("crate", "self") else used[:-1]
            names |= rust_module(inside if used[0] == "crate" else module + inside) or frozenset()
    return frozenset(names)


def rust_missing(path: tuple[str, ...]) -> str | None:
    """The part of a path below `sw4rm_sdk` that does not exist."""
    name = path[-1].split()[0]
    if path[0] == "proto":
        package = ".".join(path[1:3])
        types, services = protos().get(package, (None, {}))
        if types is None:
            return package
        clients = {re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", service).lower() + "_client": service + "Client"
                   for service in services}
        if len(path) > 4:
            return None if clients.get(path[3]) == name else "::".join(path[3:])
        # prost writes HITLType as HitlType.
        known = {item.lower() for item in types} | set(clients)
        return None if len(path) < 4 or name.lower() in known or name in ("*", "self") else name
    names = rust_module(path[:-1])
    if names is None:
        return "::".join(path[:-1])
    return None if name in names or name in ("*", "self") else name


@lru_cache(maxsize=None)
def rust_methods() -> dict[str, set[str]]:
    """The functions in the impl blocks of each type and trait."""
    found: dict[str, set[str]] = {}
    for path in RUST.rglob("*.rs"):
        text = without_comments(path.read_text(encoding="utf-8"))
        for match in re.finditer(r"^(?:impl(?:<[^{]*?>)?\s+(?:[\w:<>, ]+ for )?|pub trait )(\w+)[^{;]*(?=\{)",
                                 text, re.MULTILINE):
            block = body_after(text, match.end())
            found.setdefault(match[1], set()).update(re.findall(r"\bfn (\w+)", block))
            if re.search(r"\bfor\b", match[0]):
                found[match[1]].update(rust_trait_defaults().get(re.search(r"(\w+)(?:<[^{]*?>)? for ", match[0])[1], ()))
        for derived, name in re.findall(r"#\[derive\(([^)]*)\)\]\s*(?:#\[[^\]]*\]\s*)*pub (?:struct|enum) (\w+)", text):
            methods = {"Clone": "clone", "Default": "default"}
            found.setdefault(name, set()).update(methods[item.strip()] for item in derived.split(",")
                                                 if item.strip() in methods)
    return found


@lru_cache(maxsize=None)
def rust_trait_defaults() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in RUST.rglob("*.rs"):
        text = without_comments(path.read_text(encoding="utf-8"))
        for match in re.finditer(r"^pub trait (\w+)[^{;]*(?=\{)", text, re.MULTILINE):
            found[match[1]] = set(re.findall(r"\bfn (\w+)", body_after(text, match.end())))
    return found


def rust_problems(code: str) -> Iterator[Problem]:
    code = without_comments(code)
    from_sdk = set()
    for match in re.finditer(r"\buse sw4rm_sdk::(.*?);", code, re.DOTALL):
        for path in use_paths(match[1]):
            missing = rust_missing(path)
            if missing:
                yield (match.start(1) + max(match[1].find(missing.split("::")[-1]), 0),
                       f"sw4rm_sdk has no {'::'.join(path)}: {missing} does not exist")
            elif path[0] != "proto":
                from_sdk.add(path[-1].split()[-1])
    for match in re.finditer(r"(?<!use )\bsw4rm_sdk::([\w:]+)", code):
        if missing := rust_missing(tuple(match[1].split("::"))):
            yield match.start(), f"sw4rm_sdk::{match[1]}: {missing} does not exist"
    for match in re.finditer(r"\b(\w+)::([a-z]\w*)\s*\(", code):
        if match[1] in from_sdk and match[1] in rust_methods() and match[2] not in rust_methods()[match[1]]:
            yield match.start(2), f"{match[1]} has no function {match[2]}"
    for variable, name in re.findall(r"\blet (?:mut )?(\w+)\s*=\s*(\w+)::\w+\(", code):
        if name in from_sdk and name in rust_methods():
            for call in re.finditer(rf"\b{variable}\s*\.(\w+)\(", code):
                if call[1] not in rust_methods()[name] | {"clone"}:
                    yield call.start(1), f"{name} has no method {call[1]}"


# Elixir and Common Lisp

@lru_cache(maxsize=None)
def elixir_modules() -> dict[str, set[str]]:
    """The public functions of each module, and the RPCs of each generated stub."""
    found: dict[str, set[str]] = {}
    for path in ELIXIR.rglob("*.ex"):
        parts = re.split(r"^\s*defmodule ([\w.]+)", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
        for name, text in zip(parts[1::2], parts[2::2]):
            found.setdefault(name, set()).update(re.findall(r"^\s*(?:def|defdelegate|defmacro) (\w+[?!]?)", text, re.MULTILINE))
            rpcs = re.findall(r"^\s*rpc\(?\s*:(\w+)", text, re.MULTILINE)
            stub = name.removesuffix(".Service") + ".Stub"
            if rpcs:
                found.setdefault(stub, set()).update(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", rpc).lower() for rpc in rpcs)
    return found


def elixir_problems(code: str) -> Iterator[Problem]:
    code = re.sub(r"(?m)#(?!\{).*$", lambda match: " " * len(match[0]), code)
    for match in re.finditer(r"\b(Sw4rm(?:\.[A-Z]\w*)*)(?:\.([a-z_]\w*[?!]?)\s*\()?", code):
        module, function = match.groups()
        if module not in elixir_modules():
            yield match.start(), f"there is no module {module}"
        elif function and function not in elixir_modules()[module] | {"start_link", "child_spec"}:
            yield match.start(2), f"{module} has no function {function}"


@lru_cache(maxsize=None)
def lisp_exports() -> frozenset[str]:
    return frozenset(name.lower() for name in re.findall(r"#:([^\s()]+)", LISP.read_text(encoding="utf-8")))


def lisp_problems(code: str) -> Iterator[Problem]:
    code = re.sub(r";[^\n]*", lambda match: " " * len(match[0]), code)
    for match in re.finditer(r"\bsw4rm-sdk:(?!:)([^\s()'\"]+)", code):
        if match[1].lower() not in lisp_exports():
            yield match.start(), f"the package sw4rm-sdk does not export {match[1]}"


CHECKS = {**dict.fromkeys(("js", "javascript", "ts", "typescript"), js_problems),
          "rust": rust_problems, "elixir": elixir_problems, "lisp": lisp_problems}


def wrong_names(language: str, code: str) -> list[tuple[int, str]]:
    """(line in the sample, message) for each name that the SDK does not have."""
    if language not in CHECKS:
        return []
    found = {*CHECKS[language](code), *rpc_paths(code)}
    return [(code.count("\n", 0, offset) + 1, message) for offset, message in sorted(found)]
