"""``POST /`` with a column mapping, and ``GET /generation/{id}``.

Same stack as ``test_generation_routes.py``: real Postgres, storage and NATS
mocked where ``api.generation.service`` imports them.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text

from api.generation import service as service_module
from core.database.models import Community
from shared import problem_size
from shared.const import FileErrorCode, GenerationStatus
from shared.models.local_models import GenerationModel
from tests.factories.generation_factory import create_generation
from tests.factories.subscription_factory import create_community, create_subscription

_MAPPING = {
    "consumers": {"Alice": "consumption:1", "Bob": "consumption:2"},
    "injection": ["injection:1", "injection:2"],
}
_FILE = (
    "data.csv",
    b"#optimce-consumption-v1;format=ores;restored_cells=0\n"
    b"timestamp,consumption:1,consumption:2,injection:1,injection:2\n"
    b"2025-03-01T00:00:00Z,1,2,3,4\n",
    "text/csv",
)


def _headers(community: Community, locale: str = "en") -> dict[str, str]:
    return {
        "x-user-id": "test|admin",
        "x-community-id": community.auth_community_id,
        "x-user-role": "ADMIN",
        "accept-language": locale,
    }


async def _subscribed_community(db_session) -> Community:
    community = await create_community(db_session)
    await create_subscription(db_session, id_community=community.id, is_active=True)
    return community


@pytest.fixture
def upload(monkeypatch) -> AsyncMock:
    upload = AsyncMock()
    monkeypatch.setattr(service_module.storage, "upload", upload)
    monkeypatch.setattr(service_module, "get_jetstream", MagicMock())
    monkeypatch.setattr(service_module, "send_event", AsyncMock())
    return upload


async def _start(client, db_session, *, locale="en", file=_FILE, **form):
    community = await _subscribed_community(db_session)
    response = await client.post(
        "/",
        headers=_headers(community, locale),
        files={"file": file},
        data={
            "name": "gen",
            "algorithm_name": "brute_force",
            "inputs": json.dumps({"iterations": 1}),
            **form,
        },
    )
    return community, response


async def test_a_mapping_replaces_the_injection_name(upload, client, db_session):
    community, response = await _start(
        client,
        db_session,
        column_mapping=json.dumps(_MAPPING),
        injection_name="sent by an older screen, ignored",
    )

    assert response.status_code == 200, response.text
    id_generation = response.json()["data"]["id"]
    row = (
        await db_session.execute(select(GenerationModel).where(GenerationModel.id == id_generation))
    ).scalar_one()
    assert row.injection_name is None
    assert row.column_mapping == _MAPPING

    detail = await client.get(f"/generation/{id_generation}", headers=_headers(community))
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"] == {
        "id": id_generation,
        "name": "gen",
        "status": int(GenerationStatus.PENDING),
        "error_message": None,
        "error_code": None,
        "error_params": None,
        "column_mapping": _MAPPING,
    }


async def test_without_a_mapping_nothing_changes(upload, client, db_session):
    _community, response = await _start(
        client, db_session, injection_name="P", file=("d.csv", b"P,A,B\n1,2,3\n", "text/csv")
    )

    assert response.status_code == 200, response.text
    # SQL's NULL, not JSON's: the CHECK constraint tells the two apart.
    stored = await db_session.execute(
        text("SELECT injection_name, column_mapping IS NULL FROM generation WHERE id = :id"),
        {"id": response.json()["data"]["id"]},
    )
    assert stored.one() == ("P", True)


@pytest.mark.parametrize(
    ("form", "error_code", "message"),
    [
        (
            {"column_mapping": '{"consumers": []}'},
            2025,
            "The column mapping is not valid (code: 2025)",
        ),
        (
            {"column_mapping": json.dumps({**_MAPPING, "injection": ["consumption:2"]})},
            2026,
            "A file column can only be used once. Used several times: consumption:2 (code: 2026)",
        ),
        ({}, 2027, "Name the injection column, or map the columns of the file (code: 2027)"),
    ],
    ids=["invalid", "column-twice", "neither"],
)
async def test_refuses_a_bad_mapping_before_storing_the_file(
    form, error_code, message, upload, client, db_session
):
    community, response = await _start(client, db_session, **form)

    assert response.status_code == 422
    assert response.json() == {"data": message, "error_code": error_code}
    upload.assert_not_awaited()
    rows = await db_session.execute(
        select(GenerationModel).where(GenerationModel.id_community == community.id)
    )
    assert rows.all() == []


async def test_a_refusal_names_the_columns_in_every_language(upload, client, db_session):
    many = {"consumers": {f"C{i}": "same{braces}" for i in range(3)}, "injection": ["p"]}
    for locale in ("fr", "en", "de", "nl"):
        _community, response = await _start(
            client, db_session, locale=locale, column_mapping=json.dumps(many)
        )
        assert "same{braces}" in response.json()["data"]


@pytest.mark.parametrize(("limit", "status_code"), [(2, 200), (1, 422)])
async def test_only_the_mapped_participants_count_in_the_size(
    limit, status_code, upload, client, db_session, monkeypatch
):
    # 2 participants x 1 data row, out of four columns of values.
    monkeypatch.setattr(problem_size, "MAX_PROBLEM_CELLS", limit)

    _community, response = await _start(client, db_session, column_mapping=json.dumps(_MAPPING))

    assert response.status_code == status_code, response.text


# ---------------------------------------------------------------------------
# GET /generation/{id}
# ---------------------------------------------------------------------------


async def test_the_detail_of_a_failed_run_carries_the_coded_error(client, db_session):
    community = await _subscribed_community(db_session)
    generation = await create_generation(
        db_session,
        id_community=community.id,
        status=GenerationStatus.FAILED,
        error_message="parse_failed: column 'B' has 1 empty or non-numeric cell(s)",
        error_code=FileErrorCode.NON_NUMERIC_VALUE,
        error_params={"column": "B", "row": 12},
    )

    response = await client.get(f"/generation/{generation.id}", headers=_headers(community))

    data = response.json()["data"]
    assert data["status"] == int(GenerationStatus.FAILED)
    assert data["error_code"] == "FILE_NON_NUMERIC_VALUE"
    assert data["error_params"] == {"column": "B", "row": 12}
    assert data["error_message"].startswith("parse_failed:")
    assert data["column_mapping"] is None


async def test_the_detail_is_scoped_to_the_community(client, db_session):
    other = await _subscribed_community(db_session)
    generation = await create_generation(db_session, id_community=other.id)
    community = await _subscribed_community(db_session)

    for id_generation in (generation.id, 999_999):
        response = await client.get(f"/generation/{id_generation}", headers=_headers(community))
        assert response.status_code == 404
        assert response.json()["error_code"] == 2007
