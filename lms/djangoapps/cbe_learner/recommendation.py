"""
The rules that pick which subsection of a course to recommend to a learner next.

This module has no Django or platform imports on purpose, so the rules can be tested without a course or a
database. The caller gathers the facts about each subsection into a ``Candidate``; this module only decides.

The algorithm, given the candidates in course outline order:

1. Classify each candidate as a subsection to continue, a retake, a new attempt, or nothing at all. Drop the
   candidates that are nothing at all.
2. Find the soonest due date among the rest. A candidate with no due date counts as later than every dated one.
3. Find the candidates due on that date.
4. Recommend the first subsection to continue; if there is none, the first retake; if there is none, the first
   new attempt. "First" means first in the order the candidates were given.
"""
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class NextActionReason(StrEnum):
    """
    Why a learner has the recommendation they have, or why they have none.

    The first three are the reasons for a recommendation, and are the kinds ``classify_candidate`` gives. The
    other four are the reasons for a result with no recommendation. The values are the strings in the API response.
    """

    CONTINUE_AVAILABLE = "continue_available"
    RETRY_AVAILABLE = "retry_available"
    NOT_STARTED = "not_started"
    NO_CRITERIA_IN_COURSE = "no_criteria_in_course"
    ALL_DEMONSTRATED = "all_demonstrated"
    NOTHING_OPENABLE = "nothing_openable"
    NOTHING_ACTIONABLE = "nothing_actionable"


# The order in which kinds of candidate are preferred when they share a due date.
_KINDS_BEST_FIRST = (
    NextActionReason.CONTINUE_AVAILABLE,
    NextActionReason.RETRY_AVAILABLE,
    NextActionReason.NOT_STARTED,
)


@dataclass(frozen=True, kw_only=True)
class Candidate:
    """
    A subsection that might be recommended, with what is known about the learner's work in it.

    ``subsection_key`` is opaque to this module; the caller uses it to tell the candidates apart. ``due_date`` is
    the learner's due date for the subsection, timezone-aware, or ``None`` if it has no due date.

    ``accepts_learner_work``, ``attempted``, ``all_learner_work_done`` and ``all_scored`` are each ``True``,
    ``False`` or ``None``, where ``None`` means the answer could not be determined.

    ``has_status_on_remaining_criterion`` is True when the learner already has a mastery status on a competency
    criterion of this subsection that they have not yet demonstrated. ``score_is_hidden`` is True when the
    subsection does not show the learner the score of their earlier attempt.
    """

    subsection_key: Hashable
    due_date: datetime | None
    accepts_learner_work: bool | None
    attempted: bool | None
    all_learner_work_done: bool | None
    all_scored: bool | None
    has_status_on_remaining_criterion: bool
    score_is_hidden: bool


def _can_be_continued(candidate: Candidate) -> bool:
    """The learner has started the subsection, has work left in it, and it is not known to refuse that work."""
    return (
        candidate.attempted is True
        and candidate.all_learner_work_done is False
        and candidate.accepts_learner_work is not False
    )


def _can_be_retaken(candidate: Candidate) -> bool:
    """
    The subsection is known to accept a resubmission, and the learner can see the score of their earlier attempt.

    There is something to retake when every graded part has been scored, or when staff reset the learner's work
    (nothing attempted since, but a status remains on a remaining criterion).
    """
    if candidate.accepts_learner_work is not True or candidate.score_is_hidden:
        return False
    was_reset_by_staff = candidate.attempted is False and candidate.has_status_on_remaining_criterion
    return candidate.all_scored is True or was_reset_by_staff


def _can_be_started(candidate: Candidate) -> bool:
    """
    The learner has not attempted the subsection and has no status on a remaining criterion.

    The subsection must not be known to refuse work; an unknown answer still counts as a new attempt.
    """
    return (
        candidate.attempted is False
        and not candidate.has_status_on_remaining_criterion
        and candidate.accepts_learner_work is not False
    )


def classify_candidate(candidate: Candidate) -> NextActionReason | None:
    """
    Say what kind of recommendation the candidate would be.

    :return: ``NextActionReason.CONTINUE_AVAILABLE``, ``RETRY_AVAILABLE`` or ``NOT_STARTED``, or ``None`` if the
        candidate should not be recommended. The checks run in that order, so the first kind that fits wins.
    """
    if _can_be_continued(candidate):
        return NextActionReason.CONTINUE_AVAILABLE
    if _can_be_retaken(candidate):
        return NextActionReason.RETRY_AVAILABLE
    if _can_be_started(candidate):
        return NextActionReason.NOT_STARTED
    return None


def _find_soonest_due_date(due_dates: Sequence[datetime | None]) -> datetime | None:
    """Return the earliest date, or ``None`` if no date is set. A missing date is later than any real one."""
    actual_due_dates = [due_date for due_date in due_dates if due_date is not None]
    if not actual_due_dates:
        return None
    return min(actual_due_dates)


def _classify_candidates(candidates: Sequence[Candidate]) -> list[tuple[Candidate, NextActionReason]]:
    """Pair each candidate that qualifies with its kind, and leave out the candidates that do not."""
    classified_candidates = []
    for candidate in candidates:
        kind = classify_candidate(candidate)
        if kind is not None:
            classified_candidates.append((candidate, kind))
    return classified_candidates


def _find_candidates_with_due_date(
    classified_candidates: Sequence[tuple[Candidate, NextActionReason]], due_date: datetime | None,
) -> list[tuple[Candidate, NextActionReason]]:
    """Return the candidates whose due date is ``due_date``. A ``due_date`` of ``None`` finds the ones with none."""
    candidates_with_due_date = []
    for candidate, kind in classified_candidates:
        if candidate.due_date == due_date:
            candidates_with_due_date.append((candidate, kind))
    return candidates_with_due_date


def _pick_first_candidate_of_best_kind(
    classified_candidates: Sequence[tuple[Candidate, NextActionReason]],
) -> tuple[Candidate, NextActionReason] | None:
    """Return the first subsection to continue, else the first retake, else the first new attempt."""
    for preferred_kind in _KINDS_BEST_FIRST:
        for candidate, kind in classified_candidates:
            if kind == preferred_kind:
                return candidate, kind
    return None


def choose_candidate(candidates: Sequence[Candidate]) -> tuple[Candidate, NextActionReason] | None:
    """
    Choose the candidate to recommend, and the reason for recommending it.

    :param candidates: the subsections to consider, in course outline order.
    :return: the chosen candidate and its kind (see ``classify_candidate``), or ``None`` if no candidate qualifies.
    """
    classified_candidates = _classify_candidates(candidates)

    due_dates = [candidate.due_date for candidate, _kind in classified_candidates]
    soonest_due_date = _find_soonest_due_date(due_dates)
    candidates_due_soonest = _find_candidates_with_due_date(classified_candidates, soonest_due_date)

    return _pick_first_candidate_of_best_kind(candidates_due_soonest)
