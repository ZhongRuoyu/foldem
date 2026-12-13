# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Exercise the native cardroom's HTTP API and live seat lifecycle."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import ExitStack, contextmanager
from http import HTTPStatus
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from httpx2 import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from foldem import create_app, server
from foldem.room import (
  MAX_BODY_BYTES,
  SEAT_TIMEOUT,
  SUBSCRIPTION_TIMEOUT,
  TABLE_TIMEOUT,
  UNUSED_TABLE_TIMEOUT,
  CloseCode,
)

if TYPE_CHECKING:
  from collections.abc import AsyncIterator, Generator

  from httpx2 import Response
  from starlette.testclient import WebSocketTestSession
  from starlette.types import Message

  from .conftest import Clock

_ActiveHand = tuple[str, dict[str, dict[str, str]]]


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
  """Run one isolated cardroom and its lifespan on a single event loop."""
  with TestClient(create_app()) as client:
    yield client


@pytest.fixture(name="clock")
def server_clock(
  client: TestClient, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> Clock:
  """Advance room deadlines and the server's event loop together."""
  monkeypatch.setattr(server, "time", clock)
  assert client.portal is not None
  loop = client.portal.call(asyncio.get_running_loop)
  monkeypatch.setattr(loop, "time", clock.time)
  return clock


def _json(response: Response) -> dict:
  """Return the JSON object expected in every API response."""
  body = response.json()
  assert isinstance(body, dict)
  return body


def _create(client: TestClient) -> str:
  response = client.post("/api/tables", json={})
  assert response.status_code == HTTPStatus.CREATED
  code = _json(response)["code"]
  assert re.fullmatch(r"[0-9]{8}", code)
  return f"/api/tables/{code}"


def _join(
  client: TestClient, url: str, name: str
) -> tuple[str, dict[str, str]]:
  response = client.post(f"{url}/join", json={"nickname": name})
  assert response.status_code == HTTPStatus.CREATED
  seat = _json(response)
  return seat["table"]["me"], {"Authorization": "Bearer " + seat["token"]}


@pytest.mark.parametrize(
  ("content_type", "body", "status"),
  [
    ("text/plain", "{}", 415),
    ("application/json", "{", 400),
    ("application/json", "[]", 400),
    ("application/json", "null", 400),
    ("application/json", '{"name":"' + "a" * 4096 + '"}', 413),
  ],
  ids=["wrong-media-type", "invalid-json", "array", "null", "over-limit"],
)
def test_posts_require_a_size_limited_json_object(
  client: TestClient, content_type: str, body: str, status: int
) -> None:
  url = _create(client)
  for path in ("/api/tables", f"{url}/join"):
    response = client.post(
      path, content=body, headers={"Content-Type": content_type}
    )
    assert response.status_code == status
    assert isinstance(_json(response)["error"], str)
  assert _json(client.get(url))["players"] == []


def test_static_client_and_api_errors_have_response_headers(
  client: TestClient,
) -> None:
  url = _create(client)
  for method in ("GET", "DELETE"):
    wrong_method = client.request(method, f"{url}/join")
    assert wrong_method.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert "POST" in wrong_method.headers["Allow"]
    assert _json(wrong_method)["error"]

  home = client.get("/")
  assert home.status_code == HTTPStatus.OK
  assert home.headers["Content-Type"].startswith("text/html")
  assert b"Texas Hold'em" in home.content
  script = client.get("/app.js")
  assert script.status_code == HTTPStatus.OK
  for response in (home, script, wrong_method, client.get(url)):
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_native_and_cloudflare_clients_share_the_content_security_policy(
  client: TestClient,
) -> None:
  policy = client.get("/").headers["Content-Security-Policy"]
  assert set(policy.split("; ")) == {
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self'",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
  }
  # Cloudflare serves the HTML directly, bypassing the Worker.
  headers = Path(server.__file__).with_name("static") / "_headers"
  lines = headers.read_text(encoding="ascii").splitlines()
  block = lines[lines.index("/*") + 1 :]
  rule = takewhile(lambda line: line.startswith(" "), block)
  assert f"  Content-Security-Policy: {policy}" in rule


def test_head_and_options_follow_the_operations_method(
  client: TestClient,
) -> None:
  url = _create(client)
  for path, allowed in [
    (url, "GET, HEAD, OPTIONS"),
    (f"{url}/join", "POST, OPTIONS"),
  ]:
    response = client.options(path)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["Allow"] == allowed
  head = client.head(url)
  assert head.status_code == HTTPStatus.OK
  assert not head.content
  assert client.head(f"{url}/join").status_code == HTTPStatus.METHOD_NOT_ALLOWED


def test_server_shutdown_releases_in_memory_tables() -> None:
  app = create_app()
  with TestClient(app) as client:
    url = _create(client)
    _join(client, url, "Ada")
  with TestClient(app) as restarted:
    assert restarted.get(url).status_code == HTTPStatus.NOT_FOUND


def test_ws_requires_an_existing_room_and_an_upgrade(
  client: TestClient,
) -> None:
  missing = "/api/tables/12345678"
  for path in (missing, f"{missing}/ws"):
    assert client.get(path).status_code == HTTPStatus.NOT_FOUND
  url = _create(client)
  response = client.get(f"{url}/ws")
  assert response.status_code == HTTPStatus.UPGRADE_REQUIRED
  assert "upgrade" in _json(response)["error"].lower()


def test_code_collisions_preserve_the_reserved_room(
  client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
  first, second = "30725168", "84276195"
  draws = iter([first, first, second])
  monkeypatch.setattr(server, "new_table_code", lambda: next(draws))
  original = _create(client)
  _join(client, original, "North")
  other = _create(client)
  assert original != other
  assert _json(client.get(other))["players"] == []

  monkeypatch.setattr(server, "new_table_code", lambda: first)
  assert (
    client.post("/api/tables", json={}).status_code
    == HTTPStatus.SERVICE_UNAVAILABLE
  )
  players = _json(client.get(original))["players"]
  assert [p["nickname"] for p in players] == ["North"]


def test_authorization_is_secret_and_specific_to_one_table(
  client: TestClient,
) -> None:
  first, second = _create(client), _create(client)
  player, headers = _join(client, first, "River")
  response = client.get(second, headers=headers)
  assert response.status_code == HTTPStatus.UNAUTHORIZED
  for authorization in ("Basic guest", "Bearer " + player):
    response = client.get(first, headers={"Authorization": authorization})
    assert response.status_code == HTTPStatus.UNAUTHORIZED
  for operation in ("ready", "unready", "action", "leave"):
    assert (
      client.post(f"{first}/{operation}", json={}).status_code
      == HTTPStatus.UNAUTHORIZED
    )

  response = client.post(
    f"{first}/join", headers=headers, json={"nickname": "Another"}
  )
  assert response.status_code == HTTPStatus.CONFLICT
  public = _json(client.get(first))
  assert public["me"] is None
  assert [seat["id"] for seat in public["players"]] == [player]


def _deal(client: TestClient) -> _ActiveHand:
  """Open a heads-up hand and retain the credentials for each seat."""
  url = _create(client)
  headers = dict(_join(client, url, name) for name in ("Moss", "Birch"))
  for auth in headers.values():
    response = client.post(
      f"{url}/ready", headers=auth, json={"turn": 0, "command_id": 0}
    )
    assert response.status_code == HTTPStatus.OK
  return url, headers


@pytest.mark.parametrize(
  "turn", [{}, {"turn": True}, {"turn": 1.0}, {"turn": "1"}, {"turn": -1}]
)
def test_action_requires_a_nonnegative_integer_turn(
  client: TestClient, turn: dict[str, object]
) -> None:
  url, headers = _deal(client)
  before = _json(client.get(url))
  actor = headers[before["actor"]]
  response = client.post(
    f"{url}/action",
    headers=actor,
    json={"action": "fold", "command_id": 1, **turn},
  )
  assert response.status_code == HTTPStatus.BAD_REQUEST
  assert _json(client.get(url)) == before


def test_only_the_owner_can_show_an_uncontested_hand_before_the_next_deal(
  client: TestClient,
) -> None:
  url, headers = _deal(client)
  opening = _json(client.get(url))
  folder = headers[opening["actor"]]
  fold = {"turn": opening["turn"], "command_id": 1, "action": "fold"}
  end = _json(client.post(f"{url}/action", json=fold, headers=folder))
  winner = headers[end["payouts"][0]["id"]]
  show = {"turn": end["turn"], "command_id": 1, "action": "show"}
  for auth, move, status in (
    ({}, show, HTTPStatus.UNAUTHORIZED),
    (folder, {**show, "command_id": end["command_id"]}, HTTPStatus.BAD_REQUEST),
  ):
    assert (
      client.post(f"{url}/action", json=move, headers=auth).status_code
      == status
    )
  public = _json(client.get(url))
  assert not any(p["cards"] for p in public["players"])
  private = _json(client.get(url, headers=winner))
  assert private["legal"]["show"]
  first = client.post(f"{url}/action", json=show, headers=winner)
  assert first.status_code == HTTPStatus.OK
  retry = client.post(f"{url}/action", json=show, headers=winner)
  assert retry.status_code == HTTPStatus.OK
  assert _json(retry) == _json(first)
  revealed = _json(client.get(url))
  assert revealed["players"] == [
    {**p, "tabled": p["id"] == private["me"]} for p in private["players"]
  ]
  assert revealed["payouts"] == end["payouts"]
  for auth in headers.values():
    data = {"turn": end["turn"], "command_id": 2}
    assert (
      client.post(f"{url}/ready", json=data, headers=auth).status_code
      == HTTPStatus.OK
    )
  assert (
    client.post(f"{url}/action", json=show, headers=winner).status_code
    == HTTPStatus.CONFLICT
  )
  assert not any(p["cards"] for p in _json(client.get(url))["players"])


def test_never_occupied_table_expires_after_five_minutes(
  client: TestClient, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(server, "new_table_code", lambda: "40958217")
  url = _create(client)
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  assert client.get(url).status_code == HTTPStatus.OK
  clock.now += 1
  assert client.get(url).status_code == HTTPStatus.NOT_FOUND
  assert _create(client) == url


def test_late_lookup_does_not_extend_an_abandoned_rooms_lifetime(
  client: TestClient, clock: Clock
) -> None:
  url = _create(client)
  _join(client, url, "Guest")
  clock.now += 300 + 3600
  assert client.get(url).status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("suffix", [b'"Late"}', b"invalid"])
def test_slow_join_cannot_claim_a_seat_after_code_reuse(
  client: TestClient,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
  suffix: bytes,
) -> None:
  monkeypatch.setattr(server, "new_table_code", lambda: "40958217")
  url = _create(client)

  async def join() -> Response:
    # Deliver separate ASGI body events on the live cardroom's event loop.
    async with AsyncClient(
      transport=ASGITransport(app=client.app), base_url=client.base_url
    ) as http:

      async def chunks() -> AsyncIterator[bytes]:
        yield b'{"nickname":'
        clock.now += UNUSED_TABLE_TIMEOUT
        replacement = await http.post("/api/tables", json={})
        assert _json(replacement)["code"] == "40958217"
        yield suffix

      return await http.post(
        f"{url}/join",
        content=chunks(),
        headers={"Content-Type": "application/json"},
      )

  assert client.portal is not None
  assert client.portal.call(join).status_code == HTTPStatus.NOT_FOUND
  assert _json(client.get(url))["players"] == []


@contextmanager
def _subscribe(
  client: TestClient, url: str, headers: dict[str, str] | None = None
) -> Generator[WebSocketTestSession, None, None]:
  """Subscribe as a spectator or the owner of a seat."""
  with client.websocket_connect(f"{url}/ws") as ws:
    data = {}
    if headers:
      data["token"] = headers["Authorization"].removeprefix("Bearer ")
    ws.send_json(data)
    yield ws


def _expect_close(ws: WebSocketTestSession, code: CloseCode) -> None:
  """Check that the server closes the stream without sending another view."""
  with pytest.raises(WebSocketDisconnect) as closed:
    ws.receive_json()
  assert closed.value.code == code


def test_http_remains_available_with_many_open_streams(
  client: TestClient,
) -> None:
  first = _create(client)
  second, headers = _deal(client)
  opening = _json(client.get(second))
  with ExitStack() as stack:
    # Open enough streams to fill the former 16-thread server.
    for _ in range(16):
      viewer = stack.enter_context(_subscribe(client, first))
      assert viewer.receive_json() == _json(client.get(first))
    with client.websocket_connect(f"{first}/ws"):
      result = client.post(
        f"{second}/action",
        headers=headers[opening["actor"]],
        json={"turn": opening["turn"], "command_id": 1, "action": "fold"},
      )
      assert result.status_code == HTTPStatus.OK
      assert _json(result)["phase"] == "finished"


def test_leaving_closes_the_seat_stream_and_updates_spectators(
  client: TestClient,
) -> None:
  url, seats = _deal(client)
  opening = _json(client.get(url))
  actor = opening["actor"]
  headers = seats[actor]
  with (
    _subscribe(client, url, headers) as player,
    _subscribe(client, url) as spectator,
  ):
    assert player.receive_json() == _json(client.get(url, headers=headers))
    assert spectator.receive_json() == opening
    move = {"turn": opening["turn"], "command_id": 1, "action": "call"}
    result = client.post(f"{url}/action", headers=headers, json=move)
    assert result.status_code == HTTPStatus.OK
    view = _json(result)
    assert player.receive_json() == view
    assert spectator.receive_json() == _json(client.get(url))

    # Retrying the same move must not queue a second copy before the leave.
    retry = client.post(f"{url}/action", headers=headers, json=move)
    assert _json(retry) == view
    data = {"turn": view["turn"], "command_id": view["command_id"]}
    left = client.post(f"{url}/leave", headers=headers, json=data)
    assert left.status_code == HTTPStatus.OK
    _expect_close(player, CloseCode.SEAT_EXPIRED)
    view = spectator.receive_json()
    assert view == _json(left)
    assert actor not in [p["id"] for p in view["players"]]


@pytest.mark.parametrize("seats_empty", [False, True])
def test_spectator_stream_deals_all_in_streets_without_further_requests(
  client: TestClient, clock: Clock, *, seats_empty: bool
) -> None:
  url, seats = _deal(client)
  view = _json(client.get(url))
  for move in ("all_in", "call"):
    result = client.post(
      f"{url}/action",
      headers=seats[view["actor"]],
      json={"turn": view["turn"], "command_id": 1, "action": move},
    )
    assert result.status_code == HTTPStatus.OK
    view = _json(result)
  if seats_empty:
    data = {"turn": view["turn"], "command_id": 2}
    for headers in seats.values():
      left = client.post(f"{url}/leave", headers=headers, json=data)
      assert left.status_code == HTTPStatus.OK

  with _subscribe(client, url) as spectator:
    for board_size in (0, 3, 4, 5):
      if board_size:
        clock.now += 1
      view = spectator.receive_json()
      assert len(view["board"]) == board_size
      hands = view["departed_hands"] if seats_empty else view["players"]
      assert len(hands) == len(seats)
      assert all(p["cards"] for p in hands)
    assert view["phase"] == "finished"
    assert view["payouts"]


def test_only_the_last_socket_starts_the_reconnect_grace_period(
  client: TestClient,
  clock: Clock,
) -> None:
  url = _create(client)
  player, headers = _join(client, url, "Tabs")
  _join(client, url, "Idle")
  with _subscribe(client, url, headers) as first:
    with _subscribe(client, url, headers) as second:
      assert first.receive_json()["me"] == second.receive_json()["me"] == player
      clock.now += SEAT_TIMEOUT
      view = first.receive_json()
      assert second.receive_json() == view
      assert [p["id"] for p in view["players"]] == [player]
    clock.now += 2 * SEAT_TIMEOUT
    assert [p["id"] for p in _json(client.get(url))["players"]] == [player]

  clock.now += SEAT_TIMEOUT - 1
  assert _json(client.get(url))["players"]
  clock.now += 1
  assert _json(client.get(url))["players"] == []


def test_abnormal_disconnect_starts_the_reconnect_grace_period(
  client: TestClient,
  clock: Clock,
) -> None:
  url = _create(client)
  player, headers = _join(client, url, "Silent")
  with _subscribe(client, url, headers) as seat:
    assert seat.receive_json()["me"] == player
    clock.now += SEAT_TIMEOUT
    seat.close(CloseCode.ABNORMAL_CLOSURE)
  clock.now += SEAT_TIMEOUT - 1
  assert _json(client.get(url))["players"]
  clock.now += 1
  assert _json(client.get(url))["players"] == []


@pytest.mark.parametrize("disconnect", [True, False])
def test_stalled_socket_releases_its_seat_after_the_grace_period(
  client: TestClient,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
  *,
  disconnect: bool,
) -> None:
  """A disconnect interrupts a stuck write even before the write timeout."""
  monkeypatch.setattr(server, "_WRITE_TIMEOUT", 2)
  url = _create(client)
  player, headers = _join(client, url, "Slow")
  token = headers["Authorization"].removeprefix("Bearer ")
  incoming: asyncio.Queue[Message] = asyncio.Queue()
  incoming.put_nowait({"type": "websocket.connect"})
  incoming.put_nowait(
    {"type": "websocket.receive", "text": json.dumps({"token": token})}
  )
  closed = []

  async def send(message: Message) -> None:
    if message["type"] == "websocket.send":
      if disconnect:
        clock.now += 1
        incoming.put_nowait({"type": "websocket.disconnect", "code": 1006})
      else:
        clock.now += 2
      await asyncio.Future()
    elif message["type"] == "websocket.close":
      closed.append(message["code"])

  assert client.portal is not None
  scope = {"type": "websocket", "path": f"{url}/ws"}
  stream = client.portal.start_task_soon(client.app, scope, incoming.get, send)
  try:
    stream.result(timeout=2)
  finally:
    stream.cancel()
  assert closed == ([] if disconnect else [CloseCode.INTERNAL_ERROR])
  clock.now += SEAT_TIMEOUT - 1
  assert _json(client.get(url))["players"][0]["id"] == player
  clock.now += 1
  assert _json(client.get(url))["players"] == []


@pytest.mark.parametrize("timeout", [UNUSED_TABLE_TIMEOUT, TABLE_TIMEOUT])
def test_only_the_last_spectator_starts_table_expiry(
  client: TestClient, clock: Clock, timeout: int
) -> None:
  url = _create(client)
  if timeout == TABLE_TIMEOUT:
    _join(client, url, "Guest")
  with _subscribe(client, url) as first:
    assert first.receive_json()["me"] is None
    with _subscribe(client, url) as second:
      assert second.receive_json()["me"] is None
      clock.now += SEAT_TIMEOUT + TABLE_TIMEOUT
      assert _json(client.get(url))["players"] == []
    clock.now += TABLE_TIMEOUT
    assert client.get(url).status_code == HTTPStatus.OK
  clock.now += timeout - 1
  assert client.get(url).status_code == HTTPStatus.OK
  clock.now += 1
  assert client.get(url).status_code == HTTPStatus.NOT_FOUND


def test_subscription_timeout_closes_silent_peers(
  client: TestClient, clock: Clock
) -> None:
  url = _create(client)
  with client.websocket_connect(f"{url}/ws") as ws:
    clock.now += SUBSCRIPTION_TIMEOUT
    _expect_close(ws, CloseCode.POLICY_VIOLATION)


def test_pending_subscription_cannot_follow_a_reused_code(
  client: TestClient, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(server, "new_table_code", lambda: "40958217")
  url = _create(client)
  clock.now += UNUSED_TABLE_TIMEOUT - 1
  with client.websocket_connect(f"{url}/ws") as ws:
    clock.now += 1
    assert _create(client) == url
    ws.send_json({})
    _expect_close(ws, CloseCode.TABLE_NOT_FOUND)


def test_websocket_rejects_unknown_rooms_and_extra_messages(
  client: TestClient,
) -> None:
  with client.websocket_connect("/api/tables/12345678/ws") as missing:
    _expect_close(missing, CloseCode.TABLE_NOT_FOUND)
  url = _create(client)
  with _subscribe(client, url) as ws:
    assert ws.receive_json()["me"] is None
    ws.send_json({})
    _expect_close(ws, CloseCode.POLICY_VIOLATION)


@pytest.mark.parametrize(
  ("message", "code"),
  [
    (b"{}", CloseCode.POLICY_VIOLATION),
    ('{"token":"unused"}', CloseCode.SEAT_EXPIRED),
    (" " * MAX_BODY_BYTES + "{}", CloseCode.POLICY_VIOLATION),
  ],
  ids=["binary-subscription", "unknown-seat", "oversized-subscription"],
)
def test_invalid_streams_close_without_a_view(
  client: TestClient, message: str | bytes, code: CloseCode
) -> None:
  url = _create(client)
  with client.websocket_connect(f"{url}/ws") as ws:
    if isinstance(message, str):
      ws.send_text(message)
    else:
      ws.send_bytes(message)
    _expect_close(ws, code)
