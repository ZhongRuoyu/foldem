# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Serve the poker API with one SQLite-backed Durable Object per room."""

from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import suppress
from http import HTTPMethod, HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from js import WebSocket, WebSocketPair
from pyodide.ffi import JsException
from workers import DurableObject, Response, WorkerEntrypoint

from foldem.api import (
  ApiError,
  Endpoint,
  Operation,
  api_error,
  check_content_type,
  check_create,
  parse_json,
  resolve,
)
from foldem.room import (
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
  from js import DurableObjectState, DurableObjectStub, Env
  from workers import Request

  # Each socket has a seat ID or None for a spectator.
  Subscribers = list[tuple[WebSocket, str | None]]
  Pending = list[tuple[WebSocket, float]]

# Persisted on sockets that must never attach to a reused table code.
_DELETED = False
# Bound how long lost sockets can keep a seat or spectator present.
_PRESENCE_INTERVAL = 60
_RPC_TIMEOUT = 5
_CREATE_WINDOW = 15
_RETRY_INTERVAL = 30
_RECOVERY_BATCH = 5


async def _internal_fetch(stub: DurableObjectStub, url: str) -> Response | None:
  """Bound calls between objects, leaving uncertain outcomes for recovery."""
  try:
    async with asyncio.timeout(_RPC_TIMEOUT):
      return await stub.fetch(url)
  except (JsException, OSError):
    return None


def _response(
  body: object = None, status: HTTPStatus = HTTPStatus.OK, **headers: str
) -> Response:
  """Build an API response with shared headers and an optional JSON body."""
  return Response(
    json.dumps(body) if body is not None else None,
    status=status,
    headers={"Content-Type": "application/json", **RESPONSE_HEADERS, **headers},
  )


def _route(request: Request, path: str) -> Endpoint | Response:
  """Answer OPTIONS and routing errors before contacting a room."""
  try:
    method = request.method
  except KeyError:
    # The Workers SDK converts the raw verb to an HTTPMethod enum.
    method = ""
  try:
    route = resolve(path, method)
  except ApiError as error:
    body = None if method == HTTPMethod.HEAD else error.body
    return _response(body, error.status, **error.headers)
  if method == HTTPMethod.OPTIONS:
    return _response(Allow=route.allow)
  return route


def _not_found(request: Request) -> Response:
  """Return the same response for unknown and expired table codes."""
  body = api_error(TABLE_NOT_FOUND, "table_not_found")
  return _response(
    None if request.method == HTTPMethod.HEAD else body, HTTPStatus.NOT_FOUND
  )


def _create_failed() -> Response:
  """Give the client a consistent error for interrupted internal requests."""
  return _response(
    api_error("Could not create the table. Please try again.", "create_failed"),
    HTTPStatus.SERVICE_UNAVAILABLE,
  )


async def _json_object(request: Request) -> dict:
  """Limit streamed JSON before copying any chunk into Python."""
  check_content_type(request.headers.get("Content-Type", ""))
  raw = bytearray()
  if request.body:
    reader = request.body.getReader()
    try:
      while not (chunk := await reader.read()).done:
        if len(raw) + chunk.value.byteLength > MAX_BODY_BYTES:
          # A failed cancellation must not obscure the size violation.
          with suppress(JsException, OSError):
            await reader.cancel()
          raise ApiError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body too large."
          )
        raw.extend(chunk.value.to_bytes())
    except (JsException, OSError) as error:
      raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.") from error
    finally:
      reader.releaseLock()
  return parse_json(raw)


def _encode(room: Room) -> dict[str, str]:
  """Encode each snapshot field separately for storage in its own SQL row."""
  return {
    key: json.dumps(value, separators=(",", ":"))
    for key, value in room.snapshot().items()
  }


def _connected(subscribers: Subscribers) -> set[str]:
  """Return the set of player IDs with at least one subscribed socket."""
  return {player for _, player in subscribers if player is not None}


