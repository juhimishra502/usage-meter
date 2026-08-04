"""
Meter — a small usage-based billing tool: define metered products
(priced per unit, e.g. "$0.002 per 1,000 tokens"), attach customers,
ingest usage events as an AI app would report them, watch a running
total accumulate for the current billing period, then generate an
invoice — a real Stripe invoice if STRIPE_SECRET_KEY is set, a
simulated one with the same shape otherwise.

This is the third of three small portfolio pieces exploring different,
genuinely distinct parts of Stripe's product space:
  - commerce-bridge: agentic checkout (ACP vs UCP)
  - spend-guardrail: bounded spending authorization (a cap that depletes)
  - meter (this one): usage-based billing (a total that accumulates,
    then gets invoiced) — the AI-native billing pattern behind
    companies like OpenAI/Anthropic being Stripe Billing customers.
"""

import os
import sqlite3
from datetime import datetime, timezone

import stripe
from flask import Flask, g, jsonify, render_template, request

app = Flask(__name__)
stripe.api_key = os.environ.get("STRIPE_SECRET_KEY")

DB_PATH = os.path.join(os.path.dirname(__file__), "meter.db")


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            unit_label TEXT NOT NULL,
            unit_size INTEGER NOT NULL DEFAULT 1,
            price_per_unit_millicents INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT,
            stripe_customer_id TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            product_id INTEGER NOT NULL REFERENCES products(id),
            quantity INTEGER NOT NULL,
            description TEXT,
            billing_period TEXT NOT NULL,
            invoiced INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            billing_period TEXT NOT NULL,
            total_cents INTEGER NOT NULL,
            line_items_json TEXT NOT NULL,
            payment_mode TEXT NOT NULL,
            stripe_invoice_id TEXT,
            hosted_invoice_url TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()


init_db()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def current_period():
    return datetime.now(timezone.utc).strftime("%Y-%m")


# price_per_unit_millicents is the price (in 1/1000-of-a-cent, so sub-cent
# unit prices like "$0.002 per 1,000 tokens" don't get rounded away) for one
# *billing unit* of `unit_size` raw quantity — e.g. unit_size=1000 for
# "$0.002 per 1,000 tokens" priced against a raw token count logged as
# `quantity`. Without dividing by unit_size, a raw quantity of 50,000 would
# be billed as 50,000 billing units instead of 50.
def cost_for(quantity, price_per_unit_millicents, unit_size):
    return round(quantity * price_per_unit_millicents / unit_size / 1000)


def _product_or_404(product_id):
    return get_db().execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()


def _customer_or_404(customer_id):
    return get_db().execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()


def _product_json(p):
    return {
        "id": p["id"],
        "name": p["name"],
        "unit_label": p["unit_label"],
        "unit_size": p["unit_size"],
        "price_per_unit_millicents": p["price_per_unit_millicents"],
    }


def _current_period_usage(db, customer_id, period):
    """Group this customer's un-invoiced usage in `period` by product,
    returning line items + a running total, for both the live dashboard
    and invoice generation to share."""
    rows = db.execute(
        "SELECT product_id, SUM(quantity) as qty FROM usage_events "
        "WHERE customer_id = ? AND billing_period = ? AND invoiced = 0 "
        "GROUP BY product_id",
        (customer_id, period),
    ).fetchall()

    line_items = []
    total_cents = 0
    for row in rows:
        product = _product_or_404(row["product_id"])
        amount = cost_for(row["qty"], product["price_per_unit_millicents"], product["unit_size"])
        total_cents += amount
        line_items.append(
            {
                "product_id": product["id"],
                "product_name": product["name"],
                "unit_label": product["unit_label"],
                "quantity": row["qty"],
                "amount_cents": amount,
            }
        )
    return line_items, total_cents


def _get_or_create_stripe_customer(db, customer):
    if customer["stripe_customer_id"]:
        return customer["stripe_customer_id"]
    stripe_customer = stripe.Customer.create(name=customer["name"], email=customer["email"] or None)
    db.execute(
        "UPDATE customers SET stripe_customer_id = ? WHERE id = ?",
        (stripe_customer.id, customer["id"]),
    )
    db.commit()
    return stripe_customer.id


class _SimulatedInvoice:
    def __init__(self, invoice_id):
        self.id = invoice_id
        self.hosted_invoice_url = None


def _issue_invoice(db, customer, line_items, total_cents):
    """Real Stripe invoice if a test key is configured, simulated otherwise
    — same pattern used across all three portfolio projects."""
    if not stripe.api_key:
        import uuid

        return "simulated", _SimulatedInvoice(f"in_simulated_{uuid.uuid4().hex[:16]}")

    stripe_customer_id = _get_or_create_stripe_customer(db, customer)
    for item in line_items:
        stripe.InvoiceItem.create(
            customer=stripe_customer_id,
            amount=item["amount_cents"],
            currency="usd",
            description=f"{item['product_name']} — {item['quantity']} {item['unit_label']}",
        )
    invoice = stripe.Invoice.create(customer=stripe_customer_id, auto_advance=False)
    invoice = stripe.Invoice.finalize_invoice(invoice.id)
    return "real_stripe_test", invoice


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    db = get_db()
    products = db.execute("SELECT * FROM products ORDER BY id").fetchall()
    customers = db.execute("SELECT * FROM customers ORDER BY id").fetchall()
    return render_template("index.html", products=products, customers=customers)


