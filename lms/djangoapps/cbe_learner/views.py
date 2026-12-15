"""
Views of the competency-based learner API.
"""
from edx_django_utils import monitoring as monitoring_utils
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from edx_rest_framework_extensions.auth.session.authentication import SessionAuthenticationAllowInactiveUser
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.djangoapps.student.models import CourseEnrollment
from lms.djangoapps.cbe_learner.api import get_next_action
from lms.djangoapps.cbe_learner.serializers import NextActionResultSerializer
from lms.djangoapps.course_home_api.utils import get_student_user
from lms.djangoapps.courseware.access import has_access
from openedx.core.lib.api.authentication import BearerAuthenticationAllowInactiveUser


class NextActionView(APIView):
    """
    **Use Cases**

        Request the subsection a learner should work on next in a competency-based course, and the competency
        criteria that working on it can satisfy.

    **Example Requests**

        GET api/cbe_learner/v1/next-action/{course_key}
        GET api/cbe_learner/v1/next-action/{course_key}/{student_id}

        ``student_id`` is the user id of the learner to ask about.

    **Response Values**

        Body consists of the following fields, which are always all present:

        next_action: (object or null) the recommendation, or null when there is none:
            course_id: (str) the course run's key
            url: (str) the Learning MFE link to the recommended subsection
            subsection: Object with the following fields:
                id: (str) the usage key of the recommended subsection
                display_name: (str) the title the course outline gives the subsection
            criteria: List of the learner's remaining criteria on the subsection, in criterion id order, each
                with the following fields:
                criterion_id: (int) the id of the criterion
                tag_id: (int) the id of the competency the criterion belongs to
                competency_name: (str) the name of that competency
                status: (str or null) the label of the learner's mastery status on the criterion, such as
                    "AttemptedNotDemonstrated", or null when the learner has none
                rule: Object with the following fields:
                    rule_type: (str) the type of the rule that decides whether the criterion is demonstrated
                    rule_payload: (object) the parameters of that rule, as stored
        reason: (str) why the learner has this recommendation, or none. One of "continue_available",
            "retry_available", "not_started", "no_criteria_in_course", "all_demonstrated", "nothing_openable"
            or "nothing_actionable".
        resume_url: (str or null) a link to carry on with the course. It is set exactly when next_action is null,
            except for "no_criteria_in_course", where it is null.

        The response names no user.

    **Returns**

        * 200 on success with above fields.
        * 400 if the course run key is malformed.
        * 401 if the user is not authenticated, or the learner is not enrolled and the user is not course staff.
        * 404 if the user names a learner that they may not see, or that does not exist.
    """

    authentication_classes = (
        JwtAuthentication,
        BearerAuthenticationAllowInactiveUser,
        SessionAuthenticationAllowInactiveUser,
    )
    permission_classes = (IsAuthenticated,)

    def get(self, request, *args, **kwargs):
        """
        Return the next action for the requester, for the learner the requester is masquerading as, or for the
        learner the requester names. Only course staff or a CCX coach may name another learner.
        """
        # Step 1: read the course run's key from the URL.
        course_key_string = kwargs["course_key_string"]
        try:
            course_key = CourseKey.from_string(course_key_string)
        except InvalidKeyError:
            return Response({"detail": "The course run key is malformed."}, status=400)

        # Step 2: record who is asking, for monitoring. ``is_staff`` here is the user's global staff flag, recorded
        # as ``ProgressTabView`` does; it is not the course staff access that step 3 computes.
        monitoring_utils.set_custom_attribute("course_id", course_key_string)
        monitoring_utils.set_custom_attribute("user_id", request.user.id)
        monitoring_utils.set_custom_attribute("is_staff", request.user.is_staff)

        # Step 3: work out whose recommendation is being read. Nothing below reads ``request.user``.
        requester_has_staff_access = bool(has_access(request.user, "staff", course_key))
        learner = get_student_user(request, course_key, kwargs.get("student_id"), requester_has_staff_access)

        # Step 4: a learner who is not enrolled has no recommendation, unless course staff is looking.
        enrollment = CourseEnrollment.get_enrollment(learner, course_key)
        learner_is_enrolled = enrollment is not None and enrollment.is_active
        must_refuse_as_not_enrolled = not learner_is_enrolled and not requester_has_staff_access
        if must_refuse_as_not_enrolled:
            return Response("User not enrolled.", status=401)

        # Step 5: recommend, and describe the recommendation.
        next_action_result = get_next_action(course_key, learner, request=request)
        serializer = NextActionResultSerializer(next_action_result, context={"course_key": course_key})
        return Response(serializer.data)
