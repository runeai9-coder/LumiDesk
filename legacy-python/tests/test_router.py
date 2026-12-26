"""Router decisions: explicit overrides, scoring, false-positive guards."""

from __future__ import annotations

import copy

import pytest

from core.router import Router


class FakeManager:
    def __init__(self, config):
        self.config = config
        self.slot_paths = {"orchestrator": "o.gguf", "coder": "c.gguf", "backup": "b.gguf", "vision": ""}
        self.current_slot = "orchestrator"
        self.task_running = False
        self.last_routing_decision = None
        self.last_error = None


@pytest.fixture()
def router(repo_config):
    return Router(FakeManager(copy.deepcopy(repo_config)))


def test_explicit_code_override_wins_in_ide(router):
    decision = router.decide("Ember, code mode. Refactor this module.", window_title="Visual Studio Code")
    assert decision.slot == "coder"
    assert decision.explicit_override is True


def test_explicit_general_override_beats_ide_window(router):
    # Regression (v0.1 bug): "ember general mode" inside VS Code routed to Coder.
    decision = router.decide("ember general mode, explain this in plain English", window_title="Visual Studio Code - editor")
    assert decision.slot == "orchestrator"
    assert decision.explicit_override is True


def test_second_opinion_goes_to_backup(router):
    decision = router.decide("Ember, second opinion on this approach")
    assert decision.slot == "backup"
    assert decision.explicit_override is True


def test_no_false_positive_on_backup_word(router):
    # Regression (v0.1 bug): "please backup the file" routed to Backup.
    decision = router.decide("please backup the photos to the external drive")
    assert decision.slot == "orchestrator"
    assert decision.explicit_override is False


def test_no_false_positive_on_encode(router):
    decision = router.decide("encode the video to mp4")
    assert decision.slot == "orchestrator"


def test_coding_keywords_score_to_coder(router):
    decision = router.decide("fix the bug in this traceback")
    assert decision.slot == "coder"
    assert decision.coding_score >= decision.threshold
    assert decision.matched_keywords


def test_ide_window_title_scores_to_coder(router):
    decision = router.decide("check this function", window_title="main.py - Visual Studio Code")
    assert decision.slot == "coder"
    assert decision.matched_ide_titles


def test_plain_chat_stays_orchestrator(router):
    decision = router.decide("what is the weather like today?")
    assert decision.slot == "orchestrator"
    assert decision.coding_score == 0
    # Decision must be serialisable for the UI status bar.
    payload = decision.to_dict()
    assert payload["slot"] == "orchestrator"
    assert "reason" in payload


def test_blender_context_routes_to_coder(router):
    decision = router.decide("run this blender script", window_title="Blender")
    assert decision.slot == "coder"
    assert decision.coding_score >= 2
