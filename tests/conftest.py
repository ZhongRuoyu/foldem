# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Fixtures shared by the in-process cardroom tests."""

import pytest

from foldem import room

pytest_plugins = ("tests.worker_runtime",)


class Clock:
  """Supply a timestamp that tests can advance without sleeping."""

  def __init__(self) -> None:
    self.now = 100_000
    """Simulated Unix time in seconds."""

  def time(self) -> int:
    """Return the current simulated Unix timestamp."""
    return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  """Control room deadlines and the runout clock without delaying tests."""
  clock = Clock()
  monkeypatch.setattr(room, "time", clock)
  return clock
