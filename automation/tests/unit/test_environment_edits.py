"""The workbench pyproject.toml edits fail closed instead of silently drifting."""

import tomllib

import pytest

from kickstarter_workflow.environment import intended_pyproject, replace_once, verified_pyproject
from kickstarter_workflow.records import WorkflowError

GENERATED = """[project]
name = "sample"
requires-python = ">=3.11"

[dependency-groups]
dev = [
    "pytest>=8,<10",
]

[tool.basedpyright]
extraPaths = ["product"]
"""


@pytest.mark.parametrize("content", ["no anchor here\n", "dev = [\ndev = [\n"])
def test_an_anchor_must_occur_exactly_once(content: str) -> None:
    with pytest.raises(WorkflowError, match="layout is unsupported"):
        _ = replace_once(content, "dev = [\n", 'dev = [\n    "x",\n')


def test_intended_edits_are_accepted() -> None:
    expected = intended_pyproject(
        tomllib.loads(GENERATED), ">=3.12", ["humanize==4.13.0"], "product-name"
    )
    edited = (
        GENERATED.replace(">=3.11", ">=3.12")
        .replace("dev = [\n", 'dev = [\n    "product-name",\n    "humanize==4.13.0",\n')
        .replace('["product"]', '["product", "product/src"]')
        + '\n[tool.uv.sources]\n"product-name" = { path = "product", editable = true }\n'
    )
    assert verified_pyproject(edited, expected) == edited


def _base_edit(content: str) -> str:
    return content.replace(">=3.11", ">=3.12").replace('["product"]', '["product", "product/src"]')


@pytest.mark.parametrize(
    "edited",
    [
        # A dependency was dropped.
        _base_edit(GENERATED),
        # Something outside the intended keys changed.
        _base_edit(GENERATED)
        .replace("dev = [\n", 'dev = [\n    "humanize==4.13.0",\n')
        .replace('name = "sample"', 'name = "other"'),
        # The result is no longer valid TOML (for example a duplicated table).
        _base_edit(GENERATED).replace("dev = [\n", 'dev = [\n    "humanize==4.13.0",\n')
        + "\n[tool.basedpyright]\n",
    ],
)
def test_any_other_result_is_refused(edited: str) -> None:
    expected = intended_pyproject(tomllib.loads(GENERATED), ">=3.12", ["humanize==4.13.0"], None)
    with pytest.raises(WorkflowError, match=r"adapted workbench pyproject\.toml"):
        _ = verified_pyproject(edited, expected)
