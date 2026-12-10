# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Exercise Durable Object callbacks against SQLite and an adjustable clock."""

from __future__ import annotations

import asyncio
import json
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, call

import pytest

from foldem.cards import HOLE_CARDS
from foldem.room import (
  MAX_BODY_BYTES,
  SEAT_TIMEOUT,
  SUBSCRIPTION_TIMEOUT,
  TABLE_TIMEOUT,
  UNUSED_TABLE_TIMEOUT,
  CloseCode,
)
from foldem.table import BUY_IN, SEATS

from .worker_runtime import (
  TABLE_CODE,
  TABLE_PATH,
  create,
  create_request,
  sit,
  subscribe,
  upgrade,
)
from .worker_runtime import (
  request as worker_request,
)

if TYPE_CHECKING:
  from types import ModuleType

  from .conftest import Clock


@pytest.fixture(name="clock")
def worker_clock(
  clock: Clock, worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Clock:
  """Use one clock for seat timers and socket presence checks."""
  monkeypatch.setattr(worker, "time", clock)
  return clock


def _allocate(table: SimpleNamespace) -> SimpleNamespace:
  """Create a table through the public router and shared directory."""
  req = worker_request("/api/tables", "POST", data={})
  return table.run(table.router.fetch(req))


def test_unknown_code_never_allocates_storage(table: SimpleNamespace) -> None:
  assert table.fetch(table.wake()).status == HTTPStatus.NOT_FOUND
  tables = table.storage.sql.exec(
    "SELECT name FROM sqlite_master WHERE type='table'"
  )
  assert tables.toArray() == []
  table.storage.setAlarm.assert_not_awaited()


def test_creation_collision_preserves_seat_and_deadline(
  table: SimpleNamespace, clock: Clock
) -> None:
  original = create_request()
  obj = table.wake()
  assert table.run(obj.fetch(original)).status == HTTPStatus.CREATED
  token = sit(table, obj, "Lynn")
  deadline = (clock.now + 300) * 1000
  clock.now += 60
  resumed = table.wake()
  assert table.run(resumed.fetch(original)).status == HTTPStatus.CREATED
  response = table.run(resumed.fetch(create_request()))
  assert response.status == HTTPStatus.CONFLICT
  table.storage.setAlarm.assert_awaited_with(deadline)
  result = table.fetch(resumed, token=token)
  assert [p["nickname"] for p in json.loads(result.body)["players"]] == ["Lynn"]


def test_six_seat_snapshot_restores_into_the_current_table(
  table: SimpleNamespace,
) -> None:
  obj = create(table)
  old_capacity = 6
  tokens = [sit(table, obj, str(i)) for i in range(old_capacity)]
  for token in tokens:
    ready = table.fetch(
      obj, "/ready", "POST", data={"turn": 0, "command_id": 0}, token=token
    )
    assert ready.status == HTTPStatus.OK
  before = json.loads(table.fetch(obj, token=tokens[0]).body)
  assert before["phase"] == "preflop"

  rows = table.storage.sql.exec("SELECT value FROM room WHERE key = 'table'")
  saved = json.loads(rows.toArray()[0].value)
  saved["seats"] = saved["seats"][:old_capacity]
  table.storage.sql.exec(
    "UPDATE room SET value = ? WHERE key = 'table'", json.dumps(saved)
  )

  restored = table.wake()
  assert json.loads(table.fetch(restored, token=tokens[0]).body) == before
  for i in range(old_capacity, SEATS):
    sit(table, restored, str(i))
  view = json.loads(table.fetch(table.wake(), token=tokens[0]).body)
  assert view["seat_count"] == SEATS
  assert [p["seat"] for p in view["players"]] == list(range(SEATS))
  assert view["players"][:old_capacity] == before["players"]
  assert (view["actor"], view["turn"]) == (before["actor"], before["turn"])


def test_room_releases_its_reservation_after_the_last_seat_expires(
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """A seat switches retention to an hour after its own expiry."""
  monkeypatch.setattr(worker, "MAX_TABLES", 1)

  code = json.loads(_allocate(table).body)["code"]
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  join = worker_request(
    f"/api/tables/{code}/join", "POST", data={"nickname": "Ada"}
  )
  assert table.run(table.router.fetch(join)).status == HTTPStatus.CREATED
  clock.now += 1
  table.run(table.wake(code).alarm())
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  clock.now += SEAT_TIMEOUT - 1
  table.run(table.wake(code).alarm())
  clock.now += TABLE_TIMEOUT - 1
  table.run(table.wake(code).alarm())
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  clock.now += 1
  table.run(table.wake(code).alarm())
  assert _allocate(table).status == HTTPStatus.CREATED


def test_competing_creates_respect_the_limit(
  table: SimpleNamespace, worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Two requests racing for the last slot can open only one room."""
  monkeypatch.setattr(worker, "MAX_TABLES", 1)

  async def compete() -> list[int]:
    async def allocate() -> int:
      request = worker_request("/api/tables", "POST", data={})
      result = await table.router.fetch(request)
      return result.status

    return sorted(await asyncio.gather(allocate(), allocate()))

  assert table.run(compete()) == [
    HTTPStatus.CREATED,
    HTTPStatus.SERVICE_UNAVAILABLE,
  ]


def test_admission_never_polls_confirmed_rooms(
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr(worker, "MAX_TABLES", 2)

  assert _allocate(table).status == HTTPStatus.CREATED
  clock.now += 1
  second = json.loads(_allocate(table).body)["code"]
  clock.now += TABLE_TIMEOUT
  rooms = table.router.env.ROOM
  lookup = Mock(wraps=rooms.getByName)
  monkeypatch.setattr(rooms, "getByName", lookup)
  # A late alarm can hold its own slot but cannot block another release.
  table.run(table.wake_directory().alarm())
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  lookup.assert_not_called()
  table.run(table.wake(second).alarm())
  assert _allocate(table).status == HTTPStatus.CREATED
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  lookup.assert_called_once()


def test_independent_creates_can_finish_out_of_order(
  table: SimpleNamespace, worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
  """A slow room cannot hold up another creation or oversell the last slot."""
  monkeypatch.setattr(worker, "MAX_TABLES", 2)
  codes = iter([TABLE_CODE, "23456789"])
  monkeypatch.setattr(worker, "new_table_code", codes.__next__)
  rooms = table.router.env.ROOM
  lookup = rooms.getByName
  started, resume = asyncio.Event(), asyncio.Event()

  async def slow_create(url: str) -> object:
    started.set()
    await resume.wait()
    return await lookup(TABLE_CODE).fetch(url)

  def get_room(code: str) -> SimpleNamespace:
    if code == TABLE_CODE:
      return SimpleNamespace(fetch=slow_create)
    return lookup(code)

  monkeypatch.setattr(rooms, "getByName", get_room)

  async def compete() -> None:
    async with asyncio.timeout(1), asyncio.TaskGroup() as tasks:
      first = tasks.create_task(
        table.directory.fetch(worker_request("/create"))
      )
      await started.wait()
      second = await table.directory.fetch(worker_request("/create"))
      assert second.status == HTTPStatus.CREATED
      assert not first.done()
      third = await table.directory.fetch(worker_request("/create"))
      assert third.status == HTTPStatus.SERVICE_UNAVAILABLE
      resume.set()
    assert first.result().status == HTTPStatus.CREATED

  table.run(compete())


@pytest.mark.parametrize("delivered", [False, True])
def test_interrupted_creation_recovers_without_losing_a_live_room(
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
  *,
  delivered: bool,
) -> None:
  monkeypatch.setattr(worker, "MAX_TABLES", 1)
  monkeypatch.setattr(worker, "new_table_code", lambda: TABLE_CODE)
  rooms = table.router.env.ROOM
  stub = rooms.getByName(TABLE_CODE)
  sent = []

  async def interrupt(url: str) -> None:
    sent.append(url)
    if delivered:
      assert (await stub.fetch(url)).status == HTTPStatus.CREATED
    raise OSError

  with monkeypatch.context() as patch:
    patch.setattr(
      rooms, "getByName", lambda _code: SimpleNamespace(fetch=interrupt)
    )
    result = _allocate(table)
    assert result.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert json.loads(result.body)["code"] == "create_failed"

  table.directory = table.wake_directory()
  assert json.loads(_allocate(table).body)["code"] == "table_limit"
  cutoff = table.directory_storage.setAlarm.await_args.args[0] // 1000
  assert clock.now < cutoff < clock.now + UNUSED_TABLE_TIMEOUT
  clock.now = cutoff
  table.run(table.directory.alarm())
  if delivered:
    assert table.fetch(table.wake()).status == HTTPStatus.OK
    assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
    clock.now += UNUSED_TABLE_TIMEOUT
    table.run(table.wake().alarm())
  else:
    # The previously undelivered request cannot arrive after reclamation.
    assert table.run(stub.fetch(sent[0])).status == HTTPStatus.REQUEST_TIMEOUT
    assert table.fetch(table.wake()).status == HTTPStatus.NOT_FOUND
  assert _allocate(table).status == HTTPStatus.CREATED


def test_recovery_retries_unreachable_rooms_without_polling_on_create(
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr(worker, "MAX_TABLES", 1)
  alarm = table.directory_storage.setAlarm
  failed = AsyncMock(side_effect=OSError)
  with monkeypatch.context() as patch:
    patch.setattr(
      table.router.env.ROOM,
      "getByName",
      lambda _: SimpleNamespace(fetch=failed),
    )
    assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
    failed.reset_mock()
    clock.now = alarm.await_args.args[0] // 1000
    table.directory = table.wake_directory()
    table.run(table.directory.alarm())
    assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
    failed.assert_awaited_once()
    assert alarm.await_args.args[0] > clock.now * 1000

  # A room clock one second behind must compare with the original cutoff,
  # even after a retry changed the next scheduled check.
  rooms = table.router.env.ROOM
  lookup = rooms.getByName

  def slow_clock(code: str) -> SimpleNamespace:
    async def send(url: str) -> object:
      clock.now -= 1
      try:
        return await lookup(code).fetch(url)
      finally:
        clock.now += 1

    return SimpleNamespace(fetch=send)

  with monkeypatch.context() as patch:
    patch.setattr(rooms, "getByName", slow_clock)
    clock.now = alarm.await_args.args[0] // 1000
    table.run(table.wake_directory().alarm())
  assert _allocate(table).status == HTTPStatus.CREATED


def test_unreachable_directory_returns_a_creation_error(
  table: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
  directory = table.router.env.DIRECTORY.getByName("tables")
  monkeypatch.setattr(directory, "fetch", AsyncMock(side_effect=OSError))
  result = _allocate(table)
  assert result.status == HTTPStatus.SERVICE_UNAVAILABLE
  assert json.loads(result.body)["code"] == "create_failed"


def test_retired_room_retries_release_and_cannot_revoke_a_reused_code(
  table: SimpleNamespace,
  worker: ModuleType,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr(worker, "MAX_TABLES", 1)
  monkeypatch.setattr(worker, "new_table_code", lambda: TABLE_CODE)
  assert _allocate(table).status == HTTPStatus.CREATED
  directory = table.router.env.DIRECTORY.getByName("tables")
  failed = AsyncMock(side_effect=OSError)
  clock.now += UNUSED_TABLE_TIMEOUT
  with monkeypatch.context() as patch:
    patch.setattr(directory, "fetch", failed)
    table.run(table.wake().alarm())
  assert table.fetch(table.wake()).status == HTTPStatus.NOT_FOUND
  table.storage.deleteAll.assert_not_awaited()
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  clock.now = table.storage.setAlarm.await_args.args[0] // 1000
  table.directory = table.wake_directory()
  table.run(table.wake().alarm())
  table.storage.deleteAll.assert_awaited_once_with()
  assert _allocate(table).status == HTTPStatus.CREATED
  assert failed.await_args is not None
  retry = table.run(directory.fetch(failed.await_args.args[0]))
  assert retry.status == HTTPStatus.OK
  monkeypatch.setattr(worker, "new_table_code", lambda: "23456789")
  assert _allocate(table).status == HTTPStatus.SERVICE_UNAVAILABLE
  assert table.fetch(table.wake()).status == HTTPStatus.OK


@pytest.mark.parametrize(("extra_bytes", "status"), [(0, 201), (1, 413)])
def test_streamed_join_enforces_exact_byte_limit(
  table: SimpleNamespace, extra_bytes: int, status: int
) -> None:
  obj = create(table)
  # Split a UTF-8 character between chunks. Whitespace brings the body
  # exactly to the limit, or one byte over it, without changing the JSON.
  prefix = b'{"nickname":"\xc3'
  suffix = b'\xa9"}'
  padding = b" " * (MAX_BODY_BYTES + extra_bytes - len(prefix) - len(suffix))
  request = worker_request(
    f"{TABLE_PATH}/join", "POST", chunks=[prefix, suffix, padding]
  )
  reader = request.body.getReader()

  assert table.run(obj.fetch(request)).status == status
  reader.releaseLock.assert_called_once_with()
  assert reader.cancel.await_count == extra_bytes
  view = json.loads(table.fetch(obj).body)
  assert [p["nickname"] for p in view["players"]] == (
    [] if extra_bytes else ["\u00e9"]
  )


@pytest.mark.parametrize("path", ["/api/tables", f"{TABLE_PATH}/join"])
@pytest.mark.parametrize(
  ("failure", "expected"),
  [
    ("read", (400, "Invalid JSON.")),
    ("cancel", (413, "Request body too large.")),
  ],
)
def test_interrupted_upload_returns_the_request_error(
  table: SimpleNamespace,
  worker: ModuleType,
  path: str,
  failure: str,
  expected: tuple[int, str],
) -> None:
  create(table)
  request = worker_request(path, "POST", chunks=[b" " * (MAX_BODY_BYTES + 1)])
  reader = request.body.getReader()
  getattr(reader, failure).side_effect = worker.JsException

  result = table.run(table.router.fetch(request))
  body = json.loads(result.body)
  assert body["code"] == "invalid_request"
  assert (result.status, body["error"]) == expected
  reader.releaseLock.assert_called_once_with()


@pytest.mark.parametrize(
  ("route", "mime", "payload", "status"),
  [
    (("/join", "GET"), "", b"", 405),
    (("/join", "POST"), "text/plain", b'{"nickname":"Jo"}', 415),
    (("/join", "POST"), "application/json", b"{", 400),
    (("/join", "POST"), "application/json", b"[]", 400),
    (("/ws", "GET"), "", b"", 426),
  ],
)
def test_invalid_http_requests_leave_the_table_empty(
  table: SimpleNamespace,
  route: tuple[str, str],
  mime: str,
  payload: bytes,
  status: int,
) -> None:
  obj = create(table)
  suffix, method = route
  request = worker_request(TABLE_PATH + suffix, method, chunks=[payload])
  request.headers["Content-Type"] = mime
  result = table.run(obj.fetch(request))
  assert result.status == status
  assert json.loads(result.body)["error"]
  if status == HTTPStatus.METHOD_NOT_ALLOWED:
    assert set(result.headers["Allow"].split(", ")) == {"POST", "OPTIONS"}
  assert json.loads(table.fetch(obj).body)["players"] == []


def test_head_and_options_follow_the_operations_method(
  table: SimpleNamespace,
) -> None:
  obj = create(table)
  for path, allowed in [
    ("", "GET, HEAD, OPTIONS"),
    ("/join", "POST, OPTIONS"),
  ]:
    response = table.fetch(obj, path, "OPTIONS")
    assert response.status == HTTPStatus.OK
    assert response.headers["Allow"] == allowed
  head = table.fetch(obj, method="HEAD")
  assert head.status == HTTPStatus.OK
  assert head.body is None
  assert (
    table.fetch(obj, "/join", "HEAD").status == HTTPStatus.METHOD_NOT_ALLOWED
  )


def test_spectators_see_a_player_withdraw_readiness(
  table: SimpleNamespace,
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  seat = subscribe(table, obj, token)
  spectator = subscribe(table, obj)
  assert len(seat.frames) == 1
  for suffix, ready in (("/ready", True), ("/unready", False)):
    private = seat.frames[-1]
    data = {"turn": private["turn"], "command_id": private["command_id"]}
    before = len(spectator.frames)
    result = table.fetch(obj, suffix, "POST", data=data, token=token)
    assert result.status == HTTPStatus.OK
    view = json.loads(result.body)
    assert view == seat.frames[-1]
    assert view["command_id"] == private["command_id"] + 1
    assert view["revision"] == private["revision"] + 1
    assert view["players"][0]["eligible"]
    assert view["players"][0]["ready"] is ready
    assert spectator.frames[-1]["players"] == view["players"]
    assert spectator.frames[-1]["revision"] == view["revision"]
    assert "command_id" not in spectator.frames[-1]

    # Restoring a nonzero revision must not itself trigger a broadcast.
    obj = table.wake()
    retry = table.fetch(obj, suffix, "POST", data=data, token=token)
    assert retry.status == HTTPStatus.OK
    assert json.loads(retry.body) == view
    assert json.loads(table.fetch(obj, token=token).body) == view
    assert len(spectator.frames) == len(seat.frames) == before + 1


def test_leaving_closes_the_seat_stream_and_updates_spectators(
  table: SimpleNamespace,
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  sit(table, obj, "Bob")
  seat = subscribe(table, obj, token)
  spectator = subscribe(table, obj)

  data = {"turn": 0, "command_id": 0}
  result = table.fetch(obj, "/leave", "POST", data=data, token=token)
  assert result.status == HTTPStatus.OK
  assert seat.close_code == CloseCode.SEAT_EXPIRED
  assert [p["nickname"] for p in spectator.frames[-1]["players"]] == ["Bob"]


@pytest.mark.parametrize("leave", [False, True])
def test_alarms_broadcast_all_in_streets_after_hibernation(
  table: SimpleNamespace, clock: Clock, *, leave: bool
) -> None:
  obj = create(table)
  tokens = [sit(table, obj, name) for name in ("Ada", "Bob")]
  spectator = subscribe(table, obj)
  presence_check = table.storage.setAlarm.await_args.args[0]
  for token in tokens:
    subscribe(table, obj, token)
    data = {"turn": spectator.frames[-1]["turn"], "command_id": 0}
    table.fetch(obj, "/ready", "POST", data=data, token=token)
  for token, move in zip(tokens, ("all_in", "call"), strict=True):
    before = spectator.frames[-1]
    assert not any(p["cards"] for p in before["players"])
    result = table.fetch(
      obj,
      "/action",
      "POST",
      token=token,
      data={"action": move, "turn": before["turn"], "command_id": 1},
    )
    assert result.status == HTTPStatus.OK
  if leave:
    data = {"turn": spectator.frames[-1]["turn"], "command_id": 2}
    for token in tokens:
      result = table.fetch(obj, "/leave", "POST", data=data, token=token)
      assert result.status == HTTPStatus.OK
  for board_size in (0, 3, 4):
    view = spectator.frames[-1]
    assert len(view["board"]) == board_size
    assert view["runout"]
    hands = view["departed_hands"] if leave else view["players"]
    assert len(hands) == len(tokens)
    assert all(p["cards"] for p in hands)
    deadline_ms = table.storage.setAlarm.await_args.args[0]
    assert deadline_ms == (clock.now + 1) * 1000
    clock.now = deadline_ms // 1000
    table.run(table.wake().alarm())
  final = spectator.frames[-1]
  assert not final["runout"]
  assert final["phase"] == "finished"
  assert [len(v["board"]) for v in spectator.frames[-4:]] == [0, 3, 4, 5]
  table.storage.setAlarm.assert_awaited_with(presence_check)
  if leave:
    assert final["players"] == []
    assert final["payouts"]
    assert final["pot"] == len(tokens) * BUY_IN
  else:
    assert sum(p["stack"] for p in final["players"]) == final["pot"]


def test_hibernating_sockets_resume_personalized_updates(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  ada = sit(table, obj, "Ada")
  bob = sit(table, obj, "Bob")
  first = subscribe(table, obj, ada)
  second = subscribe(table, obj, bob)
  spectator = subscribe(table, obj)
  check = table.storage.setAlarm.await_args.args[0] // 1000
  assert clock.now < check < clock.now + SEAT_TIMEOUT
  clock.now = check
  count = len(spectator.frames)
  table.run(table.wake().alarm())
  assert len(spectator.frames) == count
  assert table.storage.setAlarm.await_args.args[0] > check * 1000

  # Hibernation preserves open sockets while replacing the Python object.
  clock.now += 7_200
  resumed = table.wake()
  for token in (ada, bob):
    data = {"turn": spectator.frames[-1]["turn"], "command_id": 0}
    assert (
      table.fetch(resumed, "/ready", "POST", data=data, token=token).status
      == HTTPStatus.OK
    )

  for socket, own_name in [(first, "Ada"), (second, "Bob"), (spectator, None)]:
    view = socket.frames[-1]
    assert view["phase"] == "preflop"
    assert [p["nickname"] for p in view["players"] if p["cards"]] == (
      [own_name] if own_name else []
    )
    assert all(
      len(p["cards"]) == HOLE_CARDS for p in view["players"] if p["cards"]
    )

  # Each token must authorize the same private hand after a second wake.
  restored = table.wake()
  for token, ws in ((ada, first), (bob, second)):
    result = table.fetch(restored, token=token)
    assert json.loads(result.body) == ws.frames[-1]


@pytest.mark.parametrize("missing_close_event", [False, True])
def test_last_socket_starts_grace_period(
  table: SimpleNamespace, clock: Clock, *, missing_close_event: bool
) -> None:
  obj = create(table)
  token = sit(table, obj, "Dee")
  first = subscribe(table, obj, token)
  last = subscribe(table, obj, token)
  watcher = subscribe(table, obj)

  table.storage.setAlarm.reset_mock()
  clock.now += 600
  was_clean = True
  table.run(obj.webSocketClose(first, CloseCode.NORMAL_CLOSURE, "", was_clean))
  check = table.storage.setAlarm.await_args.args[0]
  assert clock.now * 1000 < check < (clock.now + SEAT_TIMEOUT) * 1000
  if missing_close_event:
    table.sockets.remove(last)
    obj = table.wake()
    table.fetch(obj)
  else:
    table.run(obj.webSocketError(last, None))
    assert last.close_code == CloseCode.INTERNAL_ERROR
  # The spectator still needs a presence check during the seat's grace period.
  table.storage.setAlarm.assert_awaited_with(check)

  clock.now += SEAT_TIMEOUT - 1
  assert len(json.loads(table.fetch(obj).body)["players"]) == 1
  table.storage.setAlarm.assert_awaited_with((clock.now + 1) * 1000)
  clock.now += 1
  table.run(obj.alarm())
  assert watcher.frames[-1]["players"] == []
  assert table.fetch(obj, token=token).status == HTTPStatus.UNAUTHORIZED
  clock.now += TABLE_TIMEOUT
  table.run(obj.alarm())
  assert watcher.close_code is None
  assert table.fetch(table.wake()).status == HTTPStatus.OK


@pytest.mark.parametrize("timeout", [UNUSED_TABLE_TIMEOUT, TABLE_TIMEOUT])
def test_last_spectator_starts_expiry_after_hibernation(
  table: SimpleNamespace, clock: Clock, timeout: int
) -> None:
  obj = create(table)
  if timeout == TABLE_TIMEOUT:
    sit(table, obj, "Ada")
  first = subscribe(table, obj)
  last = subscribe(table, obj)
  was_clean = True
  clock.now += SEAT_TIMEOUT + TABLE_TIMEOUT
  table.run(
    table.wake().webSocketClose(first, CloseCode.NORMAL_CLOSURE, "", was_clean)
  )
  assert last.frames[-1]["players"] == []
  clock.now += TABLE_TIMEOUT
  table.run(table.wake().alarm())
  assert last.close_code is None
  assert table.fetch(table.wake()).status == HTTPStatus.OK

  # The known disconnect time takes precedence over an overdue presence check.
  clock.now += TABLE_TIMEOUT
  table.run(
    table.wake().webSocketClose(last, CloseCode.NORMAL_CLOSURE, "", was_clean)
  )
  table.storage.setAlarm.assert_awaited_with((clock.now + timeout) * 1000)
  clock.now += timeout - 1
  assert table.fetch(table.wake()).status == HTTPStatus.OK
  clock.now += 1
  table.run(table.wake().alarm())
  assert table.fetch(table.wake()).status == HTTPStatus.NOT_FOUND


def test_lost_spectator_expires_from_the_original_presence_check(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  subscribe(table, obj)
  check = table.storage.setAlarm.await_args.args[0] // 1000
  assert clock.now < check < clock.now + UNUSED_TABLE_TIMEOUT
  table.sockets.clear()
  clock.now = check + UNUSED_TABLE_TIMEOUT - 1
  assert table.fetch(table.wake()).status == HTTPStatus.OK
  table.storage.setAlarm.assert_awaited_with((clock.now + 1) * 1000)
  clock.now += 1
  table.run(table.wake().alarm())
  assert table.fetch(table.wake()).status == HTTPStatus.NOT_FOUND


def test_late_alarm_after_missing_close_uses_original_check_time(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  subscribe(table, obj, token)
  table.sockets.clear()
  check = table.storage.setAlarm.await_args.args[0] // 1000
  clock.now = check + SEAT_TIMEOUT
  resumed = table.wake()
  table.run(resumed.alarm())
  result = table.fetch(resumed, token=token)
  assert result.status == HTTPStatus.UNAUTHORIZED
  table.storage.setAlarm.assert_awaited_with((clock.now + TABLE_TIMEOUT) * 1000)


def test_surviving_tab_and_observed_close_after_a_delayed_wake(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  dropped = subscribe(table, obj, token)
  surviving = subscribe(table, obj, token)
  table.sockets.remove(dropped)
  clock.now += 2 * SEAT_TIMEOUT
  table.run(table.wake().alarm())
  assert table.storage.setAlarm.await_args.args[0] > clock.now * 1000
  assert len(surviving.frames) == 1

  # The last tab closed at a known time, so an overdue check must not
  # shorten the grace period.
  clock.now += 2 * SEAT_TIMEOUT
  was_clean = True
  table.run(
    table.wake().webSocketClose(
      surviving, CloseCode.NORMAL_CLOSURE, "", was_clean
    )
  )
  table.storage.setAlarm.assert_awaited_with((clock.now + SEAT_TIMEOUT) * 1000)


def test_lost_sockets_cannot_revive_an_abandoned_table(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  subscribe(table, obj, token)
  table.sockets.clear()
  clock.now += 86_400
  result = table.fetch(table.wake(), token=token)
  assert result.status == HTTPStatus.NOT_FOUND
  table.storage.deleteAll.assert_awaited_once_with()


def test_pending_subscriptions_expire_in_order_after_hibernation(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  player = subscribe(table, obj, token)
  presence_check = table.storage.setAlarm.await_args.args[0]
  first = upgrade(table, obj)
  deadline = clock.now + SUBSCRIPTION_TIMEOUT
  table.storage.setAlarm.assert_awaited_with(deadline * 1000)
  clock.now += 1
  second = upgrade(table, table.wake())
  table.storage.setAlarm.assert_awaited_with(deadline * 1000)

  clock.now = deadline
  table.run(table.wake().alarm())
  assert first.close_code == CloseCode.POLICY_VIOLATION
  assert not first.frames
  assert second.close_code is None
  table.storage.setAlarm.assert_awaited_with((deadline + 1) * 1000)

  table.run(table.wake().webSocketMessage(second, "{}"))
  table.storage.setAlarm.assert_awaited_with(presence_check)
  clock.now = presence_check // 1000
  table.run(table.wake().alarm())
  assert second.close_code is None
  assert second.frames[-1]["me"] is None
  assert player.close_code is None
  assert len(player.frames) == 1


def test_late_subscription_cannot_renew_a_seat_before_the_alarm(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  token = sit(table, obj, "Ada")
  seat_deadline = clock.now + SEAT_TIMEOUT
  pending = upgrade(table, obj)
  clock.now += SUBSCRIPTION_TIMEOUT
  message = json.dumps({"token": token})
  table.run(table.wake().webSocketMessage(pending, message))
  assert pending.close_code == CloseCode.POLICY_VIOLATION
  assert not pending.frames
  table.storage.setAlarm.assert_awaited_with(seat_deadline * 1000)


def test_pending_subscription_does_not_delay_table_expiry(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  pending = upgrade(table, obj)
  table.storage.setAlarm.assert_awaited_with((clock.now + 1) * 1000)
  clock.now += 1
  table.run(table.wake().alarm())
  assert pending.close_code == CloseCode.TABLE_NOT_FOUND
  assert not pending.frames
  table.storage.deleteAll.assert_awaited_once_with()


@pytest.mark.parametrize(
  ("subscription", "code"),
  [(b"{}", 1008), ('{"token":"unrecognized"}', 4401)],
)
def test_invalid_subscription_never_receives_a_view(
  table: SimpleNamespace, subscription: str | bytes, code: int
) -> None:
  obj = create(table)
  expiry = table.storage.setAlarm.await_args.args[0]
  ws = upgrade(table, obj)
  table.run(obj.webSocketMessage(ws, subscription))
  assert ws.close_code == code
  assert ws.frames == []
  table.storage.setAlarm.assert_awaited_with(expiry)


def test_slow_join_cannot_claim_seat_after_code_reuse(
  table: SimpleNamespace, clock: Clock
) -> None:
  obj = create(table)
  request = worker_request(
    f"{TABLE_PATH}/join", "POST", data={"nickname": "Late"}
  )
  reader = request.body.getReader()
  read_chunk = reader.read

  async def expire_during_read() -> SimpleNamespace:
    clock.now += 3_600
    await obj.alarm()
    assert (await obj.fetch(create_request())).status == HTTPStatus.CREATED
    reader.read = read_chunk
    return await read_chunk()

  reader.read = expire_during_read
  assert table.run(obj.fetch(request)).status == HTTPStatus.NOT_FOUND
  assert json.loads(table.fetch(obj).body)["players"] == []


@pytest.mark.parametrize(
  ("results", "status"),
  [([409, 201], 201), ([409] * 10, 503), ([500], 503)],
)
def test_router_retries_only_code_collisions(
  table: SimpleNamespace,
  worker: ModuleType,
  monkeypatch: pytest.MonkeyPatch,
  results: list[int],
  status: int,
) -> None:
  codes = [str(40_000_000 + i) for i in range(len(results))]
  monkeypatch.setattr(worker, "new_table_code", iter(codes).__next__)
  stubs = [
    SimpleNamespace(fetch=AsyncMock(return_value=SimpleNamespace(status=s)))
    for s in results
  ]
  lookup = Mock(side_effect=stubs)
  monkeypatch.setattr(table.router.env.ROOM, "getByName", lookup)
  response = _allocate(table)

  assert response.status == status
  assert lookup.call_args_list == [call(code) for code in codes]
  for stub in stubs:
    stub.fetch.assert_awaited_once()
    assert stub.fetch.await_args.args[0].startswith("https://room/create/")
  if status == HTTPStatus.CREATED:
    assert json.loads(response.body) == {"code": codes[-1]}


def test_router_forwards_only_valid_table_routes(worker: ModuleType) -> None:
  stub = SimpleNamespace(fetch=AsyncMock())
  lookup = Mock(return_value=stub)
  router = worker.Default(
    None, SimpleNamespace(ROOM=SimpleNamespace(getByName=lookup))
  )
  request = worker_request(
    "/api/tables/65432109/join", "POST", data={"nickname": "Lynn"}
  )
  assert asyncio.run(router.fetch(request)) is stub.fetch.return_value
  lookup.assert_called_once_with("65432109")
  stub.fetch.assert_awaited_once_with(request)

  for path in (
    "01234567",
    "1234",
    "65432109/",
    "65432109/table",
    "65432109/create",
    "65432109/extra/join",
  ):
    response = asyncio.run(router.fetch(worker_request("/api/tables/" + path)))
    assert response.status == HTTPStatus.NOT_FOUND
  assert lookup.call_count == 1
