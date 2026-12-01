"""NPCG — chain-game item with a prepaid rental lease, offline desk.

Domain summary
--------------
* One built-in NFT (``NPCG-0001``) and one prepaid lease.
* Lease covers blocks ``LEASE_START .. LEASE_START + LEASE_BLOCKS - 1`` and
  pays a fixed integer rent per block.
* Rent of block B belongs to the holder at the *end* of block B.  A transfer
  registered at block B takes effect at block B (new holder earns B's rent).
* Transfers, tenant handovers and early terminations are accepted in
  non-decreasing block order; several changes may occur in the same block and
  take effect in intake order within it.
* A transfer never interrupts the tenant's usage.  A *handover* passes the
  prepaid tenancy itself from one tenant to another: the new tenant gets the
  remaining usage right and the right to the early-termination refund.  A
  handover is accepted only while the lease is active and the surrendering
  tenant is the tenant at that block.  Handover-only blocks never split a rent
  segment (rent still follows the NFT holder).
* Termination or expiry stops usage and rent from that block on.  Early
  termination refunds the unexpired prepaid remainder to the tenant registered
  on the termination event (the tenant at registration time).
* The operator advances a confirmed height.  Blocks at or below it are frozen
  (no new changes accepted there).  Pending changes registered at blocks within
  the newly confirmed range are included in that confirmation's rent
  settlement.
* Rent is settled per confirmed interval (segment), not per block, and the
  tenant can query an address's confirmed rent ranges and claim each segment
  exactly once.  Confirmation and claiming cost is proportional to the number
  of events/segments, never to the block span.

Money is integer base units only.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager

from flask import Flask, g, jsonify, redirect, render_template, request, url_for

# --------------------------------------------------------------------------
# Built-in demo constants
# --------------------------------------------------------------------------

LEASE_START = 1
LEASE_BLOCKS = 120
RENT_PER_BLOCK = 7
LEASE_PREPAID_TOTAL = LEASE_BLOCKS * RENT_PER_BLOCK

ITEM_NAME = "Dragonforge Emberblade #0001"
ITEM_TOKEN = "NPCG-0001"
INITIAL_HOLDER = "holder-zhou"
TENANT = "tenant-lin"

PENDING = "pending"
CONFIRMED = "confirmed"
HANDOVER = "handover"

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "npcg.db")
DB_PATH = os.environ.get("NPCG_DB", DEFAULT_DB)


# --------------------------------------------------------------------------
# Database plumbing
# --------------------------------------------------------------------------

def connect(db_path: str | None = None) -> sqlite3.Connection:
    """Open a connection in autocommit mode; writes use explicit BEGIN."""
    conn = sqlite3.connect(db_path or DB_PATH, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection):
    """Explicit immediate transaction (serialises writers)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS item (
            id             INTEGER PRIMARY KEY,
            name           TEXT NOT NULL,
            token          TEXT NOT NULL UNIQUE,
            initial_holder TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS lease (
            id             INTEGER PRIMARY KEY,
            item_id        INTEGER NOT NULL REFERENCES item(id),
            tenant         TEXT NOT NULL,
            start_block    INTEGER NOT NULL,
            total_blocks   INTEGER NOT NULL,
            rent_per_block INTEGER NOT NULL,
            prepaid_total  INTEGER NOT NULL
        );

        -- Accepted changes.  Processing order is (block_no, id); intake
        -- enforces non-decreasing block_no but allows several per block.
        -- transfer: NFT changes holder (new_holder); handover: tenancy passes
        -- from from_tenant to to_tenant; terminate: the tenant in `tenant`
        -- ends the lease at block_no.
        CREATE TABLE IF NOT EXISTS events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_no    INTEGER NOT NULL,
            kind        TEXT NOT NULL CHECK (kind IN
                        ('transfer', 'handover', 'terminate')),
            new_holder  TEXT,
            tenant      TEXT,
            from_tenant TEXT,
            to_tenant   TEXT,
            state       TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
            created_seq INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_events_block ON events(block_no, id);
        CREATE INDEX IF NOT EXISTS ix_events_state ON events(state);
        CREATE INDEX IF NOT EXISTS ix_events_tenant
            ON events(block_no, kind, id);

        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        );

        -- Confirmed rent, stored as half-open interval [first_block, last_block]
        -- with a fixed per-block price.  One row per contiguous segment, so the
        -- row count tracks events, not the block span.
        CREATE TABLE IF NOT EXISTS rent_segments (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            holder      TEXT NOT NULL,
            first_block INTEGER NOT NULL,
            last_block  INTEGER NOT NULL,
            per_block   INTEGER NOT NULL,
            lease_id    INTEGER NOT NULL REFERENCES lease(id),
            claimed     INTEGER NOT NULL DEFAULT 0 CHECK (claimed IN (0, 1)),
            UNIQUE(first_block)
        );
        CREATE INDEX IF NOT EXISTS ix_segments_holder
            ON rent_segments(holder, claimed);

        -- One row per paid segment; (holder, range) can never be paid twice.
        CREATE TABLE IF NOT EXISTS claims (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            holder      TEXT NOT NULL,
            first_block INTEGER NOT NULL,
            last_block  INTEGER NOT NULL,
            amount      INTEGER NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE(holder, first_block, last_block)
        );

        -- Early-termination refunds, recorded when the termination is confirmed.
        CREATE TABLE IF NOT EXISTS refunds (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lease_id   INTEGER NOT NULL REFERENCES lease(id),
            block_no   INTEGER NOT NULL UNIQUE,
            tenant     TEXT NOT NULL,
            amount     INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )


