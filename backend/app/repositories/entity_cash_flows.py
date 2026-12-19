"""Inserciones idempotentes en entity_cash_flows."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

# Primer depósito fiat EUR que queremos sincronizar automáticamente desde API.
KUCOIN_FIAT_SYNC_FALLBACK_START = datetime(2025, 12, 25)
KUCOIN_FIAT_SOURCE_PREFIX = "kucoin:fiat-"


def resolve_exchange_fiat_sync_start_datetime(
    db: Session,
    entity_id: str,
    *,
    source_prefix: str = KUCOIN_FIAT_SOURCE_PREFIX,
    fallback_start: datetime = KUCOIN_FIAT_SYNC_FALLBACK_START,
) -> datetime:
    """Desde la última flow_date API del exchange (con 1 día de solape) o fallback fijo."""
    max_flow_date = db.execute(
        text(
            """
            SELECT MAX(flow_date)
            FROM public.entity_cash_flows
            WHERE entity_id = :entity_id
              AND source_reference LIKE :prefix
            """
        ),
        {"entity_id": entity_id, "prefix": f"{source_prefix}%"},
    ).scalar()

    if max_flow_date is None:
        return fallback_start

    start = datetime.combine(max_flow_date, datetime.min.time()) - timedelta(days=1)
    if start < fallback_start:
        return fallback_start
    return start


def resolve_kucoin_fiat_sync_start_datetime(db: Session, entity_id: str) -> datetime:
    """Desde la última flow_date API de KuCoin (con 1 día de solape) o fallback fijo."""
    return resolve_exchange_fiat_sync_start_datetime(
        db,
        entity_id,
        source_prefix=KUCOIN_FIAT_SOURCE_PREFIX,
        fallback_start=KUCOIN_FIAT_SYNC_FALLBACK_START,
    )


def insert_cash_flows_batch(db: Session, rows: list[dict]) -> tuple[int, int, list[dict]]:
    """Inserta filas con ON CONFLICT (source_reference) DO NOTHING.

    Cada dict: entity_id, amount, flow_date, source_reference.
    Devuelve (insertados, omitidos_por_duplicado, filas_realmente_insertadas).
    """
    insertados = 0
    omitidos = 0
    inserted_rows: list[dict] = []

    for row in rows:
        result = db.execute(
            text(
                """
                INSERT INTO public.entity_cash_flows
                    (id, entity_id, amount, flow_date, source_reference, created_at)
                VALUES
                    (:id, :entity_id, :amount, :flow_date, :source_reference, NOW())
                ON CONFLICT (source_reference) DO NOTHING
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "entity_id": row["entity_id"],
                "amount": row["amount"],
                "flow_date": row["flow_date"],
                "source_reference": row["source_reference"],
            },
        )
        if result.rowcount == 0:
            omitidos += 1
        else:
            insertados += 1
            inserted_rows.append(row)

    return insertados, omitidos, inserted_rows
