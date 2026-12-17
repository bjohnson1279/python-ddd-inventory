from datetime import date, datetime, timezone, timedelta
import pytest

from src.infrastructure.financial_models import FinancialSourceModel
from src.infrastructure.procurement_models import SupplierModel
from src.infrastructure.product.models import ProductModel
from src.infrastructure.stock_models import StockModel
from src.infrastructure.cost_models import CostLayerModel
from src.infrastructure.transfer_models import TransferModel
from src.infrastructure.serial_kit_models import SerialModel


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _create_product(client, sku: str, name: str = "Widget"):
    resp = client.post("/products/", json={
        "sku": sku, "name": name, "department": "General", "price_amount": "10.00",
    })
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def test_accounting_config_layers_valuation_and_pricing(client):
    # GET config & 403 mismatch
    assert client.get("/accounting/tenant-config/other-tenant").status_code == 403
    cfg = client.get("/accounting/tenant-config/tenant-1")
    assert cfg.status_code == 200
    assert cfg.json()["costingMethod"] == "FIFO"

    # POST config mismatch & valid change
    assert client.post("/accounting/tenant-config", json={
        "tenantId": "other-tenant", "costingMethod": "LIFO", "accountingMethod": "ACCRUAL",
    }).status_code == 403
    assert client.post("/accounting/tenant-config", json={
        "tenantId": "tenant-1", "costingMethod": "FIFO", "accountingMethod": "INVALID",
    }).status_code == 422

    saved = client.post("/accounting/tenant-config", json={
        "tenantId": "tenant-1", "costingMethod": "WAC", "accountingMethod": "ACCRUAL",
    })
    assert saved.status_code == 200
    assert saved.json()["costingMethod"] == "WAC"

    # Switch back to FIFO before adding stock
    assert client.post("/accounting/tenant-config", json={
        "tenantId": "tenant-1", "costingMethod": "FIFO", "accountingMethod": "ACCRUAL",
    }).status_code == 200

    prod = _create_product(client, "SKU-VAL-1", "Valuation Widget")
    prod_id = prod["id"]

    # Receive priced stock (2 layers with different unit costs & expirations)
    r1 = client.post("/inventory/receive", json={
        "sku": "SKU-VAL-1", "locationId": "LOC-1", "quantity": 10,
        "unitCostCents": 1000, "mutationId": "m-val-1", "expirationDate": "2027-06-01T00:00:00Z",
    })
    assert r1.status_code in (200, 201), r1.text
    r2 = client.post("/inventory/receive", json={
        "sku": "SKU-VAL-1", "locationId": "LOC-1", "quantity": 5,
        "unitCostCents": 2000, "mutationId": "m-val-2", "expirationDate": "2027-01-01T00:00:00Z",
    })
    assert r2.status_code in (200, 201), r2.text

    # Cannot change costing method while stock is on hand
    assert client.post("/accounting/tenant-config", json={
        "tenantId": "tenant-1", "costingMethod": "LIFO", "accountingMethod": "ACCRUAL",
    }).status_code == 409

    # GET cost-layers with filters
    all_layers = client.get("/accounting/cost-layers", params={"sku": "SKU-VAL-1", "locationId": "LOC-1"})
    assert all_layers.status_code == 200
    assert len(all_layers.json()) == 2

    # Valuation report: matching method ok, mismatched method -> 409
    rep = client.get("/accounting/valuation-report", params={"locationId": "LOC-1"})
    assert rep.status_code == 200
    assert rep.json()[0]["totalValueCents"] == 20000
    assert client.get("/accounting/valuation-report", params={"method": "LIFO"}).status_code == 409

    # Single-variant valuation: 404, 400 insufficient, partial FIFO/LIFO/FEFO/WAC
    assert client.get("/accounting/valuation/missing-id").status_code == 404
    assert client.get(f"/accounting/valuation/{prod_id}", params={"quantity": 99}).status_code == 400

    v_fifo = client.get(f"/accounting/valuation/{prod_id}", params={"quantity": 5, "method": "FIFO"})
    assert v_fifo.status_code == 200 and v_fifo.json()["totalCostCents"] == 5000
    v_lifo = client.get(f"/accounting/valuation/{prod_id}", params={"quantity": 5, "method": "LIFO"})
    assert v_lifo.status_code == 200 and v_lifo.json()["totalCostCents"] == 10000
    v_fefo = client.get(f"/accounting/valuation/{prod_id}", params={"quantity": 5, "method": "FEFO"})
    assert v_fefo.status_code == 200 and v_fefo.json()["totalCostCents"] == 10000
    v_wac = client.get(f"/accounting/valuation/{prod_id}", params={"quantity": 6, "method": "WAC"})
    assert v_wac.status_code == 200 and v_wac.json()["totalCostCents"] == 8000

    # Price an unpriced cost layer + idempotent replay + conflict + already priced 409 + 404
    r_unpriced = client.post("/inventory/receive", json={
        "sku": "SKU-VAL-1", "locationId": "LOC-2", "quantity": 4, "mutationId": "m-val-unpriced",
    })
    assert r_unpriced.status_code in (200, 201), r_unpriced.text
    loc2_layers = client.get("/accounting/cost-layers", params={"sku": "SKU-VAL-1", "locationId": "LOC-2"}).json()
    unpriced_id = loc2_layers[0]["id"]
    assert loc2_layers[0]["costStatus"] == "UNPRICED"

    # Valuation report fails with 409 while unpriced stock exists
    assert client.get("/accounting/valuation-report").status_code == 409

    assert client.post("/accounting/cost-layers/missing-layer/price", json={
        "unitCostCents": 500, "mutationId": "m-price-404",
    }).status_code == 404

    priced = client.post(f"/accounting/cost-layers/{unpriced_id}/price", json={
        "unitCostCents": 1500, "mutationId": "m-price-1",
    })
    assert priced.status_code == 200
    assert priced.json()["unitCostCents"] == 1500

    # Idempotent replay returns same result
    replay = client.post(f"/accounting/cost-layers/{unpriced_id}/price", json={
        "unitCostCents": 1500, "mutationId": "m-price-1",
    })
    assert replay.status_code == 200 and replay.json() == priced.json()

    # Conflicting replay -> 409
    assert client.post(f"/accounting/cost-layers/{unpriced_id}/price", json={
        "unitCostCents": 9999, "mutationId": "m-price-1",
    }).status_code == 409

    # Already priced layer -> 409
    assert client.post(f"/accounting/cost-layers/{unpriced_id}/price", json={
        "unitCostCents": 1500, "mutationId": "m-price-2",
    }).status_code == 409


