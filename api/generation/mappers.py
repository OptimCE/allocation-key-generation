from api.generation.schemas import (
    AllocationKeyGenerated,
    ConsumerGenerated,
    ConsumerShare,
    CrmDataPreview,
    Generation,
    GenerationDetail,
    IncompleteMeter,
    IterationGenerated,
    IterationShares,
    PartialAllocationKeyGenerated,
    PreviewBlocker,
)
from core.i18n import translate
from shared.crm_preflight import Preflight
from shared.models.local_models import (
    AllocationKeyGeneratedModel,
    ConsumerGeneratedModel,
    GenerationModel,
    IterationGeneratedModel,
)


def to_generation_schema(generation: GenerationModel) -> Generation:
    return Generation(
        id=generation.id,
        name=generation.name,
        status=generation.status,
    )


def to_generation_detail(generation: GenerationModel) -> GenerationDetail:
    return GenerationDetail(
        id=generation.id,
        name=generation.name,
        status=generation.status,
        error_message=generation.error_message,
        error_code=generation.error_code,
        error_params=generation.error_params,
        column_mapping=generation.column_mapping,
    )


def to_consumer_generated_schema(consumer: ConsumerGeneratedModel) -> ConsumerGenerated:
    return ConsumerGenerated(
        id=consumer.id,
        name=consumer.name,
        energy_allocated_percentage=consumer.energy_allocated_percentage,
    )


def to_iteration_generated_schema(
    iteration: IterationGeneratedModel,
) -> IterationGenerated:
    return IterationGenerated(
        id=iteration.id,
        energy_allocated_percentage=iteration.energy_allocated_percentage,
        consumers=[to_consumer_generated_schema(c) for c in iteration.consumers],
        surplus_total=iteration.surplus_total,
        number=iteration.number,
    )


def _in_order(allocation_key: AllocationKeyGeneratedModel) -> list[IterationGeneratedModel]:
    return sorted(allocation_key.iterations, key=lambda iteration: iteration.number)


def _final_surplus(allocation_key: AllocationKeyGeneratedModel) -> float:
    """What the key leaves in the end: each iteration's surplus feeds the next one."""
    iterations = _in_order(allocation_key)
    return iterations[-1].surplus_total if iterations else 0.0


def to_partial_allocation_key_generated_schema(
    allocation_key: AllocationKeyGeneratedModel,
) -> PartialAllocationKeyGenerated:
    return PartialAllocationKeyGenerated(
        id=allocation_key.id,
        name=allocation_key.name,
        description=allocation_key.description,
        surplus_total=_final_surplus(allocation_key),
        iterations=[
            IterationShares(
                number=iteration.number,
                energy_allocated_percentage=iteration.energy_allocated_percentage,
                consumers=[
                    ConsumerShare(
                        name=consumer.name,
                        energy_allocated_percentage=consumer.energy_allocated_percentage,
                    )
                    for consumer in iteration.consumers
                ],
            )
            for iteration in _in_order(allocation_key)
        ],
    )


def to_allocation_key_generated_schema(
    allocation_key: AllocationKeyGeneratedModel,
) -> AllocationKeyGenerated:
    return AllocationKeyGenerated(
        id=allocation_key.id,
        name=allocation_key.name,
        description=allocation_key.description,
        iterations=[to_iteration_generated_schema(i) for i in _in_order(allocation_key)],
        surplus_total=_final_surplus(allocation_key),
    )


def to_crm_data_preview(preflight: Preflight, locale: str) -> CrmDataPreview:
    """Render a pre-flight verdict for the manager's screen.

    Blocker messages are localised here rather than in the service so that
    translation stays at the API edge — the worker reaches the same verdict via
    ``Preflight`` and needs no locale at all.
    """
    summary = preflight.summary
    return CrmDataPreview(
        can_generate=preflight.ok,
        # The participant count, not the raw meter count: injection-only sites
        # contribute production but never receive a share.
        meter_count=len(preflight.consumer_eans),
        reading_count=summary.total_rows,
        first_timestamp=summary.first_timestamp,
        last_timestamp=summary.last_timestamp,
        total_consumption_kwh=summary.total_consumption_kwh,
        total_injection_kwh=summary.total_injection_kwh,
        incomplete_meters=[
            IncompleteMeter(
                ean=e.ean,
                readings=e.distinct_ts,
                expected=summary.grid_size,
                missing=summary.grid_size - e.distinct_ts,
            )
            for e in summary.incomplete
        ],
        blockers=[
            PreviewBlocker(
                error_code=b.error.code,
                message=translate(b.error.key, locale=locale),
                detail=b.detail,
            )
            for b in preflight.blockers
        ],
    )
