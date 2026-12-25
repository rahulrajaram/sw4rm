"""Locate the SBCL runtime for Python-driven Common Lisp tests."""

from __future__ import annotations

import os
import shutil


def sbcl_command() -> list[str]:
    """Return the SBCL command prefix: $SBCL_BIN, then sbcl, then Roswell."""
    configured = os.environ.get("SBCL_BIN")
    if configured:
        return [configured]
    sbcl = shutil.which("sbcl")
    if sbcl:
        return [sbcl]
    roswell = shutil.which("ros")
    if roswell:
        return [roswell, "run", "--"]
    raise FileNotFoundError(
        "SBCL not found. Install SBCL or Roswell, or set SBCL_BIN=/path/to/sbcl."
    )
