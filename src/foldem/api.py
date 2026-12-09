# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""HTTP routing, request validation, and errors shared by both backends."""

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPMethod, HTTPStatus
from typing import Never, assert_never

_DECISION_FIELDS = ("turn", "command_id")


class Operation(StrEnum):
  """A table operation served by both HTTP backends."""

  TABLE = "table"
  """Read the public table view or the caller's seat view."""
  JOIN = "join"
  """Claim a seat and receive its session token."""
  READY = "ready"
  """Mark the caller's seat ready for the next hand."""
  UNREADY = "unready"
  """Clear the caller's ready status before the next hand."""
  ACTION = "action"
  """Make a betting decision or voluntarily show a completed hand."""
  LEAVE = "leave"
  """Release the caller's seat and revoke its token."""

  @property
  def path_suffix(self) -> str:
    """Return the path after the table code, empty for the table itself."""
    return "" if self is Operation.TABLE else f"/{self}"

  @property
  def method(self) -> HTTPMethod:
    """Return the HTTP method accepted by this operation."""
    return HTTPMethod.GET if self is Operation.TABLE else HTTPMethod.POST

  @property
  def fields(self) -> tuple[str, ...]:
    """Return accepted request fields in the order used to compare retries."""
    match self:
      case Operation.TABLE:
        return ()
      case Operation.JOIN:
        return ("nickname", "join_key")
      case Operation.READY | Operation.UNREADY | Operation.LEAVE:
        return _DECISION_FIELDS
      case Operation.ACTION:
        return (*_DECISION_FIELDS, "action", "amount")
    assert_never(self)


def api_error(message: str, code: str = "invalid_request") -> dict[str, str]:
  """Return a stable error code alongside the message shown to a player."""
  return {"error": message, "code": code}


class ApiError(Exception):
  """An HTTP request rejected before dispatch to a room."""

  def __init__(
    self,
    status: HTTPStatus,
    message: str,
    code: str = "invalid_request",
    **headers: str,
  ) -> None:
    """Keep the response body and any required HTTP headers together."""
    super().__init__(message)
    self.status = status
    self.body = api_error(message, code)
    self.headers = headers


@dataclass(frozen=True)
class Endpoint:
  """A table route, with no code for creation and no operation for a socket."""

  code: str | None
  operation: Operation | None
  allow: str


_ROUTES = {op.path_suffix: (op, op.method) for op in Operation} | {
  "/ws": (None, HTTPMethod.GET),
}


def resolve(path: str, method: str) -> Endpoint:
  """Validate the path and method before looking up any table."""
  if path == "/api/tables":
    code, operation, expected = None, None, HTTPMethod.POST
  else:
    match = re.fullmatch(r"/api/tables/([1-9][0-9]{7})(.*)", path)
    if match is None or match[2] not in _ROUTES:
      raise ApiError(
        HTTPStatus.NOT_FOUND, "Unknown API endpoint.", "unknown_endpoint"
      )
    code = match[1]
    operation, expected = _ROUTES[match[2]]
  methods = (
    (HTTPMethod.GET, HTTPMethod.HEAD, HTTPMethod.OPTIONS)
    if expected == HTTPMethod.GET
    else (HTTPMethod.POST, HTTPMethod.OPTIONS)
  )
  allow = ", ".join(methods)
  if method not in methods:
    raise ApiError(
      HTTPStatus.METHOD_NOT_ALLOWED,
      "Method not allowed.",
      "method_not_allowed",
      Allow=allow,
    )
  return Endpoint(code, operation, allow)


def check_content_type(value: str) -> None:
  """Require JSON before reading a POST body."""
  if value.partition(";")[0].strip().lower() != "application/json":
    raise ApiError(
      HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send an application/json request."
    )


def _reject_constant(_value: str) -> Never:
  """Reject the nonstandard NaN and Infinity values accepted by json.loads."""
  msg = "Invalid JSON number."
  raise ValueError(msg)


def parse_json(raw: bytearray) -> dict:
  """Decode a size-limited request body and require a JSON object."""
  try:
    data = json.loads(raw, parse_constant=_reject_constant)
  except (ValueError, RecursionError) as error:
    raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.") from error
  if not isinstance(data, dict):
    raise ApiError(HTTPStatus.BAD_REQUEST, "Send a JSON object.")
  return data


def check_create(data: dict) -> None:
  """Reject table creation options before reserving a table code."""
  if data:
    raise ApiError(HTTPStatus.BAD_REQUEST, "Send an empty JSON object.")
