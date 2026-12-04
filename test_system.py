"""
Comprehensive Integration Test Suite for Seoul Station Stock Management
"""
import datetime
import json
from app import app
import database


def run_tests():
    client = app.test_client()
    db = database.get_db()

    # Start from a completely zeroed clean slate
    database.reset_all_stock(db)
    db.execute("DELETE FROM users WHERE email = 'usman@seoulstation.com'")
    db.execute("DELETE FROM stock_levels WHERE product_id IN (SELECT id FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY')")
    db.execute("DELETE FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'")
    db.commit()

    print("--- 1. Admin Login & Clean Zero Initial State ---")
    res = client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    assert res.status_code == 200
    assert b'Admin Overview' in res.data
    print("✓ Admin logged in successfully")

    # Verify Main Warehouse cannot dispatch when stock is 0 (no unlimited Main Warehouse)
    res = client.post('/admin/transfer', data={
        'product_id': 1,
        'from_location': 'main_warehouse',
        'to_location': 'branch_warehouse',
        'quantity': 10
    }, follow_redirects=True)
    assert b'Insufficient stock' in res.data
    print("✓ Main Warehouse enforces finite stock (rejects transfer when 0)")

    print("--- 2. Add Main Warehouse Stock with Mandatory Expiry Date ---")
    # Missing expiry date must be rejected
    res = client.post('/admin/products/add-stock', data={
        'product_id': 1,
        'quantity': 100,
        'expiry_date': ''
    }, follow_redirects=True)
    assert b'Expiry date is mandatory' in res.data

    near_expiry = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
    res = client.post('/admin/products/add-stock', data={
        'product_id': 1,
        'quantity': 100,
        'expiry_date': near_expiry,
        'notes': 'Batch A'
    }, follow_redirects=True)
    assert b'Added 100 units' in res.data

    # Also add stock for product 2 with far expiry
    far_expiry = (datetime.date.today() + datetime.timedelta(days=90)).isoformat()
    client.post('/admin/products/add-stock', data={
        'product_id': 2,
        'quantity': 50,
        'expiry_date': far_expiry
    }, follow_redirects=True)
    print("✓ Main Warehouse stock-in with mandatory expiry date works")

    # Check Admin near-expiry notification
    res = client.get('/admin/notifications')
    assert res.status_code == 200
    assert b'Expires in 5 day' in res.data
    assert b'ROSE CARBONARA' in res.data
    print("✓ Admin receives near-expiry alert for product expiring in 5 days")

    print("--- 3. Create Staff Account & Security Check ---")
    res = client.post('/admin/users/add', data={
        'name': 'Branch Staff Usman',
        'email': 'usman@seoulstation.com',
        'password': 'password123',
        'role': 'user'
    }, follow_redirects=True)
    assert res.status_code == 200
    print("✓ Staff account created")

    client.get('/logout')
    res = client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    assert res.status_code == 200
    assert b'Branch Staff Dashboard' in res.data
    print("✓ Staff logged in")

    res = client.get('/admin/dashboard', follow_redirects=True)
    assert b'Unauthorized' in res.data
    assert b'Branch Staff Dashboard' in res.data
    print("✓ Security Check: Staff blocked from secret admin portal")

    print("--- 4. Stock Transfer: Main -> Branch ---")
    client.get('/logout')
    client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    res = client.post('/admin/transfer', data={
        'product_id': 1,
        'from_location': 'main_warehouse',
        'to_location': 'branch_warehouse',
        'quantity': 30,
        'notes': 'Morning 30 pieces dispatch'
    }, follow_redirects=True)
    assert res.status_code == 200

    row = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 1 AND location = 'main_warehouse'").fetchone()
    assert row['quantity'] == 70
    t = db.execute("SELECT * FROM stock_transfers WHERE product_id = 1 AND status = 'pending'").fetchone()
    assert t is not None
    transfer_id = t['id']
    print(f"✓ Admin dispatched 30 units (Main: 100 -> 70, Transfer #{transfer_id} Pending)")

    print("--- 5. Staff Receives Stock & Moves Branch -> Floor ---")
    client.get('/logout')
    client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    res = client.get('/user/dashboard')
    assert b'Deliveries Dispatched from Main Warehouse' in res.data

    res = client.post(f'/user/receive/{transfer_id}', data={
        'action': 'received',
        'notes': 'Checked and received 30 pieces'
    }, follow_redirects=True)
    assert res.status_code == 200
    b_stock = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 1 AND location = 'branch_warehouse'").fetchone()
    assert b_stock['quantity'] == 30
    print("✓ Staff marked 'Received'. Branch warehouse now has 30 units")

    # Staff moves 10 units from Branch Warehouse -> Shop Floor
    res = client.post('/user/transfer', data={
        'product_id': 1,
        'quantity': 10,
        'notes': 'Morning floor refill'
    }, follow_redirects=True)
    assert res.status_code == 200
    assert b'Moved 10 units' in res.data
    b_after = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 1 AND location = 'branch_warehouse'").fetchone()
    f_after = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 1 AND location = 'floor'").fetchone()
    assert b_after['quantity'] == 20
    assert f_after['quantity'] == 10
    print("✓ Staff transferred Branch -> Floor (Branch: 30 -> 20, Floor: 0 -> 10)")

    # Staff cannot move more than Branch stock
    res = client.post('/user/transfer', data={
        'product_id': 1,
        'quantity': 99
    }, follow_redirects=True)
    assert b'Insufficient Branch Warehouse stock' in res.data
    print("✓ Staff Branch -> Floor rejects insufficient stock cleanly")

    print("--- 6. 'Not Received' Alert Flow ---")
    client.get('/logout')
    client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    client.post('/admin/transfer', data={
        'product_id': 2,
        'from_location': 'main_warehouse',
        'to_location': 'branch_warehouse',
        'quantity': 10,
        'notes': 'Carbonara 10 units'
    }, follow_redirects=True)

    t2 = db.execute("SELECT * FROM stock_transfers WHERE product_id = 2 AND status = 'pending'").fetchone()
    client.get('/logout')
    client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)

    res = client.post(f'/user/receive/{t2["id"]}', data={
        'action': 'not_received',
        'notes': 'Package was torn and completely empty!'
    }, follow_redirects=True)
    assert res.status_code == 200

    m2 = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 2 AND location = 'main_warehouse'").fetchone()
    assert m2['quantity'] == 50
    notif = db.execute("SELECT * FROM notifications WHERE transfer_id = ? AND to_role = 'admin'", (t2['id'],)).fetchone()
    assert notif is not None and 'NOT received' in notif['message']
    print("✓ 'Not Received' flow confirmed: Main stock restored (40 -> 50) & Admin alerted!")

    print("--- 7. Daily Inventory, FEFO Batch Deduction & Corrections ---")
    client.get('/logout')
    client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    inv_data = [{
        'product_id': 1,
        'opening_stock': 20,
        'day_received': 10,
        'sold': 15,
        'night_received': 5,
        'notes': 'Night shift count'
    }]
    res = client.post('/admin/inventory/save', data={
        'date': '2026-12-01',
        'inventory_json': json.dumps(inv_data)
    }, follow_redirects=True)
    assert res.status_code == 200

    inv_record = db.execute("SELECT * FROM daily_inventory WHERE product_id = 1 AND date = '2026-12-01'").fetchone()
    assert inv_record['closing_stock'] == 20
    batch_row = db.execute("SELECT remaining_quantity FROM stock_batches WHERE product_id = 1").fetchone()
    assert batch_row['remaining_quantity'] == 85  # 100 - 15 sold
    print("✓ Inventory & FEFO batch deduction verified (100 - 15 sold = 85 remaining)")

    res = client.post('/admin/corrections', data={
        'product_id': 1,
        'location': 'branch_warehouse',
        'new_quantity': 18,
        'reason': '2 units damaged'
    }, follow_redirects=True)
    assert res.status_code == 200
    c_log = db.execute("SELECT * FROM stock_corrections WHERE product_id = 1 ORDER BY id DESC LIMIT 1").fetchone()
    assert c_log['old_quantity'] == 20 and c_log['new_quantity'] == 18
    print("✓ Correction applied: 20 -> 18 with logged reason")

    print("--- 8. Add Product with Category + Expiry ---")
    res = client.post('/admin/products/add', data={
        'name': 'BULDAK QUATTRO CHEESE SPICY',
        'category_id': 1,
        'low_stock_threshold': 20,
        'initial_main_stock': 40,
        'expiry_date': far_expiry
    }, follow_redirects=True)
    assert res.status_code == 200
    new_prod = db.execute("SELECT * FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'").fetchone()
    assert new_prod is not None
    print(f"✓ New product '{new_prod['name']}' added in Ramen category with 40 main units")

    print("--- 9. Verify All Admin & User Pages Render (200 OK) ---")
    for path in ['/admin/dashboard', '/admin/users', '/admin/products', '/admin/products?category=1',
                 '/admin/products?low_stock=1', '/admin/transfer', '/admin/inventory',
                 '/admin/corrections', '/admin/history', '/admin/notifications', '/api/live-status']:
        r = client.get(path)
        assert r.status_code == 200, f"Failed {path}: {r.status_code}"

    client.get('/logout')
    client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    for path in ['/user/dashboard', '/user/receive', '/user/transfer', '/user/inventory', '/user/history', '/api/live-status']:
        r = client.get(path)
        assert r.status_code == 200, f"Failed {path}: {r.status_code}"
    print("✓ All 17 Admin & User routes rendered cleanly (200 OK)")

    print("--- 10. Reset All Stock to 0 & Cleanup ---")
    client.get('/logout')
    client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    res = client.post('/admin/stock/reset', data={'confirm_text': 'RESET'}, follow_redirects=True)
    assert res.status_code == 200
    assert b'reset to 0' in res.data

    non_zero = db.execute("SELECT COUNT(*) FROM stock_levels WHERE quantity != 0").fetchone()[0]
    assert non_zero == 0
    db.execute("DELETE FROM users WHERE email = 'usman@seoulstation.com'")
    db.execute("DELETE FROM stock_levels WHERE product_id IN (SELECT id FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY')")
    db.execute("DELETE FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'")
    db.commit()
    print("✓ All stock levels reset cleanly to 0")

    print("\n" + "=" * 55)
    print("ALL INTEGRATION & SPECIFICATION TESTS PASSED (10/10)!")
    print("=" * 55)


if __name__ == '__main__':
    run_tests()
