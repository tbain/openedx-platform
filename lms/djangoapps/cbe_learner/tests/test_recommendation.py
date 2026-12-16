"""Tests for the recommended next action rules, which need no course and no database."""
from datetime import UTC, datetime

import pytest

from lms.djangoapps.cbe_learner.recommendation import (
    Candidate,
    NextActionReason,
    choose_candidate,
    classify_candidate,
)

EARLIER_DUE_DATE = datetime(2030, 1, 1, tzinfo=UTC)
LATER_DUE_DATE = datetime(2030, 2, 1, tzinfo=UTC)

# The four answers of the submission-state check, in this order:
# accepts_learner_work, attempted, all_learner_work_done, all_scored.
CONTINUE = (True, True, False, False)
RETAKE = (True, True, True, True)
RESET_RETAKE = (True, False, False, False)  # staff reset: nothing attempted since, but a status remains
NEW = (True, False, False, False)
AWAITING_GRADING = (True, True, True, False)


def _make_candidate(
    subsection_key="subsection", answers=NEW, *, due_date=None, has_status_on_remaining_criterion=False,
    score_is_hidden=False,
) -> Candidate:
    """Build a candidate; ``answers`` is its (accepts, attempted, all work done, all scored) answers."""
    accepts, attempted, done, scored = answers
    return Candidate(
        subsection_key=subsection_key,
        due_date=due_date,
        accepts_learner_work=accepts,
        attempted=attempted,
        all_learner_work_done=done,
        all_scored=scored,
        has_status_on_remaining_criterion=has_status_on_remaining_criterion,
        score_is_hidden=score_is_hidden,
    )


@pytest.mark.parametrize(
    ("answers", "has_status_on_remaining_criterion", "score_is_hidden", "expected"),
    [
        pytest.param(CONTINUE, False, False, NextActionReason.CONTINUE_AVAILABLE, id="continue"),
        pytest.param(
            (None, True, False, None), False, False, NextActionReason.CONTINUE_AVAILABLE,
            id="continue, accepts unknown",
        ),
        pytest.param((False, True, False, False), False, False, None, id="continue, accepts no work"),
        pytest.param(CONTINUE, True, True, NextActionReason.CONTINUE_AVAILABLE, id="continue, score hidden"),
        pytest.param(
            (True, True, False, True), True, False, NextActionReason.CONTINUE_AVAILABLE, id="continue beats retake",
        ),
        pytest.param(RETAKE, True, False, NextActionReason.RETRY_AVAILABLE, id="retake"),
        pytest.param(RETAKE, False, False, NextActionReason.RETRY_AVAILABLE, id="retake, no status row"),
        pytest.param((None, True, True, True), True, False, None, id="retake, accepts unknown"),
        pytest.param((False, True, True, True), True, False, None, id="retake, attempts used up"),
        pytest.param(RETAKE, True, True, None, id="retake, score hidden"),
        pytest.param(RESET_RETAKE, True, False, NextActionReason.RETRY_AVAILABLE, id="reset retake"),
        pytest.param(RESET_RETAKE, True, True, None, id="reset retake, score hidden"),
        pytest.param((None, False, False, False), True, False, None, id="reset retake, accepts unknown"),
        pytest.param(NEW, False, False, NextActionReason.NOT_STARTED, id="new attempt"),
        pytest.param(
            (None, False, False, False), False, False, NextActionReason.NOT_STARTED, id="new attempt, accepts unknown",
        ),
        pytest.param((False, False, False, False), False, False, None, id="new attempt, accepts no work"),
        pytest.param(NEW, False, True, NextActionReason.NOT_STARTED, id="new attempt, score hidden"),
        pytest.param(AWAITING_GRADING, False, False, None, id="awaiting grading"),
        pytest.param((True, None, None, None), False, False, None, id="attempted unknown"),
        pytest.param((True, True, None, None), False, False, None, id="own work and scoring unknown"),
    ],
)
def test_classify_candidate(answers, has_status_on_remaining_criterion, score_is_hidden, expected):
    candidate = _make_candidate(
        answers=answers,
        has_status_on_remaining_criterion=has_status_on_remaining_criterion,
        score_is_hidden=score_is_hidden,
    )

    assert classify_candidate(candidate) == expected


