# Gift cards and store credit

The November 17, 2026 client decisions and the agreed implementation choices below govern the rollout.

## Purchase and ownership

Launch NGN first. Enable USD sales once payment and settlement are ready. Match USD liabilities with USD liquidity where feasible. Use a separate digital purchase with one stable reference per card. A verified payment issues each card once. Discounts, promo codes and stored value are ineligible for card purchases.

| Currency | Presets | Custom per card |
| --- | --- | --- |
| NGN | ₦25k, ₦50k, ₦100k, ₦150k, ₦250k | ₦10k–₦500k |
| USD | $25, $50, $100, $150, $250 | $10–$500 |

Guests can buy multiple cards with a verified buyer email. Include personal messages and an immediate or scheduled email. Default to Africa/Lagos, allow timezone selection and store UTC. Reject past schedules at checkout. Send immediately if payment clears after the scheduled time.

Require sign-in and verification of the recipient email for claim and redemption. Before claim, a verified buyer can correct the email and revoke the old link. After claim, bind the card to the recipient. Use high-entropy claim secrets with hashed storage, rate limits and masked display. Keep secrets out of logs and ledger references.

“My Gift Cards & Store Credit” shows balances and history. Purchased cards and refund credit have no expiry. Promotional grants default to 90 days with an admin-selected expiry at issue. Exclude self-top-ups, cash-out, transfers and interest. Audit freezes and reversals. Require a second admin for manual increases.

## Checkout and refunds

Apply eligible merchandise discounts first. Offer opt-outs for each credit source. Apply earliest-expiring promotional credit, refund credit, up to five selected gift cards in customer order, then the external payment. Extend existing timed sales and promo codes with targeted campaigns in a follow-up.

Keep the original balance currency. Enable conversion separately using a treasury-approved settlement partner rate with zero added spread. Disclose both amounts and the rate before confirmation. Use a 15-minute quote, round half-up to minor units and cap debits at available value. Reject missing or stale quotes. Record the original rate and amounts for reversal.

Allocate each source proportionally over remaining discounted merchandise, item tax, delivery and delivery tax. Break rounding ties by stable component order. Restore only affected allocations. Refund eligible external funds to the original method or non-expiring credit at the customer's choice. Start with verified Stripe and Paystack card payments. Track provider confirmation and route Paystack bank-detail requests to support. Preserve each designer's agreed commission on eligible discounted merchandise with 12.5% as the default. Record delivery separately and card sales as liabilities.

## PR 1 service contract

Use one PostgreSQL READ COMMITTED transaction, rolling back on errors. Callers supply trusted ownership, purchase or grant references, approved FX quotes and final order components. Paid unclaimed gifts count toward liabilities. Bind ownership once after verifying the recipient and claim proof.

Amounts are integer minor units. Use stable keys for retries and lock instruments in ID order when operating on multiple balances. Holds reduce availability. A declined order can still take holds and settle on retry. A hold placed before a promotional grant expires can still be captured, so checkout must release abandoned holds. A released hold key cannot be reused. Release unused holds before expiry processing. Settlement requires a completed external payment for any remainder. Capture and allocations belong in the same transaction as order finalization. Restore each affected stored-value allocation once, including its tax where applicable. A restored expired promotional grant expires immediately.

Report issued less captured plus restored less expired by currency. Held value remains outstanding. The service covers whole component shares. Quantity-level returns, provider refunds, claim links, delivery, checkout integration, admin controls and customer screens require subsequent integrations.

## Verification

From shopsoma-backend in a disposable PostgreSQL environment, run `alembic upgrade head` and `python -m pytest tests/test_stored_value.py tests/test_orders.py tests/test_phase_2a_migration_graph.py`. Confirm the two-card return restores only merchandise and that competing holds leave one successful reservation. On staging verify the new revision and empty ledger tables, then run a normal purchase and check payment, delivery and designer commission. Downgrade is guarded once stored value exists.
