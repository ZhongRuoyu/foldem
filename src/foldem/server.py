# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Serve in-memory poker tables and their browser client with Starlette."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, suppress
from functools import partial
from http import HTTPMethod, HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from .api import (
  ApiError,
  Operation,
  api_error,
  check_content_type,
  check_create,
  parse_json,
  resolve,
)
from .room import (
  CODE_ATTEMPTS,
  MAX_BODY_BYTES,
  MAX_TABLES,
  NO_TABLE_CODE,
  RESPONSE_HEADERS,
  SUBSCRIPTION_TIMEOUT,
  TABLE_LIMIT,
  TABLE_NOT_FOUND,
  CloseCode,
  Room,
  new_table_code,
  parse_subscription,
)

if TYPE_CHECKING:
  from collections.abc import AsyncGenerator, Callable

  from starlette.types import ASGIApp, Message, Receive, Scope, Send

_WRITE_TIMEOUT = 10


async def _json_object(request: Request) -> dict:
  """Bound streamed input before decoding a JSON object."""
  check_content_type(request.headers.get("content-type", ""))
  raw = bytearray()
  try:
    async for chunk in request.stream():
      if len(raw) + len(chunk) > MAX_BODY_BYTES:
        raise ApiError(
          HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body too large."
        )
      raw.extend(chunk)
  except ClientDisconnect as error:
    raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.") from error
  return parse_json(raw)


