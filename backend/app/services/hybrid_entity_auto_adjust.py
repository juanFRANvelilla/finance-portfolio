"""Actualiza monthly_entity_positions tras compras/ventas automáticas (KuCoin / MyInvestor)."""

from __future__ import annotations

import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.asset_type import AssetType
from app.models.entity import Entity, EntityType
from app.models.monthly_asset_investment import MonthlyAssetInvestment
from app.models.monthly_entity_position import MonthlyEntityPosition
from app.services.fx_converter import amount_to_eur
from app.services.linked_asset_investments import sum_linked_asset_investments_eur

logger = logging.getLogger(__name__)

AutoTradeSource = Literal["kucoin", "kraken", "myinvestor", "trade_republic"]
_CRYPTO_EXCHANGE_SOURCES = frozenset({"kucoin", "kraken"})
_MONEY = Decimal("0.01")


@dataclass
class HybridAutoAdjustResult:
    fills_liquid_adjusted: int = 0
    fills_skipped: int = 0
    entities_recalculated: int = 0
    skip_reasons: list[str] = field(default_factory=list)


@dataclass
class HybridCashFlowAdjustResult:
    flows_liquid_adjusted: int = 0
    flows_skipped: int = 0
    skip_reasons: list[str] = field(default_factory=list)


def _executed_year_month(fill: dict) -> tuple[int, int] | None:
    executed_at = fill.get("executed_at")
    if executed_at is None:
        return None
    if isinstance(executed_at, datetime):
        return executed_at.year, executed_at.month
    return None


def _native_cash_delta_for_fill(
    fill: dict,
    *,
    source: AutoTradeSource,
) -> Decimal | None:
    """Importe en divisa del activo: compra negativo (sale cash), venta positivo (entra cash)."""
    asset_amount = Decimal(str(fill["asset_amount"]))
    fee = Decimal(str(fill.get("fee_amount") or 0))

    if asset_amount > 0:
        invested = Decimal(str(fill.get("invested_amount") or 0))
        if source in _CRYPTO_EXCHANGE_SOURCES:
            cash_out = invested + fee
        else:
            cash_out = invested
        return -cash_out

    if asset_amount < 0:
        if source not in _CRYPTO_EXCHANGE_SOURCES:
            net = fill.get("net_liquidity")
            if net is not None:
                return Decimal(str(net))
            units = abs(asset_amount)
            price = Decimal(str(fill.get("execution_price") or 0))
            return units * price - fee
        units = abs(asset_amount)
        price = Decimal(str(fill.get("execution_price") or 0))
        return units * price - fee

    return None


class _UsdSalePool:
    """Cola FIFO de USD/USDT/USDC procedentes de ventas previas para cuadrar el líquido en EUR.

    Mantiene el coste en EUR al que entraron esos USD al vender (Enfoque A en el activo,
    líquido sin descuadres +/- por variación EUR/USD entre venta y recompra).
    """

    def __init__(self) -> None:
        self._lots: deque[tuple[Decimal, Decimal]] = deque()

    def add_sale_proceeds(self, usd_amount: Decimal, eur_amount: Decimal) -> None:
        if usd_amount > 0 and eur_amount > 0:
            self._lots.append((usd_amount, eur_amount))

    def consume_for_purchase(
        self,
        usd_needed: Decimal,
        fallback_eur_total: Decimal,
    ) -> Decimal:
        """Devuelve el importe en EUR a descontar del líquido para `usd_needed`."""
        if usd_needed <= 0 or not self._lots:
            return fallback_eur_total

        remaining_usd = usd_needed
        eur_from_pool = Decimal("0")

        while remaining_usd > 0 and self._lots:
            lot_usd, lot_eur = self._lots[0]
            if lot_usd <= remaining_usd:
                eur_from_pool += lot_eur
                remaining_usd -= lot_usd
                self._lots.popleft()
            else:
                ratio = remaining_usd / lot_usd
                eur_slice = lot_eur * ratio
                eur_from_pool += eur_slice
                self._lots[0] = (lot_usd - remaining_usd, lot_eur - eur_slice)
                remaining_usd = Decimal("0")

        if remaining_usd > 0:
            fallback_ratio = remaining_usd / usd_needed
            eur_from_pool += fallback_eur_total * fallback_ratio

        return eur_from_pool


