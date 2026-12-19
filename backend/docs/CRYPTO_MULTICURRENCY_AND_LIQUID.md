# Cripto multi-exchange (KuCoin y Kraken), divisas EUR/USD y líquido híbrido

Este documento resume las decisiones de diseño adoptadas para operar con criptomonedas en varios exchanges (`kucoin` y `kraken`) manteniendo la contabilidad en `EUR`, una referencia fiel para la renta y un líquido sin descuadres por tipo de cambio.

---

## 1. Entidades y `AssetType` separados por exchange

Cada exchange se modela como una entidad `HYBRID` independiente (`kucoin`, `kraken`) con sus propios `asset_types` (`price_source='kucoin'` / `price_source='kraken'`, `currency='EUR'`):

- Cada entidad gestiona su propio **líquido mensual** (`monthly_entity_positions`), sus propios **flujos fiat SEPA** (`entity_cash_flows`) y su propia **fecha incremental de sincronización** (`MAX(transaction_date)` por `entity_id`).
- Aunque en Kraken y KuCoin exista el mismo activo (p. ej. `BTC`), cada fila de `asset_types` tiene un `entity_id` único para que las compras/ventas en Kraken descuenten/sumen exclusivamente al líquido de Kraken.

---

## 2. Compras y ventas en EUR, USD, USDT y USDC (**Enfoque A**)

Aunque en los exchanges se opere indistintamente en pares `EUR`, `USD`, `USDT` o `USDC`, la contabilidad interna del activo se guarda siempre en **`EUR`**:

1. **Par directo `EUR` (`BTC-EUR`):** se registra el importe exacto en euros.
2. **Par en `USD` / `USDT` / `USDC` (`BTC-USD`, `BTC-USDT`, `BTC-USDC`):**
   - Si existe una orden puente previa en el batch (`BUY USDT-EUR`, `BUY USDC-EUR`, `BUY USD-EUR` o `SELL EUR-USD`), se usa esa tasa real de conversión y se enlaza en `asset_transaction_conversions.bridge_exchange_trade_id`.
   - Si no hay orden puente (por ejemplo, al recomprar con dólares procedentes de una venta anterior), se aplica el **tipo de cambio USD→EUR del BCE (Frankfurter)** correspondiente a la fecha de la operación (`fx_converter.py`).
   - El importe original en divisa de cotización y el tipo de cambio aplicado quedan conservados en `asset_transaction_conversions`.

> **Por qué este enfoque:** fija cada compra y cada venta al valor real en euros de su fecha. Además, si quieres visualizar tu precio medio (PMP) en dólares como referencia de trading, basta con convertir el PMP en `EUR` al tipo `EUR/USD` actual (el punto de *break-even* y el porcentaje de PnL son matemáticamente idénticos en ambas monedas).

### Nota sobre PMP (cartera) vs FIFO (Declaración de la Renta en España)

- En la aplicación, las ventas (`asset_sales` y `asset_transactions.invested_amount < 0`) se calculan mediante **Precio Medio Ponderado (PMP)** (`transaction_pmp.py`).
- Para el IRPF en España es obligatorio el criterio **FIFO** global por contribuyente (juntando todos los exchanges) y valorar en euros cada permuta `crypto ↔ stablecoin` a fecha de operación. Gracias al Enfoque A y a que `asset_transactions` + `asset_transaction_conversions` guardan todas las operaciones con fecha, unidades, comisiones y divisas originales, la base de datos conserva los datos brutos fidedignos para exportar un cálculo FIFO cuando sea necesario.

---

## 3. Líquido híbrido sin excedentes `+ / -` por fluctuación EUR/USD

Cuando se vende `BTC` por `USD`/`USDT`/`USDC` y semanas o meses después se recompra `BTC` con esos mismos dólares sin haber pasado por `EUR`:

- **Problema que ocurría si el líquido usaba la tasa del día de recompra:**
  - Venta el 15 oct por `1.400 $` (ese día `= 1.200 €`) → entran `+1.200 €` al líquido.
  - Recompra el 21 dic por `1.400 $`:
    - Si el dólar subió (`= 1.250 €`): el líquido quedaba en `1.200 - 1.250 = -50 €`.
    - Si el dólar bajó (`= 1.150 €`): el líquido quedaba en `1.200 - 1.150 = +50 €`.
- **Solución implementada (`_UsdSalePool` en `hybrid_entity_auto_adjust.py`):**
  - El **activo** (`asset_transactions`) sigue guardando el valor real del día de la compra (`1.250 €` o `1.150 €`, **Enfoque A**).
  - El **líquido de la entidad** (`monthly_entity_positions`) mantiene una cola FIFO en memoria reconstruida desde `asset_transaction_conversions` con los `USD`/`USDT`/`USDC` procedentes de ventas previas y el valor en `EUR` que tenían cuando entraron (`1.200 €`).
  - Al recomprar con esos dólares (sin puente `EUR → USD`), el líquido descuenta los `1.200 €` de entrada de esa bolsa FIFO.
  - **Resultado:** el líquido cuadra a **`0,00 €` exactos** tanto si el dólar subió como si bajó, sin alterar el coste real en euros registrado en el activo.
