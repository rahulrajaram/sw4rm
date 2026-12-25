from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest


CHECKER = Path(__file__).resolve().parents[2] / "scripts" / "check_docs_style.py"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("Intro.\n\n1. First item wraps\n   here.\n2. Second.\n", 0, id="wrapped-ordered"),
        pytest.param("Intro.\n\n- First item wraps\n  here.\n- Second.\n", 0, id="wrapped-unordered"),
        pytest.param("Intro.\n1. First.\n", 1, id="ordered-after-paragraph"),
        pytest.param("- Item.\n\nIntro\n  wraps.\n- Next.\n", 1, id="earlier-list-does-not-excuse"),
        pytest.param("- Item.\n## Heading\n- Next.\n", 1, id="heading-ends-list"),
        pytest.param("- Item.\n> quote\n- Next.\n", 1, id="blockquote-ends-list"),
        pytest.param("- Item.\n!!! note\n- Next.\n", 1, id="admonition-ends-list"),
        pytest.param("- Item.\n<div>\n- Next.\n", 1, id="html-ends-list"),
        pytest.param("- Item.\n  > quote\n- Next.\n", 0, id="quote-inside-item"),
        pytest.param("- See\n<https://example.com>\n- Next.\n", 0, id="link-continues-item"),
    ],
)
def test_list_spacing(tmp_path: Path, text: str, expected: int) -> None:
    docs = tmp_path / "documentation"
    docs.mkdir()
    (docs / "page.md").write_text(text, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(CHECKER)], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode == expected, result.stdout
