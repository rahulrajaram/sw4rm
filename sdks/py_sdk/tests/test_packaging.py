"""The package metadata. Building and installing it is part of the release checks."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SDK = Path(__file__).resolve().parents[1]
ROOT = SDK.parents[1]


def _requirements(text: str) -> set[str]:
    found = re.findall(r"""^\s*["']?((?:protobuf|grpcio|googleapis)[^"'\n]*[^\n]*)""", text, re.M)
    return {line.replace("'", '"').rstrip('", ') for line in found if "grpcio-tools" not in line}


def test_both_ways_to_install_need_the_same_packages():
    release = _requirements((ROOT / "pyproject.toml").read_text())
    assert release == _requirements((SDK / "requirements.txt").read_text())
    assert len(release) == 4


@pytest.mark.parametrize("extra", ["groq", "anthropic", "llm"])
def test_the_documented_extras_are_released(extra):
    pattern = rf'^{extra} = (\[.*\])$'
    released = re.search(pattern, (ROOT / "pyproject.toml").read_text(), re.M)
    assert released, extra
    in_sdk = re.search(rf'"{extra}": (\[[^\]]*\])', (SDK / "setup.py").read_text())
    assert eval(released.group(1)) == eval(in_sdk.group(1))


@pytest.mark.parametrize("directory", [ROOT, SDK], ids=["root", "sdk"])
def test_a_package_without_bindings_is_not_built(directory, tmp_path):
    pytest.importorskip("setuptools")
    for name in ("pyproject.toml", "setup.py", "requirements.txt", "README.md", "LICENSE"):
        if (directory / name).exists():
            shutil.copy(directory / name, tmp_path)
    package = tmp_path / SDK.relative_to(directory) / "sw4rm"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package.parent / "sw4rm_policies").mkdir()
    build = subprocess.run(
        [sys.executable, "setup.py", "build_py"], cwd=tmp_path, capture_output=True, text=True
    )
    assert build.returncode != 0
    assert "Run `make protos` first" in build.stderr


def test_an_install_from_the_sdk_directory_contains_the_bindings(tmp_path):
    pytest.importorskip("setuptools")
    shutil.copytree(
        SDK, tmp_path / "sdk", ignore=shutil.ignore_patterns("tests", "build", "*.egg-info", "examples")
    )
    command = [sys.executable, "setup.py", "-q", "build_py", "--build-lib", str(tmp_path / "out")]
    subprocess.run(command, cwd=tmp_path / "sdk", check=True, capture_output=True)
    assert (tmp_path / "out/sw4rm/protos/router_pb2_grpc.py").exists()
    assert (tmp_path / "out/sw4rm/llm/groq.py").exists()
