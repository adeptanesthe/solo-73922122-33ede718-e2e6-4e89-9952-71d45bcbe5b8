"""Self-test suite for the NPCG lease desk.

Covers the confirmed-height freeze, within-range pending intake, rent
attribution across transfers, early-termination refunds, and exactly-once
claiming.  Run with:  python -m pytest -q
"""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as npcg  # noqa: E402


@pytest.fixture()
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.unlink(tmp.name)
    application = npcg.create_app(tmp.name)
    application.config.update(TESTING=True)
    yield application.test_client()
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


def api(client, method, path, **json_body):
    r = getattr(client, method)(path, json=json_body or None)
    return r.status_code, r.get_json()


# --------------------------------------------------------------------------

def test_seed_state(client):
    status, data = api(client, "get", "/api/state")
    assert status == 200
    assert data["lease"]["rent_per_block"] == npcg.RENT_PER_BLOCK
    assert data["confirmed_height"] == 0
    assert data["settled"]["holder"] == npcg.INITIAL_HOLDER


def test_transfer_requires_non_decreasing_and_above_confirmed(client):
    status, data = api(client, "post", "/api/transfer", block_no=10, new_holder="a")
    assert status == 200, data
    status, data = api(client, "post", "/api/transfer", block_no=5, new_holder="b")
    assert status == 400
    assert "regression" in data["error"]


def test_confirmed_blocks_frozen(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="a")
    status, _ = api(client, "post", "/api/confirm", height=12)
    assert status == 200
    status, data = api(client, "post", "/api/transfer", block_no=11, new_holder="b")
    assert status == 400
    assert "confirmed" in data["error"]


def test_rent_goes_to_holder_at_block_end(client):
    # Transfer at block 10 -> new holder earns block 10 onwards.
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=20, new_holder="bob")
    api(client, "post", "/api/confirm", height=30)

    status, data = api(client, "get", "/api/rent?address=holder-zhou")
    assert status == 200
    assert data["total"] == 9 * npcg.RENT_PER_BLOCK  # blocks 1..9

    status, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 10 * npcg.RENT_PER_BLOCK  # blocks 10..19

    status, data = api(client, "get", "/api/rent?address=bob")
    assert data["total"] == 11 * npcg.RENT_PER_BLOCK  # blocks 20..30


def test_same_block_multiple_transfers_last_wins_rent(client):
    api(client, "post", "/api/transfer", block_no=5, new_holder="alice")
    api(client, "post", "/api/transfer", block_no=5, new_holder="bob")
    api(client, "post", "/api/confirm", height=5)

    _, data = api(client, "get", "/api/rent?address=holder-zhou")
    assert data["total"] == 4 * npcg.RENT_PER_BLOCK
    _, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 0
    _, data = api(client, "get", "/api/rent?address=bob")
    assert data["total"] == npcg.RENT_PER_BLOCK


def test_pending_change_inside_confirmation_range_counts(client):
    # Pending transfer at block 15, confirmation jumps to 30: must be included.
    api(client, "post", "/api/transfer", block_no=15, new_holder="alice")
    status, res = api(client, "post", "/api/confirm", height=30)
    assert status == 200
    assert res["events_confirmed"] == 1
    _ = api(client, "get", "/api/rent?address=alice")
    _, data = api(client, "get", "/api/rent?address=alice")
    assert data["total"] == 16 * npcg.RENT_PER_BLOCK  # 15..30


