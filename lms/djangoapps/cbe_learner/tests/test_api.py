"""
Tests for the gathering that ``get_next_action`` does before the recommendation rules run.

The tests build a real course with a published outline, and replace the openedx-core read and the submission
states check with mocks, so each test says what the learner has done and which criteria remain. Only
``GetNextActionQueryCountTests`` uses real competency criteria and the real submission states check.

The prerequisite and content-group rows of acceptance criterion 9, and the content-group masquerade of criterion 18,
rely on the same ``accessible_sequences`` mechanism that ``test_unreleased_subsection_is_skipped`` proves, and have
no test of their own.
"""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import ddt
from completion.exceptions import UnavailableCompletionData
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from edx_django_utils.cache import RequestCache
from edx_when.api import set_date_for_block, set_dates_for_course
from openedx_catalog import api as catalog_api
from openedx_catalog.models_api import CourseRun
from openedx_learning.api import (
    RemainingCourseCriteria,
    RemainingCriterion,
    associate_competency_criterion,
    create_competency_taxonomy,
)
from openedx_learning.models_api import MasteryStatus, RuleType
from openedx_tagging.api import add_tag_to_taxonomy
from xblock_problem.capa.testing.response_xml_factory import MultipleChoiceResponseXMLFactory

from cms.djangoapps.contentstore.outlines import update_outline_from_modulestore
from common.djangoapps.student.roles import CourseStaffRole
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from lms.djangoapps.cbe_learner.api import get_next_action
from lms.djangoapps.cbe_learner.recommendation import NextActionReason
from lms.djangoapps.course_home_api.progress.api import SubsectionSubmissionState
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.content.learning_sequences.data import CourseOutlineData
from openedx.core.djangolib.testing.utils import get_mock_request, skip_unless_lms
from openedx.features.course_experience.url_helpers import make_learning_mfe_courseware_url
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

API_MODULE = 'lms.djangoapps.cbe_learner.api'

# What the submission states check says about a subsection, for each situation the tests need.
NOT_ATTEMPTED = SubsectionSubmissionState(
    accepts_learner_work=True, attempted=False, all_learner_work_done=False, all_scored=False,
)
HALF_DONE = SubsectionSubmissionState(
    accepts_learner_work=True, attempted=True, all_learner_work_done=False, all_scored=False,
)
SCORED_AND_OPEN = SubsectionSubmissionState(
    accepts_learner_work=True, attempted=True, all_learner_work_done=True, all_scored=True,
)
AWAITING_GRADING = SubsectionSubmissionState(
    accepts_learner_work=False, attempted=True, all_learner_work_done=True, all_scored=False,
)

DAY = timedelta(days=1)


