# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Compare the public HTTP contract of the ASGI and Worker routers."""

from __future__ import annotations

import json
from functools import partial
from http import HTTPMethod, HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from starlette.testclient import TestClient

from foldem import create_app, server
from foldem.room import (
  MAX_BODY_BYTES,
  MAX_TABLES,
  TABLE_LIMIT,
  TABLE_NOT_FOUND,
  TABLE_TIMEOUT,
  UNUSED_TABLE_TIMEOUT,
)

from . import worker_runtime
from .worker_runtime import TABLE_PATH

if TYPE_CHECKING:
  from collections.abc import Iterator
  from types import ModuleType

  from .conftest import Clock


@pytest.fixture
def client(
  clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
  """Use the same code and expiry time as the Worker harness."""
  monkeypatch.setattr(server, "time", clock)
  code = TABLE_PATH.rsplit("/", 1)[1]
  monkeypatch.setattr(server, "new_table_code", lambda: code)
  with TestClient(create_app(), follow_redirects=False) as client:
    yield client


def _create(client: TestClient, table: SimpleNamespace) -> None:
  worker_runtime.create(table)
  assert client.post("/api/tables", json={}).status_code == HTTPStatus.CREATED


def _request(
  client: TestClient,
  table: SimpleNamespace,
  method: str,
  path: str,
  body: bytes | None = None,
  **headers: str,
) -> tuple[int, str | None, dict | None]:
  """Compare status, Allow, and JSON, preserving empty responses."""
  req = worker_runtime.request(
    path, method, chunks=[body] if body is not None else None
  )
  req.headers.update(headers)
  native = client.request(method, path, content=body, headers=req.headers)
  worker = table.run(table.router.fetch(req))
  assert native.status_code == worker.status
  assert native.headers.get("Allow") == worker.headers.get("Allow")
  assert bool(native.content) == bool(worker.body)
  data = None
  if native.content:
    assert native.headers["Content-Type"].startswith("application/json")
    assert worker.headers["Content-Type"].startswith("application/json")
    data = native.json()
    assert data == json.loads(worker.body)
  return native.status_code, native.headers.get("Allow"), data


def test_table_limit_and_expiry(
  client: TestClient,
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Keep existing tables accessible and reuse only expired capacity."""
  monkeypatch.setattr(worker, "time", clock)
  codes = [str(10_000_000 + i) for i in range(MAX_TABLES + 1)]
  for backend in (server, worker):
    monkeypatch.setattr(backend, "new_table_code", iter(codes).__next__)
  send = partial(_request, client, table)
  create = partial(send, "POST", "/api/tables", b"{}")
  assert create() == (201, None, {"code": codes[0]})
  clock.now += 1
  for code in codes[1:MAX_TABLES]:
    assert create() == (201, None, {"code": code})

  table.directory = table.wake_directory()
  full = (503, None, {"code": "table_limit", "error": TABLE_LIMIT})
  assert create() == full
  assert send("GET", f"/api/tables/{codes[0]}")[0] == HTTPStatus.OK
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  table.run(table.wake(codes[0]).alarm())
  assert create() == (201, None, {"code": codes[-1]})
  assert create() == full
  assert send("GET", f"/api/tables/{codes[0]}")[0] == HTTPStatus.NOT_FOUND
  assert send("GET", f"/api/tables/{codes[1]}")[0] == HTTPStatus.OK


def test_a_reserved_code_can_be_drawn_again_after_expiry(
  client: TestClient,
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr(worker, "time", clock)
  code = TABLE_PATH.rsplit("/", 1)[1]
  monkeypatch.setattr(worker, "new_table_code", lambda: code)
  create = partial(_request, client, table, "POST", "/api/tables", b"{}")
  assert create() == (201, None, {"code": code})
  status, _, error = create()
  assert status == HTTPStatus.SERVICE_UNAVAILABLE
  assert error is not None
  assert error["code"] == "no_table_code"
  clock.now += UNUSED_TABLE_TIMEOUT
  table.run(table.wake(code).alarm())
  assert create() == (201, None, {"code": code})


def test_unknown_paths_never_redirect_or_report_a_missing_table(
  client: TestClient, table: SimpleNamespace
) -> None:
  _create(client, table)
  error = {"code": "unknown_endpoint", "error": "Unknown API endpoint."}
  for path in (
    "/api",
    "/api/",
    "/api/tables/",
    "/api/tables/01234567",
    "/api/tables/1234/join",
    "/api/tables/abcdefgh",
    f"{TABLE_PATH}/",
    f"{TABLE_PATH}/join/",
    f"{TABLE_PATH}/table",
    f"{TABLE_PATH}/extra/join",
  ):
    assert _request(client, table, "POST", path, b"{}") == (404, None, error)
  assert _request(client, table, "HEAD", f"{TABLE_PATH}/") == (404, None, None)


@pytest.mark.parametrize("state", ["missing", "live", "expired"])
def test_methods_are_checked_before_room_lookup(
  client: TestClient, table: SimpleNamespace, clock: Clock, state: str
) -> None:
  if state != "missing":
    _create(client, table)
  if state == "expired":
    clock.now += TABLE_TIMEOUT
  send = partial(_request, client, table)
  error = {"code": "method_not_allowed", "error": "Method not allowed."}
  for path, allowed in (
    ("/api/tables", "POST, OPTIONS"),
    (TABLE_PATH, "GET, HEAD, OPTIONS"),
    (f"{TABLE_PATH}/ws", "GET, HEAD, OPTIONS"),
    (f"{TABLE_PATH}/join", "POST, OPTIONS"),
  ):
    assert send("OPTIONS", path) == (200, allowed, None)
    assert send("PUT", path) == (405, allowed, error)
  assert send("HEAD", f"{TABLE_PATH}/join") == (405, "POST, OPTIONS", None)
  if state == "live":
    assert send("HEAD", TABLE_PATH) == (200, None, None)
    assert send("HEAD", f"{TABLE_PATH}/ws") == (426, None, None)
    assert send("GET", f"{TABLE_PATH}/ws") == (
      426,
      None,
      {"code": "upgrade_required", "error": "WebSocket upgrade required."},
    )
  else:
    missing = {"code": "table_not_found", "error": TABLE_NOT_FOUND}
    # The first request after expiry must prefer 404 over the JSON error.
    assert send("POST", f"{TABLE_PATH}/join", b"{") == (404, None, missing)
    assert send("HEAD", TABLE_PATH) == (404, None, None)
    assert send("GET", TABLE_PATH) == (404, None, missing)


def test_worker_rejects_methods_outside_the_python_enum(
  table: SimpleNamespace,
) -> None:
  class ExtensionRequest:
    url = f"https://example.test{TABLE_PATH}"
    js_object = SimpleNamespace(method="PROPFIND")

    @property
    def method(self) -> HTTPMethod:
      """Mirror the Workers SDK lookup for an extension method."""
      return HTTPMethod[self.js_object.method]

  response = table.run(table.router.fetch(ExtensionRequest()))
  assert response.status == HTTPStatus.METHOD_NOT_ALLOWED
  assert response.headers["Allow"] == "GET, HEAD, OPTIONS"
  assert json.loads(response.body)["code"] == "method_not_allowed"


def test_invalid_post_bodies_use_the_same_errors(
  client: TestClient, table: SimpleNamespace
) -> None:
  _create(client, table)
  send = partial(_request, client, table, "POST")
  assert send("/api/tables", b'{"nickname":"Ada"}') == (
    400,
    None,
    {"code": "invalid_request", "error": "Send an empty JSON object."},
  )
  for path in ("/api/tables", f"{TABLE_PATH}/join"):
    assert send(path, b"{}", **{"Content-Type": "text/plain"}) == (
      415,
      None,
      {"code": "invalid_request", "error": "Send an application/json request."},
    )
    for body, status, message in (
      (b"{", 400, "Invalid JSON."),
      (b"[]", 400, "Send a JSON object."),
      (b" " * (MAX_BODY_BYTES + 1), 413, "Request body too large."),
    ):
      assert send(path, body) == (
        status,
        None,
        {"code": "invalid_request", "error": message},
      )


def test_only_invalid_credentials_report_an_expired_seat(
  client: TestClient, table: SimpleNamespace
) -> None:
  _create(client, table)
  # The ASGI server decodes paths before dispatch. Workers receive raw URLs.
  send = partial(
    _request, client, table, "POST", f"{TABLE_PATH}/%72eady", b"{}"
  )
  assert send() == (
    401,
    None,
    {"code": "seat_required", "error": "Join the table first."},
  )
  assert send(Authorization="Bearer invalid") == (
    401,
    None,
    {
      "code": "seat_expired",
      "error": "Your seat has expired. Please join again.",
    },
  )
