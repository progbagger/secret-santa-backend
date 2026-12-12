from random import Random

import pytest
from hamcrest import assert_that, equal_to

from secret_santa_backend.services.draw import (
    InvalidAssignmentsError,
    NotEnoughParticipantsError,
    build_assignments,
    validate_assignments,
)


@pytest.mark.parametrize("size", [2, 3, 5, 12, 100])
def test_draw_assigns_each_participant_to_exactly_one_different_participant(size: int) -> None:
    # arrange
    participants = tuple(range(100, 100 + size))

    # act
    proposed = build_assignments(participants=participants, randbelow=Random(size).randrange)

    # assert
    assert_that(set(proposed), equal_to(set(participants)))
    assert_that(set(proposed.values()), equal_to(set(participants)))
    assert all(giver != recipient for giver, recipient in proposed.items())
    validate_assignments(participants=participants, proposed=proposed)


@pytest.mark.parametrize("participants", [(), (5,)], ids=["empty", "one-member"])
def test_draw_rejects_too_small_a_roster(participants: tuple[int, ...]) -> None:
    # act & assert
    with pytest.raises(NotEnoughParticipantsError):
        build_assignments(participants=participants, randbelow=Random(42).randrange)


@pytest.mark.parametrize(
    "proposed",
    [
        {1: 2, 2: 1},
        {1: 2, 2: 1, 4: 3},
        {1: 2, 2: 1, 3: 4},
        {1: 2, 2: 1, 3: 1},
        {1: 1, 2: 3, 3: 2},
    ],
    ids=["incomplete", "unknown-giver", "unknown-recipient", "duplicate-recipient", "self-assignment"],
)
def test_validation_rejects_incomplete_or_invalid_pairs(proposed: dict[int, int]) -> None:
    # arrange
    participants = (1, 2, 3)

    # act & assert
    with pytest.raises(InvalidAssignmentsError):
        validate_assignments(participants=participants, proposed=proposed)
