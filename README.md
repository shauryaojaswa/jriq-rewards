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
