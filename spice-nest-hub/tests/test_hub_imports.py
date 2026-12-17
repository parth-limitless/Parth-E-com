import gc
import io
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd
import pytest

import app
import sku_cleaner
from inventory import prepare_inventory


@pytest.fixture()
def clients(tmp_path, monkeypatch):
    database = str(tmp_path / "test.db")
    monkeypatch.setattr(app, "DB", database)
    monkeypatch.setattr(sku_cleaner, "clean_by_rules", lambda *args: "Garlic Pickle - 200g")
    prepare_inventory(database)
    app.init()
    admin = app.app.test_client()
    assert admin.post("/admin-uploads", data={"pin": "test-admin"}).status_code == 302
    yield admin, app.app.test_client()
    gc.collect()


def sheet(client, endpoint, rows):
    f = io.BytesIO()
    pd.DataFrame(rows).to_excel(f, index=False)
    f.seek(0)
    res = client.post("/api/flipkart/" + endpoint, data={"file": (f, "test.xlsx")})
    assert res.status_code == 200, res.data
    return res.json


def seller(client, skus):
    return sheet(client, "upload-seller-xls", [
        {"Seller SKU Id": sku, "Listing ID": "L"+sku, "Listing Status": "Active",
         "Product Title": "Garlic", "MRP": 350, "Your Selling Price": 300, "Bank Settlement": 245}
        for sku in skus
    ])


def amazon(client, skus):
    rows = "sku\tasin\tquantity\tprice\n" + "".join(f"{s}\tASIN{s}\t17\t188\n" for s in skus)
    return client.post("/api/amazon/upload-inventory-txt", data={
        "file": (io.BytesIO(rows.encode()), "inventory.txt")
    }).json


@pytest.mark.parametrize("upload", [amazon, seller])
def test_membership(clients, upload):
    admin, public = clients
    for skus, expected in [("AB", (2, 0)), ("A", (0, 1)), ("A", (0, 0)), ("AB", (1, 0))]:
        result = upload(admin, skus)["sku_summary"]
        assert (result["added_count"], result["missing_count"]) == expected
        row = public.get("/api/compare").json["items"][0]
        assert len(row["flipkart"] + row["amazon"]) == len(skus)


def test_public_snapshot_and_promo(clients, tmp_path, monkeypatch):
    admin, public = clients
    seller(admin, "A")
    amazon(admin, "B")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from export_price_hub import export_price_hub_dashboard

    for value in [151, None]:
        sheet(admin, "upload-promo-xls", [{"Listing ID": "LA", "SKU ID": "A",
              "New Final Price": value, "New Settlement": 131 if value else None}])
        row = public.get("/api/compare").json["items"][0]
        assert row["flipkart"][0]["new_final_price"] == value
        assert row["lowest_price"] == (value or 188)
        snapshot = export_price_hub_dashboard(tmp_path).read_text(encoding="utf-8")
        assert "/admin-uploads" not in snapshot and "/static/" not in snapshot
        for page in [public.get("/").get_data(as_text=True), snapshot]:
            assert "₹245" in page and ">17</b>" in page and "Garlic" in page
            assert ("₹131" in page) == bool(value)
            assert "Price history" in page and "filterCompare()" in page


def test_authorization_and_meesho_history(clients):
    admin, public = clients
    api = "/api/meesho/upload-json"
    for url in [api, "/api/flipkart/sku-map/resolve", "/api/amazon/upload-inventory-txt",
                "/sku/delete/1", "/api/sync_to_github", "/api/meesho/clear-catalog"]:
        assert public.post(url).status_code == 403
    assert public.post("/admin-uploads", data={"pin": "1234"}).status_code != 302
    token = {"Authorization": "Bearer test-runner"}
    assert public.post("/sku/delete/1", headers=token).status_code == 403
    with closing(sqlite3.connect(app.DB)) as conn:
        conn.executemany("INSERT INTO links VALUES (?, 'Meesho', ?)",
                         [(1, "https://www.meesho.com/item/p/a"), (2, "https://www.meesho.com/p/ab?x=1")])
        conn.commit()
        rows = [{"id": k, "name": "Garlic", "price": p} for k,p in [("a", 121), ("ab", 150)]]
        res = public.post(api, json=rows, headers=token)
        assert res.status_code == 200, res.data
        assert conn.execute("SELECT sku_id, price FROM prices ORDER BY sku_id").fetchall() == [(1,121),(2,150)]
        assert admin.post(api, json=rows[:1]).status_code == 200
        active = "SELECT count(*) FROM meesho_public_catalog WHERE in_stock=1"
        assert conn.execute(active).fetchone()[0] == 2
        assert admin.post(api, json={"complete_snapshot": True, "products": rows[:1]}).status_code == 200
        assert conn.execute(active).fetchone()[0] == 1


