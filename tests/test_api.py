# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Check the same browser requests against both HTTP adapters."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx2
import pytest

from foldem import create_app
from foldem.hand import BIG_BLIND
from foldem.room import MAX_BODY_BYTES
from foldem.table import SEATS

from . import worker_runtime

if TYPE_CHECKING:
  from collections.abc import AsyncIterator, Iterator
  from types import SimpleNamespace

_Api = Callable[[str, bytes | dict | None, str | None], tuple[int, dict]]


@pytest.fixture
def asgi() -> Iterator[_Api]:
  """Send chunked POSTs to one ASGI app on a single event loop."""
  transport = httpx2.ASGITransport(app=create_app())
  client = httpx2.AsyncClient(transport=transport, base_url="http://testserver")

  def send(
    suffix: str, data: bytes | dict | None, token: str | None
  ) -> tuple[int, dict]:
    url = f"/api/tables/{code}{suffix}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if data is None:
      response = runner.run(client.get(url, headers=headers))
    else:
      raw = json.dumps(data).encode() if isinstance(data, dict) else data

      async def chunks() -> AsyncIterator[bytes]:
        yield raw[:MAX_BODY_BYTES]
        if len(raw) > MAX_BODY_BYTES:
          yield raw[MAX_BODY_BYTES:]

      headers["Content-Type"] = "application/json"
      response = runner.run(client.post(url, headers=headers, content=chunks()))
    return response.status_code, response.json()

  with asyncio.Runner() as runner:
    try:
      code = runner.run(client.post("/api/tables", json={})).json()["code"]
      yield send
    finally:
      runner.run(client.aclose())


def _worker(table: SimpleNamespace) -> _Api:
  """Exercise streamed Worker requests across Durable Object restarts."""
  worker_runtime.create(table)

  def send(
    suffix: str, data: bytes | dict | None, token: str | None
  ) -> tuple[int, dict]:
    req = worker_runtime.request(
      worker_runtime.TABLE_PATH + suffix,
      "GET" if data is None else "POST",
      data=data if isinstance(data, dict) else None,
      chunks=[data[:MAX_BODY_BYTES], data[MAX_BODY_BYTES:]]
      if isinstance(data, bytes)
      else None,
      token=token,
    )
    response = table.run(table.router.fetch(req))
    return response.status, json.loads(response.body)

  return send


@pytest.fixture(params=["asgi", "worker"])
def api(request: pytest.FixtureRequest) -> _Api:
  """Send operations to one fresh table on the selected backend."""
  if request.param == "asgi":
    return request.getfixturevalue("asgi")
  return _worker(request.getfixturevalue("table"))


def _command(view: dict) -> dict:
  """Use the turn and next command ID from the caller's private view."""
  return {"turn": view["turn"], "command_id": view["command_id"]}


def _two_seats(api: _Api) -> tuple[str, str, dict]:
  """Return two tokens and the first decision shared by both seats."""
  _, first = api("/join", {"nickname": "Ada"}, None)
  _, second = api("/join", {"nickname": "Bo"}, None)
  original = _command(first["table"])
  assert original == _command(second["table"])
  return first["token"], second["token"], original


def test_table_view_is_served_at_the_table_url(api: _Api) -> None:
  status, view = api("", None, None)
  assert status == HTTPStatus.OK
  assert view["players"] == []
  assert view["seat_count"] == SEATS
  assert view["revision"] == 0
  assert "command_id" not in view
  assert api("", {}, None)[0] == HTTPStatus.METHOD_NOT_ALLOWED
  assert api("/table", None, None)[0] == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize(("suffix", "status"), [(b"", 201), (b"x", 413)])
def test_streamed_join_validates_the_whole_body(
  api: _Api, suffix: bytes, status: int
) -> None:
  prefix = b'{"nickname":"Bob"}'.ljust(MAX_BODY_BYTES)
  assert api("/join", prefix + suffix, None)[0] == status
  _, view = api("", None, None)
  assert [p["nickname"] for p in view["players"]] == ([] if suffix else ["Bob"])


@pytest.mark.parametrize("number", [b"NaN", b"Infinity", b"-Infinity"])
def test_nonstandard_numbers_are_invalid_json(api: _Api, number: bytes) -> None:
  assert api("/join", b'{"nickname":' + number + b"}", None) == (
    HTTPStatus.BAD_REQUEST,
    {"code": "invalid_request", "error": "Invalid JSON."},
  )


def test_misspelled_join_key_does_not_take_a_seat(api: _Api) -> None:
  data = {"nickname": "Ada", "joinKey": "a" * 64}
  status, error = api("/join", data, None)
  assert status == HTTPStatus.BAD_REQUEST
  assert error["code"] == "invalid_request"
  assert api("", None, None)[1]["players"] == []


