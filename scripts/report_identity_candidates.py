"""READ-ONLY report: customers that may be the same person under a phone and a username ID.

Lists, for ONE tenant, pairs made of a phone-number customer and a BSUID (WhatsApp username)
customer that share the same display name. This is a hint for the owner to review by hand: a
shared name is NOT a verified link and nothing here links or merges anything. Only a Meta
webhook event carrying both identifiers does that (docs/WHATSAPP_IDENTITY.md).

It changes nothing: the connection is opened READ ONLY (PostgreSQL itself refuses any write),
the transaction is always rolled back, and phone numbers / BSUIDs are printed masked.

Usage:
    SAAS_DATABASE_URL=postgresql://...  python scripts/report_identity_candidates.py \
        --tenant-id <tenant uuid> [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from platform_admin.services.identity import mask_identifier  # noqa: E402
from saas.config import TENANT_CONTEXT_SETTING  # noqa: E402
from saas.db import connect  # noqa: E402

CANDIDATES_SQL = """
select p.id, b.id, p.name, p.wa_id, b.wa_id,
       (select count(*) from public.conversations c where c.customer_id = p.id),
       (select count(*) from public.conversations c where c.customer_id = b.id),
       (select count(*) from public.orders o where o.customer_id = p.id),
       (select count(*) from public.orders o where o.customer_id = b.id),
       count(*) over (partition by lower(btrim(p.name))) as pair_count
  from public.customers p
  join public.customers b
    on b.tenant_id = p.tenant_id and b.id <> p.id
   and lower(btrim(b.name)) = lower(btrim(p.name))
 where p.tenant_id = app.current_tenant_id()
   and p.identity_kind = 'whatsapp' and b.identity_kind = 'whatsapp'
   and p.wa_id ~ '^\\+?[1-9][0-9]{6,30}$'
   and b.wa_id ~ '^[A-Z]{2}\\.[A-Za-z0-9]{1,128}$'
   and p.name is not null and btrim(p.name) <> ''
 order by lower(btrim(p.name)), p.created_at, b.created_at
"""


def open_readonly(url: str | None = None) -> Any:
    """A connection on which PostgreSQL refuses every write."""
    conn = connect(url)
    conn.rollback()
    conn.read_only = True
    return conn


def find_candidates(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    """Candidate pairs for one tenant, masked. Never writes."""
    with conn.cursor() as cursor:
        cursor.execute("select set_config(%s, %s, true)", (TENANT_CONTEXT_SETTING, tenant_id))
        cursor.execute(CANDIDATES_SQL)
        rows = cursor.fetchall()
    return [{
        "name": name,
        "phone_customer_id": str(phone_id), "phone": mask_identifier(phone),
        "username_customer_id": str(bsuid_id), "username_id": mask_identifier(bsuid),
        "phone_conversations": pc, "username_conversations": bc,
        "phone_orders": po, "username_orders": bo,
        "same_name_candidates": int(pair_count),
        "note": ("several customers share this name: do not assume a pair"
                 if int(pair_count) > 1 else "same display name only; NOT a verified link"),
    } for phone_id, bsuid_id, name, phone, bsuid, pc, bc, po, bo, pair_count in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--database-url", default=os.environ.get("SAAS_DATABASE_URL"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        tenant_id = str(uuid.UUID(args.tenant_id))
    except ValueError:
        print("--tenant-id must be a UUID", file=sys.stderr)
        return 2
    if not args.database_url:
        print("Set SAAS_DATABASE_URL or pass --database-url", file=sys.stderr)
        return 2
    conn = open_readonly(args.database_url)
    try:
        pairs = find_candidates(conn, tenant_id)
    finally:
        conn.rollback()  # never commit: this script has nothing to save
        conn.close()
    if args.json:
        print(json.dumps(pairs, indent=2, default=str))
    else:
        print(f"{len(pairs)} candidate pair(s) for tenant {tenant_id} (review by hand; nothing changed)")
        for pair in pairs:
            print(f"- {pair['name']}: phone {pair['phone']} ({pair['phone_conversations']} conv, "
                  f"{pair['phone_orders']} orders) / username {pair['username_id']} "
                  f"({pair['username_conversations']} conv, {pair['username_orders']} orders)"
                  f" -- {pair['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
