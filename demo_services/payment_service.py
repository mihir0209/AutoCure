"""
Payment Service - Demo Microservice (EQUIPPED with AutoCure)
Port: 9002  |  User ID: payment-svc

Set AUTOCURE_INJECT_ERRORS=1 to simulate failures in background checks.

Errors injected:
  - ValueError     when card number validation fails
  - KeyError       when currency code is missing
  - TypeError      when amount is wrong type
  - RuntimeError   when payment gateway "times out"
"""

from decimal import Decimal, ROUND_HALF_UP
import random
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query
import uvicorn

if __package__:
    from .autocure_client import demo_lifespan, service_health, service_logger
else:
    from autocure_client import demo_lifespan, service_health, service_logger

logger = service_logger('payment')

# ─── In-memory data ───────────────────────────────────────────────

exchange_rates = {
    "USD": 1.0,
    "EUR": 0.92,
    "GBP": 0.79,
    "JPY": 149.50,
    "INR": 83.12,
    # "CAD" deliberately missing to trigger KeyError
}

transactions: list[dict] = []
tx_counter = 0


# ─── Error-injection helpers ──────────────────────────────────────

def _maybe_value_error():
    """ValueError from card validation."""
    card = random.choice(["4111111111111111", "bad-card-number", "5500000000000004"])
    if not card.isdigit():
        raise ValueError(f"Invalid card number: '{card}' contains non-digit characters")
    return card


def _maybe_key_error():
    """KeyError for unsupported currency."""
    currency = random.choice(["USD", "EUR", "CAD", "GBP"])
    rate = exchange_rates[currency]  # KeyError on CAD
    return rate


def _maybe_type_error():
    """TypeError when amount is a string."""
    amount = random.choice([49.99, 125.0, "ninety-nine", 10.0])
    tax = amount * 0.08  # TypeError on string
    return tax


def _maybe_runtime_error():
    """RuntimeError simulating gateway timeout."""
    if random.random() < 0.6:
        raise RuntimeError("Payment gateway timeout after 30000ms - connection refused")
    return True


ERROR_FUNCS = [_maybe_value_error, _maybe_key_error, _maybe_type_error, _maybe_runtime_error]


app = FastAPI(title='Payment Service', version='1.0.0',
              lifespan=demo_lifespan(logger, ERROR_FUNCS, (40, 80), equipped=True))


@app.get("/health")
async def health():
    return service_health(app, 'payment')


@app.post("/api/payments")
async def create_payment(body: dict):
    global tx_counter
    card = body.get("card_number", "")
    amount = body.get("amount", 0)
    currency = body.get("currency", "USD")

    logger.info(f"Payment request: amount={amount} {currency}")

    # Validate card
    if not str(card).isascii() or not str(card).isdigit() or not 13 <= len(str(card)) <= 19:
        raise HTTPException(status_code=400, detail="Invalid card number")

    if type(amount) not in (int, float) or not 0 < amount <= 1_000_000_000:
        raise HTTPException(status_code=400, detail='Expected a positive amount up to 1,000,000,000')
    if not isinstance(currency, str) or currency.upper() not in exchange_rates:
        raise HTTPException(status_code=400, detail=f"Unsupported currency: {currency}")

    currency = currency.upper()
    usd_amount = (Decimal(str(amount)) / Decimal(str(exchange_rates[currency]))).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP)
    if not usd_amount:
        raise HTTPException(status_code=400, detail='Payment rounds to zero USD')
    tx_counter += 1
    tx = {
        "tx_id": tx_counter,
        "amount": amount,
        "currency": currency,
        "usd_equivalent": float(usd_amount),
        "status": "completed",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    transactions.append(tx)
    logger.info(f"Payment #{tx_counter} completed: ${usd_amount:.2f} USD")
    return tx


@app.get("/api/payments")
async def list_payments(limit: int = Query(20, ge=1)):
    logger.info("Listing recent payments")
    return {"transactions": transactions[-limit:]}


@app.post("/api/refund/{tx_id}")
async def refund_payment(tx_id: int):
    logger.info(f"Processing refund for tx#{tx_id}")
    for tx in transactions:
        if tx["tx_id"] == tx_id:
            if tx["status"] == "refunded":
                logger.warning(f"Transaction #{tx_id} already refunded")
                raise HTTPException(status_code=400, detail="Already refunded")
            tx["status"] = "refunded"
            logger.info(f"Refund completed for tx#{tx_id}")
            return tx
    logger.warning(
        f"Transaction #{tx_id} not found for refund",
        extra={"api_endpoint": f"/api/refund/{tx_id}", "http_method": "POST"},
    )
    raise HTTPException(status_code=404, detail="Transaction not found")


@app.get("/api/exchange/{currency}")
async def get_exchange_rate(currency: str):
    logger.info(f"Exchange rate lookup: {currency}")
    currency = currency.upper()
    if currency not in exchange_rates:
        logger.warning(
            f"Exchange rate for '{currency}' not found in rates table",
            extra={"api_endpoint": f"/api/exchange/{currency}", "http_method": "GET"},
        )
        raise HTTPException(status_code=404, detail=f"No rate for {currency}")
    return {"currency": currency, "rate": exchange_rates[currency]}


@app.get("/api/revenue")
async def revenue_summary():
    logger.info("Computing revenue summary")
    completed = [tx for tx in transactions if tx['status'] == 'completed']
    total = sum(Decimal(str(tx['usd_equivalent'])) for tx in completed)
    return {'total_usd': float(total), 'transaction_count': len(completed),
            'refunded_count': len(transactions) - len(completed)}


# ─── Entry point ──────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9002)