@pytest.mark.asyncio
async def test_financial_full_lifecycle_journals_documents_settlements_and_reports(client, db_session):
    today = _today()

    # Pre-activation guards
    assert client.get("/accounting/financial/status").json()["active"] is False
    assert client.get("/accounting/trial-balance").status_code == 409
    assert client.get("/accounting/financial/reconciliation").status_code == 409
    assert client.get("/accounting/chart-of-accounts").status_code == 200
    assert client.get("/accounting/journals/missing").status_code == 404
    assert client.get("/accounting/sources/missing").status_code == 404
    assert client.get("/accounting/documents/missing").status_code == 404

    # Seed priced product + opening stock
    _create_product(client, "SKU-FIN-1", "Financial Widget")
    assert client.post("/inventory/receive", json={
        "sku": "SKU-FIN-1", "locationId": "LOC-1", "quantity": 10,
        "unitCostCents": 1000, "mutationId": "m-fin-open",
    }).status_code in (200, 201)

    preview = client.get("/accounting/financial/opening-preview")
    assert preview.status_code == 200
    assert preview.json()["onHandValueCents"] == 10000
    assert preview.json()["complete"] is True

    # Activate accounting
    act = client.post("/accounting/financial/activate", json={
        "mutationId": "m-fin-act", "reason": "Go live", "expectedVersion": 0,
    })
    assert act.status_code == 200, act.text
    assert act.json()["active"] is True
    assert act.json()["openingJournalId"] is not None

    # Idempotent replay of activate
    assert client.post("/accounting/financial/activate", json={
        "mutationId": "m-fin-act", "reason": "Go live", "expectedVersion": 0,
    }).status_code == 200

    # Conflicting mutation ID -> 409
    assert client.post("/accounting/financial/activate", json={
        "mutationId": "m-fin-act", "reason": "Different reason", "expectedVersion": 0,
    }).status_code == 409

    # Double activate -> 409
    assert client.post("/accounting/financial/activate", json={
        "mutationId": "m-fin-act-2", "reason": "Again", "expectedVersion": 1,
    }).status_code == 409

    # Accounting method is now pinned -> 409
    assert client.post("/accounting/tenant-config", json={
        "tenantId": "tenant-1", "costingMethod": "FIFO", "accountingMethod": "CASH",
    }).status_code == 409

    # Manual journal + wrong method 409 + get + reverse + double reverse 409 + non-manual reverse 409
    assert client.post("/accounting/journals", json={
        "mutationId": "m-j-bad", "reason": "Wrong method", "description": "Cash",
        "date": today, "method": "CASH",
        "lines": [
            {"accountCode": "1000", "amountCents": 500, "type": "debit"},
            {"accountCode": "3000", "amountCents": 500, "type": "credit"},
        ],
    }).status_code == 409

    j_resp = client.post("/accounting/journals", json={
        "mutationId": "m-j-1", "reason": "Capital injection", "description": "Owner capital",
        "date": today, "method": "ACCRUAL", "referenceId": "CAP-1",
        "lines": [
            {"accountCode": "1000", "amountCents": 50000, "type": "debit", "memo": "Cash in"},
            {"accountCode": "3000", "amountCents": 50000, "type": "credit", "memo": "Equity"},
        ],
    })
    assert j_resp.status_code == 201, j_resp.text
    j_id = j_resp.json()["id"]
    assert client.get(f"/accounting/journals/{j_id}").status_code == 200
    assert len(client.get("/accounting/journals").json()) >= 2

    # Cannot reverse opening journal (non-MANUAL)
    opening_id = act.json()["openingJournalId"]
    assert client.post(f"/accounting/journals/{opening_id}/reverse", json={
        "mutationId": "m-rev-open", "reason": "No", "date": today,
    }).status_code == 409

    # Reverse manual journal
    rev = client.post(f"/accounting/journals/{j_id}/reverse", json={
        "mutationId": "m-rev-1", "reason": "Undo", "date": today,
    })
    assert rev.status_code == 201, rev.text

    # Double reverse -> 409
    assert client.post(f"/accounting/journals/{j_id}/reverse", json={
        "mutationId": "m-rev-2", "reason": "Undo again", "date": today,
    }).status_code == 409

    # Create a SALE source via stock dispatch, then Commercial Document (SALE) + settle
    disp = client.post("/inventory/dispatch", json={
        "sku": "SKU-FIN-1", "locationId": "LOC-1", "quantity": 2, "mutationId": "m-fin-sale-1",
    })
    assert disp.status_code in (200, 201), disp.text

    sources = client.get("/accounting/sources").json()
    sale_src = next(s for s in sources if s["kind"] == "SALE")
    assert client.get(f"/accounting/sources/{sale_src['id']}").status_code == 200

    # Sales document rejects supplierId
    assert client.post("/accounting/documents", json={
        "mutationId": "m-doc-badsup", "reason": "Sale", "kind": "SALE",
        "date": today, "reference": "INV-BAD", "counterparty": "Alice",
        "supplierId": "sup-1", "amountCents": 5000, "sourceIds": [sale_src["id"]],
    }).status_code == 400

    # Duplicate sourceIds rejected
    assert client.post("/accounting/documents", json={
        "mutationId": "m-doc-dup", "reason": "Sale", "kind": "SALE",
        "date": today, "reference": "INV-DUP", "counterparty": "Alice",
        "amountCents": 5000, "sourceIds": [sale_src["id"], sale_src["id"]],
    }).status_code == 400

    sale_doc = client.post("/accounting/documents", json={
        "mutationId": "m-doc-sale-1", "reason": "Invoice customer", "kind": "SALE",
        "date": today, "reference": "INV-100", "counterparty": "Alice",
        "amountCents": 5000, "sourceIds": [sale_src["id"]],
    })
    assert sale_doc.status_code == 201, sale_doc.text
    doc_id = sale_doc.json()["id"]
    assert client.get(f"/accounting/documents/{doc_id}").status_code == 200
    assert len(client.get("/accounting/documents").json()) == 1

    # Re-assigning same source -> 409
    assert client.post("/accounting/documents", json={
        "mutationId": "m-doc-sale-2", "reason": "Dup link", "kind": "SALE",
        "date": today, "reference": "INV-101", "counterparty": "Alice",
        "amountCents": 5000, "sourceIds": [sale_src["id"]],
    }).status_code == 409

    # Settle sale document (overpay -> 409, exact -> 200)
    assert client.post(f"/accounting/documents/{doc_id}/settle", json={
        "mutationId": "m-settle-over", "reason": "Overpay", "expectedVersion": 0,
        "reference": "PAY-OVER", "amountCents": 9999, "date": today,
    }).status_code == 409

    settled = client.post(f"/accounting/documents/{doc_id}/settle", json={
        "mutationId": "m-settle-1", "reason": "Paid", "expectedVersion": 0,
        "reference": "PAY-1", "amountCents": 5000, "date": today,
    })
    assert settled.status_code == 200, settled.text
    assert settled.json()["status"] == "SETTLED"

    # Refund without credit -> 400
    assert client.post(f"/accounting/documents/{doc_id}/refund", json={
        "mutationId": "m-ref-nocred", "reason": "No credit", "expectedVersion": 1,
        "reference": "REF-0", "amountCents": 500, "date": today,
    }).status_code == 400

    # Create an UNPRICED receipt source and resolve it, then link a PURCHASE document
    sup = SupplierModel(id="sup-fin-1", tenant_id="tenant-1", name="Acme", email="a@acme.test", lead_time_days=3, is_active=True, version=0)
    db_session.add(sup)
    unpriced_src = FinancialSourceModel(
        movement_id="mov-unpriced-rec", tenant_id="tenant-1", kind="RECEIPT",
        status="UNPRICED", date=date.fromisoformat(today), amount_cents=None,
        version=0, facts={"result": {}},
    )
    db_session.add(unpriced_src)
    await db_session.commit()

    # Resolve with non-positive 2100 liability -> 400
    assert client.post("/accounting/sources/mov-unpriced-rec/resolve", json={
        "mutationId": "m-res-bad", "reason": "Bad", "expectedVersion": 0,
        "date": today, "referenceId": "RES-0",
        "lines": [
            {"accountCode": "1200", "amountCents": 3000, "type": "debit"},
            {"accountCode": "1000", "amountCents": 3000, "type": "credit"},
        ],
    }).status_code == 400

    resolved = client.post("/accounting/sources/mov-unpriced-rec/resolve", json={
        "mutationId": "m-res-1", "reason": "Price receipt", "expectedVersion": 0,
        "date": today, "referenceId": "RES-1",
        "lines": [
            {"accountCode": "1200", "amountCents": 3000, "type": "debit"},
            {"accountCode": "2100", "amountCents": 3000, "type": "credit"},
        ],
    })
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "RESOLVED"

    # Purchase document matching resolved receipt
    purch = client.post("/accounting/documents", json={
        "mutationId": "m-doc-purch-1", "reason": "Vendor bill", "kind": "PURCHASE",
        "date": today, "reference": "BILL-1", "counterparty": "Acme",
        "supplierId": "sup-fin-1", "amountCents": 3000, "sourceIds": ["mov-unpriced-rec"],
    })
    assert purch.status_code == 201, purch.text

    # Financial reports & general ledger & reconciliation
    tb = client.get("/accounting/trial-balance", params={"asOf": today})
    assert tb.status_code == 200 and tb.json()["isBalanced"] is True

    inc = client.get("/accounting/income-statement", params={"fromDate": today, "toDate": today})
    assert inc.status_code == 200 and inc.json()["revenueCents"] == 5000

    bs = client.get("/accounting/balance-sheet", params={"asOf": today})
    assert bs.status_code == 200 and bs.json()["isBalanced"] is True

    gl = client.get("/accounting/general-ledger", params={"accountCode": "1000", "fromDate": today, "toDate": today})
    assert gl.status_code == 200 and gl.json()["totalLines"] >= 1
    assert client.get("/accounting/general-ledger", params={"accountCode": "9999"}).status_code == 400

    rec = client.get("/accounting/financial/reconciliation")
    assert rec.status_code == 200

    # Close period fails for today (not completed day)
    cur_ver = client.get("/accounting/financial/status").json()["version"]
    assert client.post("/accounting/financial/close-period", json={
        "mutationId": "m-close-today", "reason": "Too early", "expectedVersion": cur_ver, "closedThrough": today,
    }).status_code == 400
