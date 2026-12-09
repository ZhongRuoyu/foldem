# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Supply a SQLite-backed Workers runtime for server and API tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import ExitStack
from http import HTTPStatus
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

if TYPE_CHECKING:
  from collections.abc import Iterator
  from types import ModuleType

  from workers import Request

  from worker import PokerRoom

TABLE_PATH = "/api/tables/12345678"
TABLE_CODE = TABLE_PATH.rsplit("/", 1)[1]


def request(
  path: str,
  method: str = "GET",
  *,
  data: dict | None = None,
  chunks: list[bytes] | None = None,
  token: str | None = None,
) -> Request:
  """Build a Worker request from JSON data or a stream of byte chunks."""
  headers = {"Content-Type": "application/json"}
  if token is not None:
    headers["Authorization"] = f"Bearer {token}"
  if data is not None:
    chunks = [json.dumps(data).encode()]
  body = None
  if chunks is not None:
    reads = [
      SimpleNamespace(
        done=False,
        value=SimpleNamespace(byteLength=len(chunk), to_bytes=chunk.__bytes__),
      )
      for chunk in chunks
    ]
    reader = SimpleNamespace(
      read=AsyncMock(side_effect=[*reads, SimpleNamespace(done=True)]),
      cancel=AsyncMock(),
      releaseLock=Mock(),
    )
    body = SimpleNamespace(getReader=lambda: reader)
  req = SimpleNamespace(
    url=f"https://example.test{path}",
    method=method,
    headers=headers,
    body=body,
  )
  # The native test environment supplies the fields read by the Worker.
  return cast("Request", req)


class Socket:
  def __init__(self) -> None:
    self.readyState = 1
    """WebSocket state, either open (1) or closed (3)."""
    self.attachment: object = None
    """Value retained on the socket across simulated Worker restarts."""
    self.frames: list[dict] = []
    """Table views received by the client, in delivery order."""
    self.close_code: int | None = None
    """Code supplied on close, if any."""

  # These two method names are part of the Durable Object WebSocket API.
  def serializeAttachment(self, value: object) -> None:  # noqa: N802
    """Retain a subscription across Durable Object instances."""
    self.attachment = value

  def deserializeAttachment(self) -> object:  # noqa: N802
    """Read the saved subscription, if any."""
    return self.attachment

  def send(self, message: str) -> None:
    """Record the JSON view delivered to the client."""
    self.frames.append(json.loads(message))

  def close(self, code: int | None = None, _reason: str | None = None) -> None:
    """Mark the socket closed and record the close code."""
    self.readyState = 3
    self.close_code = code


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
  """Load the actual entrypoints with substitutes for Workers-only imports."""

  class Entrypoint:
    def __init__(
      self, ctx: SimpleNamespace | None, env: SimpleNamespace | None
    ) -> None:
      self.ctx = ctx
      """Runtime context supplied to the test entrypoint."""
      self.env = env
      """Worker bindings supplied by the test."""

  class Response(SimpleNamespace):
    def __init__(self, body: str | None, **kwargs: object) -> None:
      super().__init__(body=body, **kwargs)

    async def json(self) -> object:
      """Decode a response returned by another Durable Object."""
      return json.loads(self.body)

  bindings = {
    "workers": SimpleNamespace(
      DurableObject=Entrypoint,
      WorkerEntrypoint=Entrypoint,
      Response=Response,
    ),
    "pyodide.ffi": SimpleNamespace(JsException=RuntimeError),
    "js": SimpleNamespace(
      WebSocket=SimpleNamespace(OPEN=1),
      WebSocketPair=SimpleNamespace(
        new=lambda: SimpleNamespace(object_values=lambda: (Socket(), Socket()))
      ),
    ),
  }
  for name, binding in bindings.items():
    monkeypatch.setitem(sys.modules, name, binding)
  path = Path(__file__).resolve().parents[1] / "src" / "worker.py"
  spec = spec_from_file_location("worker", path)
  assert spec is not None
  assert spec.loader is not None
  module = module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _context(stack: ExitStack, name: str) -> SimpleNamespace:
  """Keep a Durable Object's storage and sockets across restarts."""
  db = sqlite3.connect(":memory:")
  stack.callback(db.close)
  db.row_factory = sqlite3.Row

  def sql(query: str, *params: str | float) -> SimpleNamespace:
    rows = [SimpleNamespace(**row) for row in db.execute(query, params)]
    return SimpleNamespace(toArray=lambda: rows)

  sockets = []
  storage = SimpleNamespace(
    sql=SimpleNamespace(exec=sql),
    setAlarm=AsyncMock(),
    deleteAlarm=AsyncMock(),
    deleteAll=AsyncMock(side_effect=lambda: db.execute("DROP TABLE room")),
  )
  return SimpleNamespace(
    id=SimpleNamespace(name=name),
    storage=storage,
    getWebSockets=lambda: sockets,
    acceptWebSocket=sockets.append,
  )


