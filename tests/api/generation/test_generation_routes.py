"""
Integration tests for api/generation/routes.py.

These tests run the full ASGI stack against a real Postgres. NATS is mocked
at the import location (`api.generation.service.send_event` /
`api.generation.service.get_jetstream`) so no broker is required.

Auth follows the same pattern as test_subscription_routes.py: send the
x-user-id / x-community-id / x-user-role headers KrakenD would forward,
and the GatewayScopeMiddleware turns them into ContextVars.

Every test must also create an active `algorithm` subscription, otherwise
the router-level `require_feature(FeatureName.ALGORITHM)` returns 403.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from core.database.models import Community
from core.middleware.request_limits import MAX_BODY_BYTES, UPLOAD_MAX_BODY_BYTES
from shared.const import GenerationStatus
from shared.models.local_models import (
    AllocationKeyGeneratedModel,
    ConsumerGeneratedModel,
    GenerationModel,
    IterationGeneratedModel,
)
from shared.problem_size import MAX_PROBLEM_CELLS
from tests.factories.generation_factory import (
    create_full_key_tree,
    create_generation,
)
from tests.factories.subscription_factory import (
    create_community,
    create_subscription,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _admin_headers(community: Community) -> dict[str, str]:
    return {
        "x-user-id": "test|admin",
        "x-community-id": community.auth_community_id,
        "x-user-role": "ADMIN",
    }


# Helpers for the multipart POST /generation/ shape. The route accepts the
# file as ``files["file"]`` and the metadata (including ``inputs`` as a JSON
# string) as ``data``. Tests mock ``api.generation.service.storage.upload``
# so no real MinIO is contacted.
_DEFAULT_FILE = ("data.csv", b"col1,col2,production\n1,2,3\n", "text/csv")


def _multipart_payload(
    *,
    name: str = "my generation",
    injection_name: str = "production",
    algorithm_name: str = "brute_force",
    inputs: dict | None = None,
    file: tuple[str, bytes, str] | None = None,
) -> dict:
    """Build the kwargs for ``client.post`` to hit the multipart endpoint."""
    return {
        "files": {"file": file or _DEFAULT_FILE},
        "data": {
            "name": name,
            "injection_name": injection_name,
            "algorithm_name": algorithm_name,
            "inputs": json.dumps(inputs if inputs is not None else {"iterations": 2}),
        },
    }


def _multipart_body(
    boundary: str,
    *,
    name: str,
    injection_name: str,
    algorithm_name: str,
    inputs: dict,
    filename: str,
    file_bytes: bytes,
) -> bytes:
    """Hand-build a raw multipart/form-data body for POST /generation/.

    Returns raw bytes so the test can feed them to httpx via ``content=`` (an
    async generator), which makes httpx send Transfer-Encoding: chunked with no
    Content-Length — the exact shape RequestLimitsMiddleware cannot screen.
    ``_multipart_payload`` can't be used here: its ``files=``/``data=`` kwargs
    make httpx compute a Content-Length, which the middleware would catch first.
    """
    delim = f"--{boundary}".encode()

    def _field(field_name: str, value: str) -> bytes:
        return (
            delim
            + b"\r\n"
            + f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'.encode()
            + value.encode()
            + b"\r\n"
        )

    return b"".join(
        [
            _field("name", name),
            _field("injection_name", injection_name),
            _field("algorithm_name", algorithm_name),
            _field("inputs", json.dumps(inputs)),
            delim
            + b"\r\n"
            + f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
            + b"Content-Type: text/csv\r\n\r\n"
            + file_bytes
            + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )


async def _community_with_subscription(db_session) -> Community:
    """Generation routes are gated by `require_feature(ALGORITHM)`.

    Every test that hits a generation route needs both the community row
    (so `resolve_internal_community` can resolve the auth id) and an active
    subscription (so `require_feature` lets the request through).
    """
    community = await create_community(db_session)
    await create_subscription(db_session, id_community=community.id, is_active=True)
    return community


# ---------------------------------------------------------------------------
# GET /generation/algorithms
# ---------------------------------------------------------------------------


async def test_get_algorithms_returns_brute_force_and_olagsa(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get("/algorithms", headers=_admin_headers(community))

    assert response.status_code == 200
    body = response.json()
    assert body["error_code"] == 0
    names = {algo["name"] for algo in body["data"]}
    assert "brute_force" in names
    assert "olagsa" in names


# ---------------------------------------------------------------------------
# GET /generation/algorithms/{algorithm_name}
# ---------------------------------------------------------------------------


async def test_get_algorithm_inputs_brute_force_returns_input_schema(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get("/algorithms/brute_force", headers=_admin_headers(community))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["name"] == "brute_force"
    assert data["queue"] == "optimce.allocation.brute_force"
    schema = data["input_schema"]
    assert "iterations" in schema["properties"]


async def test_get_algorithm_inputs_olagsa_returns_input_schema(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get("/algorithms/olagsa", headers=_admin_headers(community))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["name"] == "olagsa"
    properties = data["input_schema"]["properties"]
    assert "iterations" in properties
    assert "population_size" in properties


async def test_get_algorithm_inputs_unknown_returns_404_with_2010(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get(
        "/algorithms/does_not_exist",
        headers=_admin_headers(community),
    )

    assert response.status_code == 404
    assert response.json()["error_code"] == 2010  # ALGORITHM_NOT_FOUND


# ---------------------------------------------------------------------------
# GET /generation/  (list)
# ---------------------------------------------------------------------------


async def test_get_generations_empty_returns_pagination_zero(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get("/", headers=_admin_headers(community))

    assert response.status_code == 200
    body = response.json()
    assert body["error_code"] == 0
    assert body["data"] == []
    assert body["pagination"]["total"] == 0


async def test_get_generations_returns_only_current_community(client, db_session):
    community_a = await _community_with_subscription(db_session)
    community_b = await _community_with_subscription(db_session)
    await create_generation(db_session, id_community=community_a.id, name="A row")
    await create_generation(db_session, id_community=community_b.id, name="B row")

    response = await client.get("/", headers=_admin_headers(community_a))

    assert response.status_code == 200
    body = response.json()
    assert body["pagination"]["total"] == 1
    assert len(body["data"]) == 1
    assert body["data"][0]["name"] == "A row"


async def test_get_generations_filter_by_status(client, db_session):
    community = await _community_with_subscription(db_session)
    await create_generation(db_session, id_community=community.id, status=GenerationStatus.PENDING)
    await create_generation(db_session, id_community=community.id, status=GenerationStatus.PENDING)
    success = await create_generation(
        db_session,
        id_community=community.id,
        status=GenerationStatus.SUCCESS,
        name="successful",
    )

    response = await client.get("/?status=1", headers=_admin_headers(community))

    assert response.status_code == 200
    body = response.json()
    assert body["pagination"]["total"] == 1
    assert body["data"][0]["id"] == success.id
    assert body["data"][0]["status"] == int(GenerationStatus.SUCCESS)


async def test_get_generations_pagination(client, db_session):
    community = await _community_with_subscription(db_session)
    for _ in range(3):
        await create_generation(db_session, id_community=community.id)

    response = await client.get("/?page=1&page_size=2", headers=_admin_headers(community))

    assert response.status_code == 200
    body = response.json()
    assert body["pagination"]["total"] == 3
    assert body["pagination"]["total_pages"] == 2
    assert len(body["data"]) == 2


# ---------------------------------------------------------------------------
# POST /generation/  (start) — NATS + storage mocked
#
# The route is multipart/form-data: the file is uploaded alongside the
# metadata, the service uploads it to MinIO and stores the object key on
# the row, and the worker is responsible for deleting it. All POST tests
# mock ``storage.upload`` so no real MinIO is needed; the assertion
# pattern is "uploader was awaited with a key matching the persisted row".
# ---------------------------------------------------------------------------


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_brute_force_publishes_event_and_returns_pending(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(name="my generation", inputs={"iterations": 2}),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["error_code"] == 0
    assert body["data"]["status"] == int(GenerationStatus.PENDING)
    new_id = body["data"]["id"]

    # The file was uploaded to MinIO exactly once before publishing.
    mock_upload.assert_awaited_once()
    uploaded_key = mock_upload.await_args.args[0]
    uploaded_content = mock_upload.await_args.args[1]
    assert uploaded_key.startswith(f"allocations/{community.id}/")
    assert uploaded_key.endswith("/data.csv")
    assert uploaded_content == _DEFAULT_FILE[1]

    # The NATS publish was performed once on the algorithm's queue.
    mock_send.assert_awaited_once()
    args, _kwargs = mock_send.call_args
    assert args[1] == "optimce.allocation.brute_force"
    event = args[2]
    assert event.type == "generation.requested"
    assert event.data == {"generation_id": new_id}

    # The row was persisted with the uploaded key.
    row = (
        await db_session.execute(select(GenerationModel).where(GenerationModel.id == new_id))
    ).scalar_one()
    assert row.status == GenerationStatus.PENDING
    assert row.algorithm_name == "brute_force"
    assert row.algorithm_version == "1.0"
    assert row.inputs == {"iterations": 2, "standard_only": True}
    assert row.id_community == community.id
    assert row.file_storage_key == uploaded_key
    assert row.file_name == "data.csv"

    # Happy path: no rollback, so service.storage.delete is never called.
    mock_delete.assert_not_awaited()


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_then_list_returns_the_new_row(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    create = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(name="round trip", inputs={"iterations": 1}),
    )
    assert create.status_code == 200
    new_id = create.json()["data"]["id"]

    listing = await client.get("/", headers=_admin_headers(community))

    assert listing.status_code == 200
    ids = [row["id"] for row in listing.json()["data"]]
    assert new_id in ids


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_olagsa_publishes_to_olagsa_queue(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(name="olagsa run", algorithm_name="olagsa", inputs={"iterations": 1}),
    )

    assert response.status_code == 200
    mock_upload.assert_awaited_once()
    mock_send.assert_awaited_once()
    assert mock_send.call_args[0][1] == "optimce.allocation.olagsa"


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_unknown_algorithm_returns_404_with_2010(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(algorithm_name="missing", inputs={}),
    )

    assert response.status_code == 404
    assert response.json()["error_code"] == 2010
    mock_send.assert_not_awaited()
    # Validation happens before upload, so MinIO is never touched.
    mock_upload.assert_not_awaited()


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_invalid_inputs_returns_422_with_2012(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(inputs={"iterations": 99}),  # ge=1, le=3
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == 2012
    mock_send.assert_not_awaited()
    mock_upload.assert_not_awaited()


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_olagsa_four_iterations_returns_422_with_2012(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    """A key has at most 3 iterations. OLAGSA used to accept 4 and fail in
    the worker after evaluating its whole initial population."""
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(algorithm_name="olagsa", inputs={"iterations": 4}),
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == 2012
    mock_send.assert_not_awaited()
    mock_upload.assert_not_awaited()


async def test_start_generation_malformed_inputs_json_returns_422(client, db_session):
    """A non-JSON or non-object ``inputs`` form field is a 422 with the
    INVALID_ALGORITHM_INPUTS code, surfaced by the route before any
    service work happens.
    """
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        files={"file": _DEFAULT_FILE},
        data={
            "name": "bad inputs",
            "injection_name": "production",
            "algorithm_name": "brute_force",
            "inputs": "this is not json",
        },
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == 2012


@patch(
    "api.generation.service.GenerationService._mark_failed_to_queue",
    new_callable=AsyncMock,
)
@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch(
    "api.generation.service.send_event",
    new_callable=AsyncMock,
    side_effect=RuntimeError("nats down"),
)
async def test_start_generation_publish_failure_returns_500_and_marks_failed(
    mock_send,
    mock_jetstream,
    mock_upload,
    mock_delete,
    mock_mark_failed,
    client,
    db_session,
):
    """When the NATS publish fails after the row was committed, the route
    must return 500 with `START_GENERATION`, the cleanup helper must be
    invoked with the freshly created generation id, AND the uploaded MinIO
    object must be deleted to avoid leaking orphans.

    `_mark_failed_to_queue` is patched because it opens a fresh
    `AsyncSessionLocalFactory` session that would bypass the per-test
    rollback transaction.
    """
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(inputs={"iterations": 1}),
    )

    assert response.status_code == 500
    assert response.json()["error_code"] == 2011  # START_GENERATION

    mock_send.assert_awaited_once()
    mock_mark_failed.assert_awaited_once()
    failed_id, reason = mock_mark_failed.call_args[0]
    assert isinstance(failed_id, int)
    assert "nats down" in reason

    # Upload happened; rollback delete must have used the same key.
    mock_upload.assert_awaited_once()
    uploaded_key = mock_upload.await_args.args[0]
    mock_delete.assert_awaited_once_with(uploaded_key)


@patch(
    "api.generation.service.storage.upload",
    new_callable=AsyncMock,
    side_effect=RuntimeError("minio down"),
)
async def test_start_generation_storage_upload_failure_returns_502(mock_upload, client, db_session):
    """Upload happens before the DB row is written, so a storage failure
    surfaces as 502 STORAGE_UPLOAD_FAILED and leaves no generation row
    behind.
    """
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(name="upload fails", inputs={"iterations": 1}),
    )

    assert response.status_code == 502
    assert response.json()["error_code"] == 2013  # STORAGE_UPLOAD_FAILED
    mock_upload.assert_awaited_once()

    rows = (
        (
            await db_session.execute(
                select(GenerationModel).where(GenerationModel.name == "upload fails")
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
async def test_start_generation_empty_file_returns_422_and_skips_upload(
    mock_upload, mock_delete, client, db_session
):
    community = await _community_with_subscription(db_session)

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        files={"file": ("empty.csv", b"", "text/csv")},
        data={
            "name": "empty file",
            "injection_name": "production",
            "algorithm_name": "brute_force",
            "inputs": json.dumps({"iterations": 1}),
        },
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == 2014  # INVALID_FILE
    mock_upload.assert_not_awaited()
    mock_delete.assert_not_awaited()


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_more_values_than_the_solver_can_hold_returns_422(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    """A file over the participants x timesteps limit is refused before storage.

    Three participants plus the production column, one data row past a third
    of the limit: ~1 MB, far under the upload cap, yet too large to solve.
    """
    community = await _community_with_subscription(db_session)
    rows = MAX_PROBLEM_CELLS // 3 + 1
    content = b"a,b,c,production\n" + b"1,2,3,4\n" * rows

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(name="too large", file=("big.csv", content, "text/csv")),
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == 2024  # PROBLEM_TOO_LARGE
    mock_upload.assert_not_awaited()
    mock_send.assert_not_awaited()
    rows = (
        (
            await db_session.execute(
                select(GenerationModel).where(GenerationModel.name == "too large")
            )
        )
        .scalars()
        .all()
    )
    assert rows == []


@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
async def test_start_generation_chunked_body_over_cap_returns_413(
    mock_upload, monkeypatch, client, db_session
):
    """A chunked upload (no Content-Length) over the cap is rejected by the handler.

    RequestLimitsMiddleware can only screen the Content-Length header, so a
    chunked request slips past it; the handler's bounded read must catch it.
    The cap is shrunk so the test body stays tiny. A valid algorithm/inputs is
    sent so the request reaches the bounded read (algorithm + input validation
    run first in start_generation).
    """
    community = await _community_with_subscription(db_session)

    # Patch the binding the service actually reads (it imported the name).
    monkeypatch.setattr("api.generation.service.UPLOAD_MAX_BODY_BYTES", 64)

    boundary = "testboundaryDEADBEEF"
    body = _multipart_body(
        boundary,
        name="big gen",
        injection_name="production",
        algorithm_name="brute_force",
        inputs={"iterations": 2},  # valid → reaches the bounded read
        filename="big.csv",
        file_bytes=b"A" * 256,  # well over the 64-byte cap
    )

    async def _chunked_stream():
        # Two yields => httpx uses Transfer-Encoding: chunked with no
        # Content-Length, which is exactly the case the middleware can't screen.
        mid = len(body) // 2
        yield body[:mid]
        yield body[mid:]

    response = await client.post(
        "/",
        headers={
            **_admin_headers(community),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        content=_chunked_stream(),
    )

    assert response.status_code == 413
    # error_code 2015 proves the HANDLER rejected it; the middleware path
    # returns error_code 0.
    assert response.json()["error_code"] == 2015  # FILE_TOO_LARGE
    mock_upload.assert_not_awaited()  # rejected before the storage write


@patch("api.generation.service.storage.delete", new_callable=AsyncMock)
@patch("api.generation.service.storage.upload", new_callable=AsyncMock)
@patch("api.generation.service.get_jetstream", return_value=MagicMock())
@patch("api.generation.service.send_event", new_callable=AsyncMock)
async def test_start_generation_large_body_with_content_length_is_accepted(
    mock_send, mock_jetstream, mock_upload, mock_delete, client, db_session
):
    """A declared-length upload between the default and upload caps must pass.

    Regression test. RequestLimitsMiddleware grants the larger
    UPLOAD_MAX_BODY_BYTES only to the method/path pairs in `_UPLOAD_ROUTES`,
    matched against the path THIS APP sees. That entry once read
    ``("POST", "/generation/")`` — the public KrakenD path — but
    generation_routes is mounted with no prefix, so the upload arrives as
    ``POST /``, never matched, and every real upload over 2 MB was rejected by
    the middleware with 413 / error_code 0.

    Unlike the chunked test above, this body carries a Content-Length, which is
    the *only* thing the middleware gate looks at — so this is the path a real
    browser upload takes, and the one that was broken.
    """
    community = await _community_with_subscription(db_session)

    # Over MAX_BODY_BYTES (2 MB), under UPLOAD_MAX_BODY_BYTES (50 MB). Sent via
    # files=/data= so httpx computes a real Content-Length. The route never
    # parses the file, so filler is fine; it only counts rows and columns, so
    # long numbers make up the bytes and keep it inside the solver's limit.
    wide_row = b",".join([b"1." + b"0" * 30] * 3) + b"\n"
    rows = 25_000
    file_bytes = b"col1,col2,production\n" + wide_row * rows
    assert MAX_BODY_BYTES < len(file_bytes) < UPLOAD_MAX_BODY_BYTES
    assert 2 * rows <= MAX_PROBLEM_CELLS

    response = await client.post(
        "/",
        headers=_admin_headers(community),
        **_multipart_payload(
            name="large upload",
            file=("large.csv", file_bytes, "text/csv"),
        ),
    )

    assert response.status_code == 200
    assert response.json()["error_code"] == 0
    # Reaching the storage write proves the middleware gate let the body past.
    mock_upload.assert_awaited_once()
    assert mock_upload.await_args.args[1] == file_bytes


# ---------------------------------------------------------------------------
# GET /generation/{id}  (allocation keys list)
# ---------------------------------------------------------------------------


async def test_get_allocation_keys_for_generation_returns_partials(client, db_session):
    community = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community.id)
    await create_full_key_tree(
        db_session,
        id_community=community.id,
        id_generation=generation.id,
        iterations=2,
        consumers_per_iteration=2,
        iteration_surplus=1.5,
        name="Key 1",
    )
    await create_full_key_tree(
        db_session,
        id_community=community.id,
        id_generation=generation.id,
        iterations=1,
        consumers_per_iteration=1,
        iteration_surplus=2.0,
        name="Key 2",
    )

    response = await client.get(f"/{generation.id}", headers=_admin_headers(community))

    assert response.status_code == 200
    body = response.json()
    assert body["error_code"] == 0
    assert body["pagination"]["total"] == 2
    names = {k["name"] for k in body["data"]}
    assert names == {"Key 1", "Key 2"}
    # What the last iteration leaves: each one's surplus feeds the next, so adding them up
    # would count the same energy several times.
    surplus_by_name = {k["name"]: k["surplus_total"] for k in body["data"]}
    assert surplus_by_name["Key 1"] == 1.5
    assert surplus_by_name["Key 2"] == 2.0


async def test_get_allocation_keys_for_other_community_returns_empty(client, db_session):
    community_a = await _community_with_subscription(db_session)
    community_b = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community_b.id)
    await create_full_key_tree(
        db_session,
        id_community=community_b.id,
        id_generation=generation.id,
    )

    response = await client.get(f"/{generation.id}", headers=_admin_headers(community_a))

    assert response.status_code == 200
    assert response.json()["pagination"]["total"] == 0


# ---------------------------------------------------------------------------
# GET /generation/key/{id_key}
# ---------------------------------------------------------------------------


async def test_get_allocation_key_returns_full_tree(client, db_session):
    community = await _community_with_subscription(db_session)
    key = await create_full_key_tree(
        db_session,
        id_community=community.id,
        iterations=2,
        consumers_per_iteration=3,
        iteration_surplus=1.0,
    )

    response = await client.get(f"/key/{key.id}", headers=_admin_headers(community))

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == key.id
    assert data["surplus_total"] == 1.0
    assert len(data["iterations"]) == 2
    for iteration in data["iterations"]:
        assert len(iteration["consumers"]) == 3


async def test_get_allocation_key_unknown_returns_400_with_2003(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.get("/key/999999", headers=_admin_headers(community))

    assert response.status_code == 400
    assert response.json()["error_code"] == 2003  # ALLOCATION_KEY_NOT_FOUND


async def test_get_allocation_key_for_other_community_returns_400(client, db_session):
    community_a = await _community_with_subscription(db_session)
    community_b = await _community_with_subscription(db_session)
    key = await create_full_key_tree(db_session, id_community=community_b.id)

    response = await client.get(f"/key/{key.id}", headers=_admin_headers(community_a))

    assert response.status_code == 400
    assert response.json()["error_code"] == 2003


# ---------------------------------------------------------------------------
# DELETE /generation/generation/{id_generation}
# ---------------------------------------------------------------------------


async def test_delete_generation_removes_row(client, db_session):
    community = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community.id)

    response = await client.delete(
        f"/generation/{generation.id}",
        headers=_admin_headers(community),
    )

    assert response.status_code == 200
    assert response.json()["data"] == "success"

    remaining = (
        await db_session.execute(select(GenerationModel).where(GenerationModel.id == generation.id))
    ).scalar_one_or_none()
    assert remaining is None


async def test_delete_generation_unknown_returns_400_with_2007(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.delete("/generation/999999", headers=_admin_headers(community))

    assert response.status_code == 400
    assert response.json()["error_code"] == 2007  # GENERATION_NOT_FOUND


async def test_delete_generation_cascades_to_keys_iterations_consumers(client, db_session):
    community = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community.id)
    key = await create_full_key_tree(
        db_session,
        id_community=community.id,
        id_generation=generation.id,
        iterations=2,
        consumers_per_iteration=2,
    )
    iteration_ids = key.iteration_ids

    response = await client.delete(
        f"/generation/{generation.id}",
        headers=_admin_headers(community),
    )

    assert response.status_code == 200

    keys = (
        await db_session.execute(
            select(AllocationKeyGeneratedModel).where(AllocationKeyGeneratedModel.id == key.id)
        )
    ).scalar_one_or_none()
    assert keys is None

    iterations = (
        (
            await db_session.execute(
                select(IterationGeneratedModel).where(IterationGeneratedModel.id.in_(iteration_ids))
            )
        )
        .scalars()
        .all()
    )
    assert iterations == []

    consumers = (
        (
            await db_session.execute(
                select(ConsumerGeneratedModel).where(
                    ConsumerGeneratedModel.id_iteration.in_(iteration_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    assert consumers == []


# ---------------------------------------------------------------------------
# DELETE /generation/key/{id_key}
# ---------------------------------------------------------------------------


async def test_delete_key_removes_row_and_cascades(client, db_session):
    community = await _community_with_subscription(db_session)
    key = await create_full_key_tree(
        db_session,
        id_community=community.id,
        iterations=1,
        consumers_per_iteration=2,
    )
    iteration_ids = key.iteration_ids

    response = await client.delete(f"/key/{key.id}", headers=_admin_headers(community))

    assert response.status_code == 200
    assert response.json()["data"] == "success"

    remaining = (
        await db_session.execute(
            select(AllocationKeyGeneratedModel).where(AllocationKeyGeneratedModel.id == key.id)
        )
    ).scalar_one_or_none()
    assert remaining is None

    iterations = (
        (
            await db_session.execute(
                select(IterationGeneratedModel).where(IterationGeneratedModel.id.in_(iteration_ids))
            )
        )
        .scalars()
        .all()
    )
    assert iterations == []


async def test_delete_key_unknown_returns_400_with_allocation_key_not_found(client, db_session):
    community = await _community_with_subscription(db_session)

    response = await client.delete("/key/999999", headers=_admin_headers(community))

    assert response.status_code == 400
    assert response.json()["error_code"] == 2003


# ---------------------------------------------------------------------------
# Auth / feature gating
# ---------------------------------------------------------------------------


async def test_get_generations_without_subscription_returns_403(client, db_session):
    community = await create_community(db_session)  # no subscription

    response = await client.get("/", headers=_admin_headers(community))

    assert response.status_code == 403
    assert response.json()["error_code"] == 1003  # NOT_SUBSCRIBED


# ---------------------------------------------------------------------------
# Multi-tenant isolation — DELETE across two communities
#
# Read routes already have isolation tests (see test_get_generations_returns_
# only_current_community, test_get_allocation_keys_for_other_community_returns_
# empty, test_get_allocation_key_for_other_community_returns_400). The audit
#   1. Cross-community DELETE returns the "not found" error and leaves the
#      target row intact (no silent cross-tenant deletion).
# ---------------------------------------------------------------------------


async def test_delete_generation_for_other_community_returns_400_and_preserves_row(
    client, db_session
):
    community_a = await _community_with_subscription(db_session)
    community_b = await _community_with_subscription(db_session)
    generation_b = await create_generation(
        db_session, id_community=community_b.id, name="B's generation"
    )

    response = await client.delete(
        f"/generation/{generation_b.id}",
        headers=_admin_headers(community_a),
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == 2007  # GENERATION_NOT_FOUND

    # B's generation must still exist — A had no business deleting it.
    surviving = (
        await db_session.execute(
            select(GenerationModel).where(GenerationModel.id == generation_b.id)
        )
    ).scalar_one_or_none()
    assert surviving is not None
    assert surviving.id_community == community_b.id


async def test_delete_key_for_other_community_returns_400_and_preserves_row(client, db_session):
    community_a = await _community_with_subscription(db_session)
    community_b = await _community_with_subscription(db_session)
    key_b = await create_full_key_tree(
        db_session,
        id_community=community_b.id,
        iterations=1,
        consumers_per_iteration=1,
    )

    response = await client.delete(
        f"/key/{key_b.id}",
        headers=_admin_headers(community_a),
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == 2003  # ALLOCATION_KEY_NOT_FOUND

    surviving = (
        await db_session.execute(
            select(AllocationKeyGeneratedModel).where(AllocationKeyGeneratedModel.id == key_b.id)
        )
    ).scalar_one_or_none()
    assert surviving is not None
    assert surviving.id_community == community_b.id


# ---------------------------------------------------------------------------
# What the web app needs to have a generated key evaluated and saved
# ---------------------------------------------------------------------------


async def _key_with(db_session, community, generation, name, iterations):
    """A key whose iterations are given as (number, share, surplus, consumer shares)."""
    key = AllocationKeyGeneratedModel(
        name=name,
        description="",
        surplus_total=0,
        id_generation=generation.id,
        id_community=community.id,
        iterations=[
            IterationGeneratedModel(
                number=number,
                energy_allocated_percentage=share,
                surplus_total=surplus,
                id_community=community.id,
                consumers=[
                    ConsumerGeneratedModel(
                        name=f"C{i}", energy_allocated_percentage=pct, id_community=community.id
                    )
                    for i, pct in enumerate(shares)
                ],
            )
            for number, share, surplus, shares in iterations
        ],
    )
    db_session.add(key)
    await db_session.flush()
    return key


async def test_listed_keys_carry_their_shares_in_iteration_order(client, db_session):
    community = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community.id)
    await _key_with(
        db_session,
        community,
        generation,
        "k",
        [(2, 0.0, 1.0, [-1.0, -1.0]), (1, 1.0, 4.0, [0.5, 0.5])],
    )

    response = await client.get(f"/{generation.id}", headers=_admin_headers(community))

    [listed] = response.json()["data"]
    assert listed["surplus_total"] == 1.0
    assert listed["iterations"] == [
        {
            "number": number,
            "energy_allocated_percentage": share,
            "consumers": [
                {"name": name, "energy_allocated_percentage": pct} for name in ("C0", "C1")
            ],
        }
        for number, share, pct in ((1, 1.0, 0.5), (2, 0.0, -1.0))
    ]


async def test_keys_are_sorted_by_what_they_leave_in_the_end(client, db_session):
    community = await _community_with_subscription(db_session)
    generation = await create_generation(db_session, id_community=community.id)
    # The first key leaves less in the end, though its iterations add up to more.
    await _key_with(
        db_session, community, generation, "least", [(1, 1.0, 9.0, [1.0]), (2, 0.0, 1.0, [1.0])]
    )
    await _key_with(db_session, community, generation, "most", [(1, 1.0, 5.0, [1.0])])

    for direction, expected in (("ASC", ["least", "most"]), ("DESC", ["most", "least"])):
        response = await client.get(
            f"/{generation.id}",
            headers=_admin_headers(community),
            params={"sort_surplus": direction},
        )
        assert [key["name"] for key in response.json()["data"]] == expected


async def test_a_generated_key_is_no_longer_written_in_the_crm_from_here(client, db_session):
    # crm-backend saves it, through POST /keys, and evaluates it as any other key.
    community = await _community_with_subscription(db_session)
    response = await client.post("/save", headers=_admin_headers(community), json={"id_key": 1})
    assert response.status_code == 405


@pytest.mark.parametrize("algorithm", ["brute_force", "olagsa"])
async def test_the_form_offers_standard_keys_only_by_default(client, db_session, algorithm):
    community = await _community_with_subscription(db_session)
    response = await client.get(f"/algorithms/{algorithm}", headers=_admin_headers(community))
    properties = response.json()["data"]["input_schema"]["properties"]
    assert list(properties)[:2] == ["iterations", "standard_only"]
    option = properties["standard_only"]
    assert (option["type"], option["default"], option["ui:section"]) == ("boolean", True, "main")
    assert not option["title"].startswith("PARAMETERS.")
    assert not option["description"].startswith("PARAMETERS.")
