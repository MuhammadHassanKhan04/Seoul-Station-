import os
import json
import datetime
import traceback
from unittest.mock import patch

import app as ss_app
import database
import pdf_utils


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)


def login(client, email, password):
    return client.post('/login', data={'email': email, 'password': password}, follow_redirects=False)


def run_tests():
    database.init_db()
    database.seed_data()

    admin_client = ss_app.app.test_client()
    disp_client = ss_app.app.test_client()
    staff_client = ss_app.app.test_client()

    created_user_emails = ['test_disp@seoulstation.com', 'test_staff@seoulstation.com']
    created_product_name = '__TEST_SAUCE_2X__'

    with ss_app.app.app_context():
        db = database.get_db()
        # Clean up any leftover test artifacts before running
        database.reset_all_stock(db)
        p_ids = [r['id'] for r in db.execute("SELECT id FROM products WHERE name = ?", (created_product_name,)).fetchall()]
        for pid in p_ids:
            db.execute("DELETE FROM stock_levels WHERE product_id = ?", (pid,))
            db.execute("DELETE FROM notifications WHERE product_id = ?", (pid,))
        db.execute("DELETE FROM products WHERE name = ?", (created_product_name,))
        for em in created_user_emails:
            u_ids = [r['id'] for r in db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (em,)).fetchall()]
            for uid in u_ids:
                db.execute("DELETE FROM notifications WHERE from_user = ?", (uid,))
            db.execute("DELETE FROM users WHERE LOWER(email) = ?", (em,))
        db.commit()

    try:
        print("1. Testing Admin Login & Removed Routes...")
        r = login(admin_client, 'admin@seoulstation.com', 'admin123')
        assert_true(r.status_code == 302 and '/dashboard' in r.location, f"Admin login redirect unexpected: {r.status_code} {r.location}")
        r_dash = admin_client.get('/dashboard', follow_redirects=False)
        assert_true(r_dash.status_code == 302 and '/admin/dashboard' in r_dash.location, f"Admin /dashboard redirect unexpected: {r_dash.status_code} {r_dash.location}")

        # Removed features must not exist
        for gone in ['/user/transfer', '/user/inventory', '/admin/stock/reset']:
            rg = admin_client.get(gone)
            assert_true(rg.status_code == 404, f"Expected 404 for removed route {gone}, got {rg.status_code}")

        # Admin transfer page must NOT contain Move to Floor option
        rt = admin_client.get('/admin/transfer')
        assert_true(rt.status_code == 200, f"GET /admin/transfer failed: {rt.status_code}")
        rt_html = rt.get_data(as_text=True)
        assert_true('Move to Floor' not in rt_html and 'branch_warehouse|floor' not in rt_html, "Found removed Move to Floor reference in admin transfer page")

        print("2. Testing 3rd Role (Warehouse Manager / Dispatcher) & Staff Creation...")
        admin_client.post('/admin/users/add', data={
            'name': 'Test Dispatcher',
            'email': 'test_disp@seoulstation.com',
            'password': 'disp123',
            'role': 'dispatcher',
        }, follow_redirects=True)
        admin_client.post('/admin/users/add', data={
            'name': 'Test Staff',
            'email': 'test_staff@seoulstation.com',
            'password': 'staff123',
            'role': 'user',
        }, follow_redirects=True)

        rd_login = login(disp_client, 'test_disp@seoulstation.com', 'disp123')
        assert_true(rd_login.status_code == 302, "Dispatcher login failed")
        rd_dash = disp_client.get('/dashboard', follow_redirects=False)
        assert_true(rd_dash.status_code == 302 and '/dispatcher/dashboard' in rd_dash.location, f"Dispatcher /dashboard redirect failed: {rd_dash.location}")

        # Dispatcher role boundary checks
        assert_true(disp_client.get('/admin/products').status_code == 302, "Dispatcher should not access /admin/products")
        assert_true(disp_client.get('/admin/users').status_code == 302, "Dispatcher should not access /admin/users")
        assert_true(disp_client.get('/user/dashboard').status_code == 302, "Dispatcher should not access /user/dashboard")
        assert_true(disp_client.get('/dispatcher/dashboard').status_code == 200, "Dispatcher dashboard failed")
        assert_true(disp_client.get('/dispatcher/transfer').status_code == 200, "Dispatcher transfer failed")

        print("3. Testing Product Creation, Pricing, Mandatory Expiry & PO Invoice PDF...")
        with ss_app.app.app_context():
            cat_id = database.get_db().execute("SELECT id FROM categories ORDER BY display_order LIMIT 1").fetchone()['id']

        r_add = admin_client.post('/admin/products/add', data={
            'name': created_product_name,
            'category_id': str(cat_id),
            'low_stock_threshold': '15',
            'purchase_price': '150.00',
            'sell_price': '250.00',
            'initial_main_stock': '0',
            'expiry_date': '',
        }, follow_redirects=True)
        assert_true(r_add.status_code == 200, "Add product failed")

        with ss_app.app.app_context():
            prod = database.get_db().execute("SELECT * FROM products WHERE name = ?", (created_product_name,)).fetchone()
            assert_true(prod is not None, "Product not inserted")
            assert_true(float(prod['purchase_price']) == 150.0 and float(prod['sell_price']) == 250.0, "Product prices mismatch")
            prod_id = prod['id']

        # Stock-in without expiry_date must fail
        r_no_exp = admin_client.post('/admin/products/add-stock', data={
            'product_id': str(prod_id),
            'quantity': '100',
            'expiry_date': '',
            'purchase_price': '150',
            'sell_price': '250',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_no_exp.status_code == 400, f"Expected 400 when expiry missing, got {r_no_exp.status_code}")

        # Stock-in with near expiry (5 days from today) -> should succeed & trigger expiry alert
        near_expiry = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        r_stock = admin_client.post('/admin/products/add-stock', data={
            'product_id': str(prod_id),
            'quantity': '600',
            'expiry_date': near_expiry,
            'purchase_price': '150',
            'sell_price': '250',
            'notes': 'Initial vendor batch',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_stock.status_code == 200, f"Add stock failed: {r_stock.data}")
        stock_json = r_stock.get_json()
        assert_true(stock_json['ok'] and stock_json['main_stock'] == 600, f"Unexpected stock JSON: {stock_json}")
        assert_true(stock_json['invoice_number'].startswith('PO-'), f"Expected PO invoice, got {stock_json}")
        batch_id = stock_json['batch_id']

        # View PO Invoice HTML & PDF
        r_inv_html = admin_client.get(f'/invoice/batch/{batch_id}')
        assert_true(r_inv_html.status_code == 200 and stock_json['invoice_number'] in r_inv_html.get_data(as_text=True), "Batch invoice HTML missing PO number")
        r_inv_pdf = admin_client.get(f'/invoice/batch/{batch_id}/pdf')
        assert_true(r_inv_pdf.status_code == 200 and r_inv_pdf.mimetype == 'application/pdf' and r_inv_pdf.data.startswith(b'%PDF'), "Batch invoice PDF invalid")

        print("4. Testing Dispatcher Main -> Branch Transfer + Stock Limit + TR Invoice + Admin Alert...")
        # Over-stock transfer must fail cleanly
        r_over = disp_client.post('/dispatcher/transfer', data={
            'product_id': str(prod_id),
            'quantity': '700',
            'notes': 'Overlimit test',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_over.status_code == 400, f"Expected 400 on insufficient main stock, got {r_over.status_code}")

        # Valid 500 unit dispatch
        r_disp_tr = disp_client.post('/dispatcher/transfer', data={
            'product_id': str(prod_id),
            'quantity': '500',
            'notes': 'Evening branch dispatch',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_disp_tr.status_code == 200, f"Dispatcher transfer failed: {r_disp_tr.data}")
        disp_tr_json = r_disp_tr.get_json()
        disp_info = disp_tr_json.get('data') or {}
        assert_true(disp_tr_json['ok'] and disp_info.get('invoice_number', '').startswith('TR-'), f"Unexpected dispatch JSON: {disp_tr_json}")
        tr1_id = disp_info['transfer_id']

        # Secondary 20 unit dispatch by Admin to test Not Received
        r_adm_tr = admin_client.post('/admin/transfer', data={
            'product_id': str(prod_id),
            'quantity': '20',
            'notes': 'Extra backup',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_adm_tr.status_code == 200, "Admin transfer failed")
        tr2_id = r_adm_tr.get_json()['data']['transfer_id']

        # Dispatcher views TR invoice HTML & PDF
        assert_true(disp_client.get(f'/invoice/transfer/{tr1_id}').status_code == 200, "Dispatcher cannot view transfer invoice HTML")
        r_tr_pdf = disp_client.get(f'/invoice/transfer/{tr1_id}/pdf')
        assert_true(r_tr_pdf.status_code == 200 and r_tr_pdf.data.startswith(b'%PDF'), "Dispatcher transfer invoice PDF invalid")

        print("5. Testing Staff Workflow (Receive, Not Received, Auto Received Update, Only Sold, Short Alert)...")
        rs_login = login(staff_client, 'test_staff@seoulstation.com', 'staff123')
        assert_true(rs_login.status_code == 302, "Staff login failed")
        rs_dash_redir = staff_client.get('/dashboard', follow_redirects=False)
        assert_true(rs_dash_redir.status_code == 302 and '/user/dashboard' in rs_dash_redir.location, f"Staff /dashboard redirect unexpected: {rs_dash_redir.location}")

        # Not received on tr2 (20 units)
        r_not_recv = staff_client.post(f'/user/receive/{tr2_id}', data={
            'action': 'not_received',
            'notes': 'Packet missing',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_not_recv.status_code == 200 and r_not_recv.get_json()['ok'], "Not received action failed")

        # Received on tr1 (500 units)
        r_recv = staff_client.post(f'/user/receive/{tr1_id}', data={
            'action': 'received',
            'notes': 'All 500 verified',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        recv_json = r_recv.get_json()
        assert_true(r_recv.status_code == 200 and recv_json['ok'] and recv_json['product_id'] == prod_id and recv_json['day_received'] == 500, f"Received action failed: {recv_json}")

        with ss_app.app.app_context():
            db = database.get_db()
            branch_qty = db.execute("SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'", (prod_id,)).fetchone()['quantity']
            assert_true(branch_qty == 500, f"Expected branch stock 500, got {branch_qty}")
            today_str = datetime.date.today().isoformat()
            drow = db.execute("SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?", (today_str, prod_id)).fetchone()
            assert_true(drow is not None and drow['day_received'] == 500, f"Expected daily_inventory Received=500, got {dict(drow) if drow else None}")

        # Staff dashboard renders simplified Sold table
        rs_dash = staff_client.get('/user/dashboard')
        assert_true(rs_dash.status_code == 200, "Staff dashboard failed")
        assert_true(created_product_name in rs_dash.get_data(as_text=True), "Product missing on staff dashboard")

        # Staff saves ONLY Sold (120) -> Remaining should auto-calculate to 380
        r_sold = staff_client.post(
            '/user/sold/save',
            data=json.dumps({'items': [{'product_id': prod_id, 'sold': 120}]}),
            content_type='application/json',
            headers={'X-Requested-With': 'XMLHttpRequest'}
        )
        assert_true(r_sold.status_code == 200 and r_sold.get_json()['ok'], f"Sold save failed: {r_sold.data}")

        with ss_app.app.app_context():
            db = database.get_db()
            branch_after = db.execute("SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'", (prod_id,)).fetchone()['quantity']
            assert_true(branch_after == 380, f"Expected branch stock 380 after sold=120, got {branch_after}")
            drow2 = db.execute("SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?", (datetime.date.today().isoformat(), prod_id)).fetchone()
            assert_true(drow2['sold'] == 120 and drow2['closing_stock'] == 380, f"Expected sold=120 closing_stock=380, got {dict(drow2)}")

        # Staff sends Short Alert while holding 380 units -> Admin alert must show 380 on hand
        r_short = staff_client.post(f'/user/short-alert/{prod_id}', data={
            'note': 'Send more before weekend rush',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_short.status_code == 200 and r_short.get_json()['ok'], "Short alert failed")
        assert_true('380' in r_short.get_json()['message'], f"Short alert response missing branch qty 380: {r_short.get_json()}")

        assert_true(staff_client.get('/user/receive').status_code == 200, "Staff receive page failed")
        assert_true(staff_client.get('/user/history').status_code == 200, "Staff history page failed")

        print("6. Testing Admin Alerts, History, Shortage Report, PDF, CSV Exports & Email PDF...")
        r_notifs = admin_client.get('/admin/notifications')
        assert_true(r_notifs.status_code == 200, "Admin notifications page failed")
        notifs_html = r_notifs.get_data(as_text=True)
        assert_true('380 units' in notifs_html and 'SHORTAGE ALERT' in notifs_html, "Admin alert missing staff's on-hand branch stock (380 units)")
        assert_true(created_product_name in notifs_html, "Admin notifications missing expiry/activity product name")

        # Mark all alerts read via AJAX
        r_read_all = admin_client.post('/admin/notifications/read-all', headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_read_all.status_code == 200 and r_read_all.get_json()['ok'], "Read all alerts failed")

        # Admin History HTML + PDF + CSV datasets
        r_hist = admin_client.get('/admin/history')
        assert_true(r_hist.status_code == 200 and created_product_name in r_hist.get_data(as_text=True), "Admin history missing test product")

        r_hist_pdf = admin_client.get('/admin/history/pdf')
        assert_true(r_hist_pdf.status_code == 200 and r_hist_pdf.mimetype == 'application/pdf' and r_hist_pdf.data.startswith(b'%PDF'), "History PDF invalid")

        for ds in ['all', 'inventory', 'transfers', 'batches', 'corrections', 'products']:
            rc = admin_client.get(f'/admin/export/{ds}')
            assert_true(rc.status_code == 200 and 'text/csv' in rc.content_type, f"Export CSV {ds} failed: {rc.status_code}")

        # Save Email SMTP settings & test mocked Email PDF routes
        r_smtp = admin_client.post('/admin/settings/email', data={
            'smtp_host': 'smtp.example.com',
            'smtp_port': '587',
            'smtp_user': 'noreply@example.com',
            'smtp_pass': 'secret',
            'smtp_from': 'Seoul Station <noreply@example.com>',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_smtp.status_code == 200 and r_smtp.get_json()['ok'], "Save SMTP settings failed")

        with patch('pdf_utils.send_pdf_email', return_value=(True, 'Mock sent OK')) as mock_send:
            r_mail_hist = admin_client.post('/admin/history/email-pdf', data={
                'to_email': 'boss@seoulstation.com',
                'subject': 'Test History PDF',
                'message': 'Attached report',
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
            assert_true(r_mail_hist.status_code == 200 and r_mail_hist.get_json()['ok'], f"History email PDF failed: {r_mail_hist.data}")

            r_mail_inv = admin_client.post(f'/admin/invoice/transfer/{tr1_id}/email', data={
                'to_email': 'boss@seoulstation.com',
            }, headers={'X-Requested-With': 'XMLHttpRequest'})
            assert_true(r_mail_inv.status_code == 200 and r_mail_inv.get_json()['ok'], f"Invoice email PDF failed: {r_mail_inv.data}")
            assert_true(mock_send.call_count == 2, f"Expected 2 mocked SMTP sends, got {mock_send.call_count}")

        print("7. Testing Search/Filter Consistency, API Live Status & Soft User Deactivation...")
        for url in ['/admin/dashboard', '/admin/products', f'/admin/products?category={cat_id}', '/admin/products?low_stock=1', '/admin/corrections', '/admin/inventory', '/admin/users']:
            rp = admin_client.get(url)
            assert_true(rp.status_code == 200, f"Admin page failed {url}: {rp.status_code}")

        r_live = admin_client.get('/api/live-status')
        assert_true(r_live.status_code == 200 and 'unread_count' in r_live.get_json(), f"Live status JSON invalid: {r_live.get_json()}")

        r_sdata = admin_client.get('/api/stock-data')
        sdata_list = r_sdata.get_json()
        assert_true(r_sdata.status_code == 200 and isinstance(sdata_list, list) and any(p['name'] == created_product_name and p['branch_stock'] == 380 for p in sdata_list), f"Stock data JSON invalid: {sdata_list}")

        # Soft-deactivate test staff and verify history keeps staff name and login is blocked
        with ss_app.app.app_context():
            staff_id = database.get_db().execute("SELECT id FROM users WHERE LOWER(email) = 'test_staff@seoulstation.com'").fetchone()['id']

        r_deact = admin_client.post(f'/admin/users/delete/{staff_id}', follow_redirects=True)
        assert_true(r_deact.status_code == 200, "Soft deactivate failed")

        with ss_app.app.app_context():
            db = database.get_db()
            srow = db.execute("SELECT is_active FROM users WHERE id = ?", (staff_id,)).fetchone()
            assert_true(srow is not None and srow['is_active'] == 0, "Staff row was deleted instead of soft-deactivated!")
            inv_count = db.execute("SELECT COUNT(*) as c FROM daily_inventory WHERE product_id = ?", (prod_id,)).fetchone()['c']
            assert_true(inv_count >= 1, "Inventory history was lost when deactivating staff!")

        # Deactivated user must not be allowed to log in
        deact_client = ss_app.app.test_client()
        r_blocked = login(deact_client, 'test_staff@seoulstation.com', 'staff123')
        assert_true('/login' in (r_blocked.location or '') or r_blocked.status_code == 200, "Deactivated staff should not reach dashboard!")

        print("\nALL SYSTEM TESTS PASSED 100%!")

    finally:
        # Leave clean zero-stock DB preserving real accounts (admin@seoulstation.com, hassan@gmail.com)
        with ss_app.app.app_context():
            db = database.get_db()
            database.reset_all_stock(db)
            p_ids = [r['id'] for r in db.execute("SELECT id FROM products WHERE name = ?", (created_product_name,)).fetchall()]
            for pid in p_ids:
                db.execute("DELETE FROM stock_levels WHERE product_id = ?", (pid,))
                db.execute("DELETE FROM notifications WHERE product_id = ?", (pid,))
            db.execute("DELETE FROM products WHERE name = ?", (created_product_name,))
            for em in created_user_emails:
                u_ids = [r['id'] for r in db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (em,)).fetchall()]
                for uid in u_ids:
                    db.execute("DELETE FROM notifications WHERE from_user = ?", (uid,))
                db.execute("DELETE FROM users WHERE LOWER(email) = ?", (em,))
            db.execute("DELETE FROM app_settings WHERE setting_key IN ('smtp_host','smtp_port','smtp_user','smtp_pass','smtp_from')")
            db.commit()


if __name__ == '__main__':
    try:
        run_tests()
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
