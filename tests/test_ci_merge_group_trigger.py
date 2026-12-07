"""Pin the merge-queue readiness of the `CI Required` workflow (#115).

A GitHub merge queue runs required checks on `merge_group` events. If the
workflow that produces `CI Required` does not trigger on `merge_group`, every
queued PR waits until the queue timeout. These checks are textual (stdlib
only, no YAML dependency): the workflow must declare the trigger, and must not
read PR-only context or key a `concurrency:` group on it without a guard.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

# Expressions that are empty / undefined on a merge_group event.
PR_ONLY_CONTEXT = (
    "github.head_ref",
    "github.base_ref",
    "github.event.pull_request",
    "github.event.number",
)


def _ci_required_workflows() -> list[Path]:
    found = [
        p
        for p in sorted(WORKFLOWS.glob("*.y*ml"))
        if re.search(r"^\s+name:\s*['\"]?CI Required['\"]?\s*$", p.read_text(), re.M)
    ]
    assert found, "no workflow produces the `CI Required` check"
    return found


def _code_lines(path: Path) -> list[str]:
    """Workflow lines with full-line and trailing comments removed."""
    out = []
    for line in path.read_text().splitlines():
        stripped = re.sub(r"(^|\s)#.*$", "", line)
        if stripped.strip():
            out.append(stripped)
    return out


def test_ci_required_is_produced_by_exactly_one_workflow():
    # No path-filtered twin: a second producer would need the same trigger.
    assert [p.name for p in _ci_required_workflows()] == ["ci.yml"]


def test_ci_required_workflow_triggers_on_merge_group():
    for wf in _ci_required_workflows():
        text = "\n".join(_code_lines(wf))
        match = re.search(
            r"^  merge_group:\s*\n\s+types:\s*\[\s*checks_requested\s*\]",
            text,
            re.M,
        )
        assert match, f"{wf.name} lacks `merge_group: types: [checks_requested]`"


def test_pr_only_context_is_guarded_on_merge_group():
    for wf in _ci_required_workflows():
        text = "\n".join(_code_lines(wf))
        uses_pr_context = any(expr in text for expr in PR_ONLY_CONTEXT)
        if uses_pr_context:
            assert "github.event_name != 'merge_group'" in text, (
                f"{wf.name} reads PR-only context without a merge_group guard"
            )


def test_concurrency_group_is_not_keyed_on_pr_context():
    for wf in _ci_required_workflows():
        lines = _code_lines(wf)
        for i, line in enumerate(lines):
            if re.match(r"^\s*concurrency:", line):
                block = " ".join(lines[i : i + 3])
                assert not any(expr in block for expr in PR_ONLY_CONTEXT), (
                    f"{wf.name} concurrency group is keyed on PR-only context; "
                    "use github.ref so merge-queue batches do not cancel each other"
                )


def test_aggregator_treats_skipped_as_passing():
    for wf in _ci_required_workflows():
        assert re.search(r"success\|skipped\)", wf.read_text()), (
            f"{wf.name} `CI Required` aggregator must treat a guarded skip as green"
        )
