"""Sincronización de fills de Kraken hacia asset_transactions y asset_sales."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import ccxt
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.repositories.asset_transactions import (
    load_exchange_asset_name_map,
    resolve_kucoin_sync_start_datetime,
    sum_position_by_asset_type_ids,
)
from app.services.crypto_exchange_sync import (
    calculate_batch_usd_eur_rate,
    persist_crypto_fills,
    transform_crypto_fills,
)
from app.services.purchase_asset_type import ensure_kraken_purchase_assets

logger = logging.getLogger(__name__)

WEEK_WINDOW_DAYS = 6
KRAKEN_PAGE_SLEEP_SECONDS = 0.5
KRAKEN_PAGE_LIMIT = 50
KRAKEN_QUOTES = frozenset({"EUR", "USD", "USDT", "USDC"})


@dataclass
class KrakenSyncResult:
    start_date: datetime
    end_date: datetime
    raw_fills_count: int = 0
    usd_eur_rate: float = 0.0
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


def get_kraken_sync_start_datetime(db: Session | None = None) -> datetime:
    """MAX(transaction_date) solo en activos con entity_id=kraken."""
    entity_id = get_settings().kraken_entity_id

    def _resolve(session: Session) -> datetime:
        return resolve_kucoin_sync_start_datetime(session, entity_id=entity_id)

    if db is not None:
        return _resolve(db)
    with SessionLocal() as session:
        return _resolve(session)


def has_kraken_credentials() -> bool:
    settings = get_settings()
    return bool(settings.kraken_api_key and settings.kraken_secret)


def _kraken_credentials() -> tuple[str, str]:
    settings = get_settings()
    api_key = settings.kraken_api_key
    secret = settings.kraken_secret
    if not api_key or not secret:
        raise ValueError(
            "Faltan credenciales de Kraken. Define KRAKEN_API_KEY y KRAKEN_SECRET."
        )
    return api_key, secret


def _normalize_kraken_symbol(ccxt_symbol: str) -> str:
    """Convierte 'BTC/EUR' (ccxt) → 'BTC-EUR' (formato interno común)."""
    cleaned = str(ccxt_symbol or "").strip().upper()
    if "/" in cleaned:
        base, quote = cleaned.split("/", 1)
        # Normalizar XBT si algún par antiguo llegara así.
        base = "BTC" if base == "XBT" else base
        return f"{base}-{quote}"
    return cleaned


def _normalize_kraken_trade(trade: dict) -> dict:
    """Adapta un trade ccxt de Kraken al esquema de fill común."""
    trade_id = str(trade.get("id") or "")
    fee_obj = trade.get("fee") or {}
    return {
        "tradeId": f"kraken:{trade_id}" if trade_id else "",
        "symbol": _normalize_kraken_symbol(str(trade.get("symbol") or "")),
        "side": str(trade.get("side") or "").upper(),
        "createdAt": int(trade.get("timestamp") or 0),
        "funds": float(trade.get("cost") or 0),
        "size": float(trade.get("amount") or 0),
        "price": float(trade.get("price") or 0),
        "fee": float(fee_obj.get("cost") or 0),
        "feeCurrency": str(fee_obj.get("currency") or "").upper(),
    }


def _fetch_kraken_fills(start_date: datetime, end_date: datetime) -> list[dict]:
    api_key, secret = _kraken_credentials()
    exchange = ccxt.kraken(
        {
            "apiKey": api_key,
            "secret": secret,
            "enableRateLimit": True,
            "timeout": 10_000,
        }
    )

    all_fills: list[dict] = []
    seen_ids: set[str] = set()
    since_ms = int(start_date.timestamp() * 1000)
    end_ms = int(end_date.timestamp() * 1000)
    end_s = int(end_date.timestamp())

    logger.info("Escaneando Kraken: %s → %s", start_date.date(), end_date.date())

    ofs = 0
    while True:
        try:
            trades = exchange.fetch_my_trades(
                since=since_ms,
                limit=KRAKEN_PAGE_LIMIT,
                params={"end": end_s, "ofs": ofs},
            )
        except Exception as exc:
            logger.warning(
                "Error consultando Kraken (ofs=%s) %s → %s: %s: %s",
                ofs,
                start_date.date(),
                end_date.date(),
                type(exc).__name__,
                exc,
            )
            break

        if not trades:
            break

        for trade in trades:
            ts = int(trade.get("timestamp") or 0)
            if ts > end_ms:
                continue
            normalized = _normalize_kraken_trade(trade)
            tid = normalized["tradeId"]
            if tid and tid not in seen_ids:
                seen_ids.add(tid)
                all_fills.append(normalized)

        if len(trades) < KRAKEN_PAGE_LIMIT:
            break
        ofs += len(trades)
        time.sleep(KRAKEN_PAGE_SLEEP_SECONDS)

    logger.info("Total fills brutos extraídos de Kraken: %s", len(all_fills))
    return all_fills


def sync_kraken_transactions(start_date: datetime) -> KrakenSyncResult:
    """Extrae fills de Kraken desde `start_date` e inserta compras/ventas."""
    end_date = datetime.now()
    result = KrakenSyncResult(start_date=start_date, end_date=end_date)

    try:
        raw_fills = _fetch_kraken_fills(start_date, end_date)
        result.raw_fills_count = len(raw_fills)

        if not raw_fills:
            result.messages.append("No se encontraron fills en Kraken en el rango consultado.")
            logger.info("Kraken sync: 0 fills entre %s y %s", start_date.date(), end_date.date())
            return result

        usd_eur_rate = calculate_batch_usd_eur_rate(raw_fills)
        result.usd_eur_rate = usd_eur_rate

        with SessionLocal() as db:
            asset_map = load_exchange_asset_name_map(db, price_source="kraken")
            result.assets_created = ensure_kraken_purchase_assets(db, raw_fills, asset_map)
            if not asset_map:
                result.success = False
                result.error = "No hay activos Kraken (price_source='kraken') en asset_types."
                logger.error(result.error)
                return result

            position_totals = sum_position_by_asset_type_ids(db, list(asset_map.values()))
            fills, daily_sale_keys, stats = transform_crypto_fills(
                raw_fills,
                asset_map,
                usd_eur_rate=usd_eur_rate,
                position_totals=position_totals,
                allowed_quotes=KRAKEN_QUOTES,
                source_label="Kraken",
            )
            result.candidates = len([f for f in fills if f["asset_amount"] > 0])
            result.sales_candidates = len(daily_sale_keys)
            result.skipped_fiat_bridge = stats["skipped_fiat_bridge"]
            result.skipped_unknown_asset = stats["skipped_unknown_asset"]
            result.skipped_invalid_sell = stats["skipped_invalid_sell"]

            if not fills:
                result.messages.append("No hay operaciones válidas para insertar en Kraken.")
                return result

            inserted, skipped, sales_inserted = persist_crypto_fills(
                db,
                fills=fills,
                daily_sale_keys=daily_sale_keys,
                source="kraken",
            )
            result.inserted = inserted
            result.skipped_duplicate = skipped
            result.sales_inserted = sales_inserted

        logger.info(
            "Kraken sync OK: %s tx insertadas, %s ventas insertadas, %s duplicados (desde %s)",
            result.inserted,
            result.sales_inserted,
            result.skipped_duplicate + result.sales_skipped_duplicate,
            start_date.date(),
        )
        return result

    except Exception as exc:
        result.success = False
        result.error = str(exc)
        logger.exception("Kraken sync falló: %s", exc)
        return result


def run_scheduled_kraken_sync() -> KrakenSyncResult:
    """Ejecuta la sincronización de Kraken usando la fecha de inicio dinámica desde BD."""
    start_date = get_kraken_sync_start_datetime()
    logger.info(
        "Sync Kraken: consultando fills desde %s (MAX txs entidad %r o fallback 2025-11-20)",
        start_date.date(),
        get_settings().kraken_entity_id,
    )
    return sync_kraken_transactions(start_date)