def _table_columns(conn, table: str) -> set:
    return {r["name"] for r in conn.execute(
        f"PRAGMA table_info({table})"
    ).fetchall()}


def migrate_db(conn: sqlite3.Connection) -> None:
    """Upgrade an older ledger in place; keeps every existing row.

    The pre-handover schema lacks the from_tenant/to_tenant columns and its
    CHECK constraint only knows transfer/terminate.  SQLite cannot alter a
    CHECK, so the events table is rebuilt (FKs off, then verified).
    """
    cols = _table_columns(conn, "events")
    if not cols or {"from_tenant", "to_tenant"} <= cols:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE events_new (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                block_no    INTEGER NOT NULL,
                kind        TEXT NOT NULL CHECK (kind IN
                            ('transfer', 'handover', 'terminate')),
                new_holder  TEXT,
                tenant      TEXT,
                from_tenant TEXT,
                to_tenant   TEXT,
                state       TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
                created_seq INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO events_new"
            "(id, block_no, kind, new_holder, tenant, from_tenant, to_tenant,"
            " state, created_seq) SELECT id, block_no, kind, new_holder,"
            " tenant, NULL, NULL, state, created_seq FROM events"
        )
        conn.execute("DROP TABLE events")
        conn.execute("ALTER TABLE events_new RENAME TO events")
        conn.execute(
            "CREATE INDEX ix_events_block ON events(block_no, id)"
        )
        conn.execute("CREATE INDEX ix_events_state ON events(state)")
        conn.execute(
            "CREATE INDEX ix_events_tenant ON events(block_no, kind, id)"
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"migration left broken foreign keys: {bad}")


def seed_demo(conn: sqlite3.Connection) -> None:
    """Install the built-in NFT, lease and confirmation floor exactly once."""
    conn.execute(
        "INSERT OR IGNORE INTO item(id, name, token, initial_holder)"
        " VALUES (1, ?, ?, ?)",
        (ITEM_NAME, ITEM_TOKEN, INITIAL_HOLDER),
    )
    conn.execute(
        "INSERT OR IGNORE INTO lease(id, item_id, tenant, start_block,"
        " total_blocks, rent_per_block, prepaid_total)"
        " VALUES (1, 1, ?, ?, ?, ?, ?)",
        (TENANT, LEASE_START, LEASE_BLOCKS, RENT_PER_BLOCK, LEASE_PREPAID_TOTAL),
    )
    conn.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES ('confirmed_height', 0)"
    )


def bootstrap(db_path: str | None = None) -> None:
    with closing(connect(db_path)) as conn:
        init_db(conn)
        migrate_db(conn)
        seed_demo(conn)


# --------------------------------------------------------------------------
# Lookup helpers (all read-only)
# --------------------------------------------------------------------------

def _lease(conn):
    return conn.execute("SELECT * FROM lease WHERE id = 1").fetchone()


def _item(conn):
    return conn.execute("SELECT * FROM item WHERE id = 1").fetchone()


def lease_end_block(lease) -> int:
    return lease["start_block"] + lease["total_blocks"] - 1


def confirmed_height(conn) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'confirmed_height'"
    ).fetchone()
    return row["value"] if row else 0


