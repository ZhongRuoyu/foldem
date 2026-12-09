# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Tests for the poker engine and its HTTP and WebSocket backends."""

DECK = tuple(rank + suit for rank in "23456789TJQKA" for suit in "cdhs")
