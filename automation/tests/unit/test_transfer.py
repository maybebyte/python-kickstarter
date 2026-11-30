"""Reviewed-return reconciliation and durable interruption regressions."""

import os
import signal
import traceback
from pathlib import Path
from typing import NoReturn

import pytest

from kickstarter_workflow import transfer
from kickstarter_workflow import workflow as workflow_module
from kickstarter_workflow.records import Record, WorkflowError, text
from kickstarter_workflow.workflow import Workflow


def review(receipt: str, *files: str) -> Record:
    return {
        "project": "sample",
        "task": "one",
        "review": {
            "receipt": receipt,
            "reviewer": "independent-test-review",
            "reason": "Named product delta reviewed.",
            "allowlist": list(files),
        },
    }


def return_child(workflow: Workflow, request: Record) -> NoReturn:
    exit_code = 75
    try:
        _ = signal.signal(signal.SIGINT, signal.default_int_handler)
        _ = workflow.dispatch("return", request)
        exit_code = 74
    except KeyboardInterrupt:
        exit_code = 73
    except BaseException:
        traceback.print_exc()
        raise
    finally:
        os._exit(exit_code)


@pytest.mark.parametrize("drift", ["content", "mode"])
def test_return_refuses_unreviewed_payload_and_conflicting_newer_source(
    tmp_path: Path, plan: Record, drift: str
) -> None:
    workflow = Workflow(tmp_path / "state")
    prepared = workflow.dispatch("prepare", plan)
    workspace = Path(text(prepared, "workspace"))
    source = Path(text(plan, "source"))
    app = workspace / "product/app.py"
    _ = app.write_text(app.read_text().replace("value * 2", "value + value"))
    if drift == "mode":
        app.chmod(0o600)
    verified = workflow.dispatch("verify", plan)
    assert verified["status"] == "verified", verified
    receipt = text(verified, "receipt")
    for request in (
        review("old-receipt", "app.py"),
        review(receipt, "uv.lock"),
        review(receipt, "app.py", "app.py"),
        review(receipt, "test_app.py"),
    ):
        assert workflow.dispatch("return", request)["status"] == "blocked"
        assert "value * 2" in (source / "app.py").read_text()
    if drift == "content":
        _ = (source / "app.py").write_text(
            (source / "app.py").read_text().replace("value * 2", "value * 3")
        )
    else:
        (source / "app.py").chmod(0o640)
    result = workflow.dispatch("return", review(receipt, "app.py"))
    assert result["status"] == "blocked", result
    assert "conflict" in text(result, "reason")
    if drift == "content":
        assert "value * 3" in (source / "app.py").read_text()
    else:
        assert (source / "app.py").stat().st_mode & 0o777 == 0o640


