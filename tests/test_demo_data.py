"""The evaluation is only meaningful while these facts about the demo data hold."""

import pytest

SALES = """
    FROM order_items i
    JOIN orders o USING (order_id)
    JOIN products p USING (product_id)
    JOIN categories c USING (category_id)
    JOIN customers cu USING (customer_id)
    WHERE o.status = 'completed'
"""
REVENUE = "SUM(i.quantity * i.unit_price * (1 - i.discount))"
MEASURES = {
    "units": "SUM(i.quantity)",
    "revenue": REVENUE,
    "profit": f"{REVENUE} - SUM(i.quantity * p.unit_cost)",
    "orders": "COUNT(DISTINCT o.order_id)",
}


def ranking(connection, name: str, measure: str) -> list[tuple]:
    return connection.execute(
        f"SELECT {name}, {MEASURES[measure]} {SALES} GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()


def test_row_counts(raw_connection):
    counts = {
        table: raw_connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("categories", "products", "customers", "orders")
    }
    assert counts == {"categories": 4, "products": 8, "customers": 40, "orders": 600}


def test_top_product_differs_by_measure(raw_connection):
    top = {m: ranking(raw_connection, "p.name", m)[0][0] for m in ("units", "revenue", "profit")}
    assert top == {
        "units": "USB-C Cable",
        "revenue": "Laptop Pro 14",
        "profit": "Noise-Cancelling Headphones",
    }


def test_worst_product_differs_by_measure(raw_connection):
    worst = {m: ranking(raw_connection, "p.name", m)[-1][0] for m in ("units", "revenue", "profit")}
    assert worst == {
        "units": "Smart Projector",
        "revenue": "Phone Stand",
        "profit": "Coffee Maker",
    }


def test_top_category_and_top_customer_differ_by_measure(raw_connection):
    category = {ranking(raw_connection, "c.name", m)[0][0] for m in ("units", "revenue", "profit")}
    customer = {
        ranking(raw_connection, "cu.full_name", m)[0][0] for m in ("units", "revenue", "orders")
    }
    assert len(category) == 3
    assert len(customer) == 3


@pytest.mark.parametrize("name", ["p.name", "c.name", "cu.full_name", "cu.country"])
@pytest.mark.parametrize("measure", MEASURES)
def test_no_ties_at_the_top_or_bottom(raw_connection, name, measure):
    if name == "cu.full_name" and measure != "revenue":
        # Small whole numbers do tie between customers low down; only the top is ever used.
        values = [value for _, value in ranking(raw_connection, name, measure)]
        assert values[0] != values[1]
        return
    values = [value for _, value in ranking(raw_connection, name, measure)]
    assert values[0] != values[1]
    assert values[-1] != values[-2]
