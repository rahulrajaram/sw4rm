#!/usr/bin/env python3
"""Install a release artifact as a user would and run the README's first example.

It builds the artifact, installs it in an empty project with fresh dependency
resolution (no lock file), and runs the first example of the SDK's README
against the Python reference Registry and Router. The services run from this
checkout on their documented ports. Nothing is published.

The first example is the first code block after `<!-- first-example -->`, or
else the first one under a "Quick start" or "Basic agent example" heading. It
passes if it reaches a service and then either ends with status 0 or, when it is
an agent that keeps running, prints the text of a message sent to it.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Callable, Iterator

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "sdks/py_sdk/reference-services"
PORTS = {"registry": 50052, "router": 50051, "scheduler": 50053, "coordination": 50060}
MESSAGE = "hello from the installed-package test"
MARKER = "<!-- first-example -->"
HEADING = re.compile(r"^#+ +(?:quick start|quickstart|basic agent example)\b", re.IGNORECASE)
FENCE = re.compile(r"^```(\w*)")


class TestFailure(Exception):
    """The package does not work as its README says."""


def run(*command: object, cwd: Path, env: dict[str, str] | None = None) -> None:
    print("+", *command, flush=True)
    subprocess.run([str(part) for part in command], cwd=cwd, check=True,
                   env={**os.environ, **(env or {})})


def one(directory: Path, pattern: str) -> Path:
    found = sorted(directory.glob(pattern))
    if len(found) != 1:
        raise TestFailure(f"expected one {pattern} in {directory}, found {len(found)}")
    return found[0]


def code_blocks(text: str) -> list[tuple[int, str, str]]:
    """(line, language, body) for each fenced block."""
    blocks, start, language, body = [], None, "", []
    for number, line in enumerate(text.splitlines(), 1):
        fence = FENCE.match(line)
        if start is None and fence:
            start, language, body = number, fence.group(1).lower(), []
        elif start is not None and line.startswith("```"):
            blocks.append((start, language, "\n".join(body) + "\n"))
            start = None
        elif start is not None:
            body.append(line)
    return blocks


def first_example(text: str, languages: tuple[str, ...]) -> str:
    lines = text.splitlines()
    starts = [number for number, line in enumerate(lines, 1) if line.strip() == MARKER]
    starts = starts or [number for number, line in enumerate(lines, 1) if HEADING.match(line)]
    if not starts:
        raise TestFailure("the README has no first example")
    for line, language, body in code_blocks(text):
        if line > starts[0] and language in languages:
            return body
    raise TestFailure(f"no {'/'.join(languages)} block follows line {starts[0]} of the README")


def unpack(archive: Path, target: Path) -> Path:
    target.mkdir()
    with tarfile.open(archive) as handle:
        handle.extractall(target, filter="data")
    return target


# Each prepare function builds and installs one SDK and returns the command
# that runs the example.

def prepare_python(project: Path, dist: Path, example: str, readme: str) -> list[str]:
    run(sys.executable, "-m", "build", "--wheel", "--outdir", dist, ".", cwd=ROOT)
    python = project / "venv/bin/python"
    run(sys.executable, "-m", "venv", project / "venv", cwd=project)
    run(python, "-m", "pip", "install", "--quiet", one(dist, "*.whl"), cwd=project)
    (project / "example.py").write_text(example)
    return [str(python), "-u", "example.py"]


def prepare_javascript(project: Path, dist: Path, example: str, readme: str) -> list[str]:
    source = ROOT / "sdks/js_sdk"
    run("npm", "ci", cwd=source)
    run("npm", "run", "build", cwd=source)
    run("npm", "pack", "--pack-destination", dist, cwd=source)
    (project / "package.json").write_text('{"name": "example", "private": true, "type": "module"}\n')
    documented = re.search(r"^npm install (.+)$", readme, re.MULTILINE)
    others = [name for name in (documented.group(1).split() if documented else [])
              if not name.startswith("@sw4rm/js-sdk")]
    run("npm", "install", "--no-audit", "--no-fund", one(dist, "*.tgz"), *others, cwd=project)
    # Only runs TypeScript; the example itself gets the packages above.
    run("npm", "install", "--no-audit", "--no-fund", "--save-dev", "tsx@4", cwd=project)
    (project / "example.ts").write_text(example)
    return ["node_modules/.bin/tsx", "example.ts"]


def rust_manifest(readme: str, package: Path) -> str:
    """The README's dependencies, with the SDK taken from the unpacked crate."""
    dependencies = next((body for _, language, body in code_blocks(readme)
                         if language == "toml" and "[dependencies]" in body), None)
    if dependencies is None or not re.search(r"^sw4rm-sdk\s*=", dependencies, re.MULTILINE):
        raise TestFailure("the README has no [dependencies] block with sw4rm-sdk")
    dependencies = re.sub(r"^sw4rm-sdk\s*=.*$", lambda _: f'sw4rm-sdk = {{ path = "{package}" }}',
                          dependencies, flags=re.MULTILINE)
    return f'[package]\nname = "example"\nversion = "0.0.0"\nedition = "2021"\n\n{dependencies}\n[workspace]\n'


