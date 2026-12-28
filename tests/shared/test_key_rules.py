"""The rules file: what each regulator calls a standard key."""

import json
from pathlib import Path

import pytest

from algorithms.base import KeyType, StandardKeys
from core.config import settings
from core.database.models import Community
from shared import key_rules
from shared.crm_repository import CRMRepository

_VENDORED = Path(__file__).resolve().parents[1] / "fixtures" / "key-rules.json"
_SHARED = Path(__file__).resolve().parents[3] / "reference" / "key-rules.json"


@pytest.fixture(autouse=True)
def _reread():
    key_rules.load.cache_clear()
    yield
    key_rules.load.cache_clear()


def _use(monkeypatch, tmp_path, rules) -> None:
    path = tmp_path / "key-rules.json"
    path.write_text(rules if isinstance(rules, str) else json.dumps(rules), encoding="utf-8")
    monkeypatch.setattr(settings, "KEY_RULES_CONFIG_PATH", str(path))


def test_the_cwape_rules():
    assert key_rules.standard_keys("BE-WAL-CWAPE") == StandardKeys(
        max_iterations=3,
        key_types=frozenset(KeyType),
        full_injection=True,
        same_specific_shares=True,
    )


@pytest.mark.parametrize("regulator", ["BE-BRU-BRUGEL", "", None])
def test_a_regulator_without_rules_never_gets_the_cwape_ones(regulator):
    assert key_rules.standard_keys(regulator) is None


def test_a_missing_file_stops_the_service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "KEY_RULES_CONFIG_PATH", str(tmp_path / "none.json"))
    with pytest.raises(RuntimeError, match="KEY_RULES_CONFIG_PATH"):
        key_rules.load()


def test_a_broken_file_stops_the_service(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, "{")
    with pytest.raises(RuntimeError, match="not valid JSON"):
        key_rules.load()


@pytest.mark.parametrize("name", ["prorata_base", "egalitarian_counts"])
def test_a_calculation_the_service_does_not_have_is_refused(monkeypatch, tmp_path, name):
    rules = json.loads(_VENDORED.read_text("utf-8"))
    rules["BE-WAL-CWAPE"]["calculation"][name] = "SOMETHING"
    _use(monkeypatch, tmp_path, rules)
    with pytest.raises(RuntimeError, match="does not have"):
        key_rules.load()


@pytest.mark.skipif(not _SHARED.exists(), reason="not in the monorepo")
def test_the_vendored_copy_is_the_shared_file():
    assert json.loads(_VENDORED.read_text("utf-8")) == json.loads(_SHARED.read_text("utf-8"))


async def test_the_regulator_is_the_communitys(db_session):
    community = Community(name="C", auth_community_id="c", regulator="BE-BRU-BRUGEL")
    db_session.add(community)
    await db_session.flush()
    repository = CRMRepository(db_session)
    assert await repository.get_regulator(community.id) == "BE-BRU-BRUGEL"
    assert await repository.get_regulator(community.id + 1) is None
