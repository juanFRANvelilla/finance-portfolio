import sys
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import unittest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import Base
from app.models.asset_transaction import AssetTransaction
from app.models.asset_transaction_conversion import AssetTransactionConversion
from app.models.asset_type import AssetType
from app.models.entity import Entity, EntityType
from app.models.investment_category import InvestmentCategory
from app.models.monthly_asset_investment import MonthlyAssetInvestment
from app.models.monthly_entity_position import MonthlyEntityPosition
from app.services.crypto_exchange_sync import transform_crypto_fills
from app.services.hybrid_entity_auto_adjust import apply_auto_trades_to_hybrid_entities
from app.services.kraken_sync_service import _normalize_kraken_symbol, _normalize_kraken_trade
from app.services.market_data.kraken_provider import KrakenMarketDataProvider


class TestKrakenAndFxLiquid(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        asset_uuid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        with self.Session() as db:
            db.add(InvestmentCategory(id="crypto", name="Crypto", display_order=1))
            db.add(Entity(id="kraken", name="Kraken", entity_type=EntityType.HYBRID, is_active=True))
            db.add(
                AssetType(
                    id=asset_uuid,
                    category_id="crypto",
                    name="BTC",
                    ticker="BTC-EUR",
                    currency="EUR",
                    entity_id="kraken",
                    price_source="kraken",
                )
            )
            db.add(
                MonthlyEntityPosition(
                    entity_id="kraken",
                    year=2026,
                    month=10,
                    liquid_amount=0.0,
                    invested_amount=0.0,
                )
            )
            db.add(
                MonthlyEntityPosition(
                    entity_id="kraken",
                    year=2026,
                    month=12,
                    liquid_amount=1200.0,
                    invested_amount=0.0,
                )
            )
            db.add(
                MonthlyAssetInvestment(
                    asset_type_id=asset_uuid,
                    year=2026,
                    month=10,
                    amount=10000.0,
                    units=0.2,
                )
            )
            db.add(
                MonthlyAssetInvestment(
                    asset_type_id=asset_uuid,
                    year=2026,
                    month=12,
                    amount=8900.0,
                    units=0.18,
                )
            )
            db.commit()

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_normalize_kraken_symbol_and_trade(self) -> None:
        self.assertEqual(_normalize_kraken_symbol("XBT/EUR"), "BTC-EUR")
        self.assertEqual(_normalize_kraken_symbol("ETH/USD"), "ETH-USD")

        normalized = _normalize_kraken_trade(
            {
                "id": "T-123",
                "symbol": "XBT/USD",
                "side": "buy",
                "timestamp": 1760520000000,
                "cost": 1400.0,
                "amount": 0.02,
                "price": 70000.0,
                "fee": {"cost": 3.5, "currency": "USD"},
            }
        )
        self.assertEqual(normalized["tradeId"], "kraken:T-123")
        self.assertEqual(normalized["symbol"], "BTC-USD")
        self.assertEqual(normalized["side"], "BUY")
        self.assertEqual(normalized["funds"], 1400.0)
        self.assertEqual(normalized["feeCurrency"], "USD")

    def test_kraken_market_provider_map_symbol(self) -> None:
        symbol, quote = KrakenMarketDataProvider._map_symbol("BTC-EUR")
        self.assertEqual(symbol, "BTC/EUR")
        self.assertEqual(quote, "EUR")

    def test_transform_kraken_fills_usd_and_eur(self) -> None:
        asset_map = {"BTC": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}
        raw_fills = [
            {
                "tradeId": "kraken:bridge-1",
                "symbol": "USDT-EUR",
                "side": "BUY",
                "createdAt": 1760500000000,
                "funds": 850.0,
                "size": 1000.0,
                "price": 0.85,
                "fee": 0.0,
                "feeCurrency": "EUR",
            },
            {
                "tradeId": "kraken:buy-1",
                "symbol": "BTC-USDT",
                "side": "BUY",
                "createdAt": 1760500100000,
                "funds": 1000.0,
                "size": 0.02,
                "price": 50000.0,
                "fee": 2.0,
                "feeCurrency": "USDT",
            },
        ]
        txs, sales, stats = transform_crypto_fills(raw_fills, asset_map, usd_eur_rate=0.9)
        self.assertEqual(len(txs), 1)
        self.assertEqual(len(sales), 0)
        self.assertEqual(stats["skipped_fiat_bridge"], 1)
        self.assertAlmostEqual(float(txs[0]["invested_amount"]), 850.0)
        self.assertEqual(txs[0]["conversion"]["bridge_exchange_trade_id"], "kraken:bridge-1")

    def test_liquid_adjust_usd_sale_then_repurchase_dollar_up_or_down_keeps_zero_liquid(self) -> None:
        asset_uuid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        asset_id = str(asset_uuid)

        # 1) Venta en octubre: 1400 USD -> 1200 EUR neto (fx_rate = 1200/1400 = 0.857143)
        with self.Session() as db:
            sale_tx = AssetTransaction(
                asset_type_id=asset_uuid,
                transaction_date=date(2026, 10, 15),
                executed_at=datetime(2026, 10, 15, 12, 0, 0),
                invested_amount=-1100.0,
                asset_amount=-0.02,
                execution_price=60000.0,
                fee_amount=0.0,
                exchange_trade_id="kraken:sell-oct",
            )
            db.add(sale_tx)
            db.flush()
            db.add(
                AssetTransactionConversion(
                    transaction_id=sale_tx.id,
                    quote_currency="USD",
                    original_invested_amount=1400.0,
                    original_execution_price=70000.0,
                    fx_rate=Decimal("0.857143"),
                    bridge_exchange_trade_id=None,
                )
            )
            db.commit()

            # 2) Recompra en diciembre cuando el dólar SUBIÓ: 1400 USD = 1250 EUR (Enfoque A en activo)
            buy_fill = {
                "exchange_trade_id": "kraken:buy-dec",
                "asset_type_id": asset_uuid,
                "transaction_date": date(2026, 12, 21),
                "executed_at": datetime(2026, 12, 21, 12, 0, 0),
                "invested_amount": Decimal("1250.00"),
                "asset_amount": Decimal("0.02"),
                "execution_price": Decimal("62500.00"),
                "fee_amount": Decimal("0.00"),
                "conversion": {
                    "quote_currency": "USD",
                    "original_invested_amount": Decimal("1400.00"),
                    "original_execution_price": Decimal("70000.00"),
                    "fx_rate": Decimal("0.892857"),
                    "bridge_exchange_trade_id": None,
                },
            }

            with patch(
                "app.services.hybrid_entity_auto_adjust.sum_linked_asset_investments_eur",
                return_value={"total_eur": 10150.0},
            ):
                res = apply_auto_trades_to_hybrid_entities(db, [buy_fill], source="kraken")

            self.assertEqual(res.fills_liquid_adjusted, 1)
            pos = db.execute(
                text(
                    "SELECT liquid_amount FROM monthly_entity_positions "
                    "WHERE entity_id = 'kraken' AND year = 2026 AND month = 12"
                )
            ).scalar_one()
            # 1200 EUR que entraron en octubre - 1200 EUR consumidos de la bolsa = 0.00 EUR (no -50 EUR)
            self.assertAlmostEqual(float(pos), 0.0, places=2)


if __name__ == "__main__":
    unittest.main()