def _choose_subsection_key_and_reason(candidates):
    choice = choose_candidate(candidates)
    return None if choice is None else (choice[0].subsection_key, choice[1])


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        pytest.param(
            [],
            None, id="no candidates",
        ),
        pytest.param(
            [
                _make_candidate("awaiting_grading", AWAITING_GRADING),
            ],
            None, id="nothing classifies",
        ),
        pytest.param(
            [
                _make_candidate("retake", RETAKE, due_date=EARLIER_DUE_DATE, has_status_on_remaining_criterion=True),
                _make_candidate("continue", CONTINUE, due_date=EARLIER_DUE_DATE),
            ],
            ("continue", NextActionReason.CONTINUE_AVAILABLE), id="same due date: continue beats an earlier retake",
        ),
        pytest.param(
            [
                _make_candidate("new", NEW, due_date=EARLIER_DUE_DATE),
                _make_candidate("continue", CONTINUE, due_date=EARLIER_DUE_DATE),
            ],
            ("continue", NextActionReason.CONTINUE_AVAILABLE),
            id="same due date: continue beats an earlier new attempt",
        ),
        pytest.param(
            [
                _make_candidate("new", NEW, due_date=EARLIER_DUE_DATE),
                _make_candidate("retake", RETAKE, due_date=EARLIER_DUE_DATE, has_status_on_remaining_criterion=True),
            ],
            ("retake", NextActionReason.RETRY_AVAILABLE), id="same due date: retake beats an earlier new attempt",
        ),
        pytest.param(
            [
                _make_candidate("new", NEW, due_date=EARLIER_DUE_DATE),
                _make_candidate(
                    "reset_retake",
                    RESET_RETAKE,
                    due_date=EARLIER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                ),
            ],
            ("reset_retake", NextActionReason.RETRY_AVAILABLE),
            id="same due date: reset retake beats an earlier new attempt",
        ),
        pytest.param(
            [
                _make_candidate("retake", RETAKE, has_status_on_remaining_criterion=True),
                _make_candidate("continue", CONTINUE),
            ],
            ("continue", NextActionReason.CONTINUE_AVAILABLE), id="no due dates: continue beats retake",
        ),
        pytest.param(
            [
                _make_candidate("new", NEW),
                _make_candidate("retake", RETAKE, has_status_on_remaining_criterion=True),
            ],
            ("retake", NextActionReason.RETRY_AVAILABLE), id="no due dates: retake beats new attempt",
        ),
        pytest.param(
            [
                _make_candidate("continue_due_late", CONTINUE, due_date=LATER_DUE_DATE),
                _make_candidate("retake_undated", RETAKE, has_status_on_remaining_criterion=True),
                _make_candidate("new_due_early", NEW, due_date=EARLIER_DUE_DATE),
            ],
            ("new_due_early", NextActionReason.NOT_STARTED), id="soonest due date wins whatever its kind",
        ),
        pytest.param(
            [
                _make_candidate("continue_undated", CONTINUE),
                _make_candidate("retake_undated", RETAKE, has_status_on_remaining_criterion=True),
                _make_candidate("new_due_late", NEW, due_date=LATER_DUE_DATE),
            ],
            ("new_due_late", NextActionReason.NOT_STARTED), id="a dated candidate beats undated ones",
        ),
        pytest.param(
            [
                _make_candidate("first_undated", NEW),
                _make_candidate("dated", NEW, due_date=LATER_DUE_DATE),
                _make_candidate("second_undated", NEW),
            ],
            ("dated", NextActionReason.NOT_STARTED), id="only one has a due date",
        ),
        pytest.param(
            [
                _make_candidate("first", NEW),
                _make_candidate("second", NEW),
                _make_candidate("third", NEW),
            ],
            ("first", NextActionReason.NOT_STARTED), id="no due dates: first in outline order",
        ),
        pytest.param(
            [
                _make_candidate("first_due_early", NEW, due_date=EARLIER_DUE_DATE),
                _make_candidate("due_late", NEW, due_date=LATER_DUE_DATE),
                _make_candidate("second_due_early", NEW, due_date=EARLIER_DUE_DATE),
            ],
            ("first_due_early", NextActionReason.NOT_STARTED), id="shared soonest due date: first in outline order",
        ),
        pytest.param(
            [
                _make_candidate("awaiting_grading_due_early", AWAITING_GRADING, due_date=EARLIER_DUE_DATE),
                _make_candidate("new_due_late", NEW, due_date=LATER_DUE_DATE),
            ],
            ("new_due_late", NextActionReason.NOT_STARTED), id="a soonest date with no candidate is passed over",
        ),
        pytest.param(
            [
                _make_candidate(
                    "hidden_retake_due_early",
                    RETAKE,
                    due_date=EARLIER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                    score_is_hidden=True,
                ),
                _make_candidate(
                    "retake_due_late",
                    RETAKE,
                    due_date=LATER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                ),
            ],
            ("retake_due_late", NextActionReason.RETRY_AVAILABLE), id="hidden-score retake skipped for a later retake",
        ),
        pytest.param(
            [
                _make_candidate(
                    "hidden_retake_due_early",
                    RETAKE,
                    due_date=EARLIER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                    score_is_hidden=True,
                ),
                _make_candidate("hidden_continue_due_late", CONTINUE, due_date=LATER_DUE_DATE, score_is_hidden=True),
            ],
            ("hidden_continue_due_late", NextActionReason.CONTINUE_AVAILABLE),
            id="hidden-score retake skipped for a later hidden-score continue",
        ),
        pytest.param(
            [
                _make_candidate(
                    "hidden_retake_due_early",
                    RETAKE,
                    due_date=EARLIER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                    score_is_hidden=True,
                ),
                _make_candidate("new_due_late", NEW, due_date=LATER_DUE_DATE),
            ],
            ("new_due_late", NextActionReason.NOT_STARTED), id="hidden-score retake skipped for a later new attempt",
        ),
        pytest.param(
            [
                _make_candidate(
                    "hidden_retake",
                    RETAKE,
                    due_date=EARLIER_DUE_DATE,
                    has_status_on_remaining_criterion=True,
                    score_is_hidden=True,
                ),
            ],
            None, id="only a hidden-score retake",
        ),
    ],
)
def test_choose_candidate(candidates, expected):
    assert _choose_subsection_key_and_reason(candidates) == expected
