"""The metadata is in pyproject.toml. This only guards the build."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

BINDINGS = Path(__file__).parent / "sdks/py_sdk/sw4rm/protos/router_pb2_grpc.py"


class BuildWithBindings(build_py):
    """Refuse to build a package that would fail at its first call."""

    def run(self):
        """Look for the generated bindings, except for an editable install."""
        if not getattr(self, "editable_mode", False) and not BINDINGS.exists():
            raise SystemExit("The protobuf bindings are missing. Run `make protos` first.")
        super().run()


setup(cmdclass={"build_py": BuildWithBindings})
