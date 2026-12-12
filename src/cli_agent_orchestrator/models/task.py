"""Validated public inputs for durable tasks."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TaskState = Literal["draft", "waiting", "ready", "assigned", "held", "done", "cancelled"]
WorkerStatus = Literal["working", "blocked", "needs_input", "reported_done"]


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    expected_output: str = Field(min_length=1, max_length=2000)
    working_directory: str
    depends_on: list[str] = Field(default_factory=list)
    correlation: dict[str, str] = Field(default_factory=dict)

    @field_validator("correlation")
    @classmethod
    def correlation_is_ids(cls, correlation: dict[str, str]) -> dict[str, str]:
        if any(
            key not in {"run_id", "step_id", "session"}
            or not re.fullmatch(r"[\w.:-]{1,128}", value)
            for key, value in correlation.items()
        ):
            raise ValueError("correlation accepts only short run, step and session ids")
        return correlation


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