def all_events(conn) -> list:
    return conn.execute(
        "SELECT * FROM events ORDER BY block_no, id"
    ).fetchall()


def pending_events(conn) -> list:
    return conn.execute(
        "SELECT * FROM events WHERE state = 'pending' ORDER BY block_no, id"
    ).fetchall()


def last_event_block(conn) -> int:
    row = conn.execute("SELECT MAX(block_no) AS m FROM events").fetchone()
    return row["m"] if row and row["m"] is not None else LEASE_START - 1


def apply_event(holder, active, event):
    if event["kind"] == "transfer":
        return event["new_holder"], active
    if event["kind"] == "terminate":
        return holder, False
    return holder, active


def state_at(conn, block_no: int):
    """(holder, lease_active) at the end of ``block_no``.

    All accepted events (pending or confirmed) with block_no <= the queried
    block are applied.  This is O(number of events), never O(block span).
    """
    item = _item(conn)
    holder = item["initial_holder"]
    active = True
    for ev in all_events(conn):
        if ev["block_no"] > block_no:
            break
        holder, active = apply_event(holder, active, ev)
    return holder, active


def tenant_at(conn, block_no: int):
    """Tenant entitled to use the lease at the end of ``block_no``.

    Only handover events change the tenancy, so the answer comes from the
    latest handover at or below the block (indexed lookup) — querying a tenant
    never replays every handover.  Returns None once the lease has terminated.
    """
    lease = _lease(conn)
    term = conn.execute(
        "SELECT MIN(block_no) AS b FROM events"
        " WHERE kind = 'terminate' AND block_no <= ?",
        (block_no,),
    ).fetchone()["b"]
    if term is not None:
        return None
    row = conn.execute(
        "SELECT to_tenant FROM events"
        " WHERE kind = 'handover' AND block_no <= ?"
        " ORDER BY block_no DESC, id DESC LIMIT 1",
        (block_no,),
    ).fetchone()
    return row["to_tenant"] if row else lease["tenant"]


def lease_status(conn, block_no: int) -> str:
    """Human-readable lease usability at block ``block_no``."""
    lease = _lease(conn)
    end = lease_end_block(lease)
    _, active = state_at(conn, block_no)
    if block_no < lease["start_block"]:
        return "not_started"
    if not active:
        return "terminated"
    if block_no > end:
        return "expired"
    return "active"


def rent_for_block(conn, block_no: int) -> int:
    lease = _lease(conn)
    if block_no < lease["start_block"] or block_no > lease_end_block(lease):
        return 0
    holder, active = state_at(conn, block_no)
    return lease["rent_per_block"] if active and holder else 0


def block_info(conn, block_no: int) -> dict:
    holder, active = state_at(conn, block_no)
    tenant = tenant_at(conn, block_no) if active else None
    lease = _lease(conn)
    evs = conn.execute(
        "SELECT * FROM events WHERE block_no = ? ORDER BY id", (block_no,)
    ).fetchall()
    return {
        "block_no": block_no,
        "holder": holder,
        "tenant": tenant,
        "lease_active": active,
        "usable": active
        and lease["start_block"] <= block_no <= lease_end_block(lease),
        "status": lease_status(conn, block_no),
        "rent": rent_for_block(conn, block_no),
        "confirmed": block_no <= confirmed_height(conn),
        "events": evs,
    }


def segments_for(conn, holder: str):
    return conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? ORDER BY first_block",
        (holder,),
    ).fetchall()


def unclaimed_segments(conn, holder: str):
    return conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
        " ORDER BY first_block",
        (holder,),
    ).fetchall()


# --------------------------------------------------------------------------
# Confirmation and rent materialisation
# --------------------------------------------------------------------------

def _emit(conn, holder, active, start, stop, lease):
    """Store rent for the interval [start, stop] if it earns rent."""
    if holder is None or not active:
        return
    end = lease_end_block(lease)
    if start > end or start > stop:
        return
    last = min(stop, end)
    conn.execute(
        "INSERT OR IGNORE INTO rent_segments"
        "(holder, first_block, last_block, per_block, lease_id)"
        " VALUES (?, ?, ?, ?, ?)",
        (holder, start, last, lease["rent_per_block"], lease["id"]),
    )


