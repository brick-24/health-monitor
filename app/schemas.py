"""Pydantic v2 request and response schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _strip_and_validate_length(value: str, min_len: int, max_len: int, field_name: str) -> str:
    cleaned = value.strip()
    if len(cleaned) < min_len:
        raise ValueError(f"{field_name} must not be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return cleaned


class CheckResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    check_id: int
    is_up: bool
    status_code: int | None
    latency_ms: int | None
    error: str | None
    checked_at: datetime


class CheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    url: str
    method: str
    interval_seconds: int
    timeout_seconds: int
    expected_status: int
    is_active: bool
    last_status: str
    last_code: int | None
    last_latency_ms: int | None
    last_error: str | None
    last_checked_at: datetime | None
    next_run_at: datetime
    created_at: datetime
    uptime_pct: float | None = None
    recent_results: list[CheckResultOut] = Field(default_factory=list)


class CheckCreate(BaseModel):
    name: str
    url: str
    method: Literal["GET", "HEAD"] = "GET"
    interval_seconds: int = Field(default=60, ge=15, le=86400)
    timeout_seconds: int = Field(default=10, ge=1, le=30)
    expected_status: int = Field(default=200, ge=100, le=599)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_and_validate_length(value, 1, 120, "name")

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _strip_and_validate_length(value, 1, 2048, "url")

    @field_validator("method", mode="before")
    @classmethod
    def normalize_method(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value


class CheckUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    method: Literal["GET", "HEAD"] | None = None
    interval_seconds: int | None = Field(default=None, ge=15, le=86400)
    timeout_seconds: int | None = Field(default=None, ge=1, le=30)
    expected_status: int | None = Field(default=None, ge=100, le=599)
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_and_validate_length(value, 1, 120, "name")

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_and_validate_length(value, 1, 2048, "url")

    @field_validator("method", mode="before")
    @classmethod
    def normalize_method(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value


class DueCheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    method: str
    timeout_seconds: int
    expected_status: int
    interval_seconds: int


class WorkerResultIn(BaseModel):
    check_id: int
    is_up: bool
    status_code: int | None = None
    latency_ms: int | None = None
    error: str | None = None
    checked_at: datetime


class WorkerResultsPayload(BaseModel):
    results: list[WorkerResultIn]


class WorkerResultsResponse(BaseModel):
    processed: int
