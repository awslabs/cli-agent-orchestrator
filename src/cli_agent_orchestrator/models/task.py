"""Validated public inputs for durable tasks."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TaskState = Literal["draft", "waiting", "ready", "assigned", "held", "done", "cancelled"]
WorkerStatus = Literal["working", "blocked", "needs_input", "reported_done"]


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    expected_output: str = Field(min_length=1, max_length=2000)
    working_directory: str
    depends_on: list[str] = Field(default_factory=list)
    correlation: dict[str, str] = Field(default_factory=dict)


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check: dict
    version: int | None = None


class WorkerReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_status: WorkerStatus
    evidence: list[str] = Field(default_factory=list, max_length=16)
    version: int | None = None


class TaskDependencies(BaseModel):
    model_config = ConfigDict(extra="forbid")

    depends_on: list[str]
    version: int | None = None