def test_interrupted_return_reports_actual_effects_and_retry_does_not_rewrite_them(
    tmp_path: Path, plan: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = Workflow(tmp_path / "state")
    prepared = workflow.dispatch("prepare", plan)
    workspace = Path(text(prepared, "workspace"))
    source = Path(text(plan, "source"))
    app, tests = workspace / "product/app.py", workspace / "product/test_app.py"
    _ = app.write_text(app.read_text().replace("value * 2", "value + value"))
    _ = tests.write_text(tests.read_text().replace("test_twice", "test_double"))
    verified = workflow.dispatch("verify", plan)
    assert verified["status"] == "verified", verified
    request = review(text(verified, "receipt"), "app.py", "test_app.py")
    original = Path.replace

    def interrupt(path: Path, target: Path) -> Path:
        result = original(path, target)
        if target == source / "app.py":
            os.kill(os.getpid(), signal.SIGINT)
        return result

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", interrupt)
        pid = os.fork()
        if pid == 0:
            return_child(workflow, request)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    observed = workflow.dispatch("status", plan)
    assert observed["status"] == "returning", observed
    assert observed["applied"] == ["app.py"]
    before_retry = (source / "app.py").stat().st_mtime_ns
    untouched = source / "test_app.py"
    before_test = untouched.read_bytes()
    _ = untouched.write_bytes(before_test + b"\n# A concurrent owner changed this file.\n")
    refused = workflow.dispatch("return", request)
    assert refused["status"] == "blocked", refused
    assert "interrupted return" in text(refused, "reason")
    assert (source / "app.py").stat().st_mtime_ns == before_retry
    _ = untouched.write_bytes(before_test)
    returned = workflow.dispatch("return", request)
    assert returned["status"] == "returned", returned
    assert returned["applied"] == ["app.py", "test_app.py"]
    assert (source / "app.py").stat().st_mtime_ns == before_retry
    assert "test_double" in (source / "test_app.py").read_text()
    assert workflow.dispatch("cleanup", plan)["status"] == "cleaned"
    assert not workspace.exists()
    assert (tmp_path / "state/sample/one/return.json").is_file()


def test_compatible_three_way_merge_preserves_both_edits_and_exact_whitespace(
    tmp_path: Path, plan: Record
) -> None:
    source = Path(text(plan, "source"))
    original = "\nHeading\n\nA\nB\nC\nD\nFooter\n\n"
    _ = (source / "README.md").write_text(original)
    workflow = Workflow(tmp_path / "state")
    prepared = workflow.dispatch("prepare", plan)
    assert prepared["status"] == "prepared", prepared
    workspace = Path(text(prepared, "workspace"))
    _ = (workspace / "product/README.md").write_text(original.replace("Heading", "Task heading"))
    verified = workflow.dispatch("verify", plan)
    assert verified["status"] == "verified", verified
    _ = (source / "README.md").write_text(original.replace("Footer", "Other footer"))
    result = workflow.dispatch("return", review(text(verified, "receipt"), "README.md"))
    assert result["status"] == "review_required", result
    assert result["receipt"] != verified["receipt"]
    assert (source / "README.md").read_text() == original.replace("Footer", "Other footer")
    diff = Path(text(result, "reconciliation_diff")).read_text()
    assert "Other footer" in diff
    assert (
        workflow.dispatch("return", review(text(verified, "receipt"), "README.md"))["status"]
        == "blocked"
    )
    assert workflow.dispatch("resume", plan)["status"] == "review_required"
    result = workflow.dispatch("return", review(text(result, "receipt"), "README.md"))
    assert result["status"] == "returned", result
    assert (source / "README.md").read_text() == "\nTask heading\n\nA\nB\nC\nD\nOther footer\n\n"
    assert result["reconciled"] is True


def _fail_verification(*_: object) -> NoReturn:
    raise WorkflowError("simulated newer gate failure")


def test_failed_verification_supersedes_a_return_interrupted_before_any_write(
    tmp_path: Path, plan: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = Workflow(tmp_path / "state")
    prepared = workflow.dispatch("prepare", plan)
    workspace = Path(text(prepared, "workspace"))
    source = Path(text(plan, "source"))
    app = workspace / "product/app.py"
    _ = app.write_text(app.read_text().replace("value * 2", "value + value"))
    verified = workflow.dispatch("verify", plan)
    assert verified["status"] == "verified", verified
    request = review(text(verified, "receipt"), "app.py")
    original = Path.replace

    def interrupt(path: Path, target: Path) -> Path:
        if target == source / "app.py":
            os.kill(os.getpid(), signal.SIGINT)
        return original(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", interrupt)
        pid = os.fork()
        if pid == 0:
            return_child(workflow, request)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    observed = workflow.dispatch("status", plan)
    assert observed["status"] == "returning", observed
    assert observed["applied"] == []
    with monkeypatch.context() as fault:
        fault.setattr(workflow_module, "verify", _fail_verification)
        assert workflow.dispatch("verify", plan)["status"] == "blocked"
    refused = workflow.dispatch("return", request)
    assert refused["status"] == "blocked", refused
    assert "successful current verification" in text(refused, "reason")
    assert "value * 2" in (source / "app.py").read_text()
    reverified = workflow.dispatch("verify", plan)
    assert reverified["status"] == "verified", reverified
    returned = workflow.dispatch("return", review(text(reverified, "receipt"), "app.py"))
    assert returned["status"] == "returned", returned
    assert "value + value" in (source / "app.py").read_text()


def test_reconciled_candidate_that_fails_verification_stays_recoverable(
    tmp_path: Path, plan: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(text(plan, "source"))
    original = "Heading\nA\nB\nC\nFooter\n"
    _ = (source / "README.md").write_text(original)
    workflow = Workflow(tmp_path / "state")
    prepared = workflow.dispatch("prepare", plan)
    workspace = Path(text(prepared, "workspace"))
    _ = (workspace / "product/README.md").write_text(original.replace("Heading", "Task heading"))
    verified = workflow.dispatch("verify", plan)
    assert verified["status"] == "verified", verified
    _ = (source / "README.md").write_text(original.replace("Footer", "Other footer"))
    with monkeypatch.context() as fault:
        fault.setattr(transfer, "verify", _fail_verification)
        failed = workflow.dispatch("return", review(text(verified, "receipt"), "README.md"))
    assert failed["status"] == "blocked", failed
    assert (source / "README.md").read_text() == original.replace("Footer", "Other footer")
    observed = workflow.dispatch("status", plan)
    assert observed["status"] == "blocked", observed
    assert "reconciled candidate failed verification" in text(observed, "reason")
    assert "Other footer" in Path(text(observed, "reconciliation_diff")).read_text()
    reverified = workflow.dispatch("verify", plan)
    assert reverified["status"] == "verified", reverified
    returned = workflow.dispatch("return", review(text(reverified, "receipt"), "README.md"))
    assert returned["status"] == "returned", returned
    assert (source / "README.md").read_text() == "Task heading\nA\nB\nC\nOther footer\n"
