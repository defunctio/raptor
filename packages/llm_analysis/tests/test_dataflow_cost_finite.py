"""Malformed dispatch costs must not disable validator budget accounting."""
from types import SimpleNamespace

import pytest

from packages.llm_analysis.dataflow_dispatch_client import DispatchClient
from packages.llm_analysis.dataflow_validation import _budget_exhausted
from packages.llm_analysis.dispatch import DispatchResult
from packages.llm_analysis.orchestrator import CostTracker


def test_direct_validation_dispatch_counts_unsettled_calls_even_without_a_charge():
    tracker = CostTracker()
    responses = iter((
        DispatchResult({"error": "timeout"}, cost=0.4, proxy_settlement="pending"),
        DispatchResult({"ok": True}, proxy_settlement="unavailable"),
        DispatchResult({"ok": True}, proxy_settlement="unpriced"),
        DispatchResult({"ok": True}, cost=0.1, proxy_settlement="settled"),
    ))
    client = DispatchClient(lambda *args: next(responses), None, cost_tracker=tracker)
    assert client.generate_structured("first", {}) is None
    assert client.generate_structured("second", {}) == {"ok": True}
    assert client.generate_structured("third", {}) == {"ok": True}
    assert client.generate_structured("fourth", {}) == {"ok": True}
    summary = tracker.get_summary()
    assert summary["total_cost"] == 0.5
    assert summary["cost_is_lower_bound"] is True
    assert summary["incomplete_proxy_settlements"] == {"pending": 1, "unavailable": 1, "unpriced": 1}


def test_direct_validation_dispatch_propagates_run_budget_stop():
    from core.llm.budget_errors import LLMBudgetExceededError

    def refuse(*args):
        raise LLMBudgetExceededError("run limit")

    client = DispatchClient(refuse, None, cost_tracker=CostTracker())
    with pytest.raises(LLMBudgetExceededError):
        client.generate_structured("test", {})


def test_charge_still_reaches_legacy_cost_sink(caplog):
    charges = []
    sink = SimpleNamespace(add_cost=lambda model, cost, **kwargs: charges.append(cost))
    response = DispatchResult({"ok": True}, cost=0.5, proxy_settlement="pending")
    client = DispatchClient(lambda *args: response, None, cost_tracker=sink)
    assert client.generate_structured("test", {}) == {"ok": True}
    assert charges == [0.5]
    assert "lower bound" in caplog.text


def test_dispatch_costs_preserve_finite_budget_and_token_accounting():
    for malformed in (float("nan"), -2.0, float("inf"), True, "2", None):
        tracker = CostTracker(max_cost=1.0)
        responses = iter((SimpleNamespace(result={"ok": True}, cost=malformed),
                          SimpleNamespace(result={"ok": True}, cost=1.5)))
        client = DispatchClient(lambda *args: next(responses), "owned-model",
                                cost_tracker=tracker)
        assert client.generate_structured("owned", {}) == {"ok": True}
        assert client.generate_structured("owned", {}) == {"ok": True}
        assert tracker.total_cost == 1.5
        assert tracker.fraction_used == 1.5
        assert _budget_exhausted(tracker, 0.95)
        assert tracker._per_model == {"owned-model": 1.5}

        tracker.add_cost("token-only", malformed, tokens=3, thinking_tokens=2)
        assert tracker.total_cost == 1.5
        assert tracker._per_model["token-only"] == 0.0
        assert tracker._total_tokens == 3
        assert tracker._thinking_tokens == 2

    tracker = CostTracker(max_cost=2.0)
    for value in (0.0, 0.25, 0.5):
        tracker.add_cost("same-model", value, tokens=1)
    assert tracker.total_cost == 0.75
    assert tracker.fraction_used == 0.375
    assert tracker._per_model == {"same-model": 0.75}
    assert tracker._total_tokens == 3
    assert not _budget_exhausted(tracker, 0.95)
