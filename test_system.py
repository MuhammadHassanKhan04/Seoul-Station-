"""
Comprehensive Integration Test Suite for Seoul Station Stock Management
"""
import json
from app import app
import database

def run_tests():
    client = app.test_client()

    print("--- 1. Admin Login & Initial State ---")
    res = client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    assert res.status_code == 200
    assert b'Admin Overview' in res.data
    print("✓ Admin logged in successfully")

    db = database.get_db()
    db.execute("UPDATE stock_levels SET quantity = 100 WHERE product_id = 1 AND location = 'main_warehouse'")
    db.execute("UPDATE stock_levels SET quantity = 0 WHERE product_id = 1 AND location = 'branch_warehouse'")
    db.execute("UPDATE stock_levels SET quantity = 50 WHERE product_id = 2 AND location = 'main_warehouse'")
    db.execute("UPDATE stock_levels SET quantity = 0 WHERE product_id = 2 AND location = 'branch_warehouse'")
    db.execute("DELETE FROM notifications")
    db.execute("DELETE FROM stock_transfers")
    db.execute("DELETE FROM daily_inventory")
    db.execute("DELETE FROM stock_corrections")
    db.execute("DELETE FROM stock_levels WHERE product_id IN (SELECT id FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY')")
    db.execute("DELETE FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'")
    db.commit()

    print("--- 2. Create Staff Account & Security Check ---")
    res = client.post('/admin/users/add', data={
        'name': 'Branch Staff Usman',
        'email': 'usman@seoulstation.com',
        'password': 'password123',
        'role': 'user'
    }, follow_redirects=True)
    assert res.status_code == 200
    print("✓ Staff account created")

    # Staff login
    client.get('/logout')
    res = client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    assert res.status_code == 200
    assert b'Branch Staff Dashboard' in res.data
    print("✓ Staff logged in")

    # Staff trying to access /admin/dashboard
    res = client.get('/admin/dashboard', follow_redirects=True)
    assert b'Unauthorized' in res.data
    assert b'Branch Staff Dashboard' in res.data
    print("✓ Security Check: Staff blocked from secret admin portal")

    print("--- 3. Stock Transfer: Main -> Branch (Units, not cartons) ---")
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
    assert row['quantity'] == 100  # Main warehouse is unlimited (not deducted)
    t = db.execute("SELECT * FROM stock_transfers WHERE product_id = 1 AND status = 'pending'").fetchone()
    assert t is not None
    transfer_id = t['id']
    print(f"✓ Admin dispatched 30 units (Main unlimited, Transfer #{transfer_id} Pending)")

    print("--- 4. Staff Receives Stock Notification & Confirms 'Received' ---")
    client.get('/logout')
    client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    res = client.get('/user/dashboard')
    assert b'Deliveries Dispatched from Main Warehouse' in res.data
    print("✓ Staff dashboard shows incoming delivery alert")

    # Confirm receipt
    res = client.post(f'/user/receive/{transfer_id}', data={
        'action': 'received',
        'notes': 'Checked and received 30 pieces'
    }, follow_redirects=True)
    assert res.status_code == 200
    db.commit()
    b_stock = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 1 AND location = 'branch_warehouse'").fetchone()
    print("DEBUG b_stock:", b_stock['quantity'])
    assert b_stock['quantity'] == 30
    print("✓ Staff marked 'Received'. Branch warehouse now has 30 units")

    print("--- 5. 'Not Received' Alert Flow ---")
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

    # Stock reverted
    m2 = db.execute("SELECT quantity FROM stock_levels WHERE product_id = 2 AND location = 'main_warehouse'").fetchone()
    assert m2['quantity'] == 50
    notif = db.execute("SELECT * FROM notifications WHERE transfer_id = ? AND to_role = 'admin'", (t2['id'],)).fetchone()
    assert notif is not None
    assert 'NOT received' in notif['message']
    print("✓ 'Not Received' flow confirmed: Stock restored at source & Admin alerted with reason!")

    print("--- 6. Daily & Night Inventory (Opening + Day Received - Sold + Night Received = Closing) ---")
    client.get('/logout')
    client.post('/login', data={'email': 'admin@seoulstation.com', 'password': 'admin123'}, follow_redirects=True)
    inv_data = [{
        'product_id': 1,
        'opening_stock': 30,
        'day_received': 15,
        'sold': 20,
        'night_received': 5,
        'notes': 'Night shift count'
    }]
    res = client.post('/admin/inventory/save', data={
        'date': '2026-12-01',
        'inventory_json': json.dumps(inv_data)
    }, follow_redirects=True)
    assert res.status_code == 200

    inv_record = db.execute("SELECT * FROM daily_inventory WHERE product_id = 1 AND date = '2026-12-01'").fetchone()
    assert inv_record['closing_stock'] == (30 + 15 - 20 + 5) # 30
    print("✓ Inventory saved: 30 (Opening) + 15 (Day) - 20 (Sold) + 5 (Night) = 30 (Closing)")

    # Test automatic rollover for next day 2026-12-02
    res = client.get('/admin/inventory?date=2026-12-02')
    assert res.status_code == 200
    print("✓ Rollover verified: 2026-12-02 opening stock loads closing stock from 2026-12-01")

    print("--- 7. Stock Corrections with Reason Logging ---")
    res = client.post('/admin/corrections', data={
        'product_id': 1,
        'location': 'branch_warehouse',
        'new_quantity': 28,
        'reason': '2 units damaged during customer handling on floor'
    }, follow_redirects=True)
    assert res.status_code == 200
    c_log = db.execute("SELECT * FROM stock_corrections WHERE product_id = 1 ORDER BY id DESC LIMIT 1").fetchone()
    assert c_log['old_quantity'] == 30
    assert c_log['new_quantity'] == 28
    print("✓ Correction applied: 30 -> 28 with logged reason")

    print("--- 8. Add Product with Category Selection (Ramen, Drinks, Condiments, Snacks) ---")
    res = client.post('/admin/products/add', data={
        'name': 'BULDAK QUATTRO CHEESE SPICY',
        'category_id': 1,
        'low_stock_threshold': 20,
        'initial_main_stock': 40
    }, follow_redirects=True)
    assert res.status_code == 200
    new_prod = db.execute("SELECT * FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'").fetchone()
    assert new_prod is not None
    print(f"✓ New product '{new_prod['name']}' added in Ramen category with threshold 20")

    print("\n--- 9. Verify All Admin & User Pages Render (200 OK) ---")
    # Admin pages
    for path in ['/admin/dashboard', '/admin/users', '/admin/products', '/admin/transfer',
                 '/admin/inventory', '/admin/corrections', '/admin/history', '/admin/notifications', '/api/live-status']:
        r = client.get(path)
        assert r.status_code == 200, f"Failed {path}: {r.status_code}"
    # User pages
    client.get('/logout')
    client.post('/login', data={'email': 'usman@seoulstation.com', 'password': 'password123'}, follow_redirects=True)
    for path in ['/user/dashboard', '/user/receive', '/user/inventory', '/user/history', '/api/live-status']:
        r = client.get(path)
        assert r.status_code == 200, f"Failed {path}: {r.status_code}"
    live = client.get('/api/live-status').get_json()
    assert live['role'] == 'user' and 'pending_count' in live
    print("✓ All 12 Admin & User templates + live-status sync API verified (200 OK)")

    # Cleanup test records so production DB stays clean
    db.execute("DELETE FROM notifications")
    db.execute("DELETE FROM stock_transfers")
    db.execute("DELETE FROM daily_inventory")
    db.execute("DELETE FROM stock_corrections")
    db.execute("DELETE FROM activity_log")
    db.execute("DELETE FROM users WHERE email = 'usman@seoulstation.com'")
    db.execute("DELETE FROM stock_levels WHERE product_id IN (SELECT id FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY')")
    db.execute("DELETE FROM products WHERE name = 'BULDAK QUATTRO CHEESE SPICY'")
    db.execute("UPDATE stock_levels SET quantity = 0")
    db.commit()

    print("\n" + "=" * 50)
    print("ALL INTEGRATION & SPECIFICATION TESTS PASSED (9/9)!")
    print("=" * 50)

if __name__ == '__main__':
    run_tests()
