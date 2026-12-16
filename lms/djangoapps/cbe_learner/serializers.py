"""
Serializers for the next action response.

They read from the dataclasses in ``lms.djangoapps.cbe_learner.api`` and name no user: the response says what to do
next, not who it is for.

A nested serializer declared with ``source="*"`` is given the whole object, so the response can nest fields that
the dataclass keeps flat.
"""
from rest_framework import serializers

from lms.djangoapps.course_home_api.serializers import ReadOnlySerializer


class RuleSerializer(ReadOnlySerializer):
    """
    The rule that decides whether a criterion is demonstrated, as it is stored.
    """

    rule_type = serializers.CharField()
    rule_payload = serializers.DictField()


class CriterionSerializer(ReadOnlySerializer):
    """
    A competency criterion the learner has still to demonstrate, from a ``RemainingCriterion``.
    """

    criterion_id = serializers.IntegerField()
    tag_id = serializers.IntegerField()
    competency_name = serializers.CharField()
    status = serializers.SerializerMethodField()
    rule = RuleSerializer(source="*")

    def get_status(self, criterion):
        """
        Return the label of the learner's mastery status on the criterion, or ``None`` when they have none.
        """
        if criterion.status is None:
            return None
        return criterion.status.label


class SubsectionSerializer(ReadOnlySerializer):
    """
    The subsection a ``NextAction`` recommends.
    """

    id = serializers.CharField(source="subsection_key")
    display_name = serializers.CharField(source="subsection_title")


class NextActionSerializer(ReadOnlySerializer):
    """
    The recommended subsection and the criteria that working on it can satisfy, from a ``NextAction``.

    The serializer context must hold the course run's key as ``course_key``.
    """

    course_id = serializers.SerializerMethodField()
    url = serializers.CharField(source="subsection_url")
    subsection = SubsectionSerializer(source="*")
    criteria = CriterionSerializer(many=True, source="remaining_criteria")

    def get_course_id(self, _next_action):
        """
        Return the course run's key, which the serializer context supplies.
        """
        return str(self.context["course_key"])


class NextActionResultSerializer(ReadOnlySerializer):
    """
    The response body, from a ``NextActionResult``. It always has ``next_action``, ``reason`` and ``resume_url``.

    The serializer context must hold the course run's key as ``course_key``.
    """

    next_action = NextActionSerializer(allow_null=True)
    reason = serializers.CharField()
    resume_url = serializers.CharField(allow_null=True)