class _LiveRoom(Room):
  """Serialize room changes on one event loop, without awaiting network I/O."""

  def __init__(self, remove: Callable[[], object]) -> None:
    super().__init__()
    self._remove = remove
    self._timer: asyncio.TimerHandle | None = None
    self._deadline: float | None = None
    self._published = self.revision
    self._viewers: dict[asyncio.Event, str | None] = {}
    """One wake-up per socket, so slow readers only retain the latest view."""
    self._retired = False
    self._refresh()

  def _connected(self) -> set[str]:
    return {p for p in self._viewers.values() if p is not None}

  def retire(self) -> None:
    """Release the code, cancel its deadline and wake any remaining viewers."""
    self._retired = True
    self._remove()
    if self._timer is not None:
      self._timer.cancel()
    for changed in self._viewers:
      changed.set()

  def _refresh(self) -> None:
    """Publish changes and arm one timer, even for a room with no viewers."""
    if self._retired:
      return
    if self.is_expired():
      self.retire()
      return
    if self.revision != self._published:
      self._published = self.revision
      for changed in self._viewers:
        changed.set()
    deadline = self.next_deadline(self._connected())
    if deadline is not None and deadline == self._deadline:
      return
    self._deadline = deadline
    if self._timer is not None:
      self._timer.cancel()
      self._timer = None
    if deadline is not None:
      loop = asyncio.get_running_loop()
      self._timer = loop.call_later(deadline - time.time(), self._tick)

  def _tick(self) -> None:
    """Advance due streets and expire disconnected seats or an empty room."""
    self._deadline = None
    self.process_timers(self._connected())
    self._refresh()

  def check_deadline(self) -> None:
    """Catch up if a request arrives before an overdue timer runs."""
    if self._deadline is not None and self._deadline <= time.time():
      self._tick()

  def apply(
    self,
    operation: Operation,
    authorization: str | None,
    data: dict | None = None,
  ) -> tuple[dict, HTTPStatus]:
    """Apply one request to the room that was live when it began."""
    # A streamed body or subscription can outlive the original table code.
    if self._retired:
      return api_error(TABLE_NOT_FOUND, "table_not_found"), HTTPStatus.NOT_FOUND
    result = self.dispatch(
      operation, authorization, data, connected=self._connected()
    )
    self._refresh()
    return result

  async def stream(self, ws: WebSocket) -> None:
    """Authenticate once, then stream only the subscribed seat's view."""
    try:
      async with asyncio.timeout(SUBSCRIPTION_TIMEOUT):
        message = await ws.receive()
      if message["type"] == "websocket.disconnect":
        return
      authorization = parse_subscription(message.get("text"))
    except (TimeoutError, ValueError):
      await ws.close(CloseCode.POLICY_VIOLATION, "Invalid subscription.")
      return

    view, status = self.apply(Operation.TABLE, authorization)
    if status == HTTPStatus.NOT_FOUND:
      await ws.close(CloseCode.TABLE_NOT_FOUND, TABLE_NOT_FOUND)
      return
    if status != HTTPStatus.OK:
      await ws.close(CloseCode.SEAT_EXPIRED, "Your seat has expired.")
      return

    if close := await self._watch(ws, view):
      # Release the subscription before attempting a final, bounded write.
      with suppress(TimeoutError):
        async with asyncio.timeout(_WRITE_TIMEOUT):
          await ws.close(*close)

  async def _watch(
    self, ws: WebSocket, view: dict
  ) -> tuple[CloseCode, str] | None:
    """Keep the viewer present until either side closes the stream."""
    player = view["me"]
    changed = asyncio.Event()
    self._viewers[changed] = player
    if player is None and not self.watching:
      self.set_watching(watching=True)
    self._refresh()
    try:
      # A peer disconnect must interrupt even a blocked network write.
      async with asyncio.TaskGroup() as tasks:
        writer = tasks.create_task(
          self._send_updates(ws, player, changed, view)
        )
        peer = tasks.create_task(ws.receive())
        _, pending = await asyncio.wait(
          (writer, peer), return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
          task.cancel()
    finally:
      del self._viewers[changed]
      if player not in self._viewers.values():
        if player is None:
          self.set_watching(watching=False)
        else:
          self.disconnected(player)
      self._refresh()

    if peer.cancelled():
      return writer.result()
    if peer.result()["type"] == "websocket.receive":
      return CloseCode.POLICY_VIOLATION, "Already subscribed."
    return None

  async def _send_updates(
    self, ws: WebSocket, player: str | None, changed: asyncio.Event, view: dict
  ) -> tuple[CloseCode, str] | None:
    """Send the latest revision until the subscription should close."""
    while True:
      try:
        async with asyncio.timeout(_WRITE_TIMEOUT):
          await ws.send_json(view)
      except TimeoutError:
        return CloseCode.INTERNAL_ERROR, "Connection interrupted."
      except WebSocketDisconnect:
        return None
      await changed.wait()
      changed.clear()
      if self._retired:
        return CloseCode.TABLE_NOT_FOUND, TABLE_NOT_FOUND
      if player and player not in self.seated:
        return CloseCode.SEAT_EXPIRED, "Your seat has expired."
      view = self.stream_view(player)


def _response_headers(app: ASGIApp) -> ASGIApp:
  """Apply the shared cache and security headers to all HTTP responses."""

  async def handle(scope: Scope, receive: Receive, send: Send) -> None:
    async def send_with_headers(message: Message) -> None:
      if message["type"] == "http.response.start":
        MutableHeaders(scope=message).update(RESPONSE_HEADERS)
      await send(message)

    await app(scope, receive, send_with_headers)

  return handle


async def _http_error(_request: Request, error: Exception) -> JSONResponse:
  """Return the shared error body and preserve headers such as Allow."""
  if isinstance(error, ApiError):
    return JSONResponse(error.body, error.status, error.headers)
  if isinstance(error, HTTPException):
    return JSONResponse(
      {"error": error.detail}, error.status_code, error.headers
    )
  raise error


class _Cardroom:
  """Manage the in-memory rooms belonging to a single ASGI application."""

  def __init__(self) -> None:
    self._rooms: dict[str, _LiveRoom] = {}

  @asynccontextmanager
  async def lifespan(self, _app: Starlette) -> AsyncGenerator[None]:
    """Release room timers and subscriptions on server shutdown."""
    try:
      yield
    finally:
      for room in list(self._rooms.values()):
        room.retire()

  def _lookup(self, code: str) -> _LiveRoom | None:
    room = self._rooms.get(code)
    if room is not None:
      room.check_deadline()
    return self._rooms.get(code)

  async def create_table(self, request: Request) -> JSONResponse:
    """Reserve an unused share code and open an empty table."""
    check_create(await _json_object(request))
    if len(self._rooms) >= MAX_TABLES:
      # The event loop may not have run all overdue expiry callbacks yet.
      for room in list(self._rooms.values()):
        room.check_deadline()
      if len(self._rooms) >= MAX_TABLES:
        raise ApiError(
          HTTPStatus.SERVICE_UNAVAILABLE, TABLE_LIMIT, "table_limit"
        )
    for _ in range(CODE_ATTEMPTS):
      code = new_table_code()
      if self._lookup(code) is None:
        self._rooms[code] = _LiveRoom(partial(self._rooms.pop, code))
        return JSONResponse({"code": code}, HTTPStatus.CREATED)
    raise ApiError(
      HTTPStatus.SERVICE_UNAVAILABLE, NO_TABLE_CODE, "no_table_code"
    )

  async def api(self, request: Request) -> Response:
    """Resolve the endpoint before looking up a room or reading a POST."""
    path = "/api/" + request.path_params.get("path", "")
    route = resolve(path, request.method)
    if request.method == HTTPMethod.OPTIONS:
      return Response(headers={"Allow": route.allow})
    if route.code is None:
      return await self.create_table(request)
    room = self._lookup(route.code)
    if room is None:
      raise ApiError(HTTPStatus.NOT_FOUND, TABLE_NOT_FOUND, "table_not_found")
    if route.operation is None:
      raise ApiError(
        HTTPStatus.UPGRADE_REQUIRED,
        "WebSocket upgrade required.",
        "upgrade_required",
      )
    try:
      data = await _json_object(request) if request.method == "POST" else None
    except ApiError as error:
      # As on the Worker, expiry during a streamed POST takes precedence.
      if self._lookup(route.code) is room:
        raise
      raise ApiError(
        HTTPStatus.NOT_FOUND, TABLE_NOT_FOUND, "table_not_found"
      ) from error
    body, status = room.apply(
      route.operation, request.headers.get("Authorization"), data
    )
    return JSONResponse(body, status)

  async def stream(self, ws: WebSocket) -> None:
    """Subscribe to an existing room by its original share code."""
    room = self._lookup(ws.path_params["code"])
    # Accept first so the browser receives the application's close code.
    await ws.accept()
    with suppress(WebSocketDisconnect):
      if room is None:
        await ws.close(CloseCode.TABLE_NOT_FOUND, TABLE_NOT_FOUND)
      else:
        await room.stream(ws)


def create_app() -> Starlette:
  """Create an ASGI cardroom with independent tables and anonymous seats."""
  cardroom = _Cardroom()
  static = StaticFiles(directory=Path(__file__).with_name("static"), html=True)
  return Starlette(
    routes=[
      # Send every HTTP verb to the same method checks as the Worker.
      Route("/api", cardroom.api, methods=()),
      Route("/api/{path:path}", cardroom.api, methods=()),
      WebSocketRoute("/api/tables/{code}/ws", cardroom.stream),
      Mount("/", app=static),
    ],
    lifespan=cardroom.lifespan,
    middleware=[Middleware(_response_headers)],
    exception_handlers={ApiError: _http_error, HTTPException: _http_error},
  )
