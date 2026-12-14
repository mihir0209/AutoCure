"""
Inventory Service - Demo Microservice (EQUIPPED with AutoCure)
Port: 9001  |  User ID: inventory-svc

Set AUTOCURE_INJECT_ERRORS=1 to simulate failures in background checks.

Errors injected:
  - ZeroDivisionError  in discount calculation
  - KeyError           when looking up a missing product
  - TypeError          when quantity is wrong type
  - IndexError         when accessing empty warehouse list
"""

import random
from decimal import Decimal, ROUND_HALF_UP

from fastapi import FastAPI, HTTPException, Query
import uvicorn

if __package__:
    from .autocure_client import demo_lifespan, service_health, service_logger
else:
    from autocure_client import demo_lifespan, service_health, service_logger

logger = service_logger('inventory')

# ─── In-memory data store ──────────────────────────────────────────

products = {
    "SKU001": {"name": "Mechanical Keyboard", "price": 89.99, "stock": 150},
    "SKU002": {"name": "USB-C Hub", "price": 34.50, "stock": 300},
    "SKU003": {"name": "Monitor Stand", "price": 45.00, "stock": 80},
    "SKU004": {"name": "Webcam 1080p", "price": 59.99, "stock": 200},
    "SKU005": {"name": "Desk Lamp LED", "price": 27.00, "stock": 0},
}

warehouses: list[dict] = []
order_counter = 0


# ─── Error-injection helpers ──────────────────────────────────────

def _maybe_div_zero():
    """ZeroDivisionError in discount calc."""
    discount_pct = random.choice([10, 20, 0])
    price = 100.0
    final = price / discount_pct  # explodes when 0
    return final


def _maybe_key_error():
    """KeyError when product missing."""
    sku = random.choice(["SKU001", "SKU002", "SKU_MISSING", "SKU003"])
    return products[sku]  # KeyError on SKU_MISSING


def _maybe_type_error():
    """TypeError when quantity is a string."""
    qty = random.choice([5, 10, "fifteen", 3])
    total = qty * 9.99  # TypeError on "fifteen"
    return total


def _maybe_index_error():
    """IndexError on empty warehouse list."""
    return warehouses[0]  # IndexError because list is empty


ERROR_FUNCS = [_maybe_div_zero, _maybe_key_error, _maybe_type_error, _maybe_index_error]


app = FastAPI(title='Inventory Service', version='1.0.0',
              lifespan=demo_lifespan(logger, ERROR_FUNCS, (10, 15), equipped=True))


@app.get("/health")
async def health():
    return service_health(app, 'inventory')


@app.get("/api/products")
async def list_products():
    logger.info("Listing all products")
    return {"products": products}


@app.get("/api/products/{sku}")
async def get_product(sku: str):
    logger.info(f"Looking up product {sku}")
    if sku not in products:
        logger.warning(f"Product not found: {sku}")
        raise HTTPException(status_code=404, detail="Product not found")
    return products[sku]


def stock_request(body, default=None):
    sku, qty = body.get('sku'), body.get('quantity', default)
    if not isinstance(sku, str) or not sku.strip() or type(qty) is not int or not 1 <= qty <= 1_000_000_000:
        raise HTTPException(status_code=400, detail='Expected a SKU and an integer quantity from 1 to 1,000,000,000')
    if sku not in products:
        raise HTTPException(status_code=404, detail="Product not found")
    return sku, qty


@app.post("/api/orders")
async def create_order(body: dict):
    global order_counter
    sku, qty = stock_request(body, default=1)

    product = products[sku]
    if product["stock"] < qty:
        logger.warning(f"Insufficient stock for {sku}: have {product['stock']}, need {qty}")
        raise HTTPException(status_code=400, detail="Insufficient stock")

    product["stock"] -= qty
    order_counter += 1
    logger.info(f"Order #{order_counter} placed: {qty}x {product['name']}")
    return {"order_id": order_counter, "total": round(product["price"] * qty, 2)}


@app.post("/api/restock")
async def restock(body: dict):
    sku, qty = stock_request(body)
    logger.info(f"Restocking {sku} with {qty} units")
    products[sku]["stock"] += qty
    return {"sku": sku, "new_stock": products[sku]["stock"]}


@app.get("/api/warehouse/primary")
async def primary_warehouse():
    if not warehouses:
        raise HTTPException(status_code=404, detail='No warehouses configured')
    return warehouses[0]


@app.get("/api/discount/{sku}")
async def calculate_discount(sku: str, pct: int = Query(10, ge=0, le=100)):
    logger.info(f"Calculating discount for {sku}: {pct}%")
    if sku not in products:
        raise HTTPException(status_code=404, detail="Product not found")
    base = products[sku]['price']
    discounted = Decimal(str(base)) * (100 - pct) / 100
    return {'sku': sku, 'original': base,
            'discounted': float(discounted.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))}


# ─── Entry point ──────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9001)
