# Meter

A small usage-based billing tool: define a metered product (priced per group of raw units — e.g. **$0.002 per 1,000 tokens**), attach customers, and let usage accumulate through a billing period. Generate an invoice whenever — line items computed automatically, issued through **Stripe's real Invoicing API** (or simulated if no test key is configured, same pattern as the other two projects below).

## Why this exists

The third of three small portfolio pieces, each exploring a genuinely different part of Stripe's product space (not re-demonstrating the others):

- [commerce-bridge](../commerce-bridge) — agentic checkout (ACP vs UCP, two competing standards)
- [spend-guardrail](../spend-guardrail) — bounded spending authorization (a cap that **depletes**, enforced per-transaction)
- **meter** (this one) — usage-based billing (a total that **accumulates** through a period, then gets invoiced) — the pattern behind AI-native Stripe Billing customers like OpenAI, Anthropic, and Cursor, who bill by consumption rather than a flat subscription.

## What it does

- **Metered products**: name, a raw unit name (e.g. "tokens"), how many raw units make up one billing group (e.g. 1,000), and a price per billing group.
- **Customers**: whoever's usage is being metered.
- **Usage ingestion**: simulates an AI app reporting consumption (`POST /api/customers/<id>/usage`) — quantity is always the *raw* unit count (e.g. 50,000 tokens), and the cost is computed correctly against the product's billing-group size, not the raw count directly.
- **Live running total** for the current period, broken down by product, updating without a page reload as usage is logged.
- **Generate invoice**: closes out all unbilled usage for the period into one invoice. With `STRIPE_SECRET_KEY` set, this creates a real Stripe Customer + InvoiceItems + a finalized Invoice (Stripe's actual Invoicing API — `stripe.Customer`, `stripe.InvoiceItem`, `stripe.Invoice.finalize_invoice`). Without a key, it's simulated with the identical response shape.

## A bug worth mentioning honestly

While building this, the first version priced usage directly against the raw quantity reported (e.g. treating "$0.002 per 1,000 tokens" as "$0.002 per token" once a customer logged 50,000 raw tokens) — a 1000x overcharge. Caught it during testing by checking the actual dollar math rather than trusting that the code "looked right." Fixed by adding an explicit `unit_size` (raw units per billing group) so the price entered and the quantity logged are unambiguous about what they're each measuring. Mentioned here deliberately — this is exactly the kind of unit-of-measure bug that's easy to miss and expensive to ship in a real billing system, and the fix (and how it was caught) is part of the story.

## Running it

```bash
cd usage-meter
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open **http://localhost:4244**, add a metered product and a customer, log a few usage events against them, watch the running total update live, then generate an invoice.

**To issue real Stripe test-mode invoices instead of simulated ones:**
```bash
export STRIPE_SECRET_KEY=sk_test_your_key_here
python app.py
```

## Key routes

| Route | Purpose |
|---|---|
| `/` | Product + customer directory |
| `/customers/<id>` | Live usage dashboard for one customer |
| `/invoices/<id>` | Itemized invoice view |
| `POST /api/products` | Define a metered product |
| `POST /api/customers` | Add a customer |
| `POST /api/customers/<id>/usage` | Ingest a usage event |
| `POST /api/customers/<id>/generate-invoice` | Close out the period into an invoice |
