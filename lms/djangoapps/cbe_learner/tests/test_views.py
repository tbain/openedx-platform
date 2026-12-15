"""
Tests for the next action endpoint: who may ask for whose recommendation, and what the response looks like.

``NextActionViewTests`` replaces ``get_next_action`` with a mock that returns a canned result, so each test shows
which learner the view asked about. ``NextActionViewEndToEndTests`` replaces nothing.
"""
from unittest.mock import ANY, patch

import ddt
from django.urls import reverse
from openedx_learning.api import RemainingCriterion
from openedx_learning.models_api import MasteryStatus, RuleType

from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.tests.factories import UserFactory
from lms.djangoapps.cbe_learner.api import NOTHING_ACTIONABLE, NextAction, NextActionResult
from lms.djangoapps.cbe_learner.recommendation import RETRY_AVAILABLE
from lms.djangoapps.course_home_api.tests.utils import BaseCourseHomeTests

GET_NEXT_ACTION_PATH = "lms.djangoapps.cbe_learner.views.get_next_action"
MALFORMED_COURSE_KEY_URL = "/api/cbe_learner/v1/next-action/a+b+c"
MISSING_USER_ID = 987654321
RESUME_URL = "https://courses.example.com/api/courseware/jump_to/the-last-block"
SUBSECTION_URL_TEMPLATE = "https://learning.example.com/course/{course_id}/{subsection_id}"


class NextActionViewTestBase(BaseCourseHomeTests):
    """
    Helpers for the next action endpoint's tests: a course, a signed-in learner (``self.user``), and a staff user.
    """

    def build_url(self, learner_id=None):
        """
        Return the URL of the endpoint for the course, naming the learner when an id is given.
        """
        if learner_id is None:
            return reverse("cbe-learner:next-action", args=[self.course.id])
        return reverse("cbe-learner:next-action-other-student", args=[self.course.id, learner_id])

    def make_enrolled_learner(self):
        """
        Create a learner who is enrolled in the course.
        """
        learner = UserFactory()
        CourseEnrollment.enroll(learner, self.course.id)
        return learner


