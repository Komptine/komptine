# Intercompany Reconciliation

Rationale for the cross-company reconciliation design (`intercompany.py`, the
`/intercompany` dashboard page, and `GET /intercompany/reconcile`).

## Most reconciliation data is read live from both DBs, not replicated

`reconcile(local_conn, remote_conn)` connects to **both** company databases at request
time. `local_conn` is the company the page is served from; `remote_conn` is the database
at `INTERCOMPANY_DB_URL`. The counterpart entity is auto-discovered by **VAT number**
(`_find_entity_by_vat`), so there is no stored cross-reference to keep in sync.

The function is fully symmetric: from Alpha, `local`=Alpha / `remote`=Beta; from Beta,
`local`=Beta / `remote`=Alpha. Both pages compare the same two databases with the
`local`/`remote` labels swapped, which is why they show the same information. The
transactions, documents, allocations, accruals, VAT, and net-balance sections are pulled
fresh from both sides — nothing is duplicated, so nothing can drift.

## Mirror account-code config is single-sourced in the canonical DB (not mirrored)

**Context:** The C/C, interest, and balance-sheet checks need to know which account in one
company mirrors which account in the other (e.g. Alpha's receivable `41x` ↔ Beta's payable
`48x`), recorded in `intercompany_account_mappings`. Kept in both databases, mirror-flipped, it
would be two copies of the same fact to keep in sync, with nothing to notice when they diverge.

**Decision:** One database (Alpha's) is the canonical source of truth for the mappings; the other
holds none. An equality check between two copies would keep the redundancy and only *detect*
drift after it happens; a single copy removes the failure mode entirely.

**Mechanism:**
- A `company_info.intercompany_canonical` flag marks each database: `'1'` = canonical
  (Alpha), `'0'` = replica (Beta), unset = treated as canonical (single-company / fresh /
  test databases — backward compatible).
- `reconcile()` reads the mappings from whichever side is canonical
  (`_resolve_canonical_mappings`) and orients them to the local connection's perspective
  (`_orient_mappings`): used as-is when viewed from the canonical side, flipped
  (`local`↔`remote` account codes swapped) when viewed from a replica. The downstream
  checks always see `local_account_code` belonging to `local_conn` and
  `remote_account_code` to `remote_conn`, regardless of where the page is served.
- `add_account_mapping` / `delete_account_mapping` refuse to write when the flag is `'0'`
  (`_require_canonical`). Combined with replicas holding zero rows, this structurally
  prevents the config from being duplicated, so no runtime equality check is
  needed. The replica's `/intercompany` page shows the canonical mappings read-only.

## Booking-account consistency uses the mappings as the universe of valid mirror pairs

**Context:** The bank-transaction pairing check (`_match_transactions`) pairs the two
companies' bank lines by absolute amount and date, but says nothing about *which GL account*
each side booked its journal entry to. Two paired intercompany flows must hit mirror
accounts: a sale Alpha books to `70x` must be the purchase Beta books to `61x`; a
current-account movement on `41x` must mirror `48x`.

**Decision:** The booking-account check (`_check_booking_symmetry`), for each matched
bank-TX pair, looks up the counter (non-bank) account each side's entry was booked to
(`_fetch_bank_entry_accounts` — every journal line whose `account_code` differs from the
TX's own `bank_transactions.account_code`) and verifies the pair forms a recognized mirror
pair.

The universe of valid mirror pairs is the **account mappings table — all types**, oriented to
the local perspective like the other checks. The `pnl` mapping type carries
revenue/expense mirrors (e.g. `70x ↔ 61x`) so they can be registered without polluting the
`cc` / `interest` / `balance` checks, which read only their own type. The booking check, by
contrast, accepts any type, because a paired flow may be booked straight to a current-account
(`41x ↔ 48x`), an interest account, or a P&L account.

**Classification:** a pair is *consistent* if at least one (local account, remote account)
combination it was booked to is a recognized mapping pair, *inconsistent* if both sides are
booked but no combination is recognized (the actionable case — register the missing mapping),
and *unbooked* if one side has no journal entry yet (informational; surfaced elsewhere). The
"at least one recognized combination" rule means a small write-off line (e.g. `659`) added
alongside the real counter account does not break consistency.