def _load_usd_sale_pool(
    db: Session,
    *,
    entity_id: str,
    exclude_trade_ids: set[str],
) -> _UsdSalePool:
    """Reconstruye la cola FIFO de ventas previas en USD/USDT/USDC de una entidad."""
    pool = _UsdSalePool()
    try:
        rows = db.execute(
            text(
                """
                SELECT tx.exchange_trade_id,
                       tx.asset_amount,
                       tx.invested_amount,
                       tx.execution_price,
                       tx.fee_amount,
                       conv.original_invested_amount,
                       conv.fx_rate,
                       conv.bridge_exchange_trade_id
                FROM asset_transactions tx
                JOIN asset_types aty ON tx.asset_type_id = aty.id
                JOIN asset_transaction_conversions conv ON conv.transaction_id = tx.id
                WHERE aty.entity_id = :entity_id
                ORDER BY tx.transaction_date ASC, tx.executed_at ASC, tx.id ASC
                """
            ),
            {"entity_id": entity_id},
        ).fetchall()
    except Exception:
        return pool

    for row in rows:
        trade_id = str(row.exchange_trade_id or "")
        if trade_id and trade_id in exclude_trade_ids:
            continue

        asset_amount = Decimal(str(row.asset_amount or 0))
        fx_rate = Decimal(str(row.fx_rate or 0))
        fee_eur = Decimal(str(row.fee_amount or 0))

        if asset_amount < 0 and fx_rate > 0:
            units = abs(asset_amount)
            price_eur = Decimal(str(row.execution_price or 0))
            net_eur = units * price_eur - fee_eur
            net_usd = net_eur / fx_rate
            pool.add_sale_proceeds(net_usd, net_eur)
        elif asset_amount > 0 and not row.bridge_exchange_trade_id and fx_rate > 0:
            invested_eur = Decimal(str(row.invested_amount or 0))
            total_eur = invested_eur + fee_eur
            usd_spent = total_eur / fx_rate
            pool.consume_for_purchase(usd_spent, total_eur)

    return pool


def _liquid_delta_eur(
    fill: dict,
    *,
    currency: str,
    year: int,
    month: int,
    source: AutoTradeSource,
    usd_pool: _UsdSalePool | None = None,
) -> Decimal | None:
    native = _native_cash_delta_for_fill(fill, source=source)
    if native is None:
        return None

    if source in _CRYPTO_EXCHANGE_SOURCES and usd_pool is not None and currency == "EUR":
        conversion = fill.get("conversion")
        if isinstance(conversion, dict):
            fx_rate = Decimal(str(conversion.get("fx_rate") or 0))
            asset_amount = Decimal(str(fill.get("asset_amount") or 0))
            if asset_amount < 0 and fx_rate > 0 and native > 0:
                usd_pool.add_sale_proceeds(native / fx_rate, native)
            elif (
                asset_amount > 0
                and not conversion.get("bridge_exchange_trade_id")
                and fx_rate > 0
                and native < 0
            ):
                total_eur = -native
                usd_needed = total_eur / fx_rate
                adjusted_eur = usd_pool.consume_for_purchase(usd_needed, total_eur)
                return (-adjusted_eur).quantize(_MONEY)

    eur = Decimal(str(amount_to_eur(float(native), currency, year, month)))
    return eur.quantize(_MONEY)


def _coerce_uuid(value: object) -> uuid.UUID | str:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return str(value)


def _monthly_asset_row_exists(
    db: Session, *, asset_type_id: uuid.UUID | str, year: int, month: int
) -> bool:
    row_id = db.scalar(
        select(MonthlyAssetInvestment.id).where(
            MonthlyAssetInvestment.asset_type_id == asset_type_id,
            MonthlyAssetInvestment.year == year,
            MonthlyAssetInvestment.month == month,
        )
    )
    return row_id is not None


def _load_entity_position(
    db: Session, *, entity_id: str, year: int, month: int
) -> MonthlyEntityPosition | None:
    return db.scalars(
        select(MonthlyEntityPosition).where(
            MonthlyEntityPosition.entity_id == entity_id,
            MonthlyEntityPosition.year == year,
            MonthlyEntityPosition.month == month,
        )
    ).first()


def _recalc_hybrid_invested(db: Session, *, entity_id: str, year: int, month: int) -> bool:
    position = _load_entity_position(db, entity_id=entity_id, year=year, month=month)
    if position is None:
        return False
    totals = sum_linked_asset_investments_eur(db, entity_id, year, month)
    position.invested_amount = float(totals["total_eur"])
    return True


