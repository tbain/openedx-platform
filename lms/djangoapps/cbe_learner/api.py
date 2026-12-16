"""
The recommended next action for a learner in a competency-based course.

``get_next_action`` gathers the facts about the learner's remaining competency criteria and about the subsections
that hold them, builds a ``recommendation.Candidate`` for each subsection that might be recommended, and lets
``recommendation.choose_candidate`` pick one. This module reads from the platform; the rules of the choice live
in ``recommendation``.

Everything is read for the ``learner`` that is passed in, never for the user who made the request.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from operator import attrgetter

from completion.exceptions import UnavailableCompletionData
from completion.utilities import get_key_to_last_completed_block
from django.contrib.auth import get_user_model
from django.urls import reverse
from edx_django_utils import monitoring as monitoring_utils
from opaque_keys.edx.keys import CourseKey, UsageKey
from openedx_learning.api import RemainingCriterion, get_remaining_course_criteria
from xblock.scorable import ShowCorrectness

from lms.djangoapps.cbe_learner import recommendation
from lms.djangoapps.cbe_learner.recommendation import NextActionReason
from lms.djangoapps.course_home_api.progress.api import SubsectionSubmissionState, get_subsection_submission_states
from lms.djangoapps.courseware.access import has_access
from openedx.core.djangoapps.content.block_structure.api import get_block_structure_manager
from openedx.core.djangoapps.content.block_structure.block_structure import BlockStructureBlockData
from openedx.core.djangoapps.content.learning_sequences.api import get_user_course_outline_details
from openedx.core.djangoapps.content.learning_sequences.data import (
    CourseOutlineData,
    UserCourseOutlineData,
    UserCourseOutlineDetailsData,
)
from openedx.features.course_experience.url_helpers import make_learning_mfe_courseware_url
from xmodule.modulestore.django import modulestore

User = get_user_model()

SUBSECTIONS_CHECKED_ATTRIBUTE = "cbe_next_action_subsections_checked"


@dataclass(frozen=True)
class NextAction:
    """
    The subsection to work on next, and the competency criteria that working on it can satisfy.

    ``subsection_title`` is the title the course outline gives the subsection, and ``subsection_url`` is the link
    to it. ``remaining_criteria`` are the learner's remaining criteria on this subsection, in criterion id order.
    """

    subsection_key: UsageKey
    subsection_title: str
    subsection_url: str
    remaining_criteria: list[RemainingCriterion]


@dataclass(frozen=True)
class NextActionResult:
    """
    What to tell a learner to do next in a course.

    ``next_action`` is the recommendation, or ``None`` when there is none. ``reason`` says why the learner has
    this recommendation, or why they have none; it is a ``NextActionReason``.
    ``resume_url`` is an absolute link to carry on with the course, in the LMS or in the Learning MFE. It is set
    exactly when there is no recommendation, except for ``NextActionReason.NO_CRITERIA_IN_COURSE``, where the
    course is not competency-based for the learner and the link is ``None``.
    """

    next_action: NextAction | None
    reason: NextActionReason
    resume_url: str | None


def get_next_action(course_key: CourseKey, learner: User, *, request) -> NextActionResult:
    """
    Recommend the subsection that ``learner`` should work on next in the course run ``course_key``.

    The recommendation follows the competency criteria the learner has still to demonstrate, and is read for
    ``learner`` whoever is making the request. This function checks no permission; the caller decides whose
    recommendation may be read.

    :param course_key: the course run.
    :param learner: the learner to recommend for.
    :param request: used only to make the resume link absolute with ``request.build_absolute_uri``.
    :return: a ``NextActionResult``. When there is no recommendation, its ``reason`` is one of
        ``NextActionReason.NO_CRITERIA_IN_COURSE``, ``ALL_DEMONSTRATED``, ``NOTHING_OPENABLE`` or
        ``NOTHING_ACTIONABLE``.
    """
    now = datetime.now(UTC)

    # Step 1: the criteria the learner has still to demonstrate.
    remaining_course_criteria = get_remaining_course_criteria(user_id=learner.id, course_key=course_key)
    if not remaining_course_criteria.has_criteria:
        return NextActionResult(next_action=None, reason=NextActionReason.NO_CRITERIA_IN_COURSE, resume_url=None)
    if not remaining_course_criteria.criteria:
        # No later step runs on this path. The resume link needs the outline only when the learner has no completion
        # data, so it is read only then.
        read_outline_details_when_needed = partial(_read_outline_details, course_key, learner, now)
        return _build_result_without_recommendation(
            NextActionReason.ALL_DEMONSTRATED, course_key, learner, request, read_outline_details_when_needed,
        )

    # Step 2: the remaining criteria of each subsection.
    remaining_criteria_by_subsection = _group_criteria_by_subsection(remaining_course_criteria.criteria)

    # Step 3: read the learner's outline, then keep the subsections that hold remaining criteria and that the
    # learner can open.
    outline_details = _read_outline_details(course_key, learner, now)

    def read_outline_details_already_read():
        return outline_details

    openable_subsection_keys = _find_openable_subsections(remaining_criteria_by_subsection, outline_details)
    if not openable_subsection_keys:
        return _build_result_without_recommendation(
            NextActionReason.NOTHING_OPENABLE, course_key, learner, request, read_outline_details_already_read,
        )

    # Step 4: keep the gradeable subsections that are not past due.
    learner_due_dates = _find_learner_due_dates(openable_subsection_keys, outline_details)
    collected_block_structure = get_block_structure_manager(course_key).get_collected()
    course_grace_period = _read_course_grace_period(course_key)
    subsection_keys_to_check = _find_gradeable_subsections_not_past_due(
        openable_subsection_keys, learner_due_dates, collected_block_structure, course_grace_period, now,
    )

    # Step 5: put what is left in course outline order.
    subsection_keys_in_outline_order = _sort_subsections_into_outline_order(subsection_keys_to_check, outline_details)
    if not subsection_keys_in_outline_order:
        return _build_result_without_recommendation(
            NextActionReason.NOTHING_ACTIONABLE, course_key, learner, request, read_outline_details_already_read,
        )

    # Step 6: ask what the learner can still do in each subsection, then build the candidates.
    submission_states = get_subsection_submission_states(
        learner, subsection_keys_in_outline_order, collected_block_structure=collected_block_structure,
    )
    learner_has_staff_access = bool(has_access(learner, "staff", course_key))
    subsection_keys_with_hidden_score = _find_subsections_with_hidden_score(
        subsection_keys_in_outline_order, learner_due_dates, collected_block_structure, learner_has_staff_access,
    )
    candidates = _build_candidates(
        subsection_keys_in_outline_order,
        submission_states,
        remaining_criteria_by_subsection,
        learner_due_dates,
        subsection_keys_with_hidden_score,
    )

    # Step 7: record how many subsections were checked.
    monitoring_utils.set_custom_attribute(SUBSECTIONS_CHECKED_ATTRIBUTE, len(subsection_keys_in_outline_order))

    # Step 8: choose among the candidates.
    chosen_candidate_and_reason = recommendation.choose_candidate(candidates)
    if chosen_candidate_and_reason is None:
        return _build_result_without_recommendation(
            NextActionReason.NOTHING_ACTIONABLE, course_key, learner, request, read_outline_details_already_read,
        )
    chosen_candidate, reason = chosen_candidate_and_reason
    recommended_subsection_key = chosen_candidate.subsection_key
    criteria_of_recommended_subsection = remaining_criteria_by_subsection[recommended_subsection_key]
    next_action = _build_next_action(
        course_key, recommended_subsection_key, criteria_of_recommended_subsection, outline_details,
    )
    return NextActionResult(next_action=next_action, reason=reason, resume_url=None)


def _read_outline_details(
    course_key: CourseKey, learner: User, now: datetime,
) -> UserCourseOutlineDetailsData | None:
    """
    Read the learner's view of the course outline, or return ``None`` when the course run has no published outline.
    """
    try:
        return get_user_course_outline_details(course_key, learner, now)
    except CourseOutlineData.DoesNotExist:
        return None


def _group_criteria_by_subsection(criteria: list[RemainingCriterion]) -> dict[UsageKey, list[RemainingCriterion]]:
    """
    Group the remaining criteria by the subsection they are on, keeping the order they were given in.

    A criterion's ``object_id`` is the usage key of its subsection.
    """
    remaining_criteria_by_subsection = {}
    for criterion in criteria:
        # openedx-core's ``associate_competency_criterion`` validates that ``object_id`` is a usage key, so it is
        # parsed here without a guard.
        subsection_key = UsageKey.from_string(criterion.object_id)
        remaining_criteria_by_subsection.setdefault(subsection_key, []).append(criterion)
    return remaining_criteria_by_subsection


def _find_openable_subsections(
    remaining_criteria_by_subsection: dict[UsageKey, list[RemainingCriterion]],
    outline_details: UserCourseOutlineDetailsData | None,
) -> list[UsageKey]:
    """
    Return the subsections with remaining criteria that the learner can open.

    A subsection is openable when it is one of the outline's accessible sequences. A course run with no published
    outline has nothing openable.
    """
    if outline_details is None:
        return []
    accessible_subsection_keys = outline_details.outline.accessible_sequences
    openable_subsection_keys = []
    for subsection_key in remaining_criteria_by_subsection:
        if subsection_key in accessible_subsection_keys:
            openable_subsection_keys.append(subsection_key)
    return openable_subsection_keys


def _find_learner_due_dates(
    subsection_keys: list[UsageKey], outline_details: UserCourseOutlineDetailsData,
) -> dict[UsageKey, datetime | None]:
    """
    Return the learner's due date for each subsection: timezone-aware, with any extension the learner has.

    The date is ``None`` for a subsection with no due date.
    """
    learner_due_dates = {}
    for subsection_key in subsection_keys:
        schedule_item = outline_details.schedule.sequences.get(subsection_key)
        if schedule_item is None:
            learner_due_date = None
        else:
            learner_due_date = schedule_item.due
        learner_due_dates[subsection_key] = learner_due_date
    return learner_due_dates


def _read_course_grace_period(course_key: CourseKey) -> timedelta | None:
    """
    Return the course's grace period after a due date, or ``None`` when the course has none.
    """
    # This is the course-level grace period, as the ticket specifies. The submission-state check from #855 reads
    # each subsection's inherited value, so this pre-filter ignores a longer grace period set on one subsection in
    # OLX.
    course = modulestore().get_course(course_key, depth=0)
    return course.graceperiod


def _is_past_due(learner_due_date: datetime | None, course_grace_period: timedelta | None, now: datetime) -> bool:
    """
    Return whether the learner's due date and the course's grace period after it have both passed.

    A subsection with no due date is never past due.
    """
    if learner_due_date is None:
        return False
    return learner_due_date + (course_grace_period or timedelta(0)) < now


def _find_gradeable_subsections_not_past_due(
    subsection_keys: list[UsageKey],
    learner_due_dates: dict[UsageKey, datetime | None],
    collected_block_structure: BlockStructureBlockData,
    course_grace_period: timedelta | None,
    now: datetime,
) -> list[UsageKey]:
    """
    Keep the subsections that are gradeable and not past due, in the order they were given.
    """
    kept_subsection_keys = []
    for subsection_key in subsection_keys:
        # The platform's name for the field that marks a gradeable subsection is ``graded``.
        is_gradeable = bool(collected_block_structure.get_xblock_field(subsection_key, "graded"))
        is_past_due = _is_past_due(learner_due_dates[subsection_key], course_grace_period, now)
        if is_gradeable and not is_past_due:
            kept_subsection_keys.append(subsection_key)
    return kept_subsection_keys


def _sort_subsections_into_outline_order(
    subsection_keys: list[UsageKey], outline_details: UserCourseOutlineDetailsData,
) -> list[UsageKey]:
    """
    Return the given subsections in course outline order: by section, then by position in the section.
    """
    wanted_subsection_keys = set(subsection_keys)
    subsection_keys_in_outline_order = []
    for section in outline_details.outline.sections:
        for sequence in section.sequences:
            if sequence.usage_key in wanted_subsection_keys:
                subsection_keys_in_outline_order.append(sequence.usage_key)
    return subsection_keys_in_outline_order


def _is_score_hidden(
    show_correctness: str, learner_due_date: datetime | None, learner_has_staff_access: bool,
) -> bool:
    """
    Return whether the learner cannot see the score of their earlier attempt in a subsection.
    """
    correctness_is_available = ShowCorrectness.correctness_available(
        show_correctness, learner_due_date, learner_has_staff_access,
    )
    return not correctness_is_available


def _find_subsections_with_hidden_score(
    subsection_keys: list[UsageKey],
    learner_due_dates: dict[UsageKey, datetime | None],
    collected_block_structure: BlockStructureBlockData,
    learner_has_staff_access: bool,
) -> set[UsageKey]:
    """
    Return the subsections whose score the learner cannot see yet.
    """
    subsection_keys_with_hidden_score = set()
    for subsection_key in subsection_keys:
        show_correctness = collected_block_structure.get_xblock_field(subsection_key, "show_correctness")
        learner_due_date = learner_due_dates[subsection_key]
        score_is_hidden = _is_score_hidden(show_correctness, learner_due_date, learner_has_staff_access)
        if score_is_hidden:
            subsection_keys_with_hidden_score.add(subsection_key)
    return subsection_keys_with_hidden_score


def _has_status_on_any_criterion(criteria: list[RemainingCriterion]) -> bool:
    """
    Return whether the learner already has a mastery status on any of the criteria.
    """
    for criterion in criteria:
        if criterion.status is not None:
            return True
    return False


def _build_candidate(
    subsection_key: UsageKey,
    submission_state: SubsectionSubmissionState,
    criteria: list[RemainingCriterion],
    learner_due_date: datetime | None,
    score_is_hidden: bool,
) -> recommendation.Candidate:
    """
    Gather what is known about one subsection into a candidate for the recommendation.
    """
    return recommendation.Candidate(
        subsection_key=subsection_key,
        due_date=learner_due_date,
        accepts_learner_work=submission_state.accepts_learner_work,
        attempted=submission_state.attempted,
        all_learner_work_done=submission_state.all_learner_work_done,
        all_scored=submission_state.all_scored,
        has_status_on_remaining_criterion=_has_status_on_any_criterion(criteria),
        score_is_hidden=score_is_hidden,
    )


def _build_candidates(
    subsection_keys_in_outline_order: list[UsageKey],
    submission_states: dict[UsageKey, SubsectionSubmissionState | None],
    remaining_criteria_by_subsection: dict[UsageKey, list[RemainingCriterion]],
    learner_due_dates: dict[UsageKey, datetime | None],
    subsection_keys_with_hidden_score: set[UsageKey],
) -> list[recommendation.Candidate]:
    """
    Build a candidate for each subsection that has something to evaluate, in the order given.

    A subsection whose submission state is ``None`` has nothing to evaluate, so it is not a candidate.
    """
    candidates = []
    for subsection_key in subsection_keys_in_outline_order:
        submission_state = submission_states.get(subsection_key)
        has_nothing_to_evaluate = submission_state is None
        if has_nothing_to_evaluate:
            continue
        candidate = _build_candidate(
            subsection_key,
            submission_state,
            remaining_criteria_by_subsection[subsection_key],
            learner_due_dates[subsection_key],
            score_is_hidden=subsection_key in subsection_keys_with_hidden_score,
        )
        candidates.append(candidate)
    return candidates


def _find_subsection_title(outline: UserCourseOutlineData, subsection_key: UsageKey) -> str:
    """
    Return the title the course outline gives a subsection.
    """
    for section in outline.sections:
        for sequence in section.sequences:
            if sequence.usage_key == subsection_key:
                return sequence.title
    raise KeyError(subsection_key)


def _build_next_action(
    course_key: CourseKey,
    subsection_key: UsageKey,
    remaining_criteria: list[RemainingCriterion],
    outline_details: UserCourseOutlineDetailsData,
) -> NextAction:
    """
    Build the recommendation for a subsection: its outline title, its link and its criteria in criterion id order.
    """
    return NextAction(
        subsection_key=subsection_key,
        subsection_title=_find_subsection_title(outline_details.outline, subsection_key),
        subsection_url=make_learning_mfe_courseware_url(course_key, subsection_key),
        remaining_criteria=sorted(remaining_criteria, key=attrgetter("criterion_id")),
    )


def _build_result_without_recommendation(
    reason: NextActionReason,
    course_key: CourseKey,
    learner: User,
    request,
    read_outline_details: Callable[[], UserCourseOutlineDetailsData | None],
) -> NextActionResult:
    """
    Build a result that recommends nothing, with a link for the learner to carry on with the course.

    ``read_outline_details`` returns the learner's outline details, or ``None`` when the course run has no published
    outline. It is called only if the resume link needs the outline.
    """
    resume_url = _build_resume_url(course_key, learner, request, read_outline_details)
    return NextActionResult(next_action=None, reason=reason, resume_url=resume_url)


def _build_resume_url(
    course_key: CourseKey,
    learner: User,
    request,
    read_outline_details: Callable[[], UserCourseOutlineDetailsData | None],
) -> str:
    """
    Return the link for the learner to carry on with the course.

    It goes to the block the learner completed last, as the course home's resume link does. A learner with no
    completion data gets the first subsection they can open, built from the learner's own outline; the course
    home builds its fallback from the requester's outline instead, so its code is not reused. When the learner
    can open no subsection, the link is to the course alone.

    ``read_outline_details`` is called only for that fallback. A caller that has not read the outline yet therefore
    reads it only for a learner without completion data.
    """
    try:
        last_completed_block_key = get_key_to_last_completed_block(learner, course_key)
    except UnavailableCompletionData:
        first_accessible_subsection_key = _find_first_accessible_subsection(read_outline_details())
        return make_learning_mfe_courseware_url(course_key, first_accessible_subsection_key)
    jump_to_path = reverse(
        "jump_to", kwargs={"course_id": str(course_key), "location": str(last_completed_block_key)},
    )
    return request.build_absolute_uri(jump_to_path)


def _find_first_accessible_subsection(outline_details: UserCourseOutlineDetailsData | None) -> UsageKey | None:
    """
    Return the first subsection in outline order that the learner can open, or ``None`` when there is none.
    """
    if outline_details is None:
        return None
    for section in outline_details.outline.sections:
        for sequence in section.sequences:
            if sequence.usage_key in outline_details.outline.accessible_sequences:
                return sequence.usage_key
    return None
