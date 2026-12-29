from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Status(StrEnum):
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    WAITING_MANUAL = "WAITING_MANUAL"
    DONE = "DONE"
    ABORTED = "ABORTED"


class Step(StrEnum):
    IMPLEMENT = "IMPLEMENT"
    TEST = "TEST"
    REVIEW = "REVIEW"
    FINAL = "FINAL"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    DONE = "DONE"


class Reason(StrEnum):
    NONE = "none"
    RUNNER_FAILED = "runner_failed"
    QUOTA = "quota"
    NO_CHANGES = "no_changes"
    NEED_DECISION = "need_decision"
    SCOPE = "scope_violation"
    LARGE = "untracked_large_file"
    HEAD = "head_moved"
    INDEX = "index_changed"
    TEST_FAILED = "test_failed"
    TEST_MUTATED = "test_mutated_workspace"
    REVIEW_REJECTED = "review_rejected"
    REVIEW_BLOCKED = "review_blocked"
    PARSE_FAILED = "verdict_parse_failed"
    REVIEW_MUTATED = "review_mutated_workspace"
    DIFF_LARGE = "diff_too_large"
    MAX_REVISIONS = "max_revisions"
    ROLLBACK = "rollback_incomplete"
    ROLLED_BACK = "rolled_back"
    FINAL_FAILED = "final_regression_failed"
    INTERRUPTED = "interrupted_external"
    OVERRIDE = "human_override"


class Blocked(RuntimeError):
    def __init__(self, reason: Reason, detail: str):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


@dataclass(frozen=True)
class Baseline:
    head: str
    branch: str | None
    index_fingerprint: str


@dataclass(frozen=True)
class Project:
    name: str
    workspace: Path
    max_revisions: int
    test_timeout_sec: int
    untracked_max_mb: int
    diff_max_bytes: int
    generated_files: tuple[str, ...]
    default_suite: str
    final_suites: tuple[str, ...]
    test_suites: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    goal: str
    allowed_files: tuple[str, ...]
    acceptance: tuple[str, ...]
    test_suite: str
    test_args: tuple[str, ...]
    regression_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    project: str
    title: str
    global_constraints: tuple[str, ...]
    tasks: tuple[Task, ...]
    design_doc: str | None = None
    result_file: str | None = None