def test_retrying_a_join_recovers_the_same_seat(api: _Api) -> None:
  data = {"nickname": "Ada", "join_key": "a" * 64}
  first, seat = api("/join", data, None)
  assert first == HTTPStatus.CREATED
  retry, recovered = api("/join", data, None)
  assert retry == HTTPStatus.OK
  assert recovered == seat
  _, public = api("", None, None)
  assert len(public["players"]) == 1
  assert seat["table"]["command_id"] == 0
  assert public["revision"] == seat["table"]["revision"] == 1
  assert "command_id" not in public
  assert seat["token"] not in json.dumps(public)
  assert data["join_key"] not in json.dumps(public)


@pytest.mark.parametrize("path", ["/ready", "/unready", "/action", "/leave"])
def test_invalid_decision_fields_do_not_change_a_seat(
  api: _Api, path: str
) -> None:
  token, other, original = _two_seats(api)
  if path == "/action":
    for player in (token, other):
      assert api("/ready", original, player)[0] == HTTPStatus.OK
  _, view = api("", None, token)
  command = _command(view)
  if path == "/action":
    assert view["legal"]["fold"]
    command["action"] = "fold"
  extra = "chips" if path == "/action" else "amount"
  status, error = api(path, {**command, extra: 0}, token)
  assert status == HTTPStatus.BAD_REQUEST
  assert error["code"] == "invalid_request"
  for field in ("turn", "command_id"):
    data = command.copy()
    value = data.pop(field)
    assert api(path, data, token)[0] == HTTPStatus.BAD_REQUEST
    for bad in (None, False, True, -1, float(value), str(value)):
      assert api(path, {**data, field: bad}, token)[0] == HTTPStatus.BAD_REQUEST
  assert api("", None, token)[1] == view
  assert api(path, command, token)[0] == HTTPStatus.OK


def test_delayed_leave_cannot_revoke_a_ready_or_dealt_seat(api: _Api) -> None:
  ada, bo, original = _two_seats(api)
  _, ready = api("/ready", original, ada)
  assert ready["turn"] == original["turn"]
  assert api("/leave", original, ada)[0] == HTTPStatus.CONFLICT
  assert api("", None, ada) == (HTTPStatus.OK, ready)

  # Bo starts the hand without consuming Ada's next command ID.
  assert api("/ready", original, bo)[0] == HTTPStatus.OK
  _, opening = api("", None, ada)
  assert opening["actor"] == opening["me"]
  assert opening["command_id"] == ready["command_id"]
  assert api("/leave", _command(ready), ada)[0] == HTTPStatus.CONFLICT
  assert api("", None, ada) == (HTTPStatus.OK, opening)


def test_delayed_ready_cannot_undo_cancellation_on_the_same_turn(
  api: _Api,
) -> None:
  ada, bo, original = _two_seats(api)
  _, ready = api("/ready", original, ada)
  assert ready["command_id"] == original["command_id"] + 1
  assert api("/ready", original, ada) == (HTTPStatus.OK, ready)
  assert api("/unready", original, ada)[0] == HTTPStatus.CONFLICT
  _, canceled = api("/unready", _command(ready), ada)
  assert canceled["command_id"] == ready["command_id"] + 1
  assert canceled["revision"] == ready["revision"] + 1
  _, waiting = api("/ready", original, bo)
  assert waiting["turn"] == original["turn"]
  assert [p["ready"] for p in waiting["players"]] == [False, True]
  assert api("/ready", original, ada)[0] == HTTPStatus.CONFLICT
  assert api("", None, bo)[1] == waiting

  # Only Ada's fresh opt-in can post the blinds, even after a lost reply.
  fresh = _command(canceled)
  status, opening = api("/ready", fresh, ada)
  assert status == HTTPStatus.OK
  assert opening["phase"] == "preflop"
  assert api("/ready", fresh, ada) == (HTTPStatus.OK, opening)


def test_no_op_consumes_one_command_and_skipped_ids_are_rejected(
  api: _Api,
) -> None:
  _, seat = api("/join", {"nickname": "Ada"}, None)
  token = seat["token"]
  view = seat["table"]
  command = _command(view)
  skipped = {**command, "command_id": command["command_id"] + 1}
  assert api("/ready", skipped, token)[0] == HTTPStatus.CONFLICT
  assert api("", None, token)[1] == view
  status, unchanged = api("/unready", command, token)
  assert status == HTTPStatus.OK
  assert unchanged == {
    **view,
    "command_id": view["command_id"] + 1,
    "revision": view["revision"] + 1,
  }
  assert api("/unready", command, token) == (HTTPStatus.OK, unchanged)
  assert api("/unready", {**command, "action": "fold"}, token)[0] == (
    HTTPStatus.BAD_REQUEST
  )
  assert api("/ready", command, token)[0] == HTTPStatus.CONFLICT
  assert api("", None, token)[1] == unchanged


