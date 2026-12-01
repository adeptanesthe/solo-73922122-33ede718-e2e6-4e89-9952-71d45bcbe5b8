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