def _expire_pending(pending: Pending) -> float | None:
  """Close silent sockets and return the next subscription deadline."""
  now = time.time()
  earliest = None
  for ws, deadline in pending:
    if deadline <= now:
      ws.close(CloseCode.POLICY_VIOLATION, "Subscription timed out.")
    elif earliest is None or deadline < earliest:
      earliest = deadline
  return earliest


def _broadcast(
  room: Room,
  subscribers: Subscribers,
  seated: set[str],
) -> None:
  """Send each seat's own view once per change or on initial subscription."""
  frames = {}
  for ws, player in subscribers:
    if player is not None and player not in seated:
      ws.close(CloseCode.SEAT_EXPIRED, "Your seat has expired.")
      continue
    if player not in frames:
      frames[player] = json.dumps(room.stream_view(player))
    try:
      ws.send(frames[player])
    except JsException:
      # A disconnecting socket must not interrupt delivery to other seats.
      ws.close(CloseCode.INTERNAL_ERROR, "Connection interrupted.")


class PokerRoom(DurableObject):
  """Serialize room operations and persist the table and its seat sessions."""

  def __init__(self, ctx: DurableObjectState, env: Env) -> None:
    """Cache the saved room if this table code has already been reserved."""
    super().__init__(ctx, env)
    self._sql = ctx.storage.sql
    """SQLite storage for the room snapshot."""
    # Looking up an unknown code must never write to Durable Object storage.
    schema = self._sql.exec(
      "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'room'"
    )
    self._lock = asyncio.Lock()
    """Serializes room updates across HTTP, WebSocket, and alarm callbacks."""
    self._saved: dict[str, str] = {}
    """Last stored JSON string for each row in the room table."""
    self._generation: str | None = None
    """Persistent reservation ID, also checked after streaming a POST."""
    if schema.toArray():
      rows = self._sql.exec("SELECT key, value FROM room").toArray()
      self._saved.update((row.key, row.value) for row in rows)
      if "retired" not in self._saved:
        self._generation = json.loads(self._saved["reservation_id"])

    self._deadline: float | None = None
    """Room alarm deadline in Unix seconds, if cached by this instance."""

  def _load(
    self, excluding: WebSocket | None = None
  ) -> tuple[Room, Subscribers, Pending]:
    """Restore the room and its subscriptions, omitting any excluded socket."""
    subscribers: Subscribers = []
    pending: Pending = []
    for ws in self.ctx.getWebSockets():
      if ws == excluding or ws.readyState != WebSocket.OPEN:
        continue
      viewer = ws.deserializeAttachment()
      # A deadline survives hibernation until replaced by a seat ID or the
      # empty spectator string.
      if isinstance(viewer, str):
        subscribers.append((ws, viewer or None))
      elif viewer is not _DELETED:
        pending.append((ws, viewer))

    state = {k: json.loads(v) for k, v in self._saved.items()}
    room = Room.from_snapshot(state)
    # If a reset lost the close event, the next scheduled presence check
    # bounds the disconnect time even when the alarm runs late.
    closing = (
      excluding.deserializeAttachment() if excluding is not None else None
    )
    now = time.time()
    lost_at = min(now, state["check_at"] or now)
    for player in set(state["connected"]) - _connected(subscribers):
      when = now if player == closing else lost_at
      room.disconnected(player, now=when)
    room.set_watching(
      watching=any(player is None for _, player in subscribers),
      now=now if closing == "" else lost_at,
    )
    return room, subscribers, pending

  def _next_check(self) -> float:
    """Keep a periodic alarm while anyone has an open subscription."""
    now = time.time()
    check_at = json.loads(self._saved["check_at"])
    if check_at is None or check_at <= now:
      return now + _PRESENCE_INTERVAL
    return check_at

  async def _delete(self) -> None:
    """Retire before releasing the code. Retry until the directory replies."""
    if self._generation is not None:
      self._saved["retired"] = json.dumps(self._generation)
      self._sql.exec(
        "REPLACE INTO room VALUES ('retired', ?)", self._saved["retired"]
      )
      self._generation = None
    for ws in self.ctx.getWebSockets():
      if ws.readyState == WebSocket.OPEN:
        # A queued subscription must not attach to a reused table code.
        ws.serializeAttachment(_DELETED)
        ws.close(CloseCode.TABLE_NOT_FOUND, TABLE_NOT_FOUND)
    # A lost reply must leave a retryable tombstone, never a live room.
    await self._schedule(time.time() + _RETRY_INTERVAL)
    reservation = json.loads(self._saved["retired"])
    result = await _internal_fetch(
      self.env.DIRECTORY.getByName("tables"),
      f"https://directory/release/{self.ctx.id.name}/{reservation}",
    )
    if result is None or result.status != HTTPStatus.OK:
      return
    # With this Worker's compatibility date, deleteAll also cancels the alarm.
    await self.ctx.storage.deleteAll()
    self._saved = {}
    self._deadline = None

  async def _commit(
    self,
    room: Room,
    subscribers: Subscribers,
    pending: Pending,
    initial: tuple[WebSocket, str | None] | None = None,
  ) -> bool:
    """Save changed fields, send table updates, and schedule the next alarm.

    Return False if the room was retired, even if release is still pending.
    """
    if room.is_expired():
      await self._delete()
      return False
    saved = _encode(room)
    saved["reservation_id"] = json.dumps(self._generation)
    seated = room.seated
    connected = _connected(subscribers) & seated
    check_at = self._next_check() if connected or room.watching else None
    saved["connected"] = json.dumps(sorted(connected))
    saved["check_at"] = json.dumps(check_at)
    # Session renewals and presence checks can write storage without
    # changing any view. Compare against the revision before this commit.
    updated = saved["revision"] != self._saved.get("revision")
    changed = [(k, v) for k, v in saved.items() if self._saved.get(k) != v]
    if changed:
      values = ", ".join("(?, ?)" for _ in changed)
      # Only placeholder pairs are interpolated. All row data is bound below.
      query = f"REPLACE INTO room (key, value) VALUES {values}"  # noqa: S608
      self._sql.exec(query, *(item for pair in changed for item in pair))
      self._saved = saved

    if updated:
      _broadcast(room, subscribers, seated)
    elif initial is not None:
      _broadcast(room, [initial], seated)
    await self._schedule(
      room.next_deadline(connected), check_at, _expire_pending(pending)
    )
    return True

  async def _schedule(self, *deadlines: float | None) -> None:
    """Keep the single room alarm set to the earliest pending event."""
    deadline = min((d for d in deadlines if d is not None), default=None)
    if deadline != self._deadline:
      if deadline is None:
        await self.ctx.storage.deleteAlarm()
      else:
        await self.ctx.storage.setAlarm(math.ceil(deadline * 1000))
      self._deadline = deadline

  # The Workers runtime looks up WebSocket callbacks by these exact names.
  async def webSocketMessage(  # noqa: N802
    self, ws: WebSocket, message: object
  ) -> None:
    """Authenticate a socket once and send its initial, seat-specific view."""
    async with self._lock:
      await self._subscribe(ws, message)

  async def _subscribe(self, ws: WebSocket, message: object) -> None:
    """Record the verified seat or spectator on the socket for hibernation."""
    viewer = ws.deserializeAttachment()
    if ws.readyState != WebSocket.OPEN:
      return
    if self._generation is None or viewer is _DELETED:
      ws.close(CloseCode.TABLE_NOT_FOUND, TABLE_NOT_FOUND)
      return
    if isinstance(viewer, str):
      if await self._expire():
        ws.close(CloseCode.POLICY_VIOLATION, "Already subscribed.")
      return
    if viewer <= time.time():
      # A late message can arrive before the alarm runs.
      await self._expire()
      return
    try:
      authorization = parse_subscription(message)
    except ValueError:
      if await self._expire(excluding=ws):
        ws.close(CloseCode.POLICY_VIOLATION, "Invalid subscription.")
      return
    room, subscribers, pending = self._load(excluding=ws)
    view, status = room.dispatch(
      Operation.TABLE, authorization, connected=_connected(subscribers)
    )
    initial = None
    if status == HTTPStatus.OK:
      player = view["me"]
      room.set_watching(watching=room.watching or player is None)
      ws.serializeAttachment(player or "")
      initial = (ws, player)
      subscribers.append(initial)
    elif status != HTTPStatus.NOT_FOUND:
      ws.close(CloseCode.SEAT_EXPIRED, "Your seat has expired.")
    await self._commit(room, subscribers, pending, initial)

  async def _expire(self, excluding: WebSocket | None = None) -> bool:
    """Process room timers and return whether the room still exists."""
    if self._generation is None:
      return False
    room, subscribers, pending = self._load(excluding)
    room.process_timers(connected=_connected(subscribers))
    return await self._commit(room, subscribers, pending)

  async def webSocketClose(  # noqa: N802
    self,
    ws: WebSocket,
    code: int,
    _reason: str,
    _was_clean: bool,  # noqa: FBT001 - Workers passes this flag positionally.
  ) -> None:
    """Start the seat timeout when its last socket disconnects."""
    async with self._lock:
      if ws.deserializeAttachment() is _DELETED:
        return
      if code != CloseCode.ABNORMAL_CLOSURE:
        ws.close()
      await self._expire(excluding=ws)

  async def webSocketError(  # noqa: N802
    self, ws: WebSocket, _error: object
  ) -> None:
    """Release a failed connection using the normal reconnect grace period."""
    async with self._lock:
      if ws.deserializeAttachment() is _DELETED:
        return
      ws.close(CloseCode.INTERNAL_ERROR, "Connection interrupted.")
      await self._expire(excluding=ws)

  async def alarm(self, *_args: object) -> None:
    """Advance runouts and expire idle seats or tables without requests."""
    async with self._lock:
      self._deadline = None
      if "retired" in self._saved:
        await self._delete()
      else:
        await self._expire()

  async def _create(self, reservation: str, deadline: int) -> Response:
    """Reject late creates once the directory can reclaim their slots."""
    async with self._lock:
      if self._generation == reservation:
        return _response(status=HTTPStatus.CREATED)
      if self._saved:
        return _response(status=HTTPStatus.CONFLICT)
      if time.time() >= deadline:
        return _response(status=HTTPStatus.REQUEST_TIMEOUT)
      self._sql.exec("CREATE TABLE room (key TEXT PRIMARY KEY, value TEXT)")
      self._generation = reservation
      await self._commit(Room(), [], [])
      return _response(status=HTTPStatus.CREATED)

  async def _upgrade(self, request: Request) -> Response:
    """Accept a WebSocket or report that an upgrade is required."""
    if request.method == HTTPMethod.HEAD:
      return _response(status=HTTPStatus.UPGRADE_REQUIRED)
    if request.headers.get("Upgrade", "").lower() != "websocket":
      return _response(
        api_error("WebSocket upgrade required.", "upgrade_required"),
        HTTPStatus.UPGRADE_REQUIRED,
      )
    client, server = WebSocketPair.new().object_values()
    self.ctx.acceptWebSocket(server)
    deadline = time.time() + SUBSCRIPTION_TIMEOUT
    server.serializeAttachment(deadline)
    await self._schedule(self._deadline, deadline)
    return Response(
      None, status=HTTPStatus.SWITCHING_PROTOCOLS, web_socket=client
    )

  async def fetch(self, request: Request) -> Response:
    """Reserve the table, upgrade a socket, or apply a table operation."""
    path = urlsplit(request.url).path
    if path.startswith("/create/"):
      _, _, reservation, deadline = path.split("/")
      return await self._create(reservation, int(deadline))
    if path.startswith("/confirm/"):
      # A late create and this probe must agree on the cutoff, even if
      # the directory clock is ahead of the room clock.
      async with self._lock:
        _, _, reservation, deadline = path.split("/")
        if time.time() < int(deadline):
          return _response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if self._generation != reservation or not await self._expire():
          return _response(status=HTTPStatus.GONE)
        return _response()
    return await self._request(request, unquote(path))

  async def _request(self, request: Request, path: str) -> Response:
    """Read a request outside the lock and bind it to the original room."""
    route = _route(request, path)
    if not isinstance(route, Endpoint):
      return route
    generation = self._generation
    if generation is None:
      return _not_found(request)
    data = error = None
    if request.method == HTTPMethod.POST:
      try:
        data = await _json_object(request)
      except ApiError as exc:
        error = _response(exc.body, exc.status)
    async with self._lock:
      # Reading a streamed POST can outlast the table it was sent to.
      if self._generation != generation:
        return _not_found(request)
      return await self._dispatch(route.operation, request, data, error)

  async def _dispatch(
    self,
    operation: Operation | None,
    request: Request,
    data: dict | None,
    error: Response | None,
  ) -> Response:
    """Handle a request under the lock, giving room expiry precedence."""
    if error is not None or operation is None:
      if not await self._expire():
        return _not_found(request)
      return error if error is not None else await self._upgrade(request)
    room, subscribers, pending = self._load()
    body, status = room.dispatch(
      operation,
      request.headers.get("Authorization"),
      data,
      connected=_connected(subscribers),
    )
    if not await self._commit(room, subscribers, pending):
      return _not_found(request)
    return _response(
      None if request.method == HTTPMethod.HEAD else body, status
    )


