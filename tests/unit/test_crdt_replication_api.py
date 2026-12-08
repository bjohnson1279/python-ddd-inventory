from __future__ import annotations


def test_crdt_increment_decrement_merge_and_readback(client):
    # Missing state -> 404
    assert client.get("/crdt/state/SKU-CRDT-1/loc-1").status_code == 404

    # Local us-east increment (+20)
    r_inc = client.post(
        "/crdt/increment",
        json={"sku": "SKU-CRDT-1", "locationId": "loc-1", "regionId": "us-east", "amount": 20},
    )
    assert r_inc.status_code == 200
    assert r_inc.json()["value"] == 20
    assert r_inc.json()["increments"] == {"us-east": 20}

    # Local us-east decrement (-5 -> 15)
    r_dec = client.post(
        "/crdt/decrement",
        json={"sku": "SKU-CRDT-1", "locationId": "loc-1", "regionId": "us-east", "amount": 5},
    )
    assert r_dec.status_code == 200
    assert r_dec.json()["value"] == 15
    assert r_dec.json()["decrements"] == {"us-east": 5}

    # Merge remote eu-west replica (+12, -2) + stale us-east (+10) -> max keeps us-east=20, adds eu-west
    r_merge = client.post(
        "/crdt/merge",
        json={
            "sku": "SKU-CRDT-1",
            "locationId": "loc-1",
            "increments": {"us-east": 10, "eu-west": 12},
            "decrements": {"eu-west": 2},
        },
    )
    assert r_merge.status_code == 200
    merged = r_merge.json()
    assert merged["increments"] == {"us-east": 20, "eu-west": 12}
    assert merged["decrements"] == {"us-east": 5, "eu-west": 2}
    assert merged["value"] == 25  # (20+12) - (5+2)

    # Idempotent re-merge produces identical converged value
    r_merge2 = client.post(
        "/crdt/merge",
        json={
            "sku": "SKU-CRDT-1",
            "locationId": "loc-1",
            "increments": {"us-east": 10, "eu-west": 12},
            "decrements": {"eu-west": 2},
        },
    )
    assert r_merge2.status_code == 200
    assert r_merge2.json()["value"] == 25

    # Negative remote counter rejected -> 400
    r_bad = client.post(
        "/crdt/merge",
        json={
            "sku": "SKU-CRDT-1",
            "locationId": "loc-1",
            "increments": {"ap-south": -3},
            "decrements": {},
        },
    )
    assert r_bad.status_code == 400

    # Read single state & list states
    r_get = client.get("/crdt/state/SKU-CRDT-1/loc-1")
    assert r_get.status_code == 200
    assert r_get.json()["value"] == 25

    r_list = client.get("/crdt/states")
    assert r_list.status_code == 200
    assert len(r_list.json()["states"]) == 1
    assert r_list.json()["states"][0]["sku"] == "SKU-CRDT-1"
