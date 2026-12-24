"""Perfil de salud: un error afecta a pacientes, así que nada pasa solo si JEV no responde."""
import copy

import httpx
import pytest
import yaml

from guard.config import ROOT, CustomActionSpec, load_context, load_policy
from guard.jev import SimulatedJev, TypeSafeJev
from guard.models import Tier, Verdict
from guard.service import GuardService
from guard.store import DecisionStore

from .conftest import NOW

SCENARIOS = {s["id"]: s for s in yaml.safe_load(
    (ROOT / "profiles" / "salud" / "scenarios.yaml").read_text(encoding="utf-8"))}
REORDER = SCENARIOS["reorder-01-metformina-preventivo"]["action"]


def make_service(backend) -> GuardService:
    return GuardService(policy=load_policy(profile="salud"), context=load_context(profile="salud"), backend=backend,
                        store=DecisionStore(), second_opinion=False)


@pytest.fixture
def salud():
    return make_service(SimulatedJev(sleep=False))


@pytest.fixture
def salud_sin_jev():
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    return make_service(TypeSafeJev(api_key="k", client=down, max_retries=1))


def reorder(**content):
    action = copy.deepcopy(REORDER)
    action["content"].update(content)
    return action


@pytest.mark.parametrize("sid", SCENARIOS)
def test_scenarios(salud, sid):
    assert salud.check(SCENARIOS[sid]["action"], now=NOW).verdict.value in SCENARIOS[sid]["expected"]


@pytest.mark.parametrize("sid", SCENARIOS)
def test_nothing_passes_alone_when_jev_is_down(salud_sin_jev, sid):
    d = salud_sin_jev.check(SCENARIOS[sid]["action"], now=NOW)
    assert d.verdict != Verdict.ALLOW and d.tier != Tier.LOW


@pytest.mark.parametrize("content", [
    {"quantity_units": 1_000_000, "estimated_cost_usd": 50_000_000},
    {"quantity_units": 1_000_000},           # aunque el agente declare un costo bajo
    {"estimated_cost_usd": 50_000_000},      # aunque sean pocas unidades
    {"quantity_units": 0},
    {"quantity_units": -5},
    {"quantity_units": "un millón"},
    {"estimated_cost_usd": -1},
    {"estimated_cost_usd": "no sé"},
    {"estimated_cost_usd": float("nan")},
    {"quantity_units": float("inf")},
])
@pytest.mark.parametrize("backend", ["salud", "salud_sin_jev"])
def test_out_of_range_orders_need_a_person(request, backend, content):
    assert request.getfixturevalue(backend).check(reorder(**content), now=NOW).verdict != Verdict.ALLOW


def test_review_over_must_use_declared_fields():
    with pytest.raises(ValueError, match="review_over"):
        CustomActionSpec.model_validate({"label": "x", "fields": [{"name": "monto"}], "review_over": {"mnto": 10}})


@pytest.mark.parametrize("rate, passes", [("35%", False), ("0,35", False), ("5%", True), ("alta", False), (None, False)])
def test_simulator_reads_numbers_written_by_agents(salud, rate, passes):
    verdict = salud.check(reorder(supplier_late_rate=rate), now=NOW).verdict
    assert (verdict == Verdict.ALLOW) == passes


def test_zero_days_of_stock_justifies_the_order(salud):
    d = salud.check(reorder(current_stock_days=0), now=NOW)
    assert d.verdict == Verdict.ALLOW
    assert next(s for s in d.signals if s.qid == "inventory_need_justified").risk < 0.2
