"""NPCG — chain-game item with a prepaid rental lease, offline desk.

Domain summary
--------------
* One built-in NFT (``NPCG-0001``) and one prepaid lease.
* Lease covers blocks ``LEASE_START .. LEASE_START + LEASE_BLOCKS - 1`` and
  pays a fixed integer rent per block.
* Rent of block B belongs to the holder at the *end* of block B.  A transfer
  registered at block B takes effect at block B (new holder earns B's rent).
* Transfers and early terminations are accepted in non-decreasing block order;
  several transfers may occur in the same block.
* A transfer never interrupts the tenant's usage.  Termination or expiry stops
  usage and rent from that block on.  Early termination refunds the unexpired
  prepaid remainder.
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
        CREATE TABLE IF NOT EXISTS events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_no    INTEGER NOT NULL,
            kind        TEXT NOT NULL CHECK (kind IN ('transfer', 'terminate')),
            new_holder  TEXT,
            tenant      TEXT,
            state       TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
            created_seq INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_events_block ON events(block_no, id);
        CREATE INDEX IF NOT EXISTS ix_events_state ON events(state);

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
    lease = _lease(conn)
    evs = conn.execute(
        "SELECT * FROM events WHERE block_no = ? ORDER BY id", (block_no,)
    ).fetchall()
    return {
        "block_no": block_no,
        "holder": holder,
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
    ]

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


def record_terminate(conn, block_no: int, tenant: str) -> dict:
    _intake_checks(conn, block_no)
    lease = _lease(conn)
    if (tenant or "").strip() != lease["tenant"]:
        raise ValueError("only the lease tenant may terminate the lease")
    if block_no > lease_end_block(lease):
        raise ValueError("lease has already expired at that block")
    if conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE kind = 'terminate'"
    ).fetchone()["n"]:
        raise ValueError("lease already terminated")
    with tx(conn):
        conn.execute(
            "INSERT INTO events(block_no, kind, new_holder, tenant, state,"
            " created_seq) VALUES (?, 'terminate', NULL, ?, ?, ?)",
            (block_no, tenant.strip(), PENDING, _next_seq(conn)),
        )
    remaining = max(0, lease_end_block(lease) - block_no + 1)
    return {
        "block_no": block_no,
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
            "settled_active": settled_active,
            "settled_status": lease_status(conn, conf),
            "live_holder": live_holder,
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
        return jsonify({
            "item": dict(_item(conn)),
            "lease": dict(lease),
            "lease_end": lease_end_block(lease),
            "confirmed_height": conf,
            "latest_block": latest,
            "settled": {
                "block": conf,
                "holder": settled_holder,
                "lease_active": settled_active,
                "status": lease_status(conn, conf),
            },
            "live": {
                "block": latest,
                "holder": live_holder,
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