@app.route("/customers/<int:customer_id>")
def customer_detail(customer_id):
    db = get_db()
    customer = _customer_or_404(customer_id)
    products = db.execute("SELECT * FROM products ORDER BY id").fetchall()
    period = current_period()
    line_items, total_cents = _current_period_usage(db, customer_id, period)
    events = db.execute(
        "SELECT usage_events.*, products.name as product_name, products.unit_label FROM usage_events "
        "JOIN products ON products.id = usage_events.product_id "
        "WHERE usage_events.customer_id = ? AND usage_events.billing_period = ? "
        "ORDER BY usage_events.id DESC",
        (customer_id, period),
    ).fetchall()
    invoices = db.execute(
        "SELECT * FROM invoices WHERE customer_id = ? ORDER BY id DESC", (customer_id,)
    ).fetchall()
    return render_template(
        "customer_detail.html",
        customer=customer,
        products=products,
        period=period,
        line_items=line_items,
        total_cents=total_cents,
        events=events,
        invoices=invoices,
    )


@app.route("/invoices/<int:invoice_id>")
def invoice_detail(invoice_id):
    import json

    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    customer = _customer_or_404(invoice["customer_id"])
    line_items = json.loads(invoice["line_items_json"])
    return render_template("invoice_detail.html", invoice=invoice, customer=customer, line_items=line_items)


# ---------------------------------------------------------------------------
# JSON API — the interactive frontend runs on these
# ---------------------------------------------------------------------------

@app.route("/api/products", methods=["POST"])
def api_create_product():
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    unit_label = (body.get("unit_label") or "").strip()
    try:
        unit_size = int(body.get("unit_size") or 1)
    except (TypeError, ValueError):
        unit_size = 1
    try:
        # 1 dollar = 100 cents = 100,000 millicents (1 cent = 1000 millicents)
        price_per_unit_millicents = int(round(float(body.get("price_per_unit") or 0) * 100000))
    except (TypeError, ValueError):
        price_per_unit_millicents = 0

    if not name or not unit_label or price_per_unit_millicents <= 0 or unit_size <= 0:
        return jsonify({"error": "name, unit label, a positive billing group size, and a positive price are required"}), 400

    db = get_db()
    cur = db.execute(
        "INSERT INTO products (name, unit_label, unit_size, price_per_unit_millicents, created_at) VALUES (?, ?, ?, ?, ?)",
        (name, unit_label, unit_size, price_per_unit_millicents, now_iso()),
    )
    db.commit()
    return jsonify(_product_json(_product_or_404(cur.lastrowid))), 201


@app.route("/api/customers", methods=["POST"])
def api_create_customer():
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400

    db = get_db()
    cur = db.execute(
        "INSERT INTO customers (name, email, created_at) VALUES (?, ?, ?)",
        (name, email, now_iso()),
    )
    db.commit()
    return jsonify({"id": cur.lastrowid, "name": name, "email": email}), 201


@app.route("/api/customers/<int:customer_id>/usage", methods=["POST"])
def api_ingest_usage(customer_id):
    body = request.get_json(force=True, silent=True) or {}
    db = get_db()
    customer = _customer_or_404(customer_id)
    if customer is None:
        return jsonify({"error": "customer not found"}), 404

    product_id = body.get("product_id")
    product = _product_or_404(product_id)
    if product is None:
        return jsonify({"error": "unknown product"}), 400

    try:
        quantity = int(body.get("quantity") or 0)
    except (TypeError, ValueError):
        quantity = 0
    if quantity <= 0:
        return jsonify({"error": "quantity must be positive"}), 400

    description = (body.get("description") or "").strip()
    period = current_period()

    db.execute(
        "INSERT INTO usage_events (customer_id, product_id, quantity, description, billing_period, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (customer_id, product_id, quantity, description, period, now_iso()),
    )
    db.commit()

    line_items, total_cents = _current_period_usage(db, customer_id, period)
    amount_cents = cost_for(quantity, product["price_per_unit_millicents"], product["unit_size"])
    return jsonify(
        {
            "event": {
                "product_name": product["name"],
                "unit_label": product["unit_label"],
                "quantity": quantity,
                "description": description,
                "amount_cents": amount_cents,
                "created_at": now_iso(),
            },
            "line_items": line_items,
            "total_cents": total_cents,
        }
    ), 201


@app.route("/api/customers/<int:customer_id>/generate-invoice", methods=["POST"])
def api_generate_invoice(customer_id):
    import json

    db = get_db()
    customer = _customer_or_404(customer_id)
    if customer is None:
        return jsonify({"error": "customer not found"}), 404

    period = current_period()
    line_items, total_cents = _current_period_usage(db, customer_id, period)
    if not line_items:
        return jsonify({"error": "no unbilled usage for this period"}), 400

    payment_mode, stripe_invoice = _issue_invoice(db, customer, line_items, total_cents)

    cur = db.execute(
        "INSERT INTO invoices (customer_id, billing_period, total_cents, line_items_json, payment_mode, "
        "stripe_invoice_id, hosted_invoice_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            customer_id,
            period,
            total_cents,
            json.dumps(line_items),
            payment_mode,
            stripe_invoice.id,
            getattr(stripe_invoice, "hosted_invoice_url", None),
            now_iso(),
        ),
    )
    db.execute(
        "UPDATE usage_events SET invoiced = 1 WHERE customer_id = ? AND billing_period = ? AND invoiced = 0",
        (customer_id, period),
    )
    db.commit()

    return jsonify(
        {
            "invoice_id": cur.lastrowid,
            "total_cents": total_cents,
            "payment_mode": payment_mode,
            "stripe_invoice_id": stripe_invoice.id,
        }
    ), 201


if __name__ == "__main__":
    if stripe.api_key:
        print("Payment mode: REAL Stripe test-mode invoices (STRIPE_SECRET_KEY set)")
    else:
        print("Payment mode: SIMULATED (no STRIPE_SECRET_KEY set)")
    app.run(debug=True, port=4244)