def _materialise(conn, from_block: int, to_block: int) -> int:
    """Create rent segments for confirmed blocks ``from_block .. to_block``.

    Walks only the events in the window (plus the state before it), so the
    number of insertions is bounded by the number of transfer/termination
    rows, not by the block span.  Pending events are included on purpose: a
    change registered before confirmation within the range counts for the
    rent settled by this confirmation.
    """
    if to_block < from_block:
        return 0
    lease = _lease(conn)
    item = _item(conn)

    # State just before the window.
    holder = item["initial_holder"]
    active = True
    for ev in all_events(conn):
        if ev["block_no"] >= from_block:
            break
        holder, active = apply_event(holder, active, ev)

    window = [
        ev for ev in all_events(conn)
        if from_block <= ev["block_no"] <= to_block
        and ev["kind"] in ("transfer", "terminate")
    ]
    # Handover blocks are deliberately absent from the window: they move the
    # tenancy but not the holder, so they never split a rent interval.

    created = 0
    cursor = from_block
    i = 0
    while i < len(window):
        block = window[i]["block_no"]
        before = conn.total_changes
        _emit(conn, holder, active, cursor, block - 1, lease)
        created += conn.total_changes - before
        while i < len(window) and window[i]["block_no"] == block:
            holder, active = apply_event(holder, active, window[i])
            i += 1
        cursor = block
    before = conn.total_changes
    _emit(conn, holder, active, cursor, to_block, lease)
    created += conn.total_changes - before
    return created


def advance_confirmation(conn, new_height: int) -> dict:
    old = confirmed_height(conn)
    if not isinstance(new_height, int):
        raise ValueError("height must be an integer")
    if new_height < old:
        raise ValueError(
            f"confirmed height cannot decrease ({old} -> {new_height})"
        )
    if new_height == old:
        return {"confirmed_height": old, "segments_created": 0,
                "events_confirmed": 0, "refunds_created": 0}

    with tx(conn):
        events_confirmed = conn.execute(
            "SELECT COUNT(*) AS n FROM events"
            " WHERE state = 'pending' AND block_no <= ?",
            (new_height,),
        ).fetchone()["n"]
        created = _materialise(conn, old + 1, new_height)

        # A confirmed early termination refunds the unexpired prepaid blocks.
        lease = _lease(conn)
        end = lease_end_block(lease)
        refunds_created = 0
        for ev in conn.execute(
            "SELECT * FROM events WHERE kind = 'terminate' AND block_no <= ?",
            (new_height,),
        ).fetchall():
            b = ev["block_no"]
            amount = max(0, end - b + 1) * lease["rent_per_block"]
            cur = conn.execute(
                "INSERT OR IGNORE INTO refunds"
                "(lease_id, block_no, tenant, amount, created_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))",
                (lease["id"], b, ev["tenant"], amount),
            )
            refunds_created += cur.rowcount

        conn.execute(
            "UPDATE events SET state = 'confirmed'"
            " WHERE state = 'pending' AND block_no <= ?",
            (new_height,),
        )
        conn.execute(
            "UPDATE settings SET value = ? WHERE key = 'confirmed_height'",
            (new_height,),
        )

    return {
        "confirmed_height": new_height,
        "segments_created": created,
        "events_confirmed": events_confirmed,
        "refunds_created": refunds_created,
    }


# --------------------------------------------------------------------------
# Change intake
# --------------------------------------------------------------------------

def _next_seq(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(created_seq), 0) AS m FROM events"
    ).fetchone()
    return row["m"] + 1


def _intake_checks(conn, block_no: int) -> None:
    if not isinstance(block_no, int):
        raise ValueError("block must be an integer")
    if block_no < LEASE_START:
        raise ValueError(f"block must be >= {LEASE_START}")
    conf = confirmed_height(conn)
    if block_no <= conf:
        raise ValueError(
            f"block {block_no} is already confirmed (height {conf});"
            " confirmed blocks are frozen"
        )
    last = last_event_block(conn)
    if block_no < last:
        raise ValueError(
            f"block order regression: last recorded block {last},"
            f" got {block_no} (non-decreasing order required)"
        )


def record_transfer(conn, block_no: int, new_holder: str) -> None:
    _intake_checks(conn, block_no)
    new_holder = (new_holder or "").strip()
    if not new_holder:
        raise ValueError("new_holder required")
    with tx(conn):
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant, state,"
            " created_seq) VALUES (?, 'transfer', ?, NULL, ?, ?)",
            (block_no, new_holder, PENDING, _next_seq(conn)),
        )


