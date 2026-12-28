import json
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, File, Form, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from algorithms.registry import AlgorithmMetadata, registry
from api.generation.column_mapping import read_column_mapping
from api.generation.mappers import to_crm_data_preview
from api.generation.schemas import (
    AllocationKeyGenerated,
    CrmDataPreview,
    GenerateFromCrmRequest,
    GenerateRequest,
    GenerateResponse,
    Generation,
    GenerationDetail,
    LocalizedAlgorithmMetadata,
    PartialAllocationKeyGenerated,
)
from api.generation.service import GenerationService
from core.api_response import ApiResponse, ApiResponsePaginated
from core.context_vars import current_internal_community_id, current_locale
from core.database.database import get_crm_session, get_local_session
from core.errors.errors import ErrorException
from core.errors.with_default_error import with_default_error
from core.i18n import translate
from core.security.community_scope import resolve_internal_community
from core.security.dependencies import require_feature
from shared.const import FeatureName
from shared.custom_errors import errors
from shared.helpers.parse_query_params import parse_query_params

generation_routes = APIRouter(
    dependencies=[
        Depends(resolve_internal_community),
        Depends(require_feature(FeatureName.ALGORITHM)),
    ]
)


def _localize_metadata(meta: AlgorithmMetadata) -> LocalizedAlgorithmMetadata:
    # current_locale defaults to "fr_FR"; SUPPORTED_LOCALES holds bare codes.
    locale = current_locale.get().split("_")[0]
    raw_schema: dict = meta.input_schema.model_json_schema()
    localized_properties = {}
    for field_name, field_schema in raw_schema.get("properties", {}).items():
        localized_field = dict(field_schema)
        if "title" in localized_field:
            localized_field["title"] = translate(localized_field["title"], locale=locale)
        if "description" in localized_field:
            localized_field["description"] = translate(
                localized_field["description"], locale=locale
            )
        localized_properties[field_name] = localized_field
    return LocalizedAlgorithmMetadata(
        name=meta.name,
        description=translate(meta.description, locale=locale),
        version=meta.version,
        queue=meta.queue,
        input_schema={**raw_schema, "properties": localized_properties},
        tags=meta.tags,
        timeout_seconds=meta.timeout_seconds,
    )


# GET (/) : List of generation and their status (pending, success, fails)
@generation_routes.get("/", response_model=ApiResponsePaginated[list[Generation]])
@with_default_error(default_error=errors.generation.GET_GENERATIONS)
async def get_generations(
    query_param: Annotated[dict[str, Any], Depends(parse_query_params)],
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
    page: Annotated[int, Query(description="Page number.")] = 1,
    page_size: Annotated[int, Query(description="Page size.")] = 20,
):
    service = GenerationService(local_session, crm_session)
    data, pagination = await service.get_generations(page, page_size, query_param)
    return ApiResponsePaginated[list[Generation]](data=data, pagination=pagination)


# GET (/algorithms) : List of available algorithms
@generation_routes.get("/algorithms", response_model=ApiResponse[list[LocalizedAlgorithmMetadata]])
@with_default_error(default_error=errors.generation.GET_ALGORITHMS)
async def get_algorithms():
    data = [_localize_metadata(meta) for meta in registry.list_all()]
    return ApiResponse[list[LocalizedAlgorithmMetadata]](data=data)


# GET (/algorithms/{algorithm_name}): Input's list for the specified algorithms
@generation_routes.get(
    "/algorithms/{algorithm_name}", response_model=ApiResponse[LocalizedAlgorithmMetadata]
)
@with_default_error(default_error=errors.generation.GET_ALGORITHM_INPUT)
async def get_algorithm_inputs(algorithm_name: str):
    if algorithm_name not in registry:
        raise ErrorException(error=errors.generation.ALGORITHM_NOT_FOUND, status_code=404)
    data = _localize_metadata(registry.metadata(algorithm_name))
    return ApiResponse[LocalizedAlgorithmMetadata](data=data)


# GET (/crm-data-preview) : What the CRM holds for a sharing operation + period
#
# Declared BEFORE `GET /{id}`: FastAPI matches in declaration order, so putting
# this after the integer catch-all would make "/crm-data-preview" try to parse
# as an id and 422.
@generation_routes.get("/crm-data-preview", response_model=ApiResponse[CrmDataPreview])
@with_default_error(default_error=errors.generation.GET_CRM_PREVIEW)
async def get_crm_data_preview(
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
    id_sharing_operation: Annotated[int, Query(description="CRM sharing operation id.")],
    period_start: Annotated[date, Query(description="First day of the period (inclusive).")],
    period_end: Annotated[date, Query(description="Last day of the period (inclusive).")],
):
    internal_community_id = current_internal_community_id.get()
    if internal_community_id is None:
        raise ErrorException(error=errors.auth.UNAUTHORIZED, status_code=401)
    service = GenerationService(local_session, crm_session)
    preflight = await service.preview_crm_data(
        id_sharing_operation=id_sharing_operation,
        period_start=period_start,
        period_end=period_end,
        community_id=internal_community_id,
    )
    locale = current_locale.get().split("_")[0]
    return ApiResponse[CrmDataPreview](data=to_crm_data_preview(preflight, locale))


# GET (/key/{id}) : Key generated
@generation_routes.get("/key/{id_key}", response_model=ApiResponse[AllocationKeyGenerated])
@with_default_error(default_error=errors.generation.GET_ALLOCATION_KEY)
async def get_allocation_key(
    id_key: int,
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
):
    service = GenerationService(local_session, crm_session)
    data = await service.get_allocation_key(id_key)
    return ApiResponse[AllocationKeyGenerated](data=data)


