#!/usr/bin/env python3
"""Small, offline documentation contract checks.

The checker intentionally validates only contracts which can be established
from files in this repository.  It does not execute examples, start services,
or fetch links from the network.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable, Optional, Union
from urllib.parse import unquote


@dataclass(frozen=True)
class Issue:
    path: Path
    line: int
    kind: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind}: {self.message}"


_FENCE_RE = re.compile(r"^\s*```([^\s`]*)(?:\s+[^`]*)?$")
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*(<[^>]+>|[^\s)]+)", re.MULTILINE)
# Links to a file of this repository on GitHub must exist in this checkout.
_REPOSITORY_URLS = tuple(f"https://github.com/rahulrajaram/sw4rm/{kind}/master" for kind in ("blob", "tree"))
_REF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(<[^>]+>|\S+)", re.MULTILINE)
_EXTERNAL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)
_PROTO_NOISE_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_PROTO_STATEMENT_RE = re.compile(r"([^{};]*)([{};])")
_DECLARATION_RE = re.compile(r"(message|enum)\s+(\w+)$")
_FIELD_RE = re.compile(
    r"(?:(?P<label>optional|required|repeated)\s+)?"
    r"(?P<type>[.A-Za-z_][\w.]*(?:\s*<[^>]+>)?)\s+"
    r"(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<tag>-?\d+)\s*(?:\[|$)"
)
_ENUM_VALUE_RE = re.compile(r"(?P<name>[A-Z][A-Z0-9_]*)\s*=\s*(?P<value>-?\d+)")

# Message fields map to (type with any label, tag); enum values map to a number.
Fields = dict[str, tuple[str, int]]
Values = dict[str, int]

# These are deliberately narrow.  An extension draft may describe a future
# schema, so it is not evidence about the current public protobuf surface.
_PROTECTED_NAMES = (
    "SW4-007",
    "SW4-014",
    "SW4-015",
)


def _relative(path: Path, root: Path) -> Path:
    try:
        return path.relative_to(root)
    except ValueError:
        return path


def _markdown_files(root: Path) -> list[Path]:
    files = ([root / "README.md"] if (root / "README.md").is_file() else [])
    files.extend(sorted((root / "documentation").rglob("*.md")))
    return [path for path in files if not _is_protected(path, root)]


def _is_protected(path: Path, root: Path) -> bool:
    rel = _relative(path, root).as_posix()
    return any(name in Path(rel).name for name in _PROTECTED_NAMES)


def _is_versioned_or_extension(path: Path, root: Path) -> bool:
    rel = _relative(path, root).as_posix()
    return rel.startswith("documentation/protocol/extensions/") or bool(
        re.search(r"(?:^|/)(?:v\d+(?:\.\d+)*|histor(?:y|ical)|legacy)(?:[-_.]|/)", rel, re.I)
    )


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _target_path(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")]
    return target


def check_local_links(root: Path) -> list[Issue]:
    issues: list[Issue] = []
    for path in _markdown_files(root):
        text = path.read_text(encoding="utf-8")
        matches = list(_LINK_RE.finditer(text)) + list(_REF_RE.finditer(text))
        seen: set[tuple[int, str]] = set()
        for match in matches:
            target = _target_path(match.group(1))
            if target.startswith(_REPOSITORY_URLS):
                target = "/" + target.split("/master", 1)[1].lstrip("/")
            if not target or target.startswith("#") or _EXTERNAL_RE.match(target):
                continue
            target = target.split("#", 1)[0].split("?", 1)[0]
            if not target:
                continue
            candidate = (root / target.lstrip("/")) if target.startswith("/") else path.parent / target
            candidate = candidate.resolve()
            key = (_line_number(text, match.start()), target)
            if key in seen:
                continue
            seen.add(key)
            if not candidate.is_file() and not candidate.is_dir():
                issues.append(
                    Issue(
                        _relative(path, root),
                        key[0],
                        "link",
                        f"local link target does not exist: {target}",
                    )
                )
    return issues


def _proto_declarations(text: str) -> tuple[list[tuple[str, Fields]], list[tuple[str, Values]]]:
    """Read message fields and enum values from a .proto file or snippet."""
    messages: list[tuple[str, Fields]] = []
    enums: list[tuple[str, Values]] = []
    # Comments and strings may contain braces that are not block delimiters.
    source = _PROTO_NOISE_RE.sub(lambda match: '""' if match.group().startswith('"') else " ", text)
    blocks: list[tuple[str, dict]] = []
    for raw, end in _PROTO_STATEMENT_RE.findall(source):
        # Snippets may elide members with "...".
        statement = " ".join(raw.split()).lstrip(".\u2026 ")
        if end == "{":
            declaration = _DECLARATION_RE.search(statement)
            if declaration:
                kind, name = declaration.groups()
                members: dict = {}
                (messages if kind == "message" else enums).append((name, members))
                blocks.append((kind, members))
            else:
                # The fields of a oneof belong to the message around it.
                blocks.append(blocks[-1] if blocks and statement.startswith("oneof ") else ("other", {}))
            continue
        if blocks:
            kind, members = blocks[-1]
            field = _FIELD_RE.match(statement) if kind == "message" else None
            value = _ENUM_VALUE_RE.match(statement) if kind == "enum" else None
            if field:
                label = f"{field['label']} " if field["label"] else ""
                members[field["name"]] = (label + field["type"].replace(" ", ""), int(field["tag"]))
            elif value:
                members[value["name"]] = int(value["value"])
        if end == "}" and blocks:
            blocks.pop()
    return messages, enums


def _normal_type(value: str) -> str:
    """Drop package qualifiers, including those inside map<...>."""
    return re.sub(r"\.?(?:\w+\.)*(\w+)", r"\1", value)


def _proto_blocks(text: str) -> Iterable[tuple[int, str, str]]:
    lines = text.splitlines()
    active: Optional[tuple[int, str]] = None
    body: list[str] = []
    for number, line in enumerate(lines, 1):
        fence = _FENCE_RE.match(line)
        if fence and active is None:
            language = fence.group(1).lower()
            if language in {"proto", "protobuf"}:
                active = (number, language)
                body = []
            continue
        if fence and active is not None:
            yield active[0], active[1], "\n".join(body)
            active = None
            body = []
            continue
        if active is not None:
            body.append(line)


def _snippet_is_illustrative(text: str, start: int, body: str = "") -> bool:
    before = text.splitlines()[: max(0, start - 1)][-8:]
    marker = " ".join(before + body.splitlines()[:2]).lower()
    return bool(re.search(r"\b(?:illustrative|custom schema|pseudocode|not canonical|for illustration)\b", marker))


def check_proto_snippets(root: Path) -> list[Issue]:
    canonical_messages: dict[str, Fields] = {}
    canonical_enums: dict[str, Values] = {}
    for path in sorted((root / "protos").glob("*.proto")):
        messages, enums = _proto_declarations(path.read_text(encoding="utf-8"))
        canonical_messages.update(messages)
        canonical_enums.update(enums)

    issues: list[Issue] = []
    for path in _markdown_files(root):
        if _is_versioned_or_extension(path, root):
            continue
        text = path.read_text(encoding="utf-8")
        for start, _language, body in _proto_blocks(text):
            if _snippet_is_illustrative(text, start, body):
                continue
            messages, enums = _proto_declarations(body)
            for name, fields in messages:
                if name not in canonical_messages:
                    continue  # A local/custom schema is valid documentation.
                canonical = canonical_messages[name]
                for field_name, (field_type, tag) in fields.items():
                    expected = canonical.get(field_name)
                    if expected is None:
                        line = start + next(
                            (index for index, line_text in enumerate(body.splitlines(), 1) if field_name in line_text),
                            1,
                        )
                        issues.append(
                            Issue(
                                _relative(path, root),
                                line,
                                "protobuf",
                                f"{name}.{field_name} is not present in the canonical definition",
                            )
                        )
                        continue
                    expected_type, expected_tag = expected
                    if _normal_type(field_type) != _normal_type(expected_type) or tag != expected_tag:
                        line = start + next(
                            (index for index, line_text in enumerate(body.splitlines(), 1) if field_name in line_text),
                            1,
                        )
                        issues.append(
                            Issue(
                                _relative(path, root),
                                line,
                                "protobuf",
                                f"{name}.{field_name} is {field_type} = {tag}; canonical definition is {expected_type} = {expected_tag}",
                            )
                        )
            for name, values in enums:
                if name not in canonical_enums:
                    continue
                canonical = canonical_enums[name]
                for value_name, value in values.items():
                    expected = canonical.get(value_name)
                    if value != expected:
                        line = start + next(
                            (index for index, line_text in enumerate(body.splitlines(), 1) if value_name in line_text),
                            1,
                        )
                        issues.append(
                            Issue(
                                _relative(path, root),
                                line,
                                "protobuf",
                                f"{name}.{value_name} is not present in the canonical definition"
                                if expected is None
                                else f"{name}.{value_name} is {value}; canonical definition is {expected}",
                            )
                        )
    return issues


def _is_negative_claim(context: str) -> bool:
    return bool(
        re.search(
            r"\b(?:no|not|never|cannot|can't|does\s+not|do\s+not|without|isn't|is\s+not|alone\s+doesn't|alone\s+does\s+not|may\s+repeat)\b",
            context,
            re.I,
        )
    )


def check_claims(root: Path) -> list[Issue]:
    issues: list[Issue] = []
    exact_once = re.compile(r"exactly[- ]once", re.I)
    for path in _markdown_files(root):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for index, line in enumerate(lines):
            lower = line.lower()
            if re.search(r"\bstatus\s*:\s*production\s+ready\b", lower):
                issues.append(Issue(_relative(path, root), index + 1, "claim", "unsupported 'Status: Production Ready' claim"))
            claim_context = " ".join(lines[max(0, index - 1) : min(len(lines), index + 2)])
            if exact_once.search(line) and re.search(r"\bconfigurable\b", claim_context, re.I):
                if not _is_negative_claim(claim_context):
                    issues.append(Issue(_relative(path, root), index + 1, "claim", "configurable exactly-once behavior is not a supported contract"))

            window = " ".join(lines[max(0, index - 2) : min(len(lines), index + 3)])
            if exact_once.search(line) and re.search(r"\b(?:idempotency[_ ]token|deduplication[_ ]token)\b", window, re.I):
                if re.search(r"\b(?:enables|guarantees?|ensures?|provides?|processing\s+is|via)\b", line, re.I) and not _is_negative_claim(window):
                    issues.append(Issue(_relative(path, root), index + 1, "claim", "a token alone cannot guarantee exactly-once external effects"))
    return issues


# Calls whose keywords are checked, with the SDK function that defines them.
_PYTHON_CALLS: dict[str, tuple[str, str]] = {
    "register": ("clients/registry.py", "RegistryClient.register"),
    "send_message": ("clients/router.py", "RouterClient.send_message"),
    "ack_delivery": ("clients/router.py", "RouterClient.ack_delivery"),
    "build_envelope": ("envelope.py", "build_envelope"),
}


def _sdk_keywords(root: Path, function: str) -> Optional[set[str]]:
    """Read a function's keyword names from the SDK source, without importing it."""
    source, qualified_name = _PYTHON_CALLS[function]
    path = root / "sdks/py_sdk/sw4rm" / source
    if not path.is_file():
        return None
    node: ast.AST = ast.parse(path.read_text(encoding="utf-8"))
    for name in qualified_name.split("."):
        found = next((child for child in ast.iter_child_nodes(node)
                      if isinstance(child, (ast.ClassDef, ast.FunctionDef)) and child.name == name), None)
        if found is None:
            return None
        node = found
    assert isinstance(node, ast.FunctionDef)
    return {argument.arg for argument in node.args.args + node.args.kwonlyargs} - {"self"}


