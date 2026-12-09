# Copyright (c) 2026 Ruoyu Zhong
# SPDX-License-Identifier: MIT

"""Poker hands compared by category, then by the deciding cards."""

import itertools
from random import Random

import pytest

from foldem import cards
from foldem.cards import HandCategory, hand_type, new_deck, rank_hand


def test_each_new_deck_is_shuffled_and_contains_one_of_every_card(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  # A fixed seed makes the shuffle assertion reproducible.
  rng = Random(52)  # noqa: S311
  monkeypatch.setattr(cards, "SystemRandom", lambda: rng)
  expected = {r + s for r in "23456789TJQKA" for s in "cdhs"}
  first, second = new_deck(), new_deck()
  assert len(first) == len(second) == len(expected)
  assert set(first) == set(second) == expected
  assert first != second
  first.pop()
  assert len(second) == len(expected)


# Each hand beats the previous one, including the lowest possible straight.
HANDS = [
  ("High card", "Ac Ks 9c 7s 3h"),
  ("One pair", "2c 2d 6c 8h Ts"),
  ("Two pair", "2c 2d 3c 3h 4s"),
  ("Three of a kind", "2c 2d 2s 3h 4s"),
  ("Straight", "Ac 2s 3d 4d 5h"),
  ("Flush", "2s 4s 6s 8s Ts"),
  ("Full house", "2h 2s 2d 3c 3s"),
  ("Four of a kind", "2h 2s 2d 2c 3s"),
  ("Straight flush", "Ac 2c 3c 4c 5c"),
  ("Royal flush", "Th Jh Qh Kh Ah"),
]


@pytest.mark.parametrize(("name", "cards"), HANDS, ids=[h[0] for h in HANDS])
def test_hand_categories(name: str, cards: str) -> None:
  assert hand_type(cards.split()) == name


def test_category_order() -> None:
  ranks = [rank_hand(cards.split()) for _, cards in HANDS]
  assert all(a < b for a, b in itertools.pairwise(ranks))
  # A royal flush is an ace-high straight flush in the ranking tuple.
  assert [rank[0] for rank in ranks] == [
    *HandCategory,
    HandCategory.STRAIGHT_FLUSH,
  ]


@pytest.mark.parametrize(
  ("better", "worse"),
  [
    ("Ah Jh 9s 6s 4c", "Ac Jc 9c 6d 3c"),  # Last kicker.
    ("2h 2d As 9c 8c", "2s 2c Ad 9h 7h"),
    ("Qh Qc 9d 9s 3h", "Qs Qd 8h 8c Ah"),  # Lower pair before kicker.
    ("Qh Qc 9d 9s 3h", "Qs Qd 9h 9c 2h"),
    ("7h 7s 7d 9c 3h", "7c 7s 7h 9h 2c"),
    ("2c 3s 4h 5c 6d", "As 2c 3s 4h 5c"),
    ("As Js 7s 6s 5s", "Ah Jh 7h 6h 4h"),
    ("3c 3h 3d 2h 2s", "2h 2s 2d Ah Ac"),  # Trips before pair.
    ("3c 3h 3d 5h 5s", "3c 3h 3d 4h 4s"),
    ("5h 5s 5d 5c Kd", "5h 5s 5d 5c Qh"),
  ],
)
def test_first_differing_rank_decides_the_winner(
  better: str, worse: str
) -> None:
  assert rank_hand(better.split()) > rank_hand(worse.split())


@pytest.mark.parametrize(
  ("dealt", "best"),
  [
    ("4h Kh 4d Kd 4s Ks 2c", "Ks Kh Kd 4d 4s"),
    ("Ac Ah 5h 5d 9s 9c 3h", "Ac Ah 9s 9c 5h"),
    ("As Js 9s 6s 3s 2s Qd", "As Js 9s 6s 3s"),
    ("2s 3s 4s 5s Qs 6c", "Qs 5s 4s 3s 2s"),  # Flush and separate straight.
    ("Ac 2h 3c 4s 5d 6c 7d", "3c 4s 5d 6c 7d"),
  ],
)
def test_best_five_from_a_longer_hand(dealt: str, best: str) -> None:
  assert rank_hand(reversed(dealt.split())) == rank_hand(best.split())


def test_playing_the_board_splits_even_with_different_hole_cards() -> None:
  board = ["9h", "Tc", "Js", "Qs", "Kd"]
  assert rank_hand([*board, "3c", "3d"]) == rank_hand([*board, "2c", "7s"])


@pytest.mark.parametrize(
  ("hole", "name"),
  [
    ("8c 8h", "One pair"),
    ("Ah Kh", "High card"),
  ],
)
def test_preflop_hand_type(hole: str, name: str) -> None:
  assert hand_type(hole.split()) == name


@pytest.mark.parametrize(
  ("cards", "error"),
  [
    ("Ac 2c 3c 4c", "five to seven distinct cards"),
    ("Ac 2c 3c 4c 5c 6c 7c 8c", "five to seven distinct cards"),
    ("Ac 2c 3c 4c Ac", "five to seven distinct cards"),
    ("Ac 2c 3c 4c 1c", "Unknown card"),
  ],
)
def test_invalid_showdown_hand(cards: str, error: str) -> None:
  with pytest.raises(ValueError, match=error):
    rank_hand(cards.split())


@pytest.mark.parametrize("cards", [("Ac", "Ac"), ("Ac", "Az"), ("Ac", [])])
def test_invalid_hole_cards(cards: tuple[str, object]) -> None:
  with pytest.raises(ValueError, match="two distinct deck cards"):
    # Exercise runtime validation of callers that supply non-string cards.
    hand_type(cards)  # ty: ignore[invalid-argument-type]
