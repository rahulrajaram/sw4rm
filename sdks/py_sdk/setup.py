import re
from pathlib import Path

from setuptools import find_namespace_packages, setup
from setuptools.command.build_py import build_py


class BuildWithBindings(build_py):
    """Refuse to build a package that would fail at its first call."""

    def run(self):
        """Look for the generated bindings, except for an editable install."""
        bindings = Path(__file__).parent / "sw4rm" / "protos" / "router_pb2_grpc.py"
        if not getattr(self, "editable_mode", False) and not bindings.exists():
            raise SystemExit("The protobuf bindings are missing. Run `make protos` first.")
        super().run()


with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

with open("requirements.txt", "r", encoding="utf-8") as fh:
    requirements = [
        line.strip()
        for line in fh
        if line.strip() and not re.match("#|grpcio-tools", line)  # only for development
    ]

setup(
    name="sw4rm-sdk",
    version="0.7.0",
    author="SW4RM",
    description="Python SDK for the SW4RM Agentic Protocol",
    long_description=long_description,
    long_description_content_type="text/markdown",
    license="Apache-2.0",
    packages=find_namespace_packages(include=["sw4rm*"]),
    package_data={"sw4rm.protos": ["*.pyi"]},
    cmdclass={"build_py": BuildWithBindings},
    entry_points={"console_scripts": ["sw4rm-doctor=sw4rm.cli:main"]},
    python_requires=">=3.9",
    install_requires=requirements,
    extras_require={
        "dev": [
            "grpcio-tools>=1.62,<1.63; python_version < '3.13'",
            "grpcio-tools>=1.66.2,<2; python_version >= '3.13'",
            "pytest>=7.0",
            "pytest-asyncio",
            "black",
            "flake8",
        ],
        "groq": [
            "groq>=0.8",
        ],
        "anthropic": [
            "anthropic>=0.26; python_version < '3.14'", "anthropic>=0.60; python_version >= '3.14'",
        ],
        "llm": [
            "groq>=0.8",
            "anthropic>=0.26; python_version < '3.14'", "anthropic>=0.60; python_version >= '3.14'",
        ],
    },
    classifiers=[
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.9",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
    ],
)