def _is_first_party(module: str) -> bool:
    return module == "sw4rm" or module.startswith("sw4rm.")


def _local_python_module(root: Path, module: str) -> Optional[Path]:
    """Resolve a first-party module to its source without importing it."""
    candidate = (root / "sdks" / "py_sdk").joinpath(*module.split("."))
    return next((path for path in (candidate.with_suffix(".py"), candidate / "__init__.py") if path.is_file()), None)


def _module_binds(path: Path, name: str) -> bool:
    """Whether a module binds a name at its top level, including in if/try blocks."""
    pending: list[ast.AST] = [ast.parse(path.read_text(encoding="utf-8"))]
    while pending:
        for node in ast.iter_child_nodes(pending.pop()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == name:
                    return True
                continue  # Names inside are not module names.
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names):
                    return True
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == name:
                return True
            pending.append(node)
    return False


def _missing_imports(root: Path, node: ast.AST) -> list[str]:
    """First-party modules and names an import statement cannot resolve."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names
                if _is_first_party(alias.name) and _local_python_module(root, alias.name) is None]
    if not isinstance(node, ast.ImportFrom) or node.level or not node.module or not _is_first_party(node.module):
        return []
    source = _local_python_module(root, node.module)
    if source is None:
        return [node.module]
    return [f"{node.module}.{alias.name}" for alias in node.names
            if alias.name != "*"
            and _local_python_module(root, f"{node.module}.{alias.name}") is None
            and not _module_binds(source, alias.name)]


def check_first_agent_python(root: Path) -> list[Issue]:
    issues: list[Issue] = []
    for path in _markdown_files(root):
        if "first-agent" not in path.name.lower():
            continue
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        active: Optional[tuple[int, list[str]]] = None
        for number, line in enumerate(lines, 1):
            fence = _FENCE_RE.match(line)
            if fence and active is None and fence.group(1).lower() in {"python", "py"}:
                active = (number, [])
                continue
            if fence and active is not None:
                start, body = active
                source = "\n".join(body)
                try:
                    tree = ast.parse(source, filename=str(path))
                except SyntaxError as error:
                    issues.append(Issue(_relative(path, root), start + (error.lineno or 1), "python", f"example does not parse: {error.msg}"))
                else:
                    for node in ast.walk(tree):
                        for missing in _missing_imports(root, node):
                            issues.append(Issue(_relative(path, root), start + node.lineno, "python", f"first-party import does not exist: {missing}"))
                    for node in ast.walk(tree):
                        if not isinstance(node, ast.Call):
                            continue
                        function = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ""
                        if function not in _PYTHON_CALLS:
                            continue
                        allowed = _sdk_keywords(root, function)
                        if allowed is None:
                            issues.append(Issue(_relative(path, root), start + node.lineno, "python", f"cannot find the SDK definition of {function}"))
                            continue
                        unknown = [keyword.arg for keyword in node.keywords if keyword.arg and keyword.arg not in allowed]
                        if unknown:
                            issues.append(Issue(_relative(path, root), start + (node.lineno or 1), "python", f"{function} has unknown keyword(s): {', '.join(unknown)}"))
                active = None
                continue
            if active is not None:
                active[1].append(line)
    return issues


# Wording that is wrong as soon as a version is published. Dated records may use it.
_VERSION_STATUS_RE = re.compile(
    r"unpublished|not been\s+published|development target|published (?:SDK )?packages:? (?:are|remain)"
    r"|(?:pip|npm|cargo) (?:install|add) \S*sw4rm\S*(?:==|@)\d", re.IGNORECASE)


def check_version_wording(root: Path) -> list[Issue]:
    issues = []
    for path in _markdown_files(root):
        if path.name == "release-verification.md" or _is_versioned_or_extension(path, root):
            continue
        text = path.read_text(encoding="utf-8")
        issues.extend(Issue(_relative(path, root), _line_number(text, match.start()), "version",
                            f"wording goes stale with a release: {match.group(0)!r}")
                      for match in _VERSION_STATUS_RE.finditer(text))
    return issues


class _Hrefs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.targets += [(self.getpos()[0], value) for name, value in attrs if name in ("href", "src") and value]


def check_site(site: Path) -> list[Issue]:
    """Check local links in the built site. MkDocs does not check those in templates."""
    issues = []
    for path in sorted(site.rglob("*.html")):
        if path.name == "404.html":  # Its links depend on the server root.
            continue
        parser = _Hrefs()
        parser.feed(path.read_text(encoding="utf-8"))
        for line, target in parser.targets:
            local = unquote(target.split("#", 1)[0].split("?", 1)[0])
            if not local or _EXTERNAL_RE.match(target):
                continue
            candidate = site / local.lstrip("/") if local.startswith("/") else path.parent / local
            if not (candidate / "index.html" if candidate.is_dir() else candidate).is_file():
                issues.append(Issue(path.relative_to(site), line, "site", f"target does not exist: {target}"))
    return issues


def check_documentation(root: Union[Path, str]) -> list[Issue]:
    root = Path(root).resolve()
    return check_local_links(root) + check_proto_snippets(root) + check_claims(root) + check_first_agent_python(root) + check_version_wording(root)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="repository root")
    parser.add_argument("--site", type=Path, help="check the links of this built site instead")
    args = parser.parse_args(argv)
    if args.site and not (args.site / "index.html").is_file():
        parser.error(f"{args.site} holds no built site")
    issues = check_site(args.site) if args.site else check_documentation(args.root)
    for issue in issues:
        print(issue)
    if issues:
        print(f"documentation contract failed: {len(issues)} issue(s)", file=sys.stderr)
        return 1
    print("documentation contract passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
