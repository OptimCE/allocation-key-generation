import datetime
from typing import Any

from pydantic import BaseModel, Field

from shared.column_mapping import ColumnMapping
from shared.const import GenerationStatus


class Generation(BaseModel):
    id: int = Field(..., description="Unique ID for generation.")
    name: str = Field(..., description="Name of the generation.")
    status: GenerationStatus = Field(..., description="Status of the generation.")


class GenerationDetail(Generation):
    """One generation: how it was started, and why it failed if it did."""

    error_message: str | None = Field(default=None, description="Failure cause, if FAILED.")
    error_code: str | None = Field(
        default=None,
        description=(
            "Why the uploaded file could not be used: FILE_UNSUPPORTED_FORMAT, FILE_EMPTY,"
            " FILE_INJECTION_COLUMN_NOT_FOUND, FILE_CONSUMER_COLUMNS_MISSING,"
            " FILE_NON_NUMERIC_VALUE or FILE_UNREADABLE. Null for any other failure."
        ),
    )
    error_params: dict[str, Any] | None = Field(
        default=None,
        description=(
            "What `error_code` is about: `columns` (names of the missing file columns), or"
            " `column` and `row` (1-based data row, header excluded)."
        ),
    )
    column_mapping: ColumnMapping | None = Field(
        default=None, description="The column mapping the generation was started with, if any."
    )


class ConsumerShare(BaseModel):
    name: str = Field(..., description="Name of the consumer.")
    energy_allocated_percentage: float = Field(
        ...,
        description="Share of what the iteration hands out, 0 to 1; -1 when it is pro rata.",
    )


class ConsumerGenerated(ConsumerShare):
    id: int = Field(..., description="Unique ID for consumer.")


class IterationGenerated(BaseModel):
    id: int = Field(..., description="Unique ID for iteration.")
    number: int = Field(..., description="Number of the iterations")
    energy_allocated_percentage: float = Field(
        ..., description="Energy allocated percentage of the iteration."
    )
    consumers: list[ConsumerGenerated] = Field(..., description="Consumers of the iteration.")
    surplus_total: float = Field(..., description="Total surplus of the iteration.")


class IterationShares(BaseModel):
    """One iteration of a listed key: what crm-backend needs to evaluate the key."""

    number: int = Field(..., description="Number of the iteration, from 1.")
    energy_allocated_percentage: float = Field(
        ..., description="Fraction of the whole injection the iteration hands out."
    )
    consumers: list[ConsumerShare] = Field(..., description="Consumers of the iteration.")


class _KeyGenerated(BaseModel):
    id: int = Field(..., description="Unique ID for generation.")
    name: str = Field(..., description="Name of the generation.")
    description: str = Field(..., description="Description of the generation.")
    surplus_total: float = Field(
        ..., description="Energy the key leaves unshared, after its last iteration."
    )


class PartialAllocationKeyGenerated(_KeyGenerated):
    iterations: list[IterationShares] = Field(..., description="Shares of the generated key.")


class AllocationKeyGenerated(_KeyGenerated):
    iterations: list[IterationGenerated] = Field(..., description="Iterations of the generation.")


class GenerateRequest(BaseModel):
    """Internal carrier for the parsed-and-validated start-generation request.

    POST /generation/ is multipart/form-data (the file is uploaded alongside
    the metadata), so this is **not** the FastAPI body model — the route
    binds each form field individually, parses the ``inputs`` JSON string,
    and assembles this object for the service layer.

    The ``inputs`` field is validated dynamically against the algorithm's
    own input schema (``registry.metadata(algorithm_name).input_schema``)
    in the service layer — we cannot statically express it as a discriminated
    union because algorithms are pluggable.

    ``id_community`` and ``algorithm_version`` are intentionally absent:
    - community comes from the auth context (``require_community``);
    - version is snapshotted from the metadata at creation time.

    ``file_name`` is derived from ``UploadFile.filename`` in the service,
    not carried in the request.
    """

    name: str = Field(..., description="User-facing label for the generation.")
    injection_name: str | None = Field(
        default=None,
        description="Name of the injection (production) column, when there is no column mapping.",
    )
    column_mapping: ColumnMapping | None = Field(
        default=None, description="Which column of the source file is what."
    )
    algorithm_name: str = Field(..., description="Algorithm registry key, e.g. 'olagsa'.")
    inputs: dict[str, Any] = Field(
        ...,
        description=(
            "Algorithm-specific input parameters; validated against the algorithm's input schema."
        ),
    )


class GenerateResponse(BaseModel):
    """Returned by POST /generation/ once the generation row is created and queued."""

    id: int = Field(..., description="ID of the freshly created generation row.")
    status: GenerationStatus = Field(..., description="Initial status (always PENDING on success).")


class LocalizedAlgorithmMetadata(BaseModel):
    """AlgorithmMetadata with input_schema already serialized and localized.

    Used as the response_model for GET /algorithms and GET /algorithms/{name}.
    Unlike AlgorithmMetadata (which holds a Pydantic model class), this carries
    a plain dict so FastAPI can serialize it directly without triggering the
    base @field_serializer, and with titles/descriptions already translated.
    """

    name: str
    description: str
    version: str
    queue: str
    input_schema: dict[str, Any]
    tags: list[str]
    timeout_seconds: int | None


# ---------------------------------------------------------------------------
# CRM-sourced generation (source = DataSource.CRM)
# ---------------------------------------------------------------------------


class GenerateFromCrmRequest(BaseModel):
    """Body of ``POST /from-crm``.

    Unlike ``GenerateRequest`` this *is* the FastAPI body model: with no file
    part there is nothing forcing multipart, so the request is plain JSON.

    ``injection_name`` is deliberately absent — the production profile is summed
    from the meters themselves, which is the whole reason this path is simpler
    for the user than uploading a file.
    """

    name: str = Field(..., min_length=1, description="User-facing label for the generation.")
    algorithm_name: str = Field(..., description="Algorithm registry key, e.g. 'olagsa'.")
    inputs: dict[str, Any] = Field(
        ...,
        description=(
            "Algorithm-specific input parameters; validated against the algorithm's input schema."
        ),
    )
    id_sharing_operation: int = Field(..., description="CRM sharing operation to read meters from.")
    period_start: datetime.date = Field(..., description="First day of the period (inclusive).")
    period_end: datetime.date = Field(..., description="Last day of the period (inclusive).")


class IncompleteMeter(BaseModel):
    """A meter missing part of the period. Zero-filled, not fatal."""

    ean: str
    readings: int = Field(..., description="Distinct timestamps this meter actually has.")
    expected: int = Field(..., description="Distinct timestamps across the whole operation.")
    missing: int = Field(..., description="expected - readings.")


class PreviewBlocker(BaseModel):
    """A reason the period cannot be used, already localised."""

    error_code: int = Field(..., description="Matches the error_code of the eventual 4xx.")
    message: str = Field(..., description="Localised, manager-facing explanation.")
    detail: str = Field(..., description="Which meters/values triggered it.")


class CrmDataPreview(BaseModel):
    """What ``GET /crm-data-preview`` shows before the manager commits to a run.

    ``can_generate`` is the single flag the UI binds its submit button to.
    """

    can_generate: bool
    meter_count: int = Field(..., description="Meters that drew energy and will be participants.")
    reading_count: int
    first_timestamp: datetime.datetime | None
    last_timestamp: datetime.datetime | None
    total_consumption_kwh: float
    total_injection_kwh: float
    incomplete_meters: list[IncompleteMeter]
    blockers: list[PreviewBlocker]
