"""One bounded copy of displayed evidence. No saved report or provider arguments."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from schemii.common.api.errors import ApiProblem


class ExplanationRoute(APIRoute):
    """Limit even chunked uploads before JSON parsing. Keep invalid data out of errors."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def bounded(request: Request):
            remaining = 96 * 1024

            async def receive():
                nonlocal remaining
                frame = await request.receive()
                remaining -= len(frame.get("body", b""))
                if remaining < 0:
                    raise HTTPException(
                        413, "The displayed result is too large to explain."
                    )
                return frame

            try:
                return await handle(Request(request.scope, receive))
            except RequestValidationError:
                # Even unknown object keys (validation locations) may contain data.
                raise ApiProblem(
                    422, "invalid_snapshot", "Check the displayed result and question."
                ) from None

        return bounded


class _Contract(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


Scalar = str | bool | int | float | None
Row = Annotated[list[Scalar], Field(max_length=128)]


class DisplayedSnapshot(_Contract):
    dashboard_id: str = Field(pattern=r"^dashboard_[0-9a-f]{32}$")
    dashboard_revision: int = Field(ge=1)
    tile_id: str = Field(min_length=1, max_length=100)
    model_id: str = Field(pattern=r"^model_[0-9a-f]{32}$")
    model_revision: int = Field(ge=1)
    snapshot_at: str = Field(max_length=48)
    limit_reached: bool
    reason: (
        Literal[
            "row_limit",
            "byte_limit",
            "dashboard_row_limit",
            "dashboard_byte_limit",
            "database_limit",
            "browser_budget",
        ]
        | None
    ) = None
    partial: bool
    truncated: bool
    cached_rows: int = Field(ge=0, le=10_000)
    columns: list[str] = Field(min_length=1, max_length=128)
    rows: list[Row] = Field(max_length=100)

    @model_validator(mode="after")
    def validate_sample(self):
        stamp = datetime.fromisoformat(self.snapshot_at.replace("Z", "+00:00"))
        if stamp.tzinfo is None or any(
            len(row) != len(self.columns) for row in self.rows
        ):
            raise ValueError("Missing time zone or mismatched columns.")
        if (
            self.cached_rows < len(self.rows)
            or self.truncated != (len(self.rows) < self.cached_rows)
            or (self.reason and not self.limit_reached)
            or ((self.limit_reached or self.truncated) and not self.partial)
        ):
            raise ValueError("Inconsistent sample counts or limits.")
        return self


class ExplanationStop(_Contract):
    request_id: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    )
    expected_revision: int = Field(ge=1)


class ExplanationRequest(ExplanationStop):
    text: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    snapshot: DisplayedSnapshot
    acknowledge_provider_data_policy: bool = False
    approval: str | None = Field(default=None, pattern=r"^[0-9]{1,12}\.[a-f0-9]{64}$")