@pytest.fixture
def table(worker: ModuleType) -> Iterator[SimpleNamespace]:
  """Run the Worker with independent storage for the directory and each room."""
  with ExitStack() as stack:
    runner = stack.enter_context(asyncio.Runner())
    ctx = _context(stack, TABLE_CODE)
    contexts: dict[str, SimpleNamespace] = {TABLE_CODE: ctx}
    directory = _context(stack, "tables")
    state = SimpleNamespace(
      run=runner.run,
      storage=ctx.storage,
      directory_storage=directory.storage,
      sockets=ctx.getWebSockets(),
    )

    def wake(code: str = TABLE_CODE) -> PokerRoom:
      if code not in contexts:
        contexts[code] = _context(stack, code)
      return worker.PokerRoom(contexts[code], env)

    def get_room(code: str) -> SimpleNamespace:
      async def send(req: Request | str) -> object:
        if isinstance(req, str):
          req = request(req.removeprefix("https://room"))
        # Let a competing creation request run during the cross-object call.
        await asyncio.sleep(0)
        return await wake(code).fetch(req)

      return SimpleNamespace(fetch=send)

    def fetch(
      obj: PokerRoom,
      suffix: str = "",
      method: str = "GET",
      *,
      data: dict | None = None,
      token: str | None = None,
    ) -> SimpleNamespace:
      req = request(TABLE_PATH + suffix, method, data=data, token=token)
      return state.run(obj.fetch(req))

    async def send_directory(url: str) -> object:
      req = request(url.removeprefix("https://directory"))
      return await state.directory.fetch(req)

    env = SimpleNamespace(ROOM=SimpleNamespace(getByName=get_room))
    state.wake = wake
    state.wake_directory = lambda: worker.TableDirectory(directory, env)
    state.directory = state.wake_directory()
    stub = SimpleNamespace(fetch=send_directory)
    env.DIRECTORY = SimpleNamespace(getByName=lambda _name: stub)
    state.router = worker.Default(None, env)
    state.fetch = fetch
    yield state


def create_request() -> Request:
  """Give a standalone test room its own ID and a far-future cutoff."""
  return request(f"/create/{uuid4().hex}/9999999999")


def create(table: SimpleNamespace) -> PokerRoom:
  """Reserve an empty table and return its Durable Object."""
  obj = table.wake()
  response = table.run(obj.fetch(create_request()))
  assert response.status == HTTPStatus.CREATED
  return obj


def sit(table: SimpleNamespace, obj: PokerRoom, nickname: str) -> str:
  """Join the table and return the private seat token."""
  result = table.fetch(obj, "/join", "POST", data={"nickname": nickname})
  assert result.status == HTTPStatus.CREATED
  return json.loads(result.body)["token"]


def upgrade(table: SimpleNamespace, obj: PokerRoom) -> Socket:
  """Open a socket without sending its initial subscription."""
  req = request(f"{TABLE_PATH}/ws")
  req.headers["Upgrade"] = "websocket"
  assert table.run(obj.fetch(req)).status == HTTPStatus.SWITCHING_PROTOCOLS
  return table.sockets[-1]


def subscribe(
  table: SimpleNamespace, obj: PokerRoom, token: str | None = None
) -> Socket:
  """Subscribe a new socket to a seat or the public view."""
  ws = upgrade(table, obj)
  message = json.dumps({} if token is None else {"token": token})
  table.run(obj.webSocketMessage(ws, message))
  return ws