def _termination_block(conn):
    return conn.execute(
        "SELECT MIN(block_no) AS b FROM events WHERE kind = 'terminate'"
    ).fetchone()["b"]


def record_handover(conn, block_no: int, from_tenant: str,
                    to_tenant: str) -> dict:
    """Pass the prepaid tenancy from one tenant to another at ``block_no``.

    Same block-height rules as transfers and termination apply.  A handover is
    rejected (the books stay unchanged) when the block is already frozen, the
    lease has already terminated (including a termination registered earlier
    in the same block), it is past the lease end, the surrendering address is
    not the current tenant, or both addresses are identical.
    """
    _intake_checks(conn, block_no)
    from_tenant = (from_tenant or "").strip()
    to_tenant = (to_tenant or "").strip()
    if not from_tenant:
        raise ValueError("from_tenant required")
    if not to_tenant:
        raise ValueError("to_tenant required")
    if from_tenant == to_tenant:
        raise ValueError("from_tenant and to_tenant must differ")
    lease = _lease(conn)
    if block_no > lease_end_block(lease):
        raise ValueError("lease has already expired at that block")
    if _termination_block(conn) is not None:
        raise ValueError("lease already terminated; handover not accepted")
    current = tenant_at(conn, block_no)
    if current != from_tenant:
        raise ValueError(
            f"only the current tenant may hand over the lease:"
            f" expected {current}, got {from_tenant}"
        )
    with tx(conn):
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant,"
            " from_tenant, to_tenant, state, created_seq)"
            " VALUES (?, 'handover', NULL, NULL, ?, ?, ?, ?)",
            (block_no, from_tenant, to_tenant, PENDING, _next_seq(conn)),
        )
    return {"block_no": block_no, "from_tenant": from_tenant,
            "to_tenant": to_tenant}


def record_terminate(conn, block_no: int, tenant: str) -> dict:
    _intake_checks(conn, block_no)
    lease = _lease(conn)
    if block_no > lease_end_block(lease):
        raise ValueError("lease has already expired at that block")
    if _termination_block(conn) is not None:
        raise ValueError("lease already terminated")
    # Accepted against the tenant registered at intake time (after any
    # handovers at or below this block), not the original lease.tenant.
    current = tenant_at(conn, block_no)
    if (tenant or "").strip() != current:
        raise ValueError(
            f"only the current tenant may terminate the lease:"
            f" expected {current}"
        )
    with tx(conn):
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant, state,"
            " created_seq) VALUES (?, 'terminate', NULL, ?, ?, ?)",
            (block_no, tenant.strip(), PENDING, _next_seq(conn)),
        )
    remaining = max(0, lease_end_block(lease) - block_no + 1)
    return {
        "block_no": block_no,
        "tenant": tenant.strip(),
        "refund_blocks": remaining,
        "refund": remaining * lease["rent_per_block"],
    }


# --------------------------------------------------------------------------
# Claiming
# --------------------------------------------------------------------------

def claimable(conn, holder: str) -> dict:
    """Confirmed, unclaimed rent segments for an address."""
    conf = confirmed_height(conn)
    rows = conn.execute(
        "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
        " AND last_block <= ? ORDER BY first_block",
        (holder, conf),
    ).fetchall()
    total = sum(r["per_block"] * (r["last_block"] - r["first_block"] + 1)
                for r in rows)
    return {
        "holder": holder,
        "confirmed_height": conf,
        "segments": rows,
        "total": total,
    }


def claim(conn, holder: str, segment_ids=None) -> dict:
    """Pay confirmed unclaimed segments of ``holder`` exactly once.

    ``segment_ids`` empty/None means "all currently unclaimed segments".
    Claiming marks each segment and records one claim row; a segment can never
    be paid twice.
    """
    holder = (holder or "").strip()
    if not holder:
        raise ValueError("holder required")
    conf = confirmed_height(conn)
    with tx(conn):
        rows = conn.execute(
            "SELECT * FROM rent_segments WHERE holder = ? AND claimed = 0"
            " AND last_block <= ? ORDER BY first_block",
            (holder, conf),
        ).fetchall()
        if segment_ids is not None:
            wanted = {int(x) for x in segment_ids}
            rows = [r for r in rows if r["id"] in wanted]
            missing = wanted - {r["id"] for r in rows}
            if missing:
                raise ValueError(
                    "segment(s) not claimable: " + ", ".join(map(str, sorted(missing)))
                )
        if not rows:
            raise ValueError("no confirmed unclaimed rent for this address")

        paid = []
        for r in rows:
            cur = conn.execute(
                "UPDATE rent_segments SET claimed = 1"
                " WHERE id = ? AND claimed = 0",
                (r["id"],),
            )
            if cur.rowcount != 1:
                raise ValueError("segment already claimed")
            amount = r["per_block"] * (r["last_block"] - r["first_block"] + 1)
            conn.execute(
                "INSERT INTO claims"
                "(holder, first_block, last_block, amount, created_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))",
                (holder, r["first_block"], r["last_block"], amount),
            )
            paid.append({
                "first_block": r["first_block"],
                "last_block": r["last_block"],
                "amount": amount,
            })
    return {
        "holder": holder,
        "segments": paid,
        "amount": sum(p["amount"] for p in paid),
    }