def prepare_rust(project: Path, dist: Path, example: str, readme: str) -> list[str]:
    run("cargo", "package", "--allow-dirty", "--no-verify", "--target-dir", dist,
        cwd=ROOT / "sdks/rust_sdk")
    package = one(unpack(one(dist / "package", "*.crate"), project / "crate"), "*")
    (project / "Cargo.toml").write_text(rust_manifest(readme, package))
    (project / "src").mkdir()
    (project / "src/main.rs").write_text(example)
    run("cargo", "build", cwd=project)
    return ["target/debug/example"]


def prepare_elixir(project: Path, dist: Path, example: str, readme: str) -> list[str]:
    source = ROOT / "sdks/ex_sdk"
    run("mix", "deps.get", cwd=source)
    run("mix", "hex.build", "--output", dist / "sw4rm_sdk.tar", cwd=source)
    package = unpack(unpack(dist / "sw4rm_sdk.tar", project / "hex") / "contents.tar.gz",
                     project / "sw4rm_sdk")
    (project / "mix.exs").write_text(f'''defmodule Example.MixProject do
  use Mix.Project
  def project, do: [app: :example, version: "0.0.0", deps: [{{:sw4rm_sdk, path: "{package}"}}]]
  def application, do: [extra_applications: [:logger]]
end
''')
    (project / "example.exs").write_text(example)
    run("mix", "deps.get", cwd=project)
    run("mix", "compile", cwd=project)
    return ["mix", "run", "example.exs"]


def prepare_lisp(project: Path, dist: Path, example: str, readme: str) -> list[str]:
    run("git", "archive", "--output", dist / "source.tar", "HEAD", "sdks/cl_sdk", cwd=ROOT)
    system = unpack(dist / "source.tar", project / "source") / "sdks/cl_sdk/"
    quicklisp = Path.home() / "quicklisp/setup.lisp"
    lisp = (["sbcl", "--non-interactive", "--load", str(quicklisp)]
            if shutil.which("sbcl") and quicklisp.is_file()
            else ["ros", "run", "--non-interactive", "--eval", "(sb-ext:disable-debugger)"])
    lisp += ["--eval", f'(push #p"{system}/" asdf:*central-registry*)']
    run(*lisp, "--eval", "(ql:quickload :sw4rm-sdk)", cwd=project)
    (project / "example.lisp").write_text(example)
    return [*lisp, "--load", "example.lisp", "--eval", "(finish-output)", "--eval", "(sb-ext:exit)"]


@dataclass(frozen=True)
class Sdk:
    directory: str
    languages: tuple[str, ...]
    prepare: Callable[[Path, Path, str, str], list[str]]


SDKS = {
    "py": Sdk("py_sdk", ("python",), prepare_python),
    "npm": Sdk("js_sdk", ("ts", "typescript", "js", "javascript"), prepare_javascript),
    "rs": Sdk("rust_sdk", ("rust",), prepare_rust),
    "ex": Sdk("ex_sdk", ("elixir",), prepare_elixir),
    "cl": Sdk("cl_sdk", ("lisp",), prepare_lisp),
}


def wait_for_port(port: int, process: subprocess.Popen, log: Path) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.25)
    raise TestFailure(f"no service on port {port}:\n{log.read_text()}")


