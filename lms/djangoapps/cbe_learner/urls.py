"""
The URLs of the competency-based learner API.
"""
from django.conf import settings
from django.urls import re_path

from lms.djangoapps.cbe_learner.views import NextActionView

urlpatterns = [
    re_path(
        fr"^v1/next-action/{settings.COURSE_KEY_PATTERN}/(?P<student_id>[^/]+)$",
        NextActionView.as_view(),
        name="next-action-other-student",
    ),
    re_path(
        fr"^v1/next-action/{settings.COURSE_KEY_PATTERN}$",
        NextActionView.as_view(),
        name="next-action",
    ),
]
