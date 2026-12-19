"""Lógica compartida de transformación y persistencia de fills crypto (KuCoin / Kraken)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from app.repositories.asset_sales import upsert_kucoin_daily_asset_sale
from app.repositories.asset_transactions import (
    insert_transactions_batch,
    sum_position_by_asset_type_ids,
)
from app.services.fx_converter import get_usd_to_eur_rate_for_date
from app.services.hybrid_entity_auto_adjust import (
    AutoTradeSource,
    apply_auto_trades_to_hybrid_entities,
)
from app.services.kucoin_daily_asset_sales import build_daily_kucoin_sale_row
from app.services.monthly_asset_snapshot import apply_transactions_to_monthly_snapshot
from app.services.transaction_pmp import negative_invested_for_sell

logger = logging.getLogger(__name__)

BRIDGE_QUOTE_CURRENCIES = frozenset({"USD", "USDT", "USDC"})


@dataclass(frozen=True)
class BridgeOrder:
    trade_id: str
    created_at_ms: int
    executed_at: datetime
    rate: float
    quote_currency: str = "USDT"


def extract_eur_bridge_orders(
    raw_fills: list[dict],
    *,
    bridge_currencies: frozenset[str] = BRIDGE_QUOTE_CURRENCIES,
) -> list[BridgeOrder]:
    """Extrae órdenes puente EUR ↔ USD/USDT/USDC (ej. BUY USDT-EUR o SELL EUR-USD)."""
    orders: list[BridgeOrder] = []
    for fill in raw_fills:
        symbol = str(fill.get("symbol", "")).upper()
        side = str(fill.get("side", "")).upper()
        parts = symbol.split("-")
        if len(parts) != 2:
            continue
        base, quote = parts

        rate = 0.0
        target_currency = ""

        if base in bridge_currencies and quote == "EUR" and side == "BUY":
            funds = float(fill.get("funds", 0))
            size = float(fill.get("size", 0))
            price = float(fill.get("price", 0))
            rate = funds / size if size > 0 else (price if price > 0 else 0.0)
            target_currency = base
        elif base == "EUR" and quote in bridge_currencies and side == "SELL":
            # En pares EUR-USD, vender EUR por USD significa que rate EUR/USD = size_eur / funds_usd.
            funds = float(fill.get("funds", 0))
            size = float(fill.get("size", 0))
            price = float(fill.get("price", 0))
            rate = size / funds if funds > 0 else (1.0 / price if price > 0 else 0.0)
            target_currency = quote
        else:
            continue

        trade_id = str(fill.get("tradeId") or fill.get("id") or "")
        if rate > 0 and trade_id:
            created_at_ms = int(fill.get("createdAt", 0))
            orders.append(
                BridgeOrder(
                    trade_id=trade_id,
                    created_at_ms=created_at_ms,
                    executed_at=datetime.fromtimestamp(created_at_ms / 1000),
                    rate=rate,
                    quote_currency=target_currency,
                )
            )

    orders.sort(key=lambda item: item.created_at_ms)
    return orders


def resolve_quote_eur_conversion(
    created_at_ms: int,
    transaction_date: date,
    bridge_orders: list[BridgeOrder],
    fallback_rate: float | None = None,
    quote_currency: str | None = None,
) -> tuple[float, str | None]:
    """Resuelve (fx_rate, bridge_exchange_trade_id).

    1. Prioridad: orden puente EUR↔USD/USDT/USDC ejecutada antes o en el mismo momento.
    2. Si ninguna fue antes pero hay órdenes en el batch, toma la más cercana.
    3. Fallback: tipo de cambio del BCE para esa fecha (o fallback_rate explícito).
    """
    candidates = bridge_orders
    if quote_currency and bridge_orders:
        same_quote = [b for b in bridge_orders if b.quote_currency == quote_currency]
        if same_quote:
            candidates = same_quote

    if candidates:
        earlier = [b for b in candidates if b.created_at_ms <= created_at_ms]
        if earlier:
            selected = earlier[-1]
            return selected.rate, selected.trade_id
        selected = candidates[0]
        return selected.rate, selected.trade_id

    if fallback_rate is not None:
        return fallback_rate, None

    rate = get_usd_to_eur_rate_for_date(transaction_date)
    return rate, None


def calculate_batch_usd_eur_rate(
    raw_fills: list[dict],
    *,
    bridge_currencies: frozenset[str] = BRIDGE_QUOTE_CURRENCIES,
) -> float:
    """Tasa media ponderada desde órdenes puente del batch o tasa BCE del día."""
    bridge_orders = extract_eur_bridge_orders(raw_fills, bridge_currencies=bridge_currencies)
    if bridge_orders:
        total_eur = 0.0
        total_usd = 0.0
        for fill in raw_fills:
            symbol = str(fill.get("symbol", "")).upper()
            side = str(fill.get("side", "")).upper()
            parts = symbol.split("-")
            if len(parts) != 2:
                continue
            base, quote = parts
            if base in bridge_currencies and quote == "EUR" and side == "BUY":
                total_eur += float(fill.get("funds", 0))
                total_usd += float(fill.get("size", 0))
            elif base == "EUR" and quote in bridge_currencies and side == "SELL":
                total_eur += float(fill.get("size", 0))
                total_usd += float(fill.get("funds", 0))

        if total_usd > 0:
            rate = total_eur / total_usd
            logger.info("Tasa media USD/stable→EUR desde fills: %.6f", rate)
            return rate
        return bridge_orders[-1].rate

    today = date.today()
    rate = get_usd_to_eur_rate_for_date(today)
    logger.info("Sin operaciones puente EUR; usando tasa BCE %.4f para %s", rate, today)
    return rate


def transform_crypto_fills(
    raw_fills: list[dict],
    asset_map: dict[str, str],
    usd_eur_rate: float | None = None,
    position_totals: dict[str, tuple[Decimal, Decimal]] | None = None,
    *,
    allowed_quotes: frozenset[str] = frozenset({"EUR", "USD", "USDT", "USDC"}),
    source_label: str = "Exchange",
) -> tuple[list[dict], set[tuple[str, date]], dict[str, int]]:
    """Convierte fills normalizados ('BASE-QUOTE') a filas listas para asset_transactions y asset_sales."""
    parsed: list[dict] = []
    skipped_fiat_bridge = 0
    skipped_unknown_asset = 0
    skipped_invalid_sell = 0

    bridge_orders = extract_eur_bridge_orders(raw_fills)

    for fill in raw_fills:
        symbol = str(fill.get("symbol", ""))
        side = str(fill.get("side", "")).upper()
        if side not in {"BUY", "SELL"}:
            continue

        parts = symbol.upper().split("-")
        if len(parts) != 2:
            logger.warning("Símbolo con formato inesperado: %s", symbol)
            continue

        base_currency, quote_currency = parts

        if base_currency in BRIDGE_QUOTE_CURRENCIES or (
            base_currency == "EUR" and quote_currency in BRIDGE_QUOTE_CURRENCIES
        ):
            skipped_fiat_bridge += 1
            continue

        if quote_currency not in allowed_quotes:
            logger.warning("Divisa de cotización desconocida '%s' en %s", quote_currency, symbol)
            skipped_unknown_asset += 1
            continue

        asset_type_id = asset_map.get(base_currency)
        if asset_type_id is None:
            logger.warning(
                "Activo '%s' (par %s) no encontrado en asset_types", base_currency, symbol
            )
            skipped_unknown_asset += 1
            continue

        exchange_trade_id = fill.get("tradeId") or fill.get("id")
        if not exchange_trade_id:
            logger.warning("Fill sin tradeId/id para %s", symbol)
            skipped_unknown_asset += 1
            continue

        created_at_ms = int(fill.get("createdAt", 0))
        executed_at = datetime.fromtimestamp(created_at_ms / 1000)
        transaction_date = executed_at.date()
        funds = float(fill.get("funds", 0))
        size = float(fill.get("size", 0))
        fee = float(fill.get("fee", 0))
        fee_currency = str(fill.get("feeCurrency") or quote_currency).upper()

        if size <= 0:
            skipped_unknown_asset += 1
            continue

        conversion: dict | None = None

        if quote_currency == "EUR":
            native_amount = funds
            execution_price = native_amount / size
            fx_rate = 1.0
        else:
            fx_rate, bridge_trade_id = resolve_quote_eur_conversion(
                created_at_ms,
                transaction_date,
                bridge_orders,
                fallback_rate=usd_eur_rate,
                quote_currency=quote_currency,
            )
            native_amount = funds * fx_rate
            execution_price = native_amount / size
            price_orig = float(fill.get("price", 0)) or (funds / size)
            conversion = {
                "quote_currency": quote_currency,
                "original_invested_amount": Decimal(str(round(funds, 8))),
                "original_execution_price": Decimal(str(round(price_orig, 8))),
                "fx_rate": Decimal(str(round(fx_rate, 6))),
                "bridge_exchange_trade_id": bridge_trade_id,
            }

        if fee_currency == base_currency:
            fee_amount = fee * execution_price
        elif fee_currency == "EUR":
            fee_amount = fee
        else:
            fee_amount = fee * fx_rate

        parsed.append(
            {
                "side": side,
                "symbol": symbol,
                "exchange_trade_id": str(exchange_trade_id),
                "asset_type_id": asset_type_id,
                "transaction_date": transaction_date,
                "executed_at": executed_at,
                "native_amount": Decimal(str(round(native_amount, 8))),
                "size": Decimal(str(size)),
                "execution_price": Decimal(str(round(execution_price, 8))),
                "fee_amount": Decimal(str(round(fee_amount, 8))),
                "conversion": conversion,
            }
        )

    parsed.sort(key=lambda item: item["executed_at"])

    totals = position_totals or {}
    running: dict[str, tuple[Decimal, Decimal]] = {
        asset_id: (Decimal(str(units)), Decimal(str(invested)))
        for asset_id, (units, invested) in totals.items()
    }

    tx_rows: list[dict] = []
    daily_sale_keys: set[tuple[str, date]] = set()

    for item in parsed:
        asset_type_id = item["asset_type_id"]
        units_before, invested_before = running.get(asset_type_id, (Decimal("0"), Decimal("0")))

        if item["side"] == "BUY":
            tx_rows.append(
                {
                    "symbol": item["symbol"],
                    "exchange_trade_id": item["exchange_trade_id"],
                    "asset_type_id": asset_type_id,
                    "transaction_date": item["transaction_date"],
                    "executed_at": item["executed_at"],
                    "invested_amount": item["native_amount"],
                    "asset_amount": item["size"],
                    "execution_price": item["execution_price"],
                    "fee_amount": item["fee_amount"],
                    "conversion": item.get("conversion"),
                }
            )
            running[asset_type_id] = (
                units_before + item["size"],
                invested_before + item["native_amount"],
            )
            continue

        if units_before <= 0:
            logger.warning(
                "Venta %s omitida (sin posición previa): trade=%s asset=%s",
                source_label,
                item["exchange_trade_id"],
                item["symbol"],
            )
            skipped_invalid_sell += 1
            continue

        sold_units = item["size"]
        _, invested_out = negative_invested_for_sell(
            units_before=units_before,
            invested_before=invested_before,
            sold_units=sold_units,
        )
        cost_removed = -invested_out

        tx_rows.append(
            {
                "symbol": item["symbol"],
                "exchange_trade_id": item["exchange_trade_id"],
                "asset_type_id": asset_type_id,
                "transaction_date": item["transaction_date"],
                "executed_at": item["executed_at"],
                "invested_amount": invested_out,
                "asset_amount": -sold_units,
                "execution_price": item["execution_price"],
                "fee_amount": item["fee_amount"],
                "conversion": item.get("conversion"),
            }
        )

        daily_sale_keys.add((asset_type_id, item["transaction_date"]))

        running[asset_type_id] = (
            units_before - sold_units,
            invested_before - cost_removed,
        )

    stats = {
        "skipped_fiat_bridge": skipped_fiat_bridge,
        "skipped_unknown_asset": skipped_unknown_asset,
        "skipped_invalid_sell": skipped_invalid_sell,
    }
    return tx_rows, daily_sale_keys, stats


def persist_crypto_fills(
    db: Session,
    *,
    fills: list[dict],
    daily_sale_keys: set[tuple[str, date]],
    source: AutoTradeSource,
) -> tuple[int, int, int]:
    """Inserta fills, consolida ventas diarias y actualiza snapshots + líquido híbrido."""
    inserted, skipped, inserted_fills = insert_transactions_batch(db, fills)

    upserted_sale_keys: set[tuple[str, date]] = set()
    sales_inserted = 0
    if daily_sale_keys:
        for asset_type_id, sale_date in sorted(
            daily_sale_keys, key=lambda item: (item[1], item[0])
        ):
            daily_row = build_daily_kucoin_sale_row(
                db, asset_type_id, sale_date, source_prefix=source
            )
            if daily_row is None:
                continue
            upsert_kucoin_daily_asset_sale(db, daily_row)
            upserted_sale_keys.add((asset_type_id, sale_date))
            sales_inserted += 1
        db.commit()

    snapshot_fills: list[dict] = []
    for fill in inserted_fills:
        if Decimal(str(fill["asset_amount"])) < 0:
            sale_key = (fill["asset_type_id"], fill["transaction_date"])
            if sale_key not in upserted_sale_keys:
                continue
        snapshot_fills.append(fill)

    if snapshot_fills:
        apply_transactions_to_monthly_snapshot(db, snapshot_fills)

    if inserted_fills:
        hybrid_fills = (
            list(snapshot_fills)
            if snapshot_fills
            else [
                f
                for f in inserted_fills
                if Decimal(str(f.get("asset_amount", 0))) > 0
            ]
        )
        if hybrid_fills:
            apply_auto_trades_to_hybrid_entities(db, hybrid_fills, source=source)

    return inserted, skipped, sales_inserted
