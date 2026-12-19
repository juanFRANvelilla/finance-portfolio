"""Sync Kraken fiat EUR → entity_cash_flows."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.repositories.entity_cash_flows import (
    insert_cash_flows_batch,
    resolve_exchange_fiat_sync_start_datetime,
)
from app.services.hybrid_entity_auto_adjust import apply_hybrid_liquid_from_cash_flows
from app.services.kraken_fiat_transfers_service import (
    KrakenFiatTransfer,
    fetch_kraken_eur_fiat_transfers,
)

logger = logging.getLogger(__name__)

KRAKEN_FIAT_SOURCE_PREFIX = "kraken:fiat-"
KRAKEN_FIAT_DEPOSIT_REF_PREFIX = "kraken:fiat-deposit:"
KRAKEN_FIAT_WITHDRAW_REF_PREFIX = "kraken:fiat-withdraw:"


@dataclass
class KrakenFiatCashFlowsSyncResult:
    start_date: datetime
    end_date: datetime
    candidates: int = 0
    inserted: int = 0
    skipped_duplicate: int = 0
    liquid_adjusted: int = 0
    success: bool = True
    error: str | None = None
    messages: list[str] = field(default_factory=list)


def _round2(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def _source_reference(transfer: KrakenFiatTransfer) -> str:
    if transfer.direction == "deposit":
        return f"{KRAKEN_FIAT_DEPOSIT_REF_PREFIX}{transfer.transfer_id}"
    return f"{KRAKEN_FIAT_WITHDRAW_REF_PREFIX}{transfer.transfer_id}"


def _signed_amount(transfer: KrakenFiatTransfer) -> float:
    amount = Decimal(str(transfer.amount))
    signed = amount if transfer.direction == "deposit" else -amount
    return _round2(signed)


def sync_kraken_fiat_cash_flows(
    start_date: datetime,
    end_date: datetime | None = None,
) -> KrakenFiatCashFlowsSyncResult:
    settings = get_settings()
    entity_id = settings.kraken_entity_id
    end = end_date or datetime.now()
    result = KrakenFiatCashFlowsSyncResult(start_date=start_date, end_date=end)

    if not settings.kraken_api_key or not settings.kraken_secret:
        result.success = False
        result.error = "Faltan credenciales Kraken (KRAKEN_API_KEY, KRAKEN_SECRET)."
        return result

    try:
        fetch_result = fetch_kraken_eur_fiat_transfers(start_date, end_date=end)
        if not fetch_result.success:
            result.success = False
            result.error = fetch_result.error or "Error al consultar Kraken."
            return result

        rows_to_insert: list[dict] = []
        for transfer in fetch_result.transfers:
            if transfer.created_at < start_date:
                continue
            flow_date = transfer.created_at.date()
            amount = _signed_amount(transfer)
            source_reference = _source_reference(transfer)
            rows_to_insert.append(
                {
                    "entity_id": entity_id,
                    "amount": amount,
                    "flow_date": flow_date,
                    "source_reference": source_reference,
                }
            )
            result.messages.append(
                f"OK {transfer.direction} {flow_date} {amount:+.2f} EUR ref={source_reference}"
            )

        result.candidates = len(rows_to_insert)

        if rows_to_insert:
            with SessionLocal() as db:
                inserted, duplicates, inserted_rows = insert_cash_flows_batch(db, rows_to_insert)
                if inserted_rows:
                    adjust = apply_hybrid_liquid_from_cash_flows(db, inserted_rows)
                    result.liquid_adjusted = adjust.flows_liquid_adjusted
                db.commit()
                result.inserted = inserted
                result.skipped_duplicate = duplicates

        logger.info(
            "Kraken fiat cash flows: %s insertados, %s duplicados (desde %s)",
            result.inserted,
            result.skipped_duplicate,
            start_date.date(),
        )
        return result
    except Exception as exc:
        result.success = False
        result.error = str(exc)
        logger.exception("Kraken fiat cash flows sync falló: %s", exc)
        return result


def run_scheduled_kraken_fiat_cash_flows_sync() -> KrakenFiatCashFlowsSyncResult:
    """Sync programada: rango dinámico desde MAX(flow_date) con ref Kraken fiat."""
    settings = get_settings()
    with SessionLocal() as db:
        start_date = resolve_exchange_fiat_sync_start_datetime(
            db,
            settings.kraken_entity_id,
            source_prefix=KRAKEN_FIAT_SOURCE_PREFIX,
        )

    logger.info("Sync Kraken fiat EUR (entity_cash_flows) desde %s", start_date.date())
    return sync_kraken_fiat_cash_flows(start_date)
