# jriq rewards — multi-tenant campaign schema

The database layer of a live "spin & win" rewards product for jewellery stores.
One React frontend serves many stores; each store runs its own campaign, reward
ladder, and gift pool. Customers submit a purchase, the **server** assigns the
reward, and the customer collects it with a claim code.

This repo is the schema, policies, and RPCs only. The frontend, store-specific
reward ladders, environment keys, and all customer rows are intentionally
excluded.

## Why this is not a toy wheel

The tempting implementation picks the reward in the browser. That makes the
reward a client-side suggestion, not a business decision. It also means a
customer can retry a slow request and receive two prizes, or forge an award by
editing the bundle.

The design here puts every decision behind Postgres:

```
public customer page
      │  anon key (public by design)
      ▼
  submit_customer_entry(slug, phone, amount, request_id)
      │
      ├─ resolve the store by slug; confirm the campaign is active
      ├─ validate amount and phone
      ├─ select one eligible reward inside the transaction
      ├─ snapshot the award (name, tier, claim code)
      └─ insert one submission, unique on (store_id, request_id)
```

- **Reward selection is server-side and atomic.** No read-then-write race.
- **Retries are idempotent.** A client-generated request UUID plus a unique
  constraint means a double-tap returns the original result instead of issuing a
  second code.
- **Tenant isolation is enforced by RLS**, not by `WHERE store_id = ?` in the
  application.
- **The public role cannot insert** into `submissions` directly. The only write
  path is one `SECURITY DEFINER` function that re-validates everything.
- **Phone numbers are masked** in public confirmations.
- **Collection is separate and authenticated**, and refuses duplicate claims.
- **Admin changes are audited** in `platform_audit_logs`.

## Schema map

| Area | Objects |
|---|---|
| Tenancy | `stores`, `store_admins`, `store_subscriptions`, `subscription_plans`, `store_owner_invitations` |
| Campaign | `rewards`, `reward_tiers`, `tier_gift_options`, `gift_catalog` |
| Customer flow | `submissions`, `submit_customer_entry`, `mark_submission_collected` |
| Platform | `platform_admins`, `platform_audit_logs`, `is_platform_admin`, `is_store_admin` |
| Store admin | `create_shop`, `save_store_tiers`, `save_store_gift_options`, `get_store_gift_pool`, `rename_store_slug` |
| Guardrails | `public_submission_rate_limits`, reserved-slug guard, campaign-active check |

## The migrations

21 migrations, applied in filename order. They show the product evolving from a
single-store schema to managed multi-tenancy, a multi-pool reward engine, gift
pricing and stock, invoice details, and admin login resolution.

```sh
# with the Supabase CLI
supabase db push
```

Or paste them into the Supabase SQL editor in filename order.

> One store-specific migration (a ten-tier ladder built for a named client) is
> excluded. The generic engine that supports it is included.

## Idempotency race test

`tests/idempotency_race.py` fires N simultaneous identical
`submit_customer_entry` calls (same request UUID, same payload, as the public
`anon` role) and checks the database and the responses:

- exactly one `submissions` row exists for the request UUID, with one claim code;
- every successful RPC response carries that same submission id and claim code;
- `tier_gift_options.quantity_claimed` increased exactly once;
- a follow-up sequential retry returns the same claim;
- `duplicate_claims` is 0.

To run it locally against a scratch database (never production):

```sh
docker run --name jriq-race-db -e POSTGRES_PASSWORD=eval -e POSTGRES_USER=eval \
  -e POSTGRES_DB=jriq_eval -p 127.0.0.1:55432:5432 -d postgres:17-alpine
for f in tests/supabase_shim.sql supabase/migrations/*.sql; do
  psql "postgresql://eval:eval@127.0.0.1:55432/jriq_eval" -v ON_ERROR_STOP=1 -q -f "$f"
done
pip install "psycopg[binary]"
python tests/idempotency_race.py \
  --dsn postgresql://eval:eval@127.0.0.1:55432/jriq_eval --concurrency 20
```

`tests/supabase_shim.sql` supplies the minimal Supabase roles/schemas
(`anon`, `auth.users`/`auth.uid()`, `storage.*`, `supabase_migrations`) that the
migrations reference.

Measured on Postgres 17 (2026-12-18): **0 duplicate claims across 20 concurrent
retries**, in six runs. Each run created exactly 1 submission row
with 1 claim code, consumed 1 unit of stock, and returned that same claim on the
sequential retry. Two notes on the burst: thread timing decides how many
retries return the claim before the first commit (5–10 of 20 in those runs);
the rest are rejected by the existing per-phone 5/hour rate limiter with
`Too many entries. Please try again later` and create nothing. Those rejections
are reported separately by the script and are not duplicate claims.

## What I would change

Move the public rate limit from the edge into Postgres (or a queue) so it is
enforced even if the function is called directly. Add a per-store reward budget
with a hard daily cap, and a reconciliation job that compares issued codes
against collected codes.

## Live product

[jriq.in/gift](https://jriq.in/gift) — the customer flow.
[Case study](https://github.com/shauryaojaswa/case-studies) — the architecture and the
hard decisions, in prose.

---

Built by [Ojaswa Mohan Srivastava](https://github.com/shauryaojaswa).
