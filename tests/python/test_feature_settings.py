"""All clients share the same feature budgets and trusted configuration boundary."""

import pytest

from gearfifth.feature_settings import automatic_memory_settings, team_settings
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize(
    "validator,setting",
    [
        (automatic_memory_settings, {"enabled": "true"}),
        (automatic_memory_settings, {"max_bytes": 100}),
        (automatic_memory_settings, {"max_sources": True}),
        (automatic_memory_settings, {"max_sources": 65}),
        (team_settings, {"max_subagents": 0}),
        (team_settings, {"max_subagents": 9}),
        (team_settings, {"max_workers": 9}),
        (team_settings, {"max_workers": 2, "max_subagents": 2}),
        (team_settings, {"max_requests": True}),
        (team_settings, {"extra": 1}),
    ],
)
def test_invalid_feature_settings_fail_for_every_client(validator, setting):
    with pytest.raises(GearFifthError):
        validator(setting)