class NextActionTestBase(ModuleStoreTestCase):
    """
    Builds a course the learner is enrolled in, with subsections that have the dates a test asks for.

    Call ``publish_course`` (or anything that calls it) once the subsections are added: it writes the dates to edx-when
    and the outline to learning_sequences, which is what the platform's own course publishing does.
    """

    def setUp(self):
        super().setUp()
        self.now = datetime.now(UTC)
        self.learner = UserFactory()
        self.requester = UserFactory()
        self.request = get_mock_request(self.requester)
        self.course = None
        self.section = None
        self.dates_by_subsection = {}
        self.is_published = False
        self.start_course()

    def start_course(self, graceperiod=None):
        """
        Replace ``self.course`` with a new course that started long ago, has no subsections, and the learner is in.
        """
        fields = {'start': self.now - 60 * DAY, 'end': self.now + 60 * DAY}
        if graceperiod is not None:
            fields['graceperiod'] = graceperiod
        self.course = CourseFactory.create(**fields)
        CourseEnrollmentFactory(user=self.learner, course_id=self.course.id)
        self.section = BlockFactory.create(parent_location=self.course.location, category='chapter')
        self.dates_by_subsection = {}
        self.is_published = False

    def get_usage_key_of(self, block):
        """
        Return the block's usage key as the outline and the criteria write it, without a branch.
        """
        return block.location.map_into_course(self.course.id)

    def add_subsection(self, title, due_in=None, starts_in=None, with_problem=False, **fields):
        """
        Add a gradeable subsection and return its usage key.

        ``due_in`` and ``starts_in`` are offsets from now, or None for no date. ``fields`` are more fields of the
        subsection, such as ``visible_to_staff_only``. ``with_problem`` also gives it a scored problem.
        """
        dates = {}
        if due_in is not None:
            dates['due'] = fields['due'] = self.now + due_in
        if starts_in is not None:
            dates['start'] = fields['start'] = self.now + starts_in
        fields.setdefault('graded', True)
        subsection = BlockFactory.create(
            parent_location=self.section.location, category='sequential', display_name=title, format='Homework',
            **fields,
        )
        if with_problem:
            vertical = BlockFactory.create(parent_location=subsection.location, category='vertical')
            problem_xml = MultipleChoiceResponseXMLFactory().build_xml(choices=[False, True])
            BlockFactory.create(parent_location=vertical.location, category='problem', data=problem_xml)
        subsection_key = self.get_usage_key_of(subsection)
        if dates:
            self.dates_by_subsection[subsection_key] = dates
        return subsection_key

    def publish_course(self):
        """
        Write the course's dates to edx-when and its outline to learning_sequences. Does nothing the second time.
        """
        if self.is_published:
            return
        course_key = self.course.id
        dates = [(course_key.make_usage_key('course', 'course'), {'start': self.now - 60 * DAY})]
        dates += list(self.dates_by_subsection.items())
        set_dates_for_course(course_key, dates)
        update_outline_from_modulestore(course_key)
        self.is_published = True

    def get_next_action_for_learner(self):
        """
        Publish the course, then recommend for the learner, passing a request made by another user.
        """
        self.publish_course()
        return get_next_action(self.course.id, self.learner, request=self.request)