class TableDirectory(DurableObject):
  """Reserve codes locally and recover interrupted creates in the background."""

  def __init__(self, ctx: DurableObjectState, env: Env) -> None:
    """Keep pending and confirmed reservations across restarts."""
    super().__init__(ctx, env)
    self._sql = ctx.storage.sql
    self._alarm_at: int | None = None
    # Only pending creates have a check time. Confirmed rooms release
    # their own slots and are never polled by the directory.
    self._sql.exec(
      "CREATE TABLE IF NOT EXISTS reservations "
      "(code TEXT PRIMARY KEY, reservation_id TEXT NOT NULL, "
      "deadline INTEGER NOT NULL, check_at INTEGER)"
    )
    self._sql.exec(
      "CREATE INDEX IF NOT EXISTS pending_reservations "
      "ON reservations (check_at) WHERE check_at IS NOT NULL"
    )

  def _release(self, code: str, reservation: str) -> None:
    """A repeated or delayed release must never free a replacement room."""
    self._sql.exec(
      "DELETE FROM reservations WHERE code = ? AND reservation_id = ?",
      code,
      reservation,
    )

  def _confirm(self, code: str, reservation: str) -> None:
    """Stop checking a reservation once the room has acknowledged it."""
    self._sql.exec(
      "UPDATE reservations SET check_at = NULL "
      "WHERE code = ? AND reservation_id = ?",
      code,
      reservation,
    )

  async def _schedule_recovery(self) -> None:
    """Wake at the earliest unresolved creation."""
    pending = self._sql.exec(
      "SELECT check_at FROM reservations WHERE check_at IS NOT NULL "
      "ORDER BY check_at LIMIT 1"
    ).toArray()
    if not pending:
      return
    deadline = max(math.ceil(time.time()) + 1, int(pending[0].check_at))
    if self._alarm_at is None or self._alarm_at > deadline:
      await self.ctx.storage.setAlarm(deadline * 1000)
      self._alarm_at = deadline

  async def alarm(self, *_args: object) -> None:
    """Resolve a bounded batch of lost replies without delaying admission."""
    self._alarm_at = None
    pending = self._sql.exec(
      "SELECT code, reservation_id, deadline FROM reservations "
      "WHERE check_at <= ? ORDER BY check_at LIMIT ?",
      time.time(),
      _RECOVERY_BATCH,
    ).toArray()
    for row in pending:
      code, reservation = row.code, row.reservation_id
      result = await _internal_fetch(
        self.env.ROOM.getByName(code),
        f"https://room/confirm/{reservation}/{int(row.deadline)}",
      )
      if result is not None and result.status == HTTPStatus.GONE:
        self._release(code, reservation)
      elif result is not None and result.status == HTTPStatus.OK:
        self._confirm(code, reservation)
      else:
        # Leave unreachable rooms counted and let other pending rows run.
        self._sql.exec(
          "UPDATE reservations SET check_at = ? "
          "WHERE code = ? AND reservation_id = ? AND check_at IS NOT NULL",
          math.ceil(time.time()) + _RETRY_INTERVAL,
          code,
          reservation,
        )
    await self._schedule_recovery()

  async def fetch(self, request: Request) -> Response:
    """Release one reservation or allocate a code for a new room."""
    path = urlsplit(request.url).path
    if path.startswith("/release/"):
      _, _, code, reservation = path.split("/")
      self._release(code, reservation)
      return _response()
    if path != "/create":
      return _response(status=HTTPStatus.NOT_FOUND)

    for _ in range(CODE_ATTEMPTS):
      # No await between the capacity check and insertion. Other requests
      # can reserve their own slots while this room is being created.
      count = self._sql.exec("SELECT COUNT(*) AS n FROM reservations")
      if count.toArray()[0].n >= MAX_TABLES:
        return _response(
          api_error(TABLE_LIMIT, "table_limit"), HTTPStatus.SERVICE_UNAVAILABLE
        )
      code = new_table_code()
      reservation = uuid4().hex
      deadline = math.ceil(time.time()) + _CREATE_WINDOW
      inserted = self._sql.exec(
        "INSERT OR IGNORE INTO reservations "
        "(code, reservation_id, deadline, check_at) "
        "VALUES (?, ?, ?, ?) RETURNING code",
        code,
        reservation,
        deadline,
        deadline,
      )
      if not inserted.toArray():
        continue
      await self._schedule_recovery()
      result = await _internal_fetch(
        self.env.ROOM.getByName(code),
        f"https://room/create/{reservation}/{deadline}",
      )
      if result is not None and result.status == HTTPStatus.CREATED:
        self._confirm(code, reservation)
        return _response({"code": code}, HTTPStatus.CREATED)
      if result is not None and result.status == HTTPStatus.CONFLICT:
        self._release(code, reservation)
        continue
      # The room may exist even if its response never reached us.
      return _create_failed()
    return _response(
      api_error(NO_TABLE_CODE, "no_table_code"),
      HTTPStatus.SERVICE_UNAVAILABLE,
    )


class Default(WorkerEntrypoint):
  """Route table requests to their rooms and serve the browser client."""

  async def fetch(self, request: Request) -> Response:
    """Allocate table codes, forward table requests, and serve static assets."""
    path = unquote(urlsplit(request.url).path)
    if path != "/api" and not path.startswith("/api/"):
      return await self.env.ASSETS.fetch(request)
    route = _route(request, path)
    if not isinstance(route, Endpoint):
      return route
    if route.code is not None:
      return await self.env.ROOM.getByName(route.code).fetch(request)
    try:
      check_create(await _json_object(request))
    except ApiError as error:
      return _response(error.body, error.status)
    directory = self.env.DIRECTORY.getByName("tables")
    result = await _internal_fetch(directory, "https://directory/create")
    return result if result is not None else _create_failed()
