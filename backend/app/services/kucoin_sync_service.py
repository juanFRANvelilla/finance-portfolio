"""Sincronización de fills de KuCoin hacia asset_transactions y asset_sales."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

import ccxt
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.repositories.asset_transactions import (
    load_kucoin_asset_name_map,
    resolve_kucoin_sync_start_datetime,
    sum_position_by_asset_type_ids,
)
from app.services.crypto_exchange_sync import (
    BridgeOrder,
    calculate_batch_usd_eur_rate,
    extract_eur_bridge_orders,
    persist_crypto_fills,
    resolve_quote_eur_conversion,
    transform_crypto_fills,
)
from app.services.purchase_asset_type import ensure_kucoin_purchase_assets

logger = logging.getLogger(__name__)

WEEK_WINDOW_DAYS = 6
KUCOIN_PAGE_SLEEP_SECONDS = 0.3
_KUCOIN_QUOTES = frozenset({"EUR", "USDT"})


@dataclass
class KucoinSyncResult:
    start_date: datetime
    end_date: datetime
    raw_fills_count: int = 0
    usdt_eur_rate: float = 0.0
    candidates: int = 0
    inserted: int = 0
    skipped_duplicate: int = 0
    sales_candidates: int = 0
    sales_inserted: int = 0
    sales_skipped_duplicate: int = 0
    skipped_fiat_bridge: int = 0
    skipped_unknown_asset: int = 0
    assets_created: int = 0
    skipped_invalid_sell: int = 0
    success: bool = True
    error: str | None = None
    messages: list[str] = field(default_factory=list)


def get_sync_start_datetime(db: Session | None = None) -> datetime:
    """MAX(transaction_date) solo en activos con entity_id=kucoin (no MyInvestor ni otros)."""
    entity_id = get_settings().kucoin_entity_id

    def _resolve(session: Session) -> datetime:
        return resolve_kucoin_sync_start_datetime(session, entity_id=entity_id)

    if db is not None:
        return _resolve(db)
    with SessionLocal() as session:
        return _resolve(session)


def sync_kucoin_transactions(start_date: datetime) -> KucoinSyncResult:
    """Extrae fills de KuCoin desde `start_date` e inserta compras/ventas."""
    end_date = datetime.now()
    result = KucoinSyncResult(start_date=start_date, end_date=end_date)

    try:
        raw_fills = _fetch_kucoin_fills(start_date, end_date)
        result.raw_fills_count = len(raw_fills)

        if not raw_fills:
            result.messages.append("No se encontraron fills en el rango consultado.")
            logger.info("KuCoin sync: 0 fills entre %s y %s", start_date.date(), end_date.date())
            return result

        usdt_eur_rate = _calculate_usdt_eur_rate(raw_fills)
        result.usdt_eur_rate = usdt_eur_rate

        with SessionLocal() as db:
            asset_map = load_kucoin_asset_name_map(db)
            result.assets_created = ensure_kucoin_purchase_assets(db, raw_fills, asset_map)
            if not asset_map:
                result.success = False
                result.error = "No hay activos KuCoin (price_source='kucoin') en asset_types."
                logger.error(result.error)
                return result

            position_totals = sum_position_by_asset_type_ids(db, list(asset_map.values()))
            fills, daily_sale_keys, stats = _transform_fills(
                raw_fills,
                asset_map,
                usdt_eur_rate,
                position_totals,
            )
            result.candidates = len([f for f in fills if f["asset_amount"] > 0])
            result.sales_candidates = len(daily_sale_keys)
            result.skipped_fiat_bridge = stats["skipped_fiat_bridge"]
            result.skipped_unknown_asset = stats["skipped_unknown_asset"]
            result.skipped_invalid_sell = stats["skipped_invalid_sell"]

            if not fills:
                result.messages.append("No hay operaciones válidas para insertar.")
                return result

            inserted, skipped, sales_inserted = persist_crypto_fills(
                db,
                fills=fills,
                daily_sale_keys=daily_sale_keys,
                source="kucoin",
            )
            result.inserted = inserted
            result.skipped_duplicate = skipped
            result.sales_inserted = sales_inserted

        logger.info(
            "KuCoin sync OK: %s tx insertadas, %s ventas insertadas, %s duplicados (desde %s)",
            result.inserted,
            result.sales_inserted,
            result.skipped_duplicate + result.sales_skipped_duplicate,
            start_date.date(),
        )
        return result

    except Exception as exc:
        result.success = False
        result.error = str(exc)
        logger.exception("KuCoin sync falló: %s", exc)
        return result


def run_scheduled_kucoin_sync() -> KucoinSyncResult:
    """Ejecuta la sincronización usando la fecha de inicio dinámica desde BD."""
    start_date = get_sync_start_datetime()
    logger.info(
        "Sync KuCoin: consultando fills desde %s (MAX txs entidad %r o fallback 2025-11-20)",
        start_date.date(),
        get_settings().kucoin_entity_id,
    )
    return sync_kucoin_transactions(start_date)


def _kucoin_credentials() -> tuple[str, str, str]:
    settings = get_settings()
    api_key = settings.kucoin_api_key
    secret = settings.kucoin_secret
    passphrase = settings.kucoin_passphrase

    if not api_key or not secret or not passphrase:
        raise ValueError(
            "Faltan credenciales de KuCoin. Define KUCOIN_API_KEY, KUCOIN_SECRET y KUCOIN_PASSPHRASE."
        )
    return api_key, secret, passphrase


def _fetch_kucoin_fills(start_date: datetime, end_date: datetime) -> list[dict]:
    api_key, secret, passphrase = _kucoin_credentials()

    exchange = ccxt.kucoin(
        {
            "apiKey": api_key,
            "secret": secret,
            "password": passphrase,
            "enableRateLimit": True,
            "timeout": 10_000,
        }
    )

    all_fills: list[dict] = []
    current_start = start_date

    logger.info("Escaneando KuCoin: %s → %s", start_date.date(), end_date.date())

    while current_start < end_date:
        current_end = min(current_start + timedelta(days=WEEK_WINDOW_DAYS), end_date)
        start_ms = int(current_start.timestamp() * 1000)
        end_ms = int(current_end.timestamp() * 1000)

        try:
            response = exchange.private_get_fills(
                {"startAt": start_ms, "endAt": end_ms, "pageSize": 100}
            )
            items = response.get("data", {}).get("items", [])
            if items:
                all_fills.extend(items)
        except Exception as exc:
            logger.warning(
                "Error en ventana KuCoin %s → %s: %s: %s",
                current_start.date(),
                current_end.date(),
                type(exc).__name__,
                exc,
            )

        current_start = current_end + timedelta(seconds=1)
        time.sleep(KUCOIN_PAGE_SLEEP_SECONDS)

    logger.info("Total fills brutos extraídos: %s", len(all_fills))
    return all_fills


def _extract_usdt_eur_bridge_orders(raw_fills: list[dict]) -> list[BridgeOrder]:
    return extract_eur_bridge_orders(raw_fills, bridge_currencies=frozenset({"USDT"}))


def _resolve_usdt_eur_conversion(
    created_at_ms: int,
    transaction_date: date,
    bridge_orders: list[BridgeOrder],
    fallback_rate: float | None = None,
) -> tuple[float, str | None]:
    return resolve_quote_eur_conversion(
        created_at_ms,
        transaction_date,
        bridge_orders,
        fallback_rate=fallback_rate,
        quote_currency="USDT",
    )


def _calculate_usdt_eur_rate(raw_fills: list[dict]) -> float:
    return calculate_batch_usd_eur_rate(raw_fills, bridge_currencies=frozenset({"USDT"}))


def _transform_fills(
    raw_fills: list[dict],
    asset_map: dict[str, str],
    usdt_eur_rate: float | None = None,
    position_totals: dict[str, tuple[Decimal, Decimal]] | None = None,
) -> tuple[list[dict], set[tuple[str, date]], dict[str, int]]:
    return transform_crypto_fills(
        raw_fills,
        asset_map,
        usd_eur_rate=usdt_eur_rate,
        position_totals=position_totals,
        allowed_quotes=_KUCOIN_QUOTES,
        source_label="KuCoin",
    )
