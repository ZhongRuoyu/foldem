# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Shared operations for a poker table and its anonymous player sessions."""

import json
import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum
from http import HTTPStatus
from typing import Literal, Self, assert_never
from uuid import uuid4

from .api import Operation, api_error
from .cards import new_deck
from .table import Table

_Decision = Literal[
  Operation.READY, Operation.UNREADY, Operation.ACTION, Operation.LEAVE
]

SEAT_TIMEOUT = 5 * 60
UNUSED_TABLE_TIMEOUT = 5 * 60
TABLE_TIMEOUT = 60 * 60
SUBSCRIPTION_TIMEOUT = 10
MAX_BODY_BYTES = 4096
MAX_TABLES = 100
CODE_ATTEMPTS = 10
_ROOM_VERSION = 1
TABLE_LIMIT = f"All {MAX_TABLES} tables are reserved. Please try again later."
TABLE_NOT_FOUND = "Table not found. Check the eight-digit code."
NO_TABLE_CODE = "Could not allocate a table code. Please try again."
RESPONSE_HEADERS = {
  "Cache-Control": "no-store",
  # Cloudflare serves the browser client separately with static/_headers.
  "Content-Security-Policy": (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
  ),
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
}


class CloseCode(IntEnum):
  """WebSocket close codes used by the table and its subscribers."""

  NORMAL_CLOSURE = 1000
  """The WebSocket connection closed normally."""
  ABNORMAL_CLOSURE = 1006
  """The connection ended without a WebSocket close frame."""
  POLICY_VIOLATION = 1008
  """The client sent an invalid subscription or an extra message."""
  INTERNAL_ERROR = 1011
  """A server error interrupted the connection."""
  SEAT_EXPIRED = 4401
  """The seat token is invalid or has expired."""
  TABLE_NOT_FOUND = 4404
  """The table code is unknown or has expired."""


def new_table_code() -> str:
  """Draw an eight-digit share code. The caller must reserve it before use."""
  return str(10_000_000 + secrets.randbelow(90_000_000))


def parse_subscription(message: object) -> str | None:
  """Return None for a spectator or a bearer header for a seat token."""
  if (
    not isinstance(message, str)
    or len(message) > MAX_BODY_BYTES
    or len(message.encode("utf-8")) > MAX_BODY_BYTES
  ):
    msg = "Send a text subscription."
    raise ValueError(msg)
  try:
    data = json.loads(message)
  except RecursionError as error:
    msg = "Invalid subscription."
    raise ValueError(msg) from error
  if data == {}:
    return None
  if (
    not isinstance(data, dict)
    or data.keys() != {"token"}
    or not isinstance(data["token"], str)
    or not data["token"]
  ):
    msg = "Send an empty object or a seat token."
    raise ValueError(msg)
  return "Bearer " + data["token"]


@dataclass
class _Session:
  """Keep credentials and command ordering scoped to one seat lifetime."""

  player: str
  seen: float
  join_key: str | None
  command_id: int = 0
  """Next decision ID expected from this seat, across all of its tabs."""
  last_command: str | None = None
  """The last accepted decision, for retries after an interrupted response."""