@ddt.ddt
class NextActionViewTests(NextActionViewTestBase):
    """
    Tests for the endpoint with ``get_next_action`` replaced by a mock.
    """

    def setUp(self):
        super().setUp()
        patcher = patch(GET_NEXT_ACTION_PATH)
        self.mock_get_next_action = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_get_next_action.return_value = NextActionResult(
            next_action=None, reason=NOTHING_ACTIONABLE, resume_url=RESUME_URL,
        )

    def make_criterion(self, subsection_key, criterion_id, status):
        """
        Build a remaining criterion on a subsection.
        """
        return RemainingCriterion(
            criterion_id=criterion_id,
            tag_id=41,
            competency_name="Writing Poetry",
            object_id=str(subsection_key),
            status=status,
            rule_type=RuleType.GRADE,
            rule_payload={"op": "gte", "value": 0.75, "scale": "percent"},
        )

    def make_next_action_result(self):
        """
        Build a result that recommends a subsection with one criterion that the learner has attempted.
        """
        subsection_key = self.course.id.make_usage_key("sequential", "poetry_assignment_1")
        subsection_url = SUBSECTION_URL_TEMPLATE.format(course_id=self.course.id, subsection_id=subsection_key)
        criterion = self.make_criterion(subsection_key, 91, MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED)
        next_action = NextAction(
            subsection_key=subsection_key,
            subsection_title="Poetry Assignment 1",
            subsection_url=subsection_url,
            remaining_criteria=[criterion],
        )
        return NextActionResult(next_action=next_action, reason=RETRY_AVAILABLE, resume_url=None)

    def assert_asked_about(self, learner):
        """
        Assert that the view asked ``get_next_action`` for this course run and this learner, once.
        """
        self.mock_get_next_action.assert_called_once_with(self.course.id, learner, request=ANY)

    def assert_refused_as_not_found(self, response):
        """
        Assert a 404 whose body gives no recommendation, and that ``get_next_action`` was not called.
        """
        assert response.status_code == 404
        for key_of_a_recommendation in ("next_action", "reason", "resume_url"):
            assert key_of_a_recommendation not in response.json()
        self.mock_get_next_action.assert_not_called()

    def test_recommendation_response_shape(self):
        CourseEnrollment.enroll(self.user, self.course.id)
        next_action_result = self.make_next_action_result()
        self.mock_get_next_action.return_value = next_action_result
        subsection_key = next_action_result.next_action.subsection_key

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        assert response.json() == {
            "next_action": {
                "course_id": str(self.course.id),
                "url": SUBSECTION_URL_TEMPLATE.format(course_id=self.course.id, subsection_id=subsection_key),
                "subsection": {"id": str(subsection_key), "display_name": "Poetry Assignment 1"},
                "criteria": [
                    {
                        "criterion_id": 91,
                        "tag_id": 41,
                        "competency_name": "Writing Poetry",
                        "status": "AttemptedNotDemonstrated",
                        "rule": {
                            "rule_type": "Grade",
                            "rule_payload": {"op": "gte", "value": 0.75, "scale": "percent"},
                        },
                    },
                ],
            },
            "reason": "retry_available",
            "resume_url": None,
        }

    def test_no_recommendation_response_shape(self):
        CourseEnrollment.enroll(self.user, self.course.id)

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        assert response.json() == {"next_action": None, "reason": "nothing_actionable", "resume_url": RESUME_URL}

    def test_response_names_no_user(self):
        CourseEnrollment.enroll(self.user, self.course.id)
        self.mock_get_next_action.return_value = self.make_next_action_result()

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        response_text = response.content.decode()
        assert self.user.username not in response_text
        assert self.user.email not in response_text
        for key_naming_a_user in ("user_id", "username", "email"):
            assert key_naming_a_user not in response_text

    def test_enrolled_learner_gets_their_own_result(self):
        CourseEnrollment.enroll(self.user, self.course.id)

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        self.assert_asked_about(self.user)

    def test_anonymous_caller_is_asked_to_sign_in(self):
        self.client.logout()

        response = self.client.get(self.build_url())

        assert response.status_code == 401
        self.mock_get_next_action.assert_not_called()

    def test_malformed_course_key(self):
        response = self.client.get(MALFORMED_COURSE_KEY_URL)

        assert response.status_code == 400
        assert response.json()["detail"] == "The course run key is malformed."
        self.mock_get_next_action.assert_not_called()

    @ddt.data(False, True)
    def test_caller_who_is_not_enrolled(self, was_enrolled_before):
        if was_enrolled_before:
            CourseEnrollment.enroll(self.user, self.course.id)
            CourseEnrollment.unenroll(self.user, self.course.id)

        response = self.client.get(self.build_url())

        assert response.status_code == 401
        assert response.data == "User not enrolled."
        self.mock_get_next_action.assert_not_called()

    def test_learner_naming_another_learner(self):
        CourseEnrollment.enroll(self.user, self.course.id)
        other_learner = self.make_enrolled_learner()

        response = self.client.get(self.build_url(other_learner.id))

        self.assert_refused_as_not_found(response)

    def test_refusal_does_not_reveal_whether_the_named_user_exists(self):
        CourseEnrollment.enroll(self.user, self.course.id)
        other_learner = self.make_enrolled_learner()

        first_response = self.client.get(self.build_url(other_learner.id))
        second_response = self.client.get(self.build_url(MISSING_USER_ID))

        assert first_response.status_code == 404
        assert second_response.status_code == 404
        assert first_response.json() == second_response.json()

    def test_learner_naming_a_missing_user(self):
        CourseEnrollment.enroll(self.user, self.course.id)

        response = self.client.get(self.build_url(MISSING_USER_ID))

        self.assert_refused_as_not_found(response)

    def test_unenrolled_caller_naming_a_learner(self):
        learner = self.make_enrolled_learner()

        response = self.client.get(self.build_url(learner.id))

        self.assert_refused_as_not_found(response)

    def test_staff_naming_a_missing_user(self):
        self.switch_to_staff()

        response = self.client.get(self.build_url(MISSING_USER_ID))

        self.assert_refused_as_not_found(response)

    def test_staff_naming_a_learner(self):
        learner = self.make_enrolled_learner()
        self.switch_to_staff()

        response = self.client.get(self.build_url(learner.id))

        assert response.status_code == 200
        self.assert_asked_about(learner)

    def test_staff_naming_an_unenrolled_learner(self):
        unenrolled_learner = self.make_enrolled_learner()
        CourseEnrollment.unenroll(unenrolled_learner, self.course.id)
        self.switch_to_staff()

        response = self.client.get(self.build_url(unenrolled_learner.id))

        assert response.status_code == 200
        self.assert_asked_about(unenrolled_learner)

    def test_staff_masquerading_as_a_learner(self):
        learner = self.make_enrolled_learner()
        self.switch_to_staff()
        self.update_masquerade(username=learner.username)

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        self.assert_asked_about(learner)

    def test_staff_masquerading_as_the_learner_role(self):
        self.switch_to_staff()
        self.update_masquerade(role="student")

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        self.assert_asked_about(self.staff_user)

    def test_staff_masquerading_as_an_unenrolled_learner(self):
        learner = self.make_enrolled_learner()
        self.switch_to_staff()
        self.update_masquerade(username=learner.username)

        response_while_enrolled = self.client.get(self.build_url())

        assert response_while_enrolled.status_code == 200
        self.assert_asked_about(learner)

        # The platform drops a masquerade as a learner who has since left the course, so the staff user is asked about.
        self.mock_get_next_action.reset_mock()
        CourseEnrollment.unenroll(learner, self.course.id)

        response_after_unenrolling = self.client.get(self.build_url())

        assert response_after_unenrolling.status_code == 200
        self.assert_asked_about(self.staff_user)

    def test_staff_without_an_enrollment(self):
        self.switch_to_staff()

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        self.assert_asked_about(self.staff_user)


class NextActionViewEndToEndTests(NextActionViewTestBase):
    """
    Tests for the endpoint with nothing replaced.
    """

    def test_course_without_criteria_end_to_end(self):
        CourseEnrollment.enroll(self.user, self.course.id)

        response = self.client.get(self.build_url())

        assert response.status_code == 200
        assert response.json() == {"next_action": None, "reason": "no_criteria_in_course", "resume_url": None}