@ddt.ddt
@skip_unless_lms
class GetNextActionTests(NextActionTestBase):
    """
    Tests of what ``get_next_action`` reads, drops and returns, with the criteria and the states given by the test.
    """

    def setUp(self):
        super().setUp()
        self.submission_state_by_subsection = {}
        self.mock_get_remaining_course_criteria = self.patch_api('get_remaining_course_criteria')
        self.mock_get_subsection_submission_states = self.patch_api(
            'get_subsection_submission_states', side_effect=self.return_fake_submission_states,
        )
        # A learner with no completion data, so that the resume link falls back to a subsection of the outline.
        self.mock_get_key_to_last_completed_block = self.patch_api(
            'get_key_to_last_completed_block', side_effect=UnavailableCompletionData(self.course.id),
        )

    def make_expected_courseware_url(self, subsection_key):
        """
        Return the Learning MFE link to a subsection, written out from the course key and the subsection key.
        """
        return f'{settings.LEARNING_MICROFRONTEND_URL}/course/{self.course.id}/{subsection_key}'

    def patch_api(self, name, **kwargs):
        """
        Replace ``name`` in the module under test for the rest of the test, and return the mock.
        """
        patcher = patch(f'{API_MODULE}.{name}', **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def return_fake_submission_states(self, _user, subsection_keys, **_kwargs):
        """
        Answer for each key with the state the test set for it, or ``NOT_ATTEMPTED``.
        """
        return {key: self.submission_state_by_subsection.get(key, NOT_ATTEMPTED) for key in subsection_keys}

    def make_criterion(self, subsection_key, criterion_id, status=None):
        """
        Build a remaining criterion on a subsection.
        """
        return RemainingCriterion(
            criterion_id=criterion_id,
            tag_id=1,
            competency_name='Critical Thinking',
            object_id=str(subsection_key),
            status=status,
            rule_type=RuleType.GRADE,
            rule_payload={'op': 'gte', 'value': 0.75, 'scale': 'percent'},
        )

    def set_remaining_criteria(self, *criteria):
        """
        Make these the learner's remaining criteria. With none, the course has criteria that are all demonstrated.
        """
        self.mock_get_remaining_course_criteria.return_value = RemainingCourseCriteria(
            has_criteria=True, criteria=list(criteria),
        )

    def give_each_subsection_a_criterion(self, *subsection_keys):
        """
        Give each subsection one remaining criterion, with ids in the order given.
        """
        criteria = [self.make_criterion(key, criterion_id) for criterion_id, key in enumerate(subsection_keys, start=1)]
        self.set_remaining_criteria(*criteria)

    def get_keys_passed_to_submission_states(self):
        """
        Return the subsection keys the submission states check was asked about, in the order asked.
        """
        (_learner, subsection_keys), _kwargs = self.mock_get_subsection_submission_states.call_args
        return list(subsection_keys)

    def test_everything_is_read_for_the_learner_not_the_requester(self):
        first = self.add_subsection('First')
        self.give_each_subsection_a_criterion(first)

        self.get_next_action_for_learner()

        self.mock_get_remaining_course_criteria.assert_called_once_with(
            user_id=self.learner.id, course_key=self.course.id,
        )
        assert self.mock_get_subsection_submission_states.call_args.args[0] == self.learner

    def test_course_without_criteria(self):
        self.mock_get_remaining_course_criteria.return_value = RemainingCourseCriteria(has_criteria=False, criteria=[])
        mock_outline = self.patch_api('get_user_course_outline_details')

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NO_CRITERIA_IN_COURSE
        assert result.next_action is None
        assert result.resume_url is None
        mock_outline.assert_not_called()
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_everything_demonstrated(self):
        first_accessible = self.add_subsection('A')
        self.set_remaining_criteria()

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.ALL_DEMONSTRATED
        assert result.next_action is None
        assert result.resume_url == self.make_expected_courseware_url(first_accessible)
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_recommends_the_first_new_subsection_in_outline_order(self):
        first = self.add_subsection('First')
        second = self.add_subsection('Second')
        self.give_each_subsection_a_criterion(first, second)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == first
        assert result.next_action.subsection_title == 'First'
        assert result.next_action.subsection_url == self.make_expected_courseware_url(first)
        assert result.reason == NextActionReason.NOT_STARTED
        assert result.resume_url is None

    def test_lists_only_the_recommended_subsections_criteria_in_id_order(self):
        first = self.add_subsection('First')
        second = self.add_subsection('Second')
        criterion_7_on_first = self.make_criterion(first, 7)
        criterion_2_on_first = self.make_criterion(first, 2)
        criterion_1_on_second = self.make_criterion(second, 1)
        self.set_remaining_criteria(criterion_7_on_first, criterion_1_on_second, criterion_2_on_first)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == first
        assert result.next_action.remaining_criteria == [criterion_2_on_first, criterion_7_on_first]

    def test_unreleased_subsection_is_skipped(self):
        unreleased = self.add_subsection('Unreleased', starts_in=DAY)
        released = self.add_subsection('Released')
        self.give_each_subsection_a_criterion(unreleased, released)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == released

    def test_staff_only_subsection_is_skipped(self):
        staff_only = self.add_subsection('Staff only', visible_to_staff_only=True)
        self.add_subsection('Visible, with no criteria')
        self.give_each_subsection_a_criterion(staff_only)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.next_action is None
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_subsection_missing_from_the_course_is_skipped(self):
        missing = self.course.id.make_usage_key('sequential', 'deleted_from_the_course')
        self.add_subsection('Present, with no criteria')
        self.give_each_subsection_a_criterion(missing)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.next_action is None
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_ungradeable_subsection_is_never_checked(self):
        ungradeable = self.add_subsection('Ungradeable', graded=False)
        gradeable = self.add_subsection('Gradeable')
        self.give_each_subsection_a_criterion(ungradeable, gradeable)

        result = self.get_next_action_for_learner()

        assert self.get_keys_passed_to_submission_states() == [gradeable]
        assert result.next_action.subsection_key == gradeable

    def test_past_due_subsection_is_never_checked(self):
        self.start_course(graceperiod=timedelta(hours=1))
        past_due = self.add_subsection('Past due', due_in=-2 * DAY)
        upcoming = self.add_subsection('Upcoming', due_in=DAY)
        self.give_each_subsection_a_criterion(past_due, upcoming)

        result = self.get_next_action_for_learner()

        assert self.get_keys_passed_to_submission_states() == [upcoming]
        assert result.next_action.subsection_key == upcoming

    def test_only_ungradeable_subsections_is_nothing_actionable(self):
        ungradeable = self.add_subsection('Ungradeable', graded=False)
        also_ungradeable = self.add_subsection('Also ungradeable', graded=False)
        self.give_each_subsection_a_criterion(ungradeable, also_ungradeable)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_ACTIONABLE
        assert result.next_action is None
        assert result.resume_url == self.make_expected_courseware_url(ungradeable)
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_only_past_due_subsections_is_nothing_actionable(self):
        self.start_course(graceperiod=timedelta(hours=1))
        past_due = self.add_subsection('Past due', due_in=-2 * DAY)
        also_past_due = self.add_subsection('Also past due', due_in=-3 * DAY)
        self.give_each_subsection_a_criterion(past_due, also_past_due)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_ACTIONABLE
        assert result.next_action is None
        assert result.resume_url == self.make_expected_courseware_url(past_due)
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_subsection_inside_the_grace_period_is_recommended(self):
        self.start_course(graceperiod=3 * DAY)
        in_grace_period = self.add_subsection('In grace period', due_in=-DAY)
        upcoming = self.add_subsection('Upcoming', due_in=DAY)
        self.give_each_subsection_a_criterion(upcoming, in_grace_period)

        result = self.get_next_action_for_learner()

        assert self.get_keys_passed_to_submission_states() == [in_grace_period, upcoming]
        assert result.next_action.subsection_key == in_grace_period

    def test_course_without_a_grace_period(self):
        assert self.store.get_course(self.course.id).graceperiod is None
        past_due = self.add_subsection('Past due', due_in=-timedelta(hours=1))
        upcoming = self.add_subsection('Upcoming', due_in=DAY)
        self.give_each_subsection_a_criterion(past_due, upcoming)

        result = self.get_next_action_for_learner()

        assert self.get_keys_passed_to_submission_states() == [upcoming]
        assert result.next_action.subsection_key == upcoming

    def test_learner_extension_moves_the_due_date(self):
        extended = self.add_subsection('Extended', due_in=DAY)
        other = self.add_subsection('Other', due_in=2 * DAY)
        self.give_each_subsection_a_criterion(extended, other)
        self.publish_course()
        set_date_for_block(self.course.id, extended, 'due', self.now + 5 * DAY, user=self.learner)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == other

    def test_learner_extension_rescues_a_past_due_subsection(self):
        self.start_course(graceperiod=timedelta(hours=1))
        extended = self.add_subsection('Extended', due_in=-2 * DAY)
        self.give_each_subsection_a_criterion(extended)
        self.publish_course()
        set_date_for_block(self.course.id, extended, 'due', self.now + 5 * DAY, user=self.learner)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == extended

    def test_subsection_without_a_due_date_comes_last(self):
        undated = self.add_subsection('Undated')
        dated = self.add_subsection('Dated', due_in=30 * DAY)
        self.give_each_subsection_a_criterion(undated, dated)

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == dated

    def test_submission_states_are_read_once_in_outline_order(self):
        first = self.add_subsection('First', due_in=3 * DAY)
        second = self.add_subsection('Second', due_in=DAY)
        third = self.add_subsection('Third', due_in=2 * DAY)
        self.give_each_subsection_a_criterion(third, first, second)

        self.get_next_action_for_learner()

        self.mock_get_subsection_submission_states.assert_called_once()
        args, kwargs = self.mock_get_subsection_submission_states.call_args
        assert args[0] == self.learner
        assert list(args[1]) == [first, second, third]
        assert kwargs['collected_block_structure'] is not None

    def test_subsection_with_nothing_to_evaluate_is_not_a_candidate(self):
        nothing_to_evaluate = self.add_subsection('Nothing to evaluate')
        evaluated = self.add_subsection('Evaluated')
        self.give_each_subsection_a_criterion(nothing_to_evaluate, evaluated)
        self.submission_state_by_subsection[nothing_to_evaluate] = None

        result = self.get_next_action_for_learner()

        assert result.next_action.subsection_key == evaluated

    def test_reset_retake_uses_the_criterion_status(self):
        reset = self.add_subsection('Reset by staff')
        self.set_remaining_criteria(self.make_criterion(reset, 1, status=MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED))

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.RETRY_AVAILABLE
        assert result.next_action.subsection_key == reset

    def test_one_status_among_two_criteria_counts(self):
        reset = self.add_subsection('Reset by staff')
        self.set_remaining_criteria(
            self.make_criterion(reset, 1),
            self.make_criterion(reset, 2, status=MasteryStatus.PARTIALLY_ATTEMPTED),
        )

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.RETRY_AVAILABLE
        assert result.next_action.subsection_key == reset

    @ddt.data('never', 'never_but_include_grade', 'past_due')
    def test_hidden_score_retake_is_skipped(self, show_correctness):
        hidden = self.add_subsection('Hidden score', due_in=DAY, show_correctness=show_correctness)
        visible = self.add_subsection('Visible score', due_in=2 * DAY, show_correctness='always')
        self.give_each_subsection_a_criterion(hidden, visible)
        self.submission_state_by_subsection[hidden] = SCORED_AND_OPEN
        self.submission_state_by_subsection[visible] = SCORED_AND_OPEN

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.RETRY_AVAILABLE
        assert result.next_action.subsection_key == visible

    def test_staff_learner_sees_a_score_that_is_hidden_until_due(self):
        hidden_until_due = self.add_subsection('Hidden until due', due_in=DAY, show_correctness='past_due')
        visible = self.add_subsection('Visible score', due_in=2 * DAY, show_correctness='always')
        self.give_each_subsection_a_criterion(hidden_until_due, visible)
        self.submission_state_by_subsection[hidden_until_due] = SCORED_AND_OPEN
        self.submission_state_by_subsection[visible] = SCORED_AND_OPEN
        CourseStaffRole(self.course.id).add_users(self.learner)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.RETRY_AVAILABLE
        assert result.next_action.subsection_key == hidden_until_due

    def test_nothing_openable(self):
        unreleased = self.add_subsection('Unreleased', starts_in=DAY)
        released_without_criteria = self.add_subsection('Released, with no criteria')
        self.give_each_subsection_a_criterion(unreleased)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.next_action is None
        assert result.resume_url == self.make_expected_courseware_url(released_without_criteria)
        self.mock_get_subsection_submission_states.assert_not_called()

    def test_past_due_and_hidden_after_due_is_nothing_openable(self):
        closed = self.add_subsection('Closed', due_in=-DAY, hide_after_due=True)
        self.give_each_subsection_a_criterion(closed)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.next_action is None

    def test_nothing_actionable(self):
        waiting = self.add_subsection('Waiting for grading')
        self.give_each_subsection_a_criterion(waiting)
        self.submission_state_by_subsection[waiting] = AWAITING_GRADING

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_ACTIONABLE
        assert result.next_action is None
        assert result.resume_url == self.make_expected_courseware_url(waiting)

    def test_released_and_unreleased_mix_is_nothing_actionable(self):
        unreleased = self.add_subsection('Unreleased', starts_in=DAY)
        waiting = self.add_subsection('Waiting for grading')
        self.give_each_subsection_a_criterion(unreleased, waiting)
        self.submission_state_by_subsection[waiting] = AWAITING_GRADING

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_ACTIONABLE

    def test_course_without_an_outline_is_nothing_openable(self):
        self.add_subsection('A')
        self.give_each_subsection_a_criterion(self.course.id.make_usage_key('sequential', 'anything'))
        self.patch_api('get_user_course_outline_details', side_effect=CourseOutlineData.DoesNotExist)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.resume_url == make_learning_mfe_courseware_url(self.course.id)

    def test_resume_link_points_at_the_last_completed_block(self):
        self.add_subsection('A')
        self.set_remaining_criteria()
        last_completed_block = self.course.id.make_usage_key('vertical', 'last_completed')
        self.mock_get_key_to_last_completed_block.side_effect = None
        self.mock_get_key_to_last_completed_block.return_value = last_completed_block

        result = self.get_next_action_for_learner()

        assert result.resume_url == f'http://edx.org/courses/{self.course.id}/jump_to/{last_completed_block}'
        self.mock_get_key_to_last_completed_block.assert_called_once_with(self.learner, self.course.id)

    def test_everything_demonstrated_does_not_read_the_outline_when_the_learner_has_completion_data(self):
        self.add_subsection('A')
        self.set_remaining_criteria()
        last_completed_block = self.course.id.make_usage_key('vertical', 'last_completed')
        self.mock_get_key_to_last_completed_block.side_effect = None
        self.mock_get_key_to_last_completed_block.return_value = last_completed_block
        mock_outline = self.patch_api('get_user_course_outline_details')

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.ALL_DEMONSTRATED
        mock_outline.assert_not_called()

    def test_resume_link_falls_back_to_the_first_accessible_subsection(self):
        unreleased = self.add_subsection('Unreleased', starts_in=DAY)
        first_accessible = self.add_subsection('First accessible')
        self.give_each_subsection_a_criterion(unreleased)

        result = self.get_next_action_for_learner()

        assert result.reason == NextActionReason.NOTHING_OPENABLE
        assert result.resume_url == make_learning_mfe_courseware_url(self.course.id, first_accessible)

    def test_counts_the_subsections_checked(self):
        first = self.add_subsection('First')
        second = self.add_subsection('Second')
        self.add_subsection('Without criteria')
        self.give_each_subsection_a_criterion(first, second)

        with patch(f'{API_MODULE}.monitoring_utils.set_custom_attribute') as mock_set_custom_attribute:
            self.get_next_action_for_learner()

        mock_set_custom_attribute.assert_any_call('cbe_next_action_subsections_checked', 2)
        assert len(self.get_keys_passed_to_submission_states()) == 2


@skip_unless_lms
class GetNextActionQueryCountTests(NextActionTestBase):
    """
    Tests with real competency criteria and the real submission states check.
    """

    def make_course_with_criteria(self, subsection_count):
        """
        Build a published course whose subsections each have a scored problem and a real competency criterion.
        """
        self.start_course()
        with self.store.bulk_operations(self.course.id):
            subsection_keys = [
                self.add_subsection(f'Subsection {number}', with_problem=True) for number in range(subsection_count)
            ]
        self.publish_course()
        # The submission states check reads the course's end date from its overview.
        CourseOverview.load_from_module_store(self.course.id)
        try:
            catalog_api.get_course_run(self.course.id)
        except CourseRun.DoesNotExist:
            catalog_api.create_course_run_for_modulestore_course_with(self.course.id, title=self.course.display_name)
        taxonomy = create_competency_taxonomy(name=f'Competencies of {self.course.id}')
        tag = add_tag_to_taxonomy(taxonomy, 'Critical Thinking')
        for subsection_key in subsection_keys:
            associate_competency_criterion(
                tag.id,
                str(subsection_key),
                rule_type_override=RuleType.GRADE,
                rule_payload_override={'op': 'gte', 'value': 0.75, 'scale': 'percent'},
            )
        return self.course

    def recommend_and_count_queries(self, course):
        """
        Recommend for the learner in a course, starting from empty request caches. Return the result and the queries.
        """
        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries:
            result = get_next_action(course.id, self.learner, request=self.request)
        return result, len(queries)

    def test_query_count_does_not_grow_with_subsections(self):
        small_course = self.make_course_with_criteria(subsection_count=2)
        big_course = self.make_course_with_criteria(subsection_count=50)
        # Warm the caches that outlive a request, so that both measured calls start from the same state.
        self.recommend_and_count_queries(small_course)
        self.recommend_and_count_queries(big_course)

        small_result, small_query_count = self.recommend_and_count_queries(small_course)
        big_result, big_query_count = self.recommend_and_count_queries(big_course)

        assert small_result.reason == NextActionReason.NOT_STARTED
        assert big_result.reason == NextActionReason.NOT_STARTED
        assert big_query_count == small_query_count