# --------------------------------------------------------------------------
# Flask application
# --------------------------------------------------------------------------

def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or DB_PATH
    bootstrap(app.config["DB_PATH"])

    @app.before_request
    def _open_db():
        if "db" not in g:
            g.db = connect(app.config["DB_PATH"])

    @app.teardown_appcontext
    def _close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def db():
        return g.db

    # ---- view helpers ---------------------------------------------------

    def dashboard(error: str | None = None, message: str | None = None):
        conn = db()
        lease = _lease(conn)
        conf = confirmed_height(conn)
        latest = max(conf, last_event_block(conn))
        settled_holder, settled_active = state_at(conn, conf)
        live_holder, live_active = state_at(conn, latest)
        settled_tenant = tenant_at(conn, conf) if settled_active else None
        live_tenant = tenant_at(conn, latest) if live_active else None
        end = lease_end_block(lease)
        term = conn.execute(
            "SELECT * FROM events WHERE kind = 'terminate' ORDER BY id LIMIT 1"
        ).fetchone()
        refund_row = conn.execute(
            "SELECT * FROM refunds ORDER BY block_no LIMIT 1"
        ).fetchone()
        projected_refund = None
        if term is not None:
            projected_refund = max(0, end - term["block_no"] + 1) * lease["rent_per_block"]
        return {
            "item": _item(conn),
            "lease": lease,
            "lease_end": end,
            "confirmed": conf,
            "latest_block": latest,
            "settled_holder": settled_holder,
            "settled_tenant": settled_tenant,
            "settled_active": settled_active,
            "settled_status": lease_status(conn, conf),
            "live_holder": live_holder,
            "live_tenant": live_tenant,
            "live_active": live_active,
            "live_status": lease_status(conn, latest),
            "events": all_events(conn),
            "pending": pending_events(conn),
            "claims": conn.execute(
                "SELECT * FROM claims ORDER BY id DESC"
            ).fetchall(),
            "refunds": conn.execute(
                "SELECT * FROM refunds ORDER BY block_no"
            ).fetchall(),
            "termination": term,
            "projected_refund": projected_refund,
            "refund_row": refund_row,
            "error": error,
            "message": message,
            "query_block": None,
        }

    def flash_redirect(endpoint: str, **values):
        return redirect(url_for(endpoint, **values))

    # ---- HTML pages -----------------------------------------------------

    @app.get("/")
    def index():
        st = dashboard()
        if "block" in request.args:
            raw = request.args.get("block", "").strip()
            try:
                b = int(raw)
                st["query_block"] = block_info(db(), b)
            except ValueError:
                st["error"] = "block must be an integer"
        return render_template("index.html", **st)

    @app.post("/transfer")
    def transfer_form():
        conn = db()
        try:
            b = int(request.form.get("block_no", ""))
            record_transfer(conn, b, request.form.get("new_holder", ""))
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return flash_redirect("index")

    @app.post("/handover")
    def handover_form():
        conn = db()
        try:
            b = int(request.form.get("block_no", ""))
            record_handover(
                conn, b,
                request.form.get("from_tenant", ""),
                request.form.get("to_tenant", ""),
            )
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return flash_redirect("index")

    @app.post("/terminate")
    def terminate_form():
        conn = db()
        try:
            b = int(request.form.get("block_no", ""))
            record_terminate(conn, b, request.form.get("tenant", ""))
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return flash_redirect("index")

    @app.post("/confirm")
    def confirm_form():
        conn = db()
        try:
            h = int(request.form.get("height", ""))
            advance_confirmation(conn, h)
        except ValueError as e:
            return render_template("index.html", **{**dashboard(), "error": str(e)}), 400
        return flash_redirect("index")

    @app.get("/rent")
    def rent_page():
        conn = db()
        address = request.args.get("address", "").strip()
        st = {
            "address": address,
            "confirmed": confirmed_height(conn),
            "error": request.args.get("error"),
            "message": request.args.get("message"),
            "segments": [],
            "claims": [],
            "total_unclaimed": 0,
        }
        if address:
            st["segments"] = segments_for(conn, address)
            st["total_unclaimed"] = sum(
                s["per_block"] * (s["last_block"] - s["first_block"] + 1)
                for s in st["segments"] if not s["claimed"]
            )
            st["claims"] = conn.execute(
                "SELECT * FROM claims WHERE holder = ? ORDER BY id DESC",
                (address,),
            ).fetchall()
        return render_template("rent.html", **st)

    @app.post("/claim")
    def claim_form():
        conn = db()
        address = request.form.get("address", "").strip()
        raw = request.form.get("segment_id", "").strip()
        ids = [int(raw)] if raw else None
        try:
            res = claim(conn, address, ids)
        except ValueError as e:
            return redirect(url_for("rent_page", address=address, error=str(e)))
        return redirect(
            url_for(
                "rent_page",
                address=address,
                message=f"paid {res['amount']} base units across"
                        f" {len(res['segments'])} segment(s)",
            )
        )

    # ---- JSON API -------------------------------------------------------

    @app.get("/api/state")
    def api_state():
        conn = db()
        lease = _lease(conn)
        conf = confirmed_height(conn)
        latest = max(conf, last_event_block(conn))
        settled_holder, settled_active = state_at(conn, conf)
        live_holder, live_active = state_at(conn, latest)
        settled_tenant = tenant_at(conn, conf) if settled_active else None
        live_tenant = tenant_at(conn, latest) if live_active else None
        return jsonify({
            "item": dict(_item(conn)),
            "lease": dict(lease),
            "lease_end": lease_end_block(lease),
            "confirmed_height": conf,
            "latest_block": latest,
            "settled": {
                "block": conf,
                "holder": settled_holder,
                "tenant": settled_tenant,
                "lease_active": settled_active,
                "status": lease_status(conn, conf),
            },
            "live": {
                "block": latest,
                "holder": live_holder,
                "tenant": live_tenant,
                "lease_active": live_active,
                "status": lease_status(conn, latest),
            },
            "pending": [dict(e) for e in pending_events(conn)],
            "events": [dict(e) for e in all_events(conn)],
            "refunds": [dict(r) for r in conn.execute(
                "SELECT * FROM refunds ORDER BY block_no"
            ).fetchall()],
        })

    @app.get("/api/block/<int:block_no>")
    def api_block(block_no):
        info = block_info(db(), block_no)
        info["events"] = [dict(e) for e in info["events"]]
        return jsonify(info)

    def payload():
        return request.get_json(silent=True) or request.form

    @app.post("/api/transfer")
    def api_transfer():
        try:
            data = payload()
            record_transfer(db(), int(data["block_no"]), data.get("new_holder", ""))
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True})

    @app.post("/api/handover")
    def api_handover():
        try:
            data = payload()
            res = record_handover(
                db(), int(data["block_no"]),
                data.get("from_tenant", ""),
                data.get("to_tenant", ""),
            )
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    @app.post("/api/terminate")
    def api_terminate():
        try:
            data = payload()
            res = record_terminate(
                db(), int(data["block_no"]), data.get("tenant", "")
            )
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    @app.post("/api/confirm")
    def api_confirm():
        try:
            data = payload()
            res = advance_confirmation(db(), int(data["height"]))
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    @app.get("/api/rent")
    def api_rent():
        address = request.args.get("address", "").strip()
        if not address:
            return jsonify({"ok": False, "error": "address required"}), 400
        res = claimable(db(), address)
        res["ok"] = True
        res["segments"] = [dict(s) for s in res["segments"]]
        return jsonify(res)

    @app.post("/api/claim")
    def api_claim():
        try:
            data = payload()
            ids = data.get("segment_ids")
            if isinstance(ids, (str, int)):
                ids = [int(x) for x in str(ids).split(",") if str(x).strip()]
            res = claim(db(), data.get("address", ""), ids)
        except (KeyError, TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        return jsonify({"ok": True, **res})

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