def test_tenant_keeps_using_after_transfer(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    status, _ = api(client, "post", "/api/confirm", height=20)
    assert status == 200
    _, info = api(client, "get", "/api/block/15")
    assert info["holder"] == "alice"
    assert info["lease_active"] is True
    assert info["usable"] is True
    assert info["rent"] == npcg.RENT_PER_BLOCK


def test_early_termination_refunds_remainder_and_stops_rent(client):
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    status, res = api(client, "post", "/api/terminate", block_no=60,
                      tenant=npcg.TENANT)
    assert status == 200
    assert res["refund"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK

    api(client, "post", "/api/confirm", height=100)
    _, data = api(client, "get", "/api/state")
    assert len(data["refunds"]) == 1
    assert data["refunds"][0]["amount"] == (end - 60 + 1) * npcg.RENT_PER_BLOCK

    # Rent only for blocks 1..59.
    _, rent = api(client, "get", "/api/rent?address=holder-zhou")
    assert rent["total"] == 59 * npcg.RENT_PER_BLOCK

    # Tenant cannot use the item from block 60 on.
    _, info = api(client, "get", "/api/block/60")
    assert info["usable"] is False
    assert info["rent"] == 0


def test_expiry_stops_usability_and_rent(client):
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    _, info = api(client, "get", f"/api/block/{end + 1}")
    assert info["usable"] is False
    assert info["rent"] == 0


def test_claim_once(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/confirm", height=20)

    status, first = api(client, "post", "/api/claim", address="alice")
    assert status == 200, first
    assert first["amount"] == 11 * npcg.RENT_PER_BLOCK

    status, second = api(client, "post", "/api/claim", address="alice")
    assert status == 400
    assert "no confirmed unclaimed" in second["error"]


def test_claim_does_not_pay_unconfirmed(client):
    api(client, "post", "/api/transfer", block_no=10, new_holder="alice")
    api(client, "post", "/api/confirm", height=12)
    status, res = api(client, "get", "/api/rent?address=alice")
    assert res["total"] == 3 * npcg.RENT_PER_BLOCK  # 10..12 only

    status, data = api(client, "post", "/api/claim", address="alice")
    assert status == 200
    assert data["amount"] == 3 * npcg.RENT_PER_BLOCK


def test_confirmation_cannot_decrease(client):
    api(client, "post", "/api/confirm", height=20)
    status, data = api(client, "post", "/api/confirm", height=10)
    assert status == 400
    assert "decrease" in data["error"]


def test_confirm_work_scales_with_events_not_blocks(client):
    """A 200-block confirmation with 3 events creates only a few segments."""
    for b in (40, 90, 180):
        api(client, "post", "/api/transfer", block_no=b,
            new_holder=f"h{b}")
    status, res = api(client, "post", "/api/confirm", height=200)
    assert status == 200
    assert res["segments_created"] <= 4


def test_html_pages_render(client):
    assert client.get("/").status_code == 200
    assert client.get("/rent?address=holder-zhou").status_code == 200
    r = client.post("/transfer", data={"block_no": "5", "new_holder": "alice"},
                    follow_redirects=True)
    assert r.status_code == 200


# --------------------------------------------------------------------------
# Tenant handover (prepaid lease passed to another tenant)
# --------------------------------------------------------------------------

def test_handover_moves_tenancy(client):
    status, _ = api(client, "post", "/api/handover", block_no=10,
                    from_tenant=npcg.TENANT, to_tenant="tenant-meng")
    assert status == 200
    _, before = api(client, "get", "/api/block/9")
    assert before["tenant"] == npcg.TENANT
    _, at10 = api(client, "get", "/api/block/10")
    assert at10["tenant"] == "tenant-meng"
    assert at10["usable"] is True
    _, state = api(client, "get", "/api/state")
    assert state["live"]["tenant"] == "tenant-meng"


def test_handover_same_block_chain_intake_order(client):
    # Three handovers in one block: each needs the current tenant of intake.
    ok, _ = api(client, "post", "/api/handover", block_no=20,
                from_tenant=npcg.TENANT, to_tenant="t-b")
    assert ok == 200
    ok, _ = api(client, "post", "/api/handover", block_no=20,
                from_tenant="t-b", to_tenant="t-c")
    assert ok == 200
    ok, _ = api(client, "post", "/api/handover", block_no=20,
                from_tenant="t-c", to_tenant="t-d")
    assert ok == 200
    _, info = api(client, "get", "/api/block/20")
    assert info["tenant"] == "t-d"  # last intake wins within the block
    # A stale surrendering address is rejected and nothing is written.
    status, data = api(client, "post", "/api/handover", block_no=20,
                       from_tenant="t-b", to_tenant="t-x")
    assert status == 400
    assert "current tenant" in data["error"]
    _, state = api(client, "get", "/api/state")
    assert len([e for e in state["events"] if e["kind"] == "handover"]) == 3


def test_handover_rejects_non_tenant_and_duplicate_address(client):
    status, data = api(client, "post", "/api/handover", block_no=10,
                       from_tenant="impostor", to_tenant="t-b")
    assert status == 400
    assert "current tenant" in data["error"]
    status, data = api(client, "post", "/api/handover", block_no=10,
                       from_tenant=npcg.TENANT, to_tenant=npcg.TENANT)
    assert status == 400
    assert "differ" in data["error"]


def test_handover_block_frozen_after_confirmation(client):
    api(client, "post", "/api/confirm", height=15)
    status, data = api(client, "post", "/api/handover", block_no=15,
                       from_tenant=npcg.TENANT, to_tenant="t-b")
    assert status == 400
    assert "confirmed" in data["error"]


def test_termination_first_blocks_later_same_block_handover(client):
    # Termination registered first at block 30: handover at the same block is
    # turned away and the books stay as they were.
    status, _ = api(client, "post", "/api/terminate", block_no=30,
                    tenant=npcg.TENANT)
    assert status == 200
    status, data = api(client, "post", "/api/handover", block_no=30,
                       from_tenant=npcg.TENANT, to_tenant="t-b")
    assert status == 400
    assert "terminated" in data["error"]
    _, info = api(client, "get", "/api/block/30")
    assert info["usable"] is False
    assert info["tenant"] is None


def test_handover_first_terminate_must_use_new_tenant_same_block(client):
    # Handover first at block 30: only the new tenant may then terminate,
    # and the refund is booked to the address on the termination event.
    api(client, "post", "/api/handover", block_no=30,
        from_tenant=npcg.TENANT, to_tenant="t-b")
    status, data = api(client, "post", "/api/terminate", block_no=30,
                       tenant=npcg.TENANT)
    assert status == 400
    assert "current tenant" in data["error"]
    end = npcg.LEASE_START + npcg.LEASE_BLOCKS - 1
    status, res = api(client, "post", "/api/terminate", block_no=30,
                      tenant="t-b")
    assert status == 200
    assert res["refund"] == (end - 30 + 1) * npcg.RENT_PER_BLOCK
    api(client, "post", "/api/confirm", height=40)
    _, state = api(client, "get", "/api/state")
    assert len(state["refunds"]) == 1
    assert state["refunds"][0]["tenant"] == "t-b"
    assert state["refunds"][0]["amount"] == res["refund"]


def test_termination_after_cross_block_handover_refunds_new_tenant(client):
    api(client, "post", "/api/handover", block_no=25,
        from_tenant=npcg.TENANT, to_tenant="t-b")
    status, _ = api(client, "post", "/api/terminate", block_no=40,
                    tenant="t-b")
    assert status == 200
    api(client, "post", "/api/confirm", height=40)
    _, state = api(client, "get", "/api/state")
    assert state["refunds"][0]["tenant"] == "t-b"


def test_no_handover_after_termination_in_any_block(client):
    api(client, "post", "/api/terminate", block_no=30, tenant=npcg.TENANT)
    status, data = api(client, "post", "/api/handover", block_no=35,
                       from_tenant=npcg.TENANT, to_tenant="t-b")
    assert status == 400
    assert "terminated" in data["error"]


def test_handover_does_not_split_rent_segments(client):
    # Holder is constant; two handovers inside a confirmed span must leave one
    # rent segment for the holder instead of three.
    api(client, "post", "/api/handover", block_no=10,
        from_tenant=npcg.TENANT, to_tenant="t-b")
    api(client, "post", "/api/handover", block_no=20,
        from_tenant="t-b", to_tenant="t-c")
    res_status, res = api(client, "post", "/api/confirm", height=30)
    assert res_status == 200
    assert res["segments_created"] == 1
    _, rent = api(client, "get", "/api/rent?address=holder-zhou")
    assert rent["total"] == 30 * npcg.RENT_PER_BLOCK
    assert len(rent["segments"]) == 1


def test_tenant_lookup_does_not_replay_handovers(client):
    # Many handovers: tenant_at answers from the latest indexed handover.
    chain = [npcg.TENANT, "t1", "t2", "t3", "t4", "t5"]
    for i in range(1, len(chain)):
        api(client, "post", "/api/handover", block_no=10 + i,
            from_tenant=chain[i - 1], to_tenant=chain[i])
    with npcg.connect(client.application.config["DB_PATH"]) as conn:
        assert npcg.tenant_at(conn, 13) == "t3"
        assert npcg.tenant_at(conn, 100) == "t5"
        assert npcg.tenant_at(conn, 10) == npcg.TENANT


def test_handover_html_form(client):
    r = client.post("/handover", data={
        "block_no": "12",
        "from_tenant": npcg.TENANT,
        "to_tenant": "t-web",
    }, follow_redirects=True)
    assert r.status_code == 200
    assert "t-web".encode() in r.data


def test_legacy_schema_migrates_and_keeps_rows(tmp_path):
    import sqlite3
    db = tmp_path / "legacy.db"
    # Build the pre-handover schema by hand and put a row in every table.
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE, initial_holder TEXT NOT NULL);
        CREATE TABLE lease (id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL,
            tenant TEXT NOT NULL, start_block INTEGER NOT NULL,
            total_blocks INTEGER NOT NULL, rent_per_block INTEGER NOT NULL,
            prepaid_total INTEGER NOT NULL);
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,
            block_no INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('transfer','terminate')),
            new_holder TEXT, tenant TEXT,
            state TEXT NOT NULL CHECK (state IN ('pending','confirmed')),
            created_seq INTEGER NOT NULL);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE rent_segments (id INTEGER PRIMARY KEY AUTOINCREMENT,
            holder TEXT NOT NULL, first_block INTEGER NOT NULL,
            last_block INTEGER NOT NULL, per_block INTEGER NOT NULL,
            lease_id INTEGER NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
            UNIQUE(first_block));
        CREATE TABLE claims (id INTEGER PRIMARY KEY AUTOINCREMENT,
            holder TEXT NOT NULL, first_block INTEGER NOT NULL,
            last_block INTEGER NOT NULL, amount INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(holder, first_block, last_block));
        CREATE TABLE refunds (id INTEGER PRIMARY KEY AUTOINCREMENT,
            lease_id INTEGER NOT NULL, block_no INTEGER NOT NULL UNIQUE,
            tenant TEXT NOT NULL, amount INTEGER NOT NULL,
            created_at TEXT NOT NULL);
        INSERT INTO item VALUES (1, 'n', 'NPCG-0001', 'holder-zhou');
        INSERT INTO lease VALUES (1, 1, 'tenant-lin', 1, 120, 7, 840);
        INSERT INTO settings VALUES ('confirmed_height', 0);
        INSERT INTO events(block_no, kind, new_holder, tenant, state, created_seq)
            VALUES (5, 'transfer', 'alice', NULL, 'pending', 1);
        """
    )
    conn.commit()
    conn.close()

    npcg.bootstrap(str(db))
    application = npcg.create_app(str(db))
    c = application.test_client()
    # Old row survived and still drives state.
    _, info = api(c, "get", "/api/block/6")
    assert info["holder"] == "alice"
    assert info["tenant"] == npcg.TENANT
    # New handover kind is now accepted.
    status, _ = api(c, "post", "/api/handover", block_no=8,
                    from_tenant=npcg.TENANT, to_tenant="t-b")
    assert status == 200
    _, info = api(c, "get", "/api/block/8")
    assert info["tenant"] == "t-b"