class Room:
  """Own one table and its sessions. Callers must serialize operations."""

  def __init__(self) -> None:
    """Start an empty table and its retention period."""
    self.table = Table()
    """Game state shared by all seats in this room."""
    self.sessions: dict[str, _Session] = {}
    """Active seat sessions indexed by private bearer token."""
    self.revision = 0
    """Persistent version of the public and private room views."""
    self.last_departure = time.time()
    """Unix time of the latest departure, initially the table's creation."""
    self.watching = False
    """Whether at least one spectator is subscribed."""

  @property
  def seated(self) -> set[str]:
    """Return the players whose private subscriptions are still valid."""
    return {session.player for session in self.sessions.values()}

  def _record_departure(self, now: float) -> None:
    """A delayed seat timeout must not backdate a spectator's departure."""
    self.last_departure = max(self.last_departure, now)

  def set_watching(self, *, watching: bool, now: float | None = None) -> None:
    """Suspend expiry while spectators watch, resuming when the last leaves."""
    if self.watching and not watching:
      self._record_departure(time.time() if now is None else now)
    self.watching = watching

  def snapshot(self) -> dict:
    """Return private state for storage, including active seat credentials."""
    return {
      "version": _ROOM_VERSION,
      "revision": self.revision,
      "table": self.table.snapshot(),
      "sessions": {
        token: {
          "player": s.player,
          "seen": s.seen,
          "join_key": s.join_key,
          "command_id": s.command_id,
          "last_command": s.last_command,
        }
        for token, s in self.sessions.items()
      },
      "last_departure": self.last_departure,
      "watching": self.watching,
    }

  @classmethod
  def from_snapshot(cls, state: dict) -> Self:
    """Restore a room from a trusted snapshot, retaining session lifetimes."""
    if state.get("version") != _ROOM_VERSION:
      msg = "Unsupported room snapshot version."
      raise ValueError(msg)
    room = cls()
    room.revision = state["revision"]
    room.table = Table.from_snapshot(state["table"])
    room.sessions = {
      token: _Session(**data) for token, data in state["sessions"].items()
    }
    room.last_departure = state["last_departure"]
    room.watching = state["watching"]
    return room

  def _expires_at(self) -> float | None:
    """Return the room deadline after both seats and spectators are gone."""
    if self.sessions or self.watching:
      return None
    # The first join is always the first revision.
    timeout = TABLE_TIMEOUT if self.revision else UNUSED_TABLE_TIMEOUT
    return self.last_departure + timeout

  def is_expired(self, *, now: float | None = None) -> bool:
    """Return whether the room has been empty for the full retention window."""
    deadline = self._expires_at()
    if deadline is None:
      return False
    return (time.time() if now is None else now) >= deadline

  def next_deadline(self, connected: Iterable[str] = ()) -> float | None:
    """Return the next runout or expiry time in Unix seconds, if any."""
    active = set(connected)
    deadlines = [
      s.seen + SEAT_TIMEOUT
      for s in self.sessions.values()
      if s.player not in active
    ]
    if self.table.runout_at is not None:
      deadlines.append(self.table.runout_at)
    if (expiry := self._expires_at()) is not None:
      deadlines.append(expiry)
    return min(deadlines, default=None)

  def process_timers(
    self, connected: Iterable[str] = (), *, now: float | None = None
  ) -> bool:
    """Advance overdue streets and release idle seats, reporting changes."""
    active = set(connected)
    if now is None:
      now = time.time()
    previous = self.revision
    expired: dict[float, list[str]] = {}
    for token, session in self.sessions.items():
      deadline = session.seen + SEAT_TIMEOUT
      if session.player not in active and deadline <= now:
        expired.setdefault(deadline, []).append(token)
    # A late wake must deal the same streets and fold hands in the same order
    # as on-time wakes. Only seats with identical deadlines leave together.
    for deadline, tokens in sorted(expired.items()):
      self.revision += self.table.advance_runout(deadline)
      self._leave(tokens, deadline)
    self.revision += self.table.advance_runout(now)
    return self.revision != previous

  def _leave(self, tokens: list[str], now: float) -> None:
    """Revoke sessions only after the departure and any deal succeed."""
    self.table.leave(
      *(self.sessions[t].player for t in tokens), now=now, deck=new_deck
    )
    for token in tokens:
      del self.sessions[token]
    self.revision += 1
    if not self.sessions:
      self._record_departure(now)

  def disconnected(self, player_id: str, now: float | None = None) -> None:
    """Start the reconnect grace period when the last seat socket closes."""
    for session in self.sessions.values():
      if session.player == player_id:
        session.seen = max(session.seen, time.time() if now is None else now)
        return

  def stream_view(self, player_id: str | None) -> dict:
    """Build a versioned HTTP or socket view without renewing a session."""
    view = self.table.view(player_id)
    view["revision"] = self.revision
    if player_id is not None:
      view["command_id"] = next(
        s.command_id for s in self.sessions.values() if s.player == player_id
      )
    return view

  def dispatch(
    self,
    operation: str,
    authorization: str | None,
    data: dict | None = None,
    *,
    connected: Iterable[str] = (),
  ) -> tuple[dict, HTTPStatus]:
    """Return the operation's response body and HTTP status.

    For ready, unready, action, and leave, echo the turn and command_id
    from the seat's private view.
    Older or conflicting decisions return HTTP 409.
    Retrying the last decision returns the current view while the seat exists.
    Leaving revokes the token immediately.
    Unexpected fields are rejected before renewing a session.
    Otherwise a valid token renews the session even when a move is rejected.
    """
    try:
      operation = Operation(operation)
    except ValueError:
      return api_error(
        "Unknown API endpoint.", "unknown_endpoint"
      ), HTTPStatus.NOT_FOUND

    # Wall-clock timestamps keep their meaning across process restarts.
    now = time.time()
    self.process_timers(connected, now=now)
    if self.is_expired(now=now):
      return api_error(TABLE_NOT_FOUND, "table_not_found"), HTTPStatus.NOT_FOUND

    if data is None:
      data = {}
    if data.keys() - operation.fields:
      return api_error("Unexpected request field."), HTTPStatus.BAD_REQUEST

    player = None
    token = ""
    if authorization is not None:
      scheme, _, token = authorization.partition(" ")
      if scheme.lower() != "bearer" or token not in self.sessions:
        return api_error(
          "Your seat has expired. Please join again.", "seat_expired"
        ), HTTPStatus.UNAUTHORIZED
      player = self.sessions[token].player
      self.sessions[token].seen = now

    try:
      return self._perform(operation, player, token, data, now)
    except ValueError as error:
      return api_error(str(error)), HTTPStatus.BAD_REQUEST

  def _perform(
    self,
    operation: Operation,
    player: str | None,
    token: str,
    data: dict,
    now: float,
  ) -> tuple[dict, HTTPStatus]:
    """Apply an operation after checking the room and its seat token."""
    if operation is Operation.JOIN:
      if player is not None:
        return api_error(
          "Leave your current seat before rejoining.", "conflict"
        ), HTTPStatus.CONFLICT
      return self._join(data, now)
    if operation is Operation.TABLE:
      return self.stream_view(player), HTTPStatus.OK
    if player is None:
      return api_error(
        "Join the table first.", "seat_required"
      ), HTTPStatus.UNAUTHORIZED
    return self._decision(operation, token, data, now)

  def _decision(
    self, operation: _Decision, token: str, data: dict, now: float
  ) -> tuple[dict, HTTPStatus]:
    """Apply a seat's next decision once, or acknowledge its last retry."""
    turn = data.get("turn")
    command_id = data.get("command_id")
    if any(type(n) is not int or n < 0 for n in (turn, command_id)):
      msg = "Send the turn and command ID as nonnegative integers."
      raise ValueError(msg)

    # Normalize field order across retries and use JSON to distinguish
    # integers from equal floats and booleans.
    fields = [operation, *(data.get(key) for key in operation.fields)]
    try:
      command = json.dumps(fields)
    except RecursionError as error:
      msg = "Invalid action."
      raise ValueError(msg) from error
    session = self.sessions[token]
    player = session.player
    # The original decision may already have advanced the turn.
    if command == session.last_command:
      return self.stream_view(player), HTTPStatus.OK
    if command_id != session.command_id:
      return api_error(
        "Your seat has changed. Review the table.", "conflict"
      ), HTTPStatus.CONFLICT
    if turn != self.table.turn:
      return api_error(
        "The turn has changed. Review the table.", "conflict"
      ), HTTPStatus.CONFLICT
    if operation is Operation.LEAVE:
      self._leave([token], now)
      return self.stream_view(None), HTTPStatus.OK
    if operation is Operation.READY:
      self.table.ready(player, now=now, deck=new_deck)
    elif operation is Operation.UNREADY:
      self.table.unready(player)
    elif operation is Operation.ACTION:
      self.table.act(player, data.get("action"), data.get("amount"), now=now)
    else:
      assert_never(operation)
    # Even a redundant opt-in consumes its ID. A competing request from
    # another tab must not be able to reuse it to reverse that intent.
    session.last_command = command
    session.command_id += 1
    self.revision += 1
    return self.stream_view(player), HTTPStatus.OK

  def _join(self, data: dict, now: float) -> tuple[dict, HTTPStatus]:
    """Recover an interrupted join or allocate a fresh seat and token."""
    nickname = data.get("nickname")
    key = data.get("join_key")
    if "join_key" in data:
      if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
        return api_error(
          "Send a 32-byte join key in lowercase hexadecimal."
        ), HTTPStatus.BAD_REQUEST
      for token, session in self.sessions.items():
        if session.join_key != key:
          continue
        player = self.table.player(session.player)
        if not isinstance(nickname, str) or nickname.strip() != player.nickname:
          return api_error(
            "That join key belongs to a different nickname.", "conflict"
          ), HTTPStatus.CONFLICT
        session.seen = now
        return {
          "token": token,
          "table": self.stream_view(player.id),
        }, HTTPStatus.OK

    player_id = self.table.join(nickname, player_id=uuid4().hex)
    token = secrets.token_urlsafe(32)
    self.sessions[token] = _Session(player_id, now, key)
    self.revision += 1
    return {
      "token": token,
      "table": self.stream_view(player_id),
    }, HTTPStatus.CREATED