def test_upgrade_preserves_listings_and_backup(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("CREATE TABLE amazon_seller_listings(sku TEXT); INSERT INTO amazon_seller_listings VALUES ('A');")
        prepare_inventory(path)
        prepare_inventory(path)
        assert conn.execute("SELECT sku, is_current FROM amazon_seller_listings").fetchall() == [("A",1)]
    assert len(list(tmp_path.glob("output/backups/*.db"))) == 1


def test_runner_authentication(monkeypatch):
    import daily_console_runner as runner
    import requests
    from unittest.mock import Mock

    post = Mock()
    post.return_value.json.return_value = {"status": "SUCCESS"}
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(runner, "HUB_BASE", "https://hub.example")
    runner.post_to_hub("/api/amazon/upload-json", [{"asin": "EXAMPLE"}])
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer test-runner"}
    assert post.call_args.kwargs["allow_redirects"] is False
    monkeypatch.setattr(runner, "HUB_BASE", "http://hub.example")
    with pytest.raises(ValueError):
        runner.post_to_hub("/api/amazon/upload-json", [])
    assert post.call_count == 1


def test_blank_inventory_preserves_last_successful_report(clients):
    admin, public = clients
    amazon(admin, "A")
    assert amazon(admin, "")["status"] == "ERROR"
    assert public.get("/api/compare").json["items"][0]["amazon"][0]["sku"] == "A"


def test_employee_visibility_and_lock(clients, monkeypatch):
    admin, employee = clients
    monkeypatch.setenv("GEMINI_API_KEY", "")
    seller(admin, "A")
    amazon(admin, "B")
    for path, search, value, control in [
        ("/flipkart-seller", "sellerXlsSearch", "Bank Settlement", "Upload Discount Excel"),
        ("/amazon-seller", "azSellerSearch", "Quantity", "Upload Inventory Report"),
    ]:
        for client in (admin, employee):
            response = client.get(path)
            assert response.status_code == 200
            page = response.get_data(as_text=True)
            assert search in page and value in page
            for label in ("Last Upload", "New Added", "Missing from", control, "/sku-map/export", 'type="file"'):
                assert (label in page) == (client is admin), label
            assert response.cache_control.no_store
    for path, control in [("/price-hub", "Upload CSV"), ("/clv", "Export Analysis CSV"),
                          ("/monitor", "Recent Automation"), ("/admin-uploads", "Upload Flipkart Seller")]:
        for client in (admin, employee):
            response = client.get(path)
            assert response.status_code == 200
            page = response.get_data(as_text=True)
            assert "{% if is_admin" not in page
            assert (control in page) == (client is admin)
    assert admin.get("/admin-logout").status_code == 302
    assert b"Last Upload" not in admin.get("/flipkart-seller").data
    assert admin.get("/api/flipkart/sku-map/export").status_code == 403


def test_employee_cannot_use_download_urls(clients):
    admin, employee = clients
    for path in ("/export.csv", "/clv/export", "/api/flipkart/sku-map/export?format=json",
                 "/api/amazon/sku-map/export", "/flipkart/export", "/download/meesho-tracker-excel",
                 "/download/flipkart-catalog-json", "/flipkart_catalog.json", "/meesho_catalog.json",
                 "/download/meesho-catalog-json", "/meesho/export", "/api/buyer-monitor/export-csv",
                 "/api/buyer-monitor/product/1/export-history-csv", "/api/bot/progress"):
        assert employee.get(path).status_code == 403, path
        assert employee.head(path).status_code == 403, path
    assert admin.get("/export.csv").status_code == 200
    with employee.session_transaction() as sess:
        sess.update(user_id=1, username="employee", role="Analyst")
    assert employee.get("/api/imports/template/inventory").status_code == 403
    assert employee.post("/api/imports/inventory").status_code == 403
    assert employee.get("/api/reports/ceo?format=xlsx").status_code == 403
    assert employee.get("/api/reports/ceo?format=pdf").status_code == 403


def test_real_settlement_and_missing_values(clients):
    admin, public = clients
    sheet(admin, "upload-seller-xls", [
        {"Seller SKU Id": sku, "Listing ID": "L"+sku, "Listing Status": "Active",
         "Product Title": "Garlic", "MRP": 350, "Your Selling Price": 300,
         "Bank Settlement": settlement}
        for sku, settlement in [("A", 91.1282), ("B", 0), ("C", None)]
    ])
    for client in clients:
        page = client.get("/flipkart-seller").get_data(as_text=True)
        assert "₹91.1282" in page and "₹0" in page and 'data-amount=""' in page
    with sqlite3.connect(app.DB) as conn:
        assert conn.execute("SELECT bank_settlement FROM flipkart_seller_listings ORDER BY seller_sku_id").fetchall() == [(91.1282,), (0,), (None,)]
    assert admin.post("/api/clv/seed").status_code == 404


def test_unconfigured_sync_preserves_real_orders(clients, monkeypatch):
    import flipkart_tracker as tracker
    monkeypatch.setattr(tracker.FlipkartSellerClient, "is_configured", lambda self: False)
    assert not tracker.sync_flipkart_orders(app.DB)["success"]
    with sqlite3.connect(app.DB) as conn:
        assert not conn.execute("SELECT * FROM sku_costs").fetchall()
        conn.executemany("""
            INSERT INTO flipkart_orders(order_item_id,order_id,order_date,fsn,sku,quantity,
                selling_price,total_revenue,shipment_status,tracking_id,last_synced_at)
            VALUES (?, 'order', '2026-01-01', ?, 'sku', 1, 39, 39, 'SHIPPED', 'FMPC123', CURRENT_TIMESTAMP)
        """, [("FK-ITEM-50001", "SPICE123"), ("FK-ITEM-50002", "GENUINE")])
    data = tracker.get_flipkart_dashboard_analytics(app.DB)
    assert data["kpis"]["total_orders"] == 1
    assert data["recent_orders"][0]["fsn"] == "GENUINE"


def test_persistent_hub_navigation(clients):
    from bs4 import BeautifulSoup

    admin, employee = clients
    links = ["/", "/flipkart-seller", "/meesho-catalog", "/amazon-seller", "/jiomart-catalog", "/price-hub", "/admin-uploads"]
    for client in (employee, admin):
        for path in links + ["/compare", "/monitor", "/clv"]:
            page = BeautifulSoup(client.get(path).data, "html.parser")
            nav, = page.select("nav.hub-nav")
            assert [a["href"] for a in nav.select("a")] == links + (["/admin-logout"] if client is admin else [])
            current = [a["href"] for a in nav.select('[aria-current="page"]')]
            expected = "/" if path == "/compare" else path
            assert current == ([expected] if expected in links else [])


def test_jiomart_import_mapping_and_price_history(clients):
    import json

    admin, employee = clients
    upload = "/api/jiomart/upload-json"
    mapping = "/api/jiomart/sku-map/resolve"
    a = {"product_id": "J1", "name": "Garlic Pickle", "price": 120,
         "mrp": 0, "in_stock": True, "product_url": "https://www.jiomart.com/p/j1"}
    b = {"product_id": "J2", "name": "Other Pickle", "price": 140, "in_stock": False}
    assert b"No verified JioMart products" in employee.get("/jiomart-catalog").data
    assert employee.post(upload, json=[a]).status_code == 403
    assert employee.post(mapping, data={"product_id": "J1", "clean_sku": "Garlic Pickle - 200g"}).status_code == 403
    payload = io.BytesIO(json.dumps({"catalog": [a, b]}).encode("utf-8-sig"))
    result = admin.post(upload, data={"file": (payload, "jiomart.json")})
    assert result.json["sku_summary"] == {"added": 2, "updated": 0, "pending_mapping": 2}
    assert not employee.get("/api/compare").json["items"]
    seller(admin, "A")
    amazon(admin, "B")
    assert admin.post("/api/meesho/upload-json", json=[{
        "product_id": "M1", "name": "Garlic Pickle", "price": 210
    }]).status_code == 200
    assert admin.post(mapping, data={"product_id": "J1", "clean_sku": "Garlic Pickle - 200g"}).status_code == 303
    a["price"] = 0
    result = admin.post(upload, json=[a])
    assert result.json["sku_summary"] == {"added": 0, "updated": 1, "pending_mapping": 0}
    assert admin.post(upload, json=[a, a]).status_code == 400
    assert admin.post(upload, data={"file": (io.BytesIO(b"not JSON"), "bad.json")}).status_code == 400
    assert admin.post(upload, json=[{**a, "price": 99}, {**b, "price": -1}]).status_code == 400
    item = employee.get("/api/compare").json["items"][0]
    assert (item["platforms_count"], item["lowest_platform"], item["lowest_price"], item["spread"]) == (4, "JioMart", 0, 300)
    assert [price for _, price in item["jiomart"][0]["history"]] == [0, 120]
    assert b"Other Pickle" in employee.get("/jiomart-catalog").data
    assert b"/api/jiomart/sku-map/resolve" not in employee.get("/jiomart-catalog").data
    assert b"Upload JioMart JSON" in admin.get("/admin-uploads").data
    with sqlite3.connect(app.DB) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='amazon_snapshots'").fetchone():
            assert conn.execute("SELECT 1 FROM amazon_snapshots WHERE product_id IN ('J1','J2')").fetchone() is None