# GET (/generation/{id_generation}) : One generation, with its failure cause
#
# Under /generation like DELETE: GET /{id} already answers the keys it generated.
@generation_routes.get("/generation/{id_generation}", response_model=ApiResponse[GenerationDetail])
@with_default_error(default_error=errors.generation.GET_GENERATION)
async def get_generation(
    id_generation: int,
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
):
    service = GenerationService(local_session, crm_session)
    data = await service.get_generation(id_generation)
    return ApiResponse[GenerationDetail](data=data)


# GET (/{id}) : List of keys generated by the generation specified
@generation_routes.get(
    "/{id}", response_model=ApiResponsePaginated[list[PartialAllocationKeyGenerated]]
)
@with_default_error(default_error=errors.generation.GET_ALLOCATION_KEYS)
async def get_allocation_keys(
    id: int,
    query_param: Annotated[dict[str, Any], Depends(parse_query_params)],
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
    page: Annotated[int, Query(description="Page number.")] = 1,
    page_size: Annotated[int, Query(description="Page size.")] = 20,
):
    service = GenerationService(local_session, crm_session)
    data, pagination = await service.get_allocation_keys(id, page, page_size, query_param)
    return ApiResponsePaginated[list[PartialAllocationKeyGenerated]](
        data=data, pagination=pagination
    )


# POST (/) Generate
# Multipart/form-data: the file is uploaded alongside the metadata. The
# ``inputs`` form field carries a JSON-encoded dict because FastAPI cannot
# combine ``UploadFile`` with a Pydantic body model.
@generation_routes.post("/", response_model=ApiResponse[GenerateResponse])
@with_default_error(default_error=errors.generation.START_GENERATION)
async def start_generation(
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
    file: Annotated[UploadFile, File(description="Source data CSV/XLSX file.")],
    name: Annotated[str, Form(description="User-facing label for the generation.")],
    algorithm_name: Annotated[str, Form(description="Algorithm registry key, e.g. 'olagsa'.")],
    inputs: Annotated[str, Form(description="JSON-encoded algorithm input dict.")],
    injection_name: Annotated[
        str | None,
        Form(
            description=(
                "Injection (production) column name in the file. Required without"
                " `column_mapping`, ignored with it."
            )
        ),
    ] = None,
    column_mapping: Annotated[
        str | None,
        Form(
            description=(
                'JSON object: {"consumers": {"<name in the key>": "<file column>"},'
                ' "injection": ["<file column>", ...]}. Only the mapped columns become'
                " consumers of the generated key, under the names given here; the injection"
                " columns are summed row by row. Without it, every column but the injection"
                " one is a consumer, named by its header."
            )
        ),
    ] = None,
):
    try:
        inputs_dict = json.loads(inputs)
        if not isinstance(inputs_dict, dict):
            raise ValueError("inputs must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        raise ErrorException(
            error=errors.generation.INVALID_ALGORITHM_INPUTS, status_code=422
        ) from exc

    req = GenerateRequest(
        name=name,
        injection_name=injection_name,
        column_mapping=read_column_mapping(column_mapping, injection_name),
        algorithm_name=algorithm_name,
        inputs=inputs_dict,
    )
    # The router-level Depends(resolve_internal_community) has already
    # resolved the auth community id to the internal CRM integer id and
    # cached it in this ContextVar. Every read path scopes by that same
    # internal id (with_community_scope), so writes must use it too.
    internal_community_id = current_internal_community_id.get()
    if internal_community_id is None:
        raise ErrorException(error=errors.auth.UNAUTHORIZED, status_code=401)
    service = GenerationService(local_session, crm_session)
    data = await service.start_generation(req, file, internal_community_id)
    return ApiResponse[GenerateResponse](data=data)


# POST (/from-crm) Generate from CRM meter data
#
# Plain JSON, unlike POST / — with no file part nothing forces multipart. It
# also correctly keeps the default 2 MB body cap rather than the upload one.
@generation_routes.post("/from-crm", response_model=ApiResponse[GenerateResponse])
@with_default_error(default_error=errors.generation.START_GENERATION)
async def start_generation_from_crm(
    body: Annotated[GenerateFromCrmRequest, Body()],
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
):
    internal_community_id = current_internal_community_id.get()
    if internal_community_id is None:
        raise ErrorException(error=errors.auth.UNAUTHORIZED, status_code=401)
    service = GenerationService(local_session, crm_session)
    data = await service.start_generation_from_crm(body, internal_community_id)
    return ApiResponse[GenerateResponse](data=data)


# DELETE (/generation/{id_generation}): Delete a generation
@generation_routes.delete("/generation/{id_generation}", response_model=ApiResponse[str])
@with_default_error(default_error=errors.generation.DELETE_GENERATION)
async def delete_generation(
    id_generation: int,
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
):
    service = GenerationService(local_session, crm_session)
    await service.delete_generation(id_generation)
    return ApiResponse[str](data="success")


# DELETE (/key/{id}): Delete a key
@generation_routes.delete("/key/{id_key}", response_model=ApiResponse[str])
@with_default_error(default_error=errors.generation.DELETE_KEY)
async def delete_key(
    id_key: int,
    local_session: Annotated[AsyncSession, Depends(get_local_session)],
    crm_session: Annotated[AsyncSession, Depends(get_crm_session)],
):
    service = GenerationService(local_session, crm_session)
    await service.delete_key(id_key)
    return ApiResponse[str](data="success")
