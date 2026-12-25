#!/usr/bin/env python3
"""Run the documentation's code samples, or require a label that says why not.

A Python sample without a label must run: in an empty directory, against the
Python reference services on their documented ports, and end with status 0.
Every other sample needs one of these titles, which the website shows:

    ```python title="Runs until stopped"
        A program that keeps running. It must still run after a third of the time limit.
    ```python title="Fragment: needs channel, my_agent"
        Uses names that the reader supplies. The title lists each of them.
    ```rust title="Illustrative: needs a tool server"
        Not run, for the reason given.
    ```python title="Illustrative: from the SDK source"
        A quotation. Its functions must have the parameters shown, and its
        classes must exist.

Labelled Python samples are still checked: they must parse, their sw4rm imports
must exist, and no undefined name may be missing from the title. In JavaScript,
Rust, Elixir and Common Lisp samples, the names taken from the SDK must exist
(scripts/sample_names.py); the samples are not compiled. Shell samples
need no label; their syntax is checked. Extension drafts and the blog are skipped.
"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
import importlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import warnings

import grpc

from pyflakes import checker as pyflakes_checker
from pyflakes import messages as pyflakes_messages

from installed_package_test import TestFailure as ServiceFailure, reference_services
from sample_names import wrong_names
from sw4rm.clients.router import RouterClient

ROOT = Path(__file__).resolve().parents[1]
FENCE = re.compile(r'^\s*(`{3,})(\w*)(?:\s+title="([^"]*)")?\s*$')
LANGUAGES = {"python", "py", "javascript", "js", "typescript", "ts", "rust", "elixir", "lisp"}
SHELL = {"bash", "sh"}
RUNS_ON = "Runs until stopped"
REASON = re.compile(r"(?:Fragment|Illustrative): \S+")
QUOTED = "Illustrative: from the SDK source"
SERVICES = ("registry", "router", "scheduler", "coordination")


@dataclass(frozen=True)
class Sample:
    path: Path
    line: int
    language: str
    title: str
    code: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}"


def samples(root: Path) -> list[Sample]:
    found = []
    for path in [root / "README.md", *sorted((root / "documentation").rglob("*.md"))]:
        relative = path.relative_to(root)
        if {"extensions", "blog"} & set(relative.parts) or not path.is_file():
            continue
        opened, body = None, []
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if opened is None:
                fence = FENCE.match(line)
                if fence:
                    opened, body = (number, fence), []
                elif re.match(r"\s*```\S", line):
                    raise ValueError(f"{relative}:{number}: cannot read this code fence")
            elif re.fullmatch(rf"\s*{opened[1][1]}`*\s*", line):
                start, fence = opened
                found.append(Sample(relative, start, fence[2].lower(), fence[3] or "",
                                    textwrap.dedent("\n".join(body)) + "\n"))
                opened = None
            else:
                body.append(line)
        if opened:
            raise ValueError(f"{relative}:{opened[0]}: this code fence never ends")
    return found


def undefined_names(tree: ast.AST) -> list[str]:
    report = pyflakes_checker.Checker(tree).messages
    return sorted({message.message_args[0] for message in report
                   if isinstance(message, pyflakes_messages.UndefinedName)})


def missing_imports(tree: ast.AST) -> list[str]:
    """Names imported from the SDK that it does not have."""
    missing = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            wanted = [(alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            wanted = [(node.module, alias.name) for alias in node.names]
        else:
            continue
        for module, name in wanted:
            if module.split(".")[0] != "sw4rm":
                continue
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")  # Deprecated names still work.
                    loaded = importlib.import_module(module)
                    if name and name != "*" and not hasattr(loaded, name):
                        importlib.import_module(f"{module}.{name}")
            except ImportError:
                missing.append(f"{module}.{name}" if name else module)
    return missing


@lru_cache(maxsize=None)
def sdk_definitions() -> dict[str, set[tuple[str, ...] | None]]:
    """Every function in the SDK with its parameter names, and every class (None)."""
    found: dict[str, set[tuple[str, ...] | None]] = {}
    for path in (ROOT / "sdks/py_sdk/sw4rm").rglob("*.py"):
        if "protos" not in path.parts:
            for name, parameters in definitions(ast.parse(path.read_text(encoding="utf-8"))):
                found.setdefault(name, set()).add(parameters)
    return found


def definitions(tree: ast.AST) -> list[tuple[str, tuple[str, ...] | None]]:
    return [(node.name, None if isinstance(node, ast.ClassDef) else
             tuple(argument.arg for argument in (*node.args.args, *node.args.kwonlyargs)))
            for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]


def misquoted(tree: ast.AST) -> list[str]:
    return [name for name, parameters in definitions(tree)
            if parameters not in sdk_definitions().get(name, set())]


def static_problem(sample: Sample) -> str | None:
    """What is wrong with a sample before it runs, if anything."""
    labelled = sample.title == RUNS_ON or REASON.match(sample.title)
    if sample.title.startswith(("Fragment", "Illustrative", "Runs")) and not labelled:
        return f"the title {sample.title!r} gives no reason"
    if sample.language in SHELL:
        result = subprocess.run(["bash", "-n"], input=sample.code, text=True, capture_output=True)
        return result.stderr.strip() or None
    if sample.language not in {"python", "py"}:
        if not labelled:
            return "is not run, so it needs a title that says why"
        return "\n".join(f"{sample.path}:{sample.line + line}: {message}"
                             for line, message in wrong_names(sample.language, sample.code)) or None
    try:
        tree = ast.parse(sample.code)
    except SyntaxError as error:
        return f"line {error.lineno}: {error.msg}"
    if missing := missing_imports(tree):
        return "imports what the SDK does not have: " + ", ".join(missing)
    undefined = undefined_names(tree)
    if sample.title == QUOTED and (wrong := misquoted(tree)):
        return "differs from the SDK source: " + ", ".join(wrong)
    if sample.title.startswith("Illustrative"):
        return None
    unlisted = [name for name in undefined if not re.search(rf"\b{name}\b", sample.title)]
    if unlisted:
        return "undefined and not in the title: " + ", ".join(unlisted)
    if sample.title.startswith("Fragment") and not undefined:
        return "defines all its names, so it is not a fragment: run it or say why not"
    return None


def is_run(sample: Sample) -> bool:
    return sample.language in {"python", "py"} and not REASON.match(sample.title)


@contextmanager
def listening_agent():
    """Keep one agent subscribed, as the router refuses a message without a recipient.

    The scheduler subscribes too, but only some time after its port is open.
    """
    def receive():
        try:
            for item in stream:
                router.ack_delivery("sample-listener", item.seq)
        except (grpc.RpcError, ValueError):  # The channel was closed.
            pass

    with grpc.insecure_channel("localhost:50051") as channel:
        router = RouterClient(channel)
        stream = router.stream_incoming("sample-listener")
        stream.initial_metadata()  # Arrives when the agent is subscribed.
        threading.Thread(target=receive, daemon=True).start()
        yield


def run_problem(sample: Sample, timeout: float) -> str | None:
    with tempfile.TemporaryDirectory(prefix="sw4rm-sample-") as directory:
        script = Path(directory) / "sample.py"
        script.write_text(sample.code)
        with open(Path(directory) / "output", "w+") as output:
            process = subprocess.Popen([sys.executable, "-u", script.name], cwd=directory, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=subprocess.STDOUT)
            try:
                status = process.wait(timeout if sample.title != RUNS_ON else timeout / 3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                status = None
            output.seek(0)
            last = "\n    ".join(output.read().strip().splitlines()[-3:])
    if sample.title == RUNS_ON:
        return None if status is None else f"ended with status {status}:\n    {last}"
    if status is None:
        return f"did not end within {timeout:.0f} s:\n    {last}"
    return None if status == 0 else f"ended with status {status}:\n    {last}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("only", nargs="*", help="check only files whose path contains one of these")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--static", action="store_true", help="do not run anything")
    parser.add_argument("--timeout", type=float, default=30, help="seconds a sample may run")
    parser.add_argument("--jobs", type=int, default=4, help="samples to run at the same time")
    parser.add_argument("--private-network", action="store_true",
                        help="run in a network namespace of its own (Linux)")
    args = parser.parse_args()
    if args.private_network:
        rest = [argument for argument in sys.argv[1:] if argument != "--private-network"]
        return subprocess.run(["unshare", "--map-root-user", "--net", "--pid", "--fork", "--kill-child", "sh", "-c",
                               'ip link set lo up && exec "$@"', "sh", sys.executable, __file__, *rest]).returncode

    chosen = [sample for sample in samples(args.root)
              if sample.language in LANGUAGES | SHELL
              and (not args.only or any(part in str(sample.path) for part in args.only))]
    if not chosen:
        parser.error("no samples found")
    problems = {sample: problem for sample in chosen if (problem := static_problem(sample))}
    runnable = [sample for sample in chosen if is_run(sample) and sample not in problems]
    if runnable and not args.static:
        with tempfile.TemporaryDirectory(prefix="sw4rm-samples-") as work:
            try:
                with (reference_services(Path(work), SERVICES), listening_agent(),
                      ThreadPoolExecutor(args.jobs) as pool):
                    results = pool.map(lambda sample: run_problem(sample, args.timeout), runnable)
                    problems.update({sample: problem for sample, problem in zip(runnable, results) if problem})
            except ServiceFailure as error:
                print(error, file=sys.stderr)
                return 1
    for sample, problem in sorted(problems.items(), key=lambda item: (str(item[0].path), item[0].line)):
        print(problem if problem.startswith(f"{sample.path}:") else f"{sample}: {problem}")
    verb = "could run" if args.static else "were run"
    print(f"{len(chosen)} samples, {len(runnable)} {verb}, {len(problems)} with problems")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