def test_delayed_readiness_cannot_change_the_next_deal(api: _Api) -> None:
  ada, bo, original = _two_seats(api)
  for token in (ada, bo):
    status, view = api("/ready", original, token)
    assert status == HTTPStatus.OK
  assert view["hand"] == 1
  _, opening = api("", None, ada)
  _, end = api("/action", {**_command(opening), "action": "fold"}, ada)
  _, waiting = api("/ready", _command(end), ada)
  assert waiting["phase"] == "finished"

  # Old commands must neither withdraw Ada's new opt-in nor post Bo's blind.
  _, current = api("", None, bo)
  assert api("/ready", original, bo) == (HTTPStatus.OK, current)
  for token, private, path in (
    (ada, waiting, "/unready"),
    (bo, current, "/ready"),
  ):
    stale = {**_command(private), "turn": original["turn"]}
    assert api(path, stale, token)[0] == HTTPStatus.CONFLICT
  assert api("", None, ada)[1] == waiting
  status, second_hand = api("/ready", _command(current), bo)
  assert status == HTTPStatus.OK
  assert second_hand["hand"] == waiting["hand"] + 1


def test_private_cards_stale_moves_and_revoked_seats(api: _Api) -> None:
  tokens = {}
  for name in ("Moss", "Birch"):
    status, seat = api("/join", {"nickname": name}, None)
    assert status == HTTPStatus.CREATED
    tokens[seat["table"]["me"]] = seat["token"]
  for token in tokens.values():
    assert (
      api("/ready", {"turn": 0, "command_id": 0}, token)[0] == HTTPStatus.OK
    )

  _, public = api("", None, None)
  assert public["phase"] == "preflop"
  assert all(not seat["cards"] for seat in public["players"])
  for player, token in tokens.items():
    _, private = api("", None, token)
    assert private["command_id"] == 1
    assert private["me"] == player
    assert [len(p["cards"]) for p in private["players"]] == [
      2 if p["id"] == player else 0 for p in private["players"]
    ]

  actor = tokens[public["actor"]]
  raise_to = 36
  _, opening = api("", None, actor)
  move = {**_command(opening), "action": "raise", "amount": raise_to}
  status, updated = api("/action", move, actor)
  assert status == HTTPStatus.OK
  assert updated["pot"] == raise_to + BIG_BLIND
  assert updated["turn"] > move["turn"]
  assert api("/action", move, actor) == (HTTPStatus.OK, updated)
  for changed in (
    {"amount": raise_to + 1},
    {"amount": float(raise_to)},
    {"action": "fold"},
    {"turn": updated["turn"]},
    {"command_id": updated["command_id"]},
  ):
    assert api("/action", {**move, **changed}, actor)[0] == HTTPStatus.CONFLICT
  assert api("", None, actor)[1] == updated
  caller = tokens[updated["actor"]]
  _, pending = api("", None, caller)

  status, left = api("/leave", _command(updated), actor)
  assert status == HTTPStatus.OK
  assert left["me"] is None
  assert "command_id" not in left
  assert public["actor"] not in [p["id"] for p in left["players"]]
  assert api("", None, actor)[0] == HTTPStatus.UNAUTHORIZED
  assert left["departed_hands"] == [
    {
      "id": public["actor"],
      "nickname": "Moss",
      "status": "active",
      "bet": raise_to,
      "committed": raise_to,
      "cards": [],
    }
  ]

  # Reusing the seat must not replace the raiser or invalidate a pending call.
  status, newcomer = api("/join", {"nickname": "Fern"}, None)
  assert status == HTTPStatus.CREATED
  replacement = newcomer["table"]
  assert replacement["players"][0]["id"] == replacement["me"]
  assert replacement["players"][0]["cards"] == []
  assert replacement["departed_hands"] == left["departed_hands"]
  assert replacement["actor"] == updated["actor"]
  call = {**_command(pending), "action": "call"}
  status, flop = api("/action", call, caller)
  assert status == HTTPStatus.OK
  assert flop["phase"] == "flop"
  assert flop["pot"] == 2 * raise_to
  assert flop["departed_hands"] == [{**left["departed_hands"][0], "bet": 0}]