def apply_hybrid_liquid_from_cash_flows(
    db: Session,
    inserted_flows: list[dict],
    *,
    position_as_of: date | None = None,
) -> HybridCashFlowAdjustResult:
    """Suma importes EUR al líquido híbrido del mes en curso al procesar el sync."""
    result = HybridCashFlowAdjustResult()
    if not inserted_flows:
        return result

    as_of = position_as_of or date.today()
    year, month = as_of.year, as_of.month

    for flow in inserted_flows:
        entity_id = flow.get("entity_id")
        amount = flow.get("amount")
        source_reference = flow.get("source_reference")

        if not entity_id or amount is None:
            result.flows_skipped += 1
            result.skip_reasons.append(f"flow incompleto ref={source_reference}")
            continue

        entity = db.get(Entity, entity_id)
        if entity is None or entity.entity_type != EntityType.HYBRID:
            result.flows_skipped += 1
            result.skip_reasons.append(f"entidad no HYBRID ref={source_reference}")
            continue
        position = _load_entity_position(db, entity_id=entity_id, year=year, month=month)
        if position is None:
            result.flows_skipped += 1
            result.skip_reasons.append(
                f"sin monthly_entity_positions {entity_id} {year}-{month:02d} ref={source_reference}"
            )
            continue

        delta = Decimal(str(amount)).quantize(_MONEY)
        liquid = Decimal(str(position.liquid_amount))
        position.liquid_amount = float((liquid + delta).quantize(_MONEY))
        result.flows_liquid_adjusted += 1
        logger.info(
            "híbrida líquido (cash flow) entity=%s %s-%02d delta_eur=%s ref=%s",
            entity_id,
            year,
            month,
            delta,
            source_reference,
        )

    return result


def apply_auto_trades_to_hybrid_entities(
    db: Session,
    inserted_fills: list[dict],
    *,
    source: AutoTradeSource,
) -> HybridAutoAdjustResult:
    """Ajusta líquido por fill y recalcula invertido híbrido por entidad/mes afectados."""
    result = HybridAutoAdjustResult()
    if not inserted_fills:
        return result

    entities_to_recalc: set[tuple[str, int, int]] = set()
    usd_pools: dict[str, _UsdSalePool] = {}
    batch_trade_ids = {
        str(f["exchange_trade_id"]) for f in inserted_fills if f.get("exchange_trade_id")
    }

    for fill in inserted_fills:
        ym = _executed_year_month(fill)
        if ym is None:
            result.fills_skipped += 1
            result.skip_reasons.append(f"sin executed_at trade={fill.get('exchange_trade_id')}")
            continue

        year, month = ym
        asset_type_id = str(fill["asset_type_id"])
        asset_key = _coerce_uuid(fill["asset_type_id"])
        asset = db.get(AssetType, asset_key)
        if asset is None:
            result.fills_skipped += 1
            result.skip_reasons.append(f"asset desconocido {asset_type_id}")
            continue

        if not asset.entity_id:
            result.fills_skipped += 1
            result.skip_reasons.append(f"asset {asset_type_id} sin entity_id")
            continue

        entity = db.get(Entity, asset.entity_id)
        if entity is None or entity.entity_type != EntityType.HYBRID:
            result.fills_skipped += 1
            result.skip_reasons.append(f"entidad no HYBRID para asset {asset_type_id}")
            continue

        if not _monthly_asset_row_exists(db, asset_type_id=asset_key, year=year, month=month):
            result.fills_skipped += 1
            result.skip_reasons.append(
                f"sin monthly_asset_investments {asset_type_id} {year}-{month:02d}"
            )
            continue

        position = _load_entity_position(db, entity_id=entity.id, year=year, month=month)
        if position is None:
            result.fills_skipped += 1
            result.skip_reasons.append(
                f"sin monthly_entity_positions {entity.id} {year}-{month:02d}"
            )
            continue

        entity_pool: _UsdSalePool | None = None
        if source in _CRYPTO_EXCHANGE_SOURCES:
            entity_pool = usd_pools.get(entity.id)
            if entity_pool is None:
                entity_pool = _load_usd_sale_pool(
                    db,
                    entity_id=entity.id,
                    exclude_trade_ids=batch_trade_ids,
                )
                usd_pools[entity.id] = entity_pool

        delta_eur = _liquid_delta_eur(
            fill,
            currency=asset.currency,
            year=year,
            month=month,
            source=source,
            usd_pool=entity_pool,
        )
        if delta_eur is None:
            result.fills_skipped += 1
            result.skip_reasons.append(
                f"sin delta líquido trade={fill.get('exchange_trade_id')}"
            )
            continue

        liquid = Decimal(str(position.liquid_amount))
        position.liquid_amount = float((liquid + delta_eur).quantize(_MONEY))
        result.fills_liquid_adjusted += 1
        entities_to_recalc.add((entity.id, year, month))
        logger.info(
            "híbrida líquido entity=%s %s-%02d delta_eur=%s trade=%s",
            entity.id,
            year,
            month,
            delta_eur,
            fill.get("exchange_trade_id"),
        )

    for entity_id, year, month in sorted(entities_to_recalc):
        if _recalc_hybrid_invested(db, entity_id=entity_id, year=year, month=month):
            result.entities_recalculated += 1
            logger.info(
                "híbrida invertido recalculado entity=%s %s-%02d",
                entity_id,
                year,
                month,
            )

    if result.fills_liquid_adjusted or result.entities_recalculated:
        db.commit()

    return result
