#!/usr/bin/env python3
"""Concurrent-retry idempotency test for public.submit_customer_entry.

Fires N simultaneous calls with the same request UUID and payload at the
reward RPC (as the ``anon`` role, the way the public page calls it), then
checks the database and the responses:

* exactly one submission row exists for the request UUID;
* every successful response carries the same submission id and claim code;
* stock (tier_gift_options.quantity_claimed) was consumed exactly once;
* a follow-up sequential retry returns the same claim;
* duplicate_claims is 0.

Note on the per-phone rate limiter: retries that were already past the
existing-entry check when the first call committed can increment the
5-per-hour counter and be rejected with "Too many entries". Those rejections
create nothing; the test reports them as ``rate_limited`` and only treats
duplicates / unexpected errors as failures.

Usage:
    python tests/idempotency_race.py --dsn postgresql://eval:eval@127.0.0.1:55432/jriq_eval
    python tests/idempotency_race.py --dsn ... --concurrency 50 --json result.json

The database must be a scratch Postgres 17 with tests/supabase_shim.sql and
supabase/migrations/*.sql applied (see README).
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import secrets
import sys
import threading
import uuid
from pathlib import Path

try:
    import psycopg
except ImportError:  # pragma: no cover - dependency hint
    sys.exit("psycopg is required: pip install 'psycopg[binary]'")

RATE_LIMIT_ERROR = "Too many entries. Please try again later"


def setup_fixture(dsn: str) -> dict:
    """Create an isolated active shop with one pooled gift (100 in stock)."""
    slug = f"race-{secrets.token_hex(4)}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        store_id = conn.execute(
            """
            insert into public.stores (slug, name, min_spin_amount, active, status)
            values (%s, %s, 1000, true, 'active')
            returning id
            """,
            (slug, f"Idempotency race {slug}"),
        ).fetchone()[0]
        conn.execute(
            """
            insert into public.store_subscriptions
              (store_id, status, payment_status, trial_ends_at)
            values (%s, 'trial', 'unpaid', current_date + 30)
            """,
            (store_id,),
        )
        gift_id = conn.execute(
            """
            insert into public.gift_catalog
              (name, wheel_label, voucher_value, claim_code_prefix, active)
            values ('Race Gift', 'Race Gift', 500, 'RACE', true)
            returning id
            """
        ).fetchone()[0]
        reward_id = conn.execute(
            """
            insert into public.rewards
              (store_id, name, wheel_label, voucher_value, claim_code_prefix,
               catalog_gift_id, active)
            values (%s, 'Race Gift', 'Race Gift', 500, 'RACE', %s, true)
            returning id
            """,
            (store_id, gift_id),
        ).fetchone()[0]
        tier_id = conn.execute(
            """
            insert into public.reward_tiers
              (store_id, min_amount, max_amount, target_segment, active)
            values (%s, 1000, 5000, 0, true)
            returning id
            """,
            (store_id,),
        ).fetchone()[0]
        conn.execute(
            """
            insert into public.tier_gift_options
              (store_id, tier_id, reward_id, active, quantity, quantity_claimed)
            values (%s, %s, %s, true, 100, 0)
            """,
            (store_id, tier_id, reward_id),
        )
    return {
        "slug": slug,
        "store_id": store_id,
        "gift_id": gift_id,
        "request_id": str(uuid.uuid4()),
        "customer_name": "Asha Rao",
        "phone": "9876543210",
        "amount": 2500,
    }


def call_rpc(dsn: str, fixture: dict) -> tuple[str, str]:
    with psycopg.connect(dsn) as conn:
        conn.execute("set local role anon")
        row = conn.execute(
            """
            select submission_id, claim_code
            from public.submit_customer_entry(%s, %s, %s, %s, %s)
            """,
            (
                fixture["slug"],
                fixture["request_id"],
                fixture["customer_name"],
                fixture["phone"],
                fixture["amount"],
            ),
        ).fetchone()
        conn.commit()
        return str(row[0]), row[1]


def cleanup(dsn: str, fixture: dict) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("delete from public.stores where id = %s", (fixture["store_id"],))
        conn.execute("delete from public.gift_catalog where id = %s", (fixture["gift_id"],))


def run_race(dsn: str, concurrency: int, keep_fixture: bool = False) -> dict:
    fixture = setup_fixture(dsn)
    barrier = threading.Barrier(concurrency)
    responses: list[dict] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        out: dict = {"worker": index}
        try:
            with psycopg.connect(dsn) as conn:
                conn.execute("set local role anon")
                barrier.wait(timeout=30)
                row = conn.execute(
                    """
                    select submission_id, claim_code
                    from public.submit_customer_entry(%s, %s, %s, %s, %s)
                    """,
                    (
                        fixture["slug"],
                        fixture["request_id"],
                        fixture["customer_name"],
                        fixture["phone"],
                        fixture["amount"],
                    ),
                ).fetchone()
                conn.commit()
                out["submission_id"] = str(row[0])
                out["claim_code"] = row[1]
        except Exception as exc:  # noqa: BLE001 - every failure is reported
            out["error"] = str(exc).splitlines()[0].strip()
        with lock:
            responses.append(out)

    threads = [
        threading.Thread(target=worker, args=(i,), daemon=True)
        for i in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            """
            select id, coupon_code
            from public.submissions
            where store_id = %s and request_id = %s
            """,
            (fixture["store_id"], fixture["request_id"]),
        ).fetchall()
        stock = conn.execute(
            "select quantity_claimed from public.tier_gift_options where store_id = %s",
            (fixture["store_id"],),
        ).fetchone()[0]
        rate_limit = conn.execute(
            "select submission_count from public.public_submission_rate_limits where store_id = %s",
            (fixture["store_id"],),
        ).fetchone()
        rate_limit_count = rate_limit[0] if rate_limit else 0

    # A sequential retry after the burst must return the persisted claim.
    follow: dict = {}
    try:
        sub_id, claim_code = call_rpc(dsn, fixture)
        follow = {"submission_id": sub_id, "claim_code": claim_code}
    except Exception as exc:  # noqa: BLE001
        follow = {"error": str(exc).splitlines()[0].strip()}

    ok = [r for r in responses if "claim_code" in r]
    errors = [r for r in responses if "error" in r]
    rate_limited = [r for r in errors if r["error"] == RATE_LIMIT_ERROR]
    unexpected_errors = [r for r in errors if r["error"] != RATE_LIMIT_ERROR]
    error_counts = collections.Counter(r["error"] for r in errors)

    db_rows = len(rows)
    db_codes = sorted({code for _, code in rows})
    db_ids = sorted({str(row_id) for row_id, _ in rows})
    resp_codes = sorted({r["claim_code"] for r in ok})
    resp_ids = sorted({r["submission_id"] for r in ok})
    canonical_code = db_codes[0] if len(db_codes) == 1 else None
    canonical_id = db_ids[0] if len(db_ids) == 1 else None

    mismatched_responses = sum(
        1
        for r in ok
        if r["claim_code"] != canonical_code or r["submission_id"] != canonical_id
    )
    duplicate_claims = max(0, db_rows - 1)
    if canonical_code is not None:
        duplicate_claims += sum(1 for r in ok if r["claim_code"] != canonical_code)
    else:
        duplicate_claims += max(0, len(resp_codes) - 1)

    follow_up_ok = bool(
        canonical_code
        and canonical_id
        and follow.get("claim_code") == canonical_code
        and follow.get("submission_id") == canonical_id
    )
    passed = bool(
        db_rows == 1
        and len(db_codes) == 1
        and stock == 1
        and duplicate_claims == 0
        and len(ok) >= 1
        and mismatched_responses == 0
        and not unexpected_errors
        and follow_up_ok
    )

    report = {
        "fixture": {"slug": fixture["slug"], "request_id": fixture["request_id"]},
        "concurrency": concurrency,
        "responses": {
            "ok": len(ok),
            "rate_limited": len(rate_limited),
            "unexpected_errors": len(unexpected_errors),
            "error_counts": dict(error_counts),
        },
        "distinct_success_claim_codes": len(resp_codes),
        "distinct_success_submission_ids": len(resp_ids),
        "submission_rows_for_request": db_rows,
        "distinct_db_coupon_codes": len(db_codes),
        "stock_quantity_claimed": stock,
        "rate_limit_counter": rate_limit_count,
        "mismatched_responses": mismatched_responses,
        "duplicate_claims": duplicate_claims,
        "follow_up_retry": {
            "same_claim": follow_up_ok,
            "error": follow.get("error"),
        },
        "passed": passed,
    }
    if not keep_fixture:
        cleanup(dsn, fixture)
    return report


def format_report(report: dict) -> str:
    r = report["responses"]
    lines = [
        "idempotency race — public.submit_customer_entry",
        f"  concurrency: {report['concurrency']} simultaneous identical calls (role anon)",
        f"  responses: {r['ok']} ok, {r['rate_limited']} rate-limited, {r['unexpected_errors']} unexpected errors",
    ]
    for message, count in r["error_counts"].items():
        lines.append(f"    {count} x {message}")
    lines.extend(
        [
            f"  distinct successful claim codes: {report['distinct_success_claim_codes']} "
            f"(submission ids: {report['distinct_success_submission_ids']})",
            f"  submission rows for request UUID: {report['submission_rows_for_request']} "
            f"(distinct coupon codes: {report['distinct_db_coupon_codes']})",
            f"  stock quantity_claimed: {report['stock_quantity_claimed']}",
            f"  rate-limit counter after burst: {report['rate_limit_counter']}",
            f"  mismatched responses: {report['mismatched_responses']}",
            f"  duplicate claims: {report['duplicate_claims']}",
            f"  follow-up sequential retry returned the same claim: {report['follow_up_retry']['same_claim']}",
            f"  result: {'PASS' if report['passed'] else 'FAIL'}",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dsn",
        default=os.environ.get("JRIQ_TEST_DSN"),
        help="scratch Postgres DSN (default: $JRIQ_TEST_DSN)",
    )
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--json", type=Path, default=None, help="write the report as JSON")
    parser.add_argument("--keep-fixture", action="store_true", help="do not delete the test shop")
    args = parser.parse_args(argv)

    if not args.dsn:
        parser.error("--dsn or $JRIQ_TEST_DSN is required (point it at a scratch database)")
    if args.concurrency < 2:
        parser.error("--concurrency must be at least 2")

    report = run_race(args.dsn, args.concurrency, keep_fixture=args.keep_fixture)
    print(format_report(report))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
