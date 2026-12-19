"""Consulta depósitos y retiros fiat EUR en Kraken vía ccxt."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import ccxt

from app.services.kraken_sync_service import _kraken_credentials

logger = logging.getLogger(__name__)

FIAT_CURRENCY = "EUR"
KrakenFiatDirection = Literal["deposit", "withdrawal"]


@dataclass(frozen=True)
class KrakenFiatTransfer:
    direction: KrakenFiatDirection
    transfer_id: str
    currency: str
    amount: float
    fee: float
    status: str
    created_at: datetime


@dataclass
class KrakenFiatTransfersResult:
    start_date: datetime
    end_date: datetime
    currency: str
    deposits_count: int = 0
    withdrawals_count: int = 0
    transfers: list[KrakenFiatTransfer] = field(default_factory=list)
    success: bool = True
    error: str | None = None


def _parse_ccxt_transfer(item: dict, direction: KrakenFiatDirection) -> KrakenFiatTransfer | None:
    status = str(item.get("status") or "").lower()
    if status and status not in {"ok", "complete", "completed", "success"}:
        return None
    transfer_id = str(item.get("id") or item.get("txid") or "")
    amount = float(item.get("amount") or 0)
    if not transfer_id or amount <= 0:
        return None

    ts = int(item.get("timestamp") or 0)
    created_at = datetime.fromtimestamp(ts / 1000, tz=UTC).replace(tzinfo=None) if ts else datetime.now()
    fee_obj = item.get("fee") or {}
    fee = float(fee_obj.get("cost") or 0) if isinstance(fee_obj, dict) else 0.0

    return KrakenFiatTransfer(
        direction=direction,
        transfer_id=transfer_id,
        currency=str(item.get("currency") or FIAT_CURRENCY).upper(),
        amount=amount,
        fee=fee,
        status=status or "ok",
        created_at=created_at,
    )


def fetch_kraken_eur_fiat_transfers(
    start_date: datetime,
    end_date: datetime | None = None,
) -> KrakenFiatTransfersResult:
    """Descarga depósitos y retiros fiat EUR completados en Kraken desde `start_date`."""
    end = end_date or datetime.now()
    result = KrakenFiatTransfersResult(start_date=start_date, end_date=end, currency=FIAT_CURRENCY)

    try:
        api_key, secret = _kraken_credentials()
        exchange = ccxt.kraken(
            {
                "apiKey": api_key,
                "secret": secret,
                "enableRateLimit": True,
                "timeout": 10_000,
            }
        )
        since_ms = int(start_date.timestamp() * 1000)

        deposits_raw = exchange.fetch_deposits(code=FIAT_CURRENCY, since=since_ms)
        withdrawals_raw = exchange.fetch_withdrawals(code=FIAT_CURRENCY, since=since_ms)

        transfers: list[KrakenFiatTransfer] = []
        for item in deposits_raw or []:
            parsed = _parse_ccxt_transfer(item, "deposit")
            if parsed and start_date <= parsed.created_at <= end:
                transfers.append(parsed)
                result.deposits_count += 1

        for item in withdrawals_raw or []:
            parsed = _parse_ccxt_transfer(item, "withdrawal")
            if parsed and start_date <= parsed.created_at <= end:
                transfers.append(parsed)
                result.withdrawals_count += 1

        transfers.sort(key=lambda t: t.created_at)
        result.transfers = transfers
        return result
    except Exception as exc:
        result.success = False
        result.error = str(exc)
        logger.exception("Error consultando transferencias fiat Kraken: %s", exc)
        return result