@contextmanager
def reference_services(work: Path, names: tuple[str, ...] = ("registry", "router")) -> Iterator[Path]:
    """Run the named services; yield their log file."""
    for port in (PORTS[name] for name in names):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                raise TestFailure(f"port {port} is in use; try --private-network") from None
    log = work / "services.log"
    env = {**os.environ, "REFERENCE_SERVICE_DB_DIR": str(work / "state"),
           "SW4RM_NEGOTIATION_ROOM_DB": str(work / "state" / "negotiation_room.sqlite3"),
           "REFERENCE_METRICS_ENABLED": "0", "REFERENCE_LOG_FORMAT": "plain"}
    processes = []
    try:
        with log.open("w") as output:
            for name in names:
                program = ["-m", "coordination.server"] if name == "coordination" else [f"hive/{name}_service.py"]
                process = subprocess.Popen([sys.executable, *program], cwd=SERVICES,
                                           env=env, stdout=output, stderr=subprocess.STDOUT)
                processes.append(process)
                wait_for_port(PORTS[name], process, log)
        yield log
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()


def send_message(agent: str) -> None:
    import json
    import grpc
    from sw4rm import constants
    from sw4rm.clients.router import RouterClient
    from sw4rm.envelope import build_envelope
    with grpc.insecure_channel(f"127.0.0.1:{PORTS['router']}") as channel:
        RouterClient(channel).send_message(build_envelope(
            producer_id="installed-package-test", message_type=constants.DATA,
            content_type="application/json",
            payload=json.dumps({"to": agent, "text": MESSAGE}).encode()))


def check_example(command: list[str], project: Path, work: Path, timeout: float) -> str:
    """Run the example against fresh services and return what it proved."""
    printed = work / "example.log"
    with reference_services(work, ("registry", "router", "scheduler")) as services, printed.open("w") as output:
        process = subprocess.Popen(command, cwd=project, stdout=output, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                ended = process.poll()
                # The scheduler is an agent too, and not what this looks for.
                log = "\n".join(line for line in services.read_text().splitlines() if "scheduler" not in line)
                streams = re.findall(r"Starting message stream for agent: ['\"]?([^\s'\"]+)", log)
                reached = streams or "Registered agent" in log or re.search(r"Message \S+ delivered", log)
                if ended:
                    raise TestFailure(f"the example ended with status {ended}:\n{printed.read_text()}")
                if ended == 0:
                    if not reached:
                        raise TestFailure(f"the example reached no service:\n{printed.read_text()}")
                    return "ended with status 0"
                if MESSAGE in printed.read_text(errors="replace"):
                    return "received and printed a message"
                if streams:
                    send_message(streams[-1])
                time.sleep(1)
            raise TestFailure(f"the example did nothing within {timeout:.0f} s:\n{printed.read_text()}\n"
                              f"services:\n{services.read_text()[-3000:]}")
        finally:
            if process.poll() is None:
                os.killpg(process.pid, 15)
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, 9)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sdk", choices=SDKS, help="SDK, named as in its release tag")
    parser.add_argument("--timeout", type=float, default=60, help="seconds the example may take")
    parser.add_argument("--private-network", action="store_true",
                        help="run the services and the example in a network namespace of their own (Linux)")
    parser.add_argument("--run-prepared", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.run_prepared:  # Inside the namespace of --private-network.
        project, *command = args.run_prepared
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
        try:
            print(f"{args.sdk}: the example {check_example(command, Path(project), Path(project).parent, args.timeout)}")
        except TestFailure as error:
            print(f"{args.sdk}: {error}", file=sys.stderr)
            return 1
        return 0

    sdk = SDKS[args.sdk]
    with tempfile.TemporaryDirectory(prefix="sw4rm-installed-") as temporary:
        work = Path(temporary)
        project, dist = work / "project", work / "dist"
        project.mkdir()
        dist.mkdir()
        try:
            readme = (ROOT / "sdks" / sdk.directory / "README.md").read_text()
            command = sdk.prepare(project, dist, first_example(readme, sdk.languages), readme)
            if args.private_network:
                return subprocess.run(["unshare", "--map-root-user", "--net", "--pid", "--fork", "--kill-child",
                                       sys.executable, __file__, args.sdk, "--timeout", str(args.timeout),
                                       "--run-prepared", project, *command]).returncode
            print(f"{args.sdk}: the example {check_example(command, project, work, args.timeout)}")
        except TestFailure as error:
            print(f"{args.sdk}: {error}", file=sys.stderr)
            return 1
        except subprocess.CalledProcessError as error:
            print(f"{args.sdk}: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
