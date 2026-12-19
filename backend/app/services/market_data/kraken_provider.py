"""Proveedor de precios de mercado en vivo vía Kraken (ccxt)."""

from __future__ import annotations

import logging

import ccxt

from app.services.market_data.base import MarketDataProvider, PriceQuote

logger = logging.getLogger(__name__)


class KrakenMarketDataProvider(MarketDataProvider):
    """Consulta el último precio (`last`) de un par en Kraken.

    El `ticker` de `asset_types` se espera en formato 'BASE-QUOTE' (p.ej. 'BTC-EUR',
    'ETH-USD') y se traduce al formato de símbolo que usa ccxt ('BTC/EUR').
    """

    def __init__(self) -> None:
        self._exchange: ccxt.kraken | None = None

    def _get_exchange(self) -> ccxt.kraken:
        # Los datos de ticker son públicos: no requieren API key/secret.
        if self._exchange is None:
            self._exchange = ccxt.kraken({"enableRateLimit": True})
        return self._exchange

    @staticmethod
    def _map_symbol(ticker: str) -> tuple[str, str]:
        cleaned = ticker.strip().upper()
        if "-" not in cleaned:
            raise ValueError(f"Ticker Kraken inválido, se espera formato 'BASE-QUOTE': '{ticker}'")
        base, quote = cleaned.split("-", 1)
        if not base or not quote:
            raise ValueError(f"Ticker Kraken inválido, se espera formato 'BASE-QUOTE': '{ticker}'")
        return f"{base}/{quote}", quote

    def get_price(self, ticker: str) -> PriceQuote:
        symbol, quote_currency = self._map_symbol(ticker)
        exchange = self._get_exchange()

        try:
            ticker_data = exchange.fetch_ticker(symbol)
        except Exception as exc:
            logger.warning("Kraken: fallo al consultar ticker '%s' (%s): %s", symbol, ticker, exc)
            raise

        last_price = ticker_data.get("last")
        if last_price is None:
            raise ValueError(f"Kraken no devolvió precio 'last' para '{symbol}'")

        display_currency = "USD" if quote_currency in {"USDT", "USDC"} else quote_currency
        return {"price": float(last_price), "currency": display_currency}
