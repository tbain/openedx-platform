"""
Application configuration for the competency-based learner API.
"""
from django.apps import AppConfig


class CbeLearnerConfig(AppConfig):
    """
    Configuration for the competency-based learner API, an app with no models.
    """

    name = "lms.djangoapps.cbe_learner"
