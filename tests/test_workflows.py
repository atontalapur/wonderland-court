"""Security checks on the GitHub workflows and actions in this repository."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PAGES = ROOT / ".github" / "workflows" / "pages.yml"
WORKFLOW_FILES = [
    *sorted((ROOT / ".github").rglob("*.yml")),
    ROOT / "action.yml",
]
_USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)", re.MULTILINE)
_PINNED = re.compile(r"[^@\s]+@[0-9a-f]{40}")


def _unpinned(path: Path) -> list[str]:
    used = _USES.findall(path.read_text(encoding="utf-8"))
    return [use for use in used if not use.startswith("./") and not _PINNED.fullmatch(use)]


def test_pages_build_job_cannot_deploy() -> None:
    """The build job runs `npm ci` and `uv sync`, so it gets a read-only token."""
    workflow: dict[str, Any] = yaml.safe_load(PAGES.read_text(encoding="utf-8"))

    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["build"]
    assert workflow["jobs"]["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}


def test_pages_build_pins_checkout_and_setup_uv() -> None:
    unpinned = _unpinned(PAGES)

    assert not [use for use in unpinned if use.startswith(("actions/checkout@", "astral-sh/"))]


@pytest.mark.xfail(
    strict=True,
    reason="SECURITY_REVIEW.md F4: setup-node, upload-pages-artifact and deploy-pages are still "
    "on version tags. Their commit SHAs have to be looked up on GitHub.",
)
def test_every_action_is_pinned_to_a_commit() -> None:
    assert {path.name: _unpinned(path) for path in WORKFLOW_FILES if _unpinned(path)} == {}
