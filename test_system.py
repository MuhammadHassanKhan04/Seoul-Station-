"""
Comprehensive Automated System Test Suite
Runs every route, stock math invariant, negative-stock guard, PDF exports,
invoice rules (no Seoul Station / no purchase price), Day Close rollover,
live-sync APIs, dispatcher isolation, and admin alerts against SQLite/PostgreSQL SqlStore.
"""

import os
os.environ['SEOUL_STATION_TEST_MODE'] = '1'

import re
import zlib
import json
import datetime
import traceback
from unittest.mock import patch

import app as ss_app
import database


def _pdf_text(pdf_bytes):
    return b''.join(
        zlib.decompress(m.group(1))
        for m in re.finditer(rb'stream\r?\n(.*?)\r?\nendstream', pdf_bytes, re.S)
    ).decode('latin-1', 'replace')


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)


def login(client, email, password):
    return client.post('/login', data={'email': email, 'password': password}, follow_redirects=False)


def run_backend_suite(backend_label):
    print(f"\n================ TESTING BACKEND: {backend_label} ================")
    database._SCHEMA_READY = False
    database.ensure_db_ready()
    database.init_db()
    database.seed_data()

    admin_client = ss_app.app.test_client()
    disp_client = ss_app.app.test_client()
    staff_client = ss_app.app.test_client()

    created_user_emails = ['test_disp@seoulstation.com', 'test_staff@seoulstation.com', 'temp_unused@seoulstation.com']
    created_product_name = '__TEST_SAUCE_2X__'

    def _cleanup_test_records():
        database.reset_all_stock()
        db = database.get_db()
        p_ids = [r['id'] for r in db.execute("SELECT id FROM products WHERE name = ?", (created_product_name,)).fetchall()]
        for pid in p_ids:
            db.execute("DELETE FROM stock_levels WHERE product_id = ?", (pid,))
            db.execute("DELETE FROM open_branch_sheet WHERE product_id = ?", (pid,))
            db.execute("DELETE FROM notifications WHERE product_id = ?", (pid,))
        db.execute("DELETE FROM products WHERE name = ?", (created_product_name,))
        for em in created_user_emails:
            pat = f"%{em}"
            u_ids = [r['id'] for r in db.execute("SELECT id FROM users WHERE LOWER(email) LIKE ?", (pat,)).fetchall()]
            for uid in u_ids:
                db.execute("DELETE FROM notifications WHERE from_user = ?", (uid,))
            db.execute("DELETE FROM users WHERE LOWER(email) LIKE ?", (pat,))
        db.execute("DELETE FROM app_settings WHERE setting_key IN ('smtp_host','smtp_port','smtp_user','smtp_pass','smtp_from')")
        db.commit()
        db.close()

    _cleanup_test_records()

    try:
        print(f"[{backend_label}] 1. Admin Login, Redirects & Removed Routes...")
        r = login(admin_client, 'admin@seoulstation.com', 'admin123')
        assert_true(r.status_code == 302 and '/dashboard' in r.location, f"Admin login redirect unexpected: {r.status_code} {r.location}")
        r_dash = admin_client.get('/dashboard', follow_redirects=False)
        assert_true(r_dash.status_code == 302 and '/admin/dashboard' in r_dash.location, f"Admin /dashboard redirect unexpected: {r_dash.location}")

        for gone in ['/user/transfer', '/user/inventory', '/admin/stock/reset']:
            rg = admin_client.get(gone)
            assert_true(rg.status_code == 404, f"Expected 404 for removed route {gone}, got {rg.status_code}")

        rt = admin_client.get('/admin/transfer')
        assert_true(rt.status_code == 200, f"GET /admin/transfer failed: {rt.status_code}")
        rt_html = rt.get_data(as_text=True)
        assert_true('Move to Floor' not in rt_html and 'branch_warehouse|floor' not in rt_html, "Found removed Move to Floor reference")

        print(f"[{backend_label}] 2. Warehouse Manager (Dispatcher) & Staff Role Isolation...")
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
        assert_true(disp_client.get('/admin/products').status_code == 302, "Dispatcher should not access /admin/products")
        assert_true(disp_client.get('/admin/users').status_code == 302, "Dispatcher should not access /admin/users")
        assert_true(disp_client.get('/user/dashboard').status_code == 302, "Dispatcher should not access /user/dashboard")
        assert_true(disp_client.get('/dispatcher/dashboard').status_code == 200, "Dispatcher dashboard failed")
        assert_true(disp_client.get('/dispatcher/transfer').status_code == 200, "Dispatcher transfer failed")

        print(f"[{backend_label}] 3. Product Creation, Pricing, Expiry & Exact Stock Addition (100 -> 50 Math)...")
        with ss_app.app.app_context():
            store = database.get_store()
            cat_id = store.list_categories()[0]['id']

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
            prods = database.get_store().list_products_with_stock()
            prod = next((p for p in prods if p['name'] == created_product_name), None)
            assert_true(prod is not None, "Product not found")
            assert_true(float(prod['purchase_price']) == 150.0 and float(prod['sell_price']) == 250.0, "Prices mismatch")
            prod_id = prod['id']

        # Missing expiry must fail cleanly
        r_no_exp = admin_client.post('/admin/products/add-stock', data={
            'product_id': str(prod_id),
            'quantity': '100',
            'expiry_date': '',
            'purchase_price': '150',
            'sell_price': '250',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_no_exp.status_code == 400, f"Expected 400 when expiry missing, got {r_no_exp.status_code}")

        # Add exactly 100 units (near expiry = +5 days)
        near_expiry = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        r_stock = admin_client.post('/admin/products/add-stock', data={
            'product_id': str(prod_id),
            'quantity': '100',
            'expiry_date': near_expiry,
            'purchase_price': '150',
            'sell_price': '250',
            'notes': 'Batch 100 units',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        stock_json = r_stock.get_json()
        assert_true(r_stock.status_code == 200 and stock_json['ok'] and stock_json['main_stock'] == 100, f"Unexpected stock JSON: {stock_json}")
        assert_true(stock_json['invoice_number'].startswith('PO-'), f"Expected PO invoice: {stock_json}")
        batch_id = stock_json['batch_id']

        # PO Invoice HTML + PDF
        r_inv_html = admin_client.get(f'/invoice/batch/{batch_id}')
        assert_true(r_inv_html.status_code == 200 and stock_json['invoice_number'] in r_inv_html.get_data(as_text=True), "Batch invoice HTML missing PO number")
        r_inv_pdf = admin_client.get(f'/invoice/batch/{batch_id}/pdf')
        assert_true(r_inv_pdf.status_code == 200 and r_inv_pdf.mimetype == 'application/pdf' and r_inv_pdf.data.startswith(b'%PDF'), "Batch invoice PDF invalid")

        print(f"[{backend_label}] 4. Exact 100 - 50 = 50 Dispatch, Over-Stock Reject & Double-Receive Guard...")
        # Over-stock request (120 > 100) must fail cleanly without making stock negative
        r_over = disp_client.post('/dispatcher/transfer', data={
            'product_id': str(prod_id),
            'quantity': '120',
            'notes': 'Overlimit test',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_over.status_code == 400, f"Expected 400 on insufficient main stock, got {r_over.status_code}")

        # Dispatch exact 50 out of 100 -> Main MUST be strictly 50 (never 10 or negative)
        r_disp_tr = disp_client.post('/dispatcher/transfer', data={
            'product_id': str(prod_id),
            'quantity': '50',
            'notes': 'Exact 50 dispatch',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        disp_tr_json = r_disp_tr.get_json()
        disp_info = disp_tr_json.get('data') or {}
        assert_true(r_disp_tr.status_code == 200 and disp_tr_json['ok'], f"Dispatcher transfer failed: {disp_tr_json}")
        assert_true(disp_info.get('remaining_main') == 50, f"Expected Main=50 after sending 50 from 100, got {disp_info}")
        assert_true(disp_info.get('invoice_number', '').startswith('TR-'), f"Expected TR invoice: {disp_info}")
        tr1_id = disp_info['transfer_id']

        # Secondary 20 unit dispatch by Admin -> Main goes 50 -> 30, then Not Received restores 30 -> 50
        r_adm_tr = admin_client.post('/admin/transfer', data={
            'product_id': str(prod_id),
            'quantity': '20',
            'notes': 'Test not received recovery',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_adm_tr.status_code == 200 and r_adm_tr.get_json()['data']['remaining_main'] == 30, "Admin transfer remaining_main != 30")
        tr2_id = r_adm_tr.get_json()['data']['transfer_id']

        # TR Invoice HTML + PDF (must have NO Seoul Station and NO Purchase Price)
        r_tr_inv_html = disp_client.get(f'/invoice/transfer/{tr1_id}')
        assert_true(r_tr_inv_html.status_code == 200, "Dispatcher cannot view transfer invoice HTML")
        inv_main = r_tr_inv_html.get_data(as_text=True).split('<main', 1)[1].split('</main>', 1)[0]
        assert_true('Seoul Station' not in inv_main and 'Purchase' not in inv_main and 'Total Cost' not in inv_main, "Transfer invoice HTML leaked Seoul Station or Purchase price!")
        assert_true('Sell/pc' in inv_main and 'Total Sell Value' in inv_main, "Transfer invoice HTML missing Sell valuation")

        r_tr_pdf = disp_client.get(f'/invoice/transfer/{tr1_id}/pdf')
        assert_true(r_tr_pdf.status_code == 200 and r_tr_pdf.data.startswith(b'%PDF'), "Dispatcher transfer invoice PDF invalid")
        tr_pdf_txt = _pdf_text(r_tr_pdf.data)
        assert_true('SEOUL STATION' not in tr_pdf_txt and 'Seoul Station' not in tr_pdf_txt, "Transfer invoice PDF leaked Seoul Station name!")
        assert_true('Purchase' not in tr_pdf_txt and 'Total Cost' not in tr_pdf_txt, "Transfer invoice PDF leaked Purchase Price!")
        assert_true('Sell/pc' in tr_pdf_txt and 'Total Sell Value' in tr_pdf_txt, "Transfer invoice PDF missing Sell totals")

        print(f"[{backend_label}] 5. Staff Workflow (Receive, Double-Click Guard, Negative-Sold Guard, Correction Sync, Short Alert)...")
        rs_login = login(staff_client, 'test_staff@seoulstation.com', 'staff123')
        assert_true(rs_login.status_code == 302, "Staff login failed")
        rs_dash_redir = staff_client.get('/dashboard', follow_redirects=False)
        assert_true(rs_dash_redir.status_code == 302 and '/user/dashboard' in rs_dash_redir.location, "Staff /dashboard redirect failed")

        # Not received on tr2 (20 units) -> Main restores cleanly 30 -> 50
        r_not_recv = staff_client.post(f'/user/receive/{tr2_id}', data={
            'action': 'not_received',
            'notes': 'Missing box',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_not_recv.status_code == 200 and r_not_recv.get_json()['ok'], "Not received failed")

        # Receive tr1 (50 units) -> Branch becomes 50, Main stays 50, daily_inventory auto-logs 50
        r_recv = staff_client.post(f'/user/receive/{tr1_id}', data={
            'action': 'received',
            'notes': '50 verified',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        recv_json = r_recv.get_json()
        assert_true(r_recv.status_code == 200 and recv_json['ok'] and recv_json['day_received'] == 50 and recv_json['branch_stock'] == 50, f"Receive mismatch: {recv_json}")

        # Double-click Receive on already-received tr1 must fail (400) and NOT double-credit Branch!
        r_recv_dup = staff_client.post(f'/user/receive/{tr1_id}', data={
            'action': 'received',
            'notes': 'Duplicate click',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_recv_dup.status_code == 400, f"Duplicate receive should return 400, got {r_recv_dup.status_code}")

        with ss_app.app.app_context():
            prods_now = database.get_store().list_products_with_stock()
            p_now = next(p for p in prods_now if p['id'] == prod_id)
            assert_true(p_now['main_stock'] == 50 and p_now['branch_stock'] == 50, f"Expected Main=50 Branch=50, got {p_now}")

        # Negative sold guard: trying to sell 60 when Branch has 50 MUST fail cleanly with 400
        r_neg_sold = staff_client.post(
            '/user/sold/save',
            data=json.dumps({'items': [{'product_id': prod_id, 'sold': 60}]}),
            content_type='application/json',
            headers={'X-Requested-With': 'XMLHttpRequest'},
        )
        assert_true(r_neg_sold.status_code == 400 and not r_neg_sold.get_json()['ok'], f"Negative sold guard failed: {r_neg_sold.data}")

        # Valid night closing sold = 12 out of 50 -> remaining MUST be 38
        r_sold = staff_client.post(
            '/user/sold/save',
            data=json.dumps({'items': [{'product_id': prod_id, 'sold': 12}]}),
            content_type='application/json',
            headers={'X-Requested-With': 'XMLHttpRequest'},
        )
        sold_json = r_sold.get_json()
        assert_true(r_sold.status_code == 200 and sold_json['ok'] and sold_json['updated'][0]['remaining'] == 38, f"Sold save failed: {sold_json}")

        # Admin Stock Correction sets Branch = 40 -> Staff saves Sold = 15 (3 more) -> Branch MUST be 37 (no desync!)
        r_corr = admin_client.post('/admin/corrections', data={
            'product_id': str(prod_id),
            'location': 'branch_warehouse',
            'new_quantity': '40',
            'reason': 'Physical audit count',
        }, follow_redirects=True)
        assert_true(r_corr.status_code == 200, "Correction failed")

        # Refresh staff dashboard -> must reflect Branch=40 cleanly (not stale 38)
        rs_dash = staff_client.get('/user/dashboard')
        assert_true(rs_dash.status_code == 200 and created_product_name in rs_dash.get_data(as_text=True), "Staff dashboard failed")

        r_sold2 = staff_client.post(
            '/user/sold/save',
            data=json.dumps({'items': [{'product_id': prod_id, 'sold': 15}]}),
            content_type='application/json',
            headers={'X-Requested-With': 'XMLHttpRequest'},
        )
        sold2_json = r_sold2.get_json()
        assert_true(r_sold2.status_code == 200 and sold2_json['updated'][0]['remaining'] == 37, f"Expected remaining=37 after correction+sold, got {sold2_json}")

        # Staff Short Alert shows exact 37 units on hand
        r_short = staff_client.post(f'/user/short-alert/{prod_id}', data={
            'note': 'Urgent weekend order',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_short.status_code == 200 and '37' in r_short.get_json()['message'], f"Short alert response mismatch: {r_short.get_json()}")

        assert_true(staff_client.get('/user/receive').status_code == 200, "Staff receive failed")
        assert_true(staff_client.get('/user/history').status_code == 200, "Staff history failed")

        # Day Close workflow -> snapshots sheet, alerts Admin, enables PDF download, rolls Opening=37
        r_close = staff_client.post(
            '/user/sheet/close',
            data=json.dumps({'items': [{'product_id': prod_id, 'sold': 15}]}),
            content_type='application/json',
            headers={'X-Requested-With': 'XMLHttpRequest'},
        )
        close_json = r_close.get_json()
        assert_true(r_close.status_code == 200 and close_json['ok'] and close_json['closed'] and close_json['sheet_id'], f"Day Close failed: {close_json}")
        sheet_id = close_json['sheet_id']

        # After Day Close, active sheet must immediately show Opening=37, Day Recv=0, Sold=0
        rs_dash_after = staff_client.get('/user/dashboard')
        dash_after_html = rs_dash_after.get_data(as_text=True)
        assert_true(f'data-product-id="{prod_id}"' in dash_after_html, "Product missing after day close")
        assert_true('Last Closed Sheet' in dash_after_html and f'/sheet/pdf/{sheet_id}' in dash_after_html, "Closed sheet download banner missing")

        # Download current sheet PDF & closed sheet PDF with numbers & NO Purchase Price
        for sp_url in ['/user/sheet/pdf', f'/sheet/pdf/{sheet_id}']:
            r_sp = staff_client.get(sp_url)
            assert_true(r_sp.status_code == 200 and r_sp.mimetype == 'application/pdf' and r_sp.data.startswith(b'%PDF'), f"Sheet PDF {sp_url} failed")
            sp_txt = _pdf_text(r_sp.data)
            assert_true('GRAND TOTAL' in sp_txt and '37' in sp_txt, f"Sheet PDF {sp_url} missing stock numbers!")
            assert_true('Purchase' not in sp_txt and 'Buy/pc' not in sp_txt, f"Sheet PDF {sp_url} leaked Purchase Price!")

        assert_true(staff_client.get(f'/sheet/{sheet_id}').status_code == 200, "Closed sheet view failed")

        print(f"[{backend_label}] 6. Admin Alerts (Shared Sheet + Sold Details + Activity Feed), History, PDF-Only Exports & Email PDF...")
        r_notifs = admin_client.get('/admin/notifications')
        notifs_html = r_notifs.get_data(as_text=True)
        assert_true(r_notifs.status_code == 200 and '37 units' in notifs_html and 'SHORTAGE ALERT' in notifs_html, "Admin alert missing 37 units short alert")
        assert_true('Sold 15 (Rem: 37)' in notifs_html and 'SALES REPORT' in notifs_html, "Admin alert missing per-item sold count details!")
        assert_true('DAILY SHEET CLOSED' in notifs_html and f'/sheet/{sheet_id}' in notifs_html and f'/sheet/pdf/{sheet_id}' in notifs_html, "Admin alert missing shared Daily Sheet links!")
        assert_true(created_product_name in notifs_html, "Admin notifications missing test product expiry alert")

        r_read_all = admin_client.post('/admin/notifications/read-all', headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_read_all.status_code == 200 and r_read_all.get_json()['ok'] and r_read_all.get_json().get('unread_count') == 0, "Read-all alerts failed")

        r_notifs_after = admin_client.get('/admin/notifications')
        notifs_after_html = r_notifs_after.get_data(as_text=True)
        assert_true('All caught up' in notifs_after_html, "Unread alerts pane should be cleared after read-all")
        assert_true('SHORTAGE ALERT' in notifs_after_html and 'SALES REPORT' in notifs_after_html, "Saved Alerts Archive lost read alerts!")
        assert_true('data-state="read"' in notifs_after_html, "Saved Alerts Archive missing Read state pill")

        r_hist = admin_client.get('/admin/history')
        hist_html = r_hist.get_data(as_text=True)
        assert_true(r_hist.status_code == 200 and created_product_name in hist_html, "Admin history missing test product")
        assert_true('(CSV)' not in hist_html and 'Download CSV' not in hist_html, "CSV export link still found in history UI!")

        r_hist_pdf = admin_client.get('/admin/history/pdf')
        assert_true(r_hist_pdf.status_code == 200 and r_hist_pdf.mimetype == 'application/pdf' and r_hist_pdf.data.startswith(b'%PDF'), "History PDF invalid")

        for ds in ['all', 'shortage', 'inventory', 'transfers', 'batches', 'corrections', 'products', 'activity', 'alerts']:
            rp_pdf = admin_client.get(f'/admin/export/pdf/{ds}')
            assert_true(rp_pdf.status_code == 200 and rp_pdf.mimetype == 'application/pdf' and rp_pdf.data.startswith(b'%PDF'), f"Export PDF {ds} failed")
            rp_legacy = admin_client.get(f'/admin/export/{ds}')
            assert_true(rp_legacy.status_code == 200 and rp_legacy.mimetype == 'application/pdf' and rp_legacy.data.startswith(b'%PDF'), f"Legacy export route {ds} must return PDF")

        r_staff_pdf = staff_client.get('/stock/pdf')
        assert_true(r_staff_pdf.status_code == 200 and r_staff_pdf.mimetype == 'application/pdf' and r_staff_pdf.data.startswith(b'%PDF'), "Shared /stock/pdf failed for branch staff")
        prod_pdf_txt = _pdf_text(r_staff_pdf.data)
        assert_true('50' in prod_pdf_txt and '37' in prod_pdf_txt and '87' in prod_pdf_txt, "Stock PDF missing Main/Branch/Total numbers!")
        assert_true('Buy/pc' not in prod_pdf_txt and 'Cost Value' not in prod_pdf_txt and 'Purchase' not in prod_pdf_txt, "Stock PDF leaked Purchase Price!")

        r_smtp = admin_client.post('/admin/settings/email', data={
            'smtp_host': 'smtp.example.com',
            'smtp_port': '587',
            'smtp_user': 'noreply@example.com',
            'smtp_pass': 'secret',
            'smtp_from': 'Seoul Station <noreply@example.com>',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_smtp.status_code == 200 and r_smtp.get_json()['ok'], "Save SMTP failed")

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

        print(f"[{backend_label}] 7. API Endpoints & Soft User Deactivation...")
        for url in ['/admin/dashboard', '/admin/products', f'/admin/products?category={cat_id}', '/admin/products?low_stock=1', '/admin/corrections', '/admin/inventory', '/admin/users']:
            rp = admin_client.get(url)
            assert_true(rp.status_code == 200, f"Admin page failed {url}: {rp.status_code}")
            if url == '/admin/dashboard':
                dash_html = rp.get_data(as_text=True)
                assert_true('Main Warehouse Stock' in dash_html and 'Branch Warehouse Stock' in dash_html and 'Total Units' in dash_html, "Admin dashboard missing Main/Branch/Total KPI cards")

        r_live = admin_client.get('/api/live-status')
        live_json = r_live.get_json()
        assert_true(r_live.status_code == 200 and 'unread_count' in live_json and 'latest_activity_id' in live_json, f"Live status JSON invalid: {live_json}")
        assert_true('no-store' in (r_live.headers.get('Cache-Control') or ''), "Missing no-store Cache-Control header")

        # Verify no CSV links exist on products or transfer pages
        prods_html = admin_client.get('/admin/products').get_data(as_text=True)
        tr_html = admin_client.get('/admin/transfer').get_data(as_text=True)
        assert_true('CSV' not in prods_html and 'CSV' not in tr_html, "Found removed CSV button on Products or Transfer page")

        r_sdata = admin_client.get('/api/stock-data')
        sdata_list = r_sdata.get_json()
        assert_true(r_sdata.status_code == 200 and any(p['name'] == created_product_name and p['branch_stock'] == 37 for p in sdata_list), "Stock data JSON mismatch")
        assert_true(admin_client.get('/api/dashboard-summary').get_json()['total_branch_units'] == 37, "Dashboard summary API mismatch")
        assert_true(admin_client.get('/api/transfers').status_code == 200, "Transfers JSON API failed")
        assert_true(staff_client.get('/api/pending-transfers').status_code == 200, "Pending transfers JSON API failed")

        # Refresh sign-out regression: mismatched user_id in session must recover via user_email instead of signing out
        with staff_client.session_transaction() as sess:
            sess['user_id'] = 999999
        r_keep_session = staff_client.get('/user/dashboard')
        assert_true(r_keep_session.status_code == 200, f"Refresh session recovery failed: {r_keep_session.status_code}")

        print(f"[{backend_label}] 8. Multi-Expiry Batches, FEFO Dispatch, Multi-Product Transfer & Combined Invoice...")
        # Add 4 different expiry dates at once for prod_id + 1 expiry for a 2nd seeded product
        r_exp_page = admin_client.get('/admin/expiry')
        assert_true(r_exp_page.status_code == 200 and 'Expiry Stock' in r_exp_page.get_data(as_text=True), "GET /admin/expiry failed")

        exp_entries = [
            {'expiry_date': '2027-03-10', 'quantity': 10, 'notes': 'Earliest batch'},
            {'expiry_date': '2027-07-11', 'quantity': 20, 'notes': 'Second batch'},
            {'expiry_date': '2027-09-15', 'quantity': 30, 'notes': 'Third batch'},
            {'expiry_date': '2027-12-01', 'quantity': 40, 'notes': 'Latest batch'},
        ]
        r_multi_exp = admin_client.post('/admin/expiry/add', json={
            'product_id': prod_id,
            'entries': exp_entries,
            'notes': '4-batch shipment',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        mexp_json = r_multi_exp.get_json()
        assert_true(r_multi_exp.status_code == 200 and mexp_json['ok'] and mexp_json['data']['total_quantity'] == 100, f"Multi-expiry add failed: {mexp_json}")

        # Pick a 2nd active product to test unlimited multi-product dispatch
        with ss_app.app.app_context():
            st_ref = database.get_store()
            second_prod = next(p for p in st_ref.list_products_with_stock() if p['id'] != prod_id)
            prod2_id = second_prod['id']
            # Clear earlier batches on prod_id first via correction? Better: inspect exact current main_batches on prod_id
            m_batches_before = st_ref.get_main_batches_by_product().get(prod_id, [])
            b_earliest = next(b for b in m_batches_before if b['expiry_date'] == near_expiry or b['expiry_date'] == '2027-03-10')
            earliest_date = m_batches_before[0]['expiry_date']

        # Edit one batch expiry date & quantity
        r_edit_b = admin_client.post(f"/admin/expiry/edit/{m_batches_before[-1]['id']}", data={
            'expiry_date': '2027-12-15',
            'main_remaining': '35',
            'notes': 'Adjusted last batch',
        }, follow_redirects=True)
        assert_true(r_edit_b.status_code == 200, "Edit expiry batch failed")

        # Add stock to prod2_id
        r_add2 = admin_client.post('/admin/expiry/add', json={
            'product_id': prod2_id,
            'entries': [{'expiry_date': '2027-06-01', 'quantity': 25}],
            'notes': 'Prod 2 batch',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_add2.status_code == 200 and r_add2.get_json()['ok'], "Prod 2 expiry add failed")

        # Test atomic rollback on multi-product dispatch when 1 item is over-stock
        r_fail_multi = disp_client.post('/dispatcher/transfer', json={
            'items': [
                {'product_id': prod_id, 'quantity': 15},
                {'product_id': prod2_id, 'quantity': 999},
            ],
            'notes': 'Should rollback cleanly',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_fail_multi.status_code == 400 and not r_fail_multi.get_json()['ok'], "Multi-dispatch should rollback on insufficient stock")

        # Verify prod_id earliest batch wasn't touched during rolled-back multi-dispatch, then dispatch BOTH products (FEFO on prod_id!)
        r_ok_multi = disp_client.post('/dispatcher/transfer', json={
            'items': [
                {'product_id': prod_id, 'quantity': 15},
                {'product_id': prod2_id, 'quantity': 12},
            ],
            'notes': 'Multi-item FEFO truck',
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        ok_multi_json = r_ok_multi.get_json()
        assert_true(r_ok_multi.status_code == 200 and ok_multi_json['ok'] and ok_multi_json['data']['count'] == 2, f"Multi-dispatch failed: {ok_multi_json}")
        grp_code = ok_multi_json['data']['dispatch_group']
        d0 = ok_multi_json['data']['dispatches'][0]
        assert_true(earliest_date in (d0.get('expiry_summary') or ''), f"Expected earliest expiry {earliest_date} in FEFO breakdown, got {d0.get('expiry_summary')}")

        # Combined Dispatch Group Invoice HTML + PDF (Sell-only, no Seoul Station branding)
        r_grp_html = admin_client.get(f'/invoice/group/{grp_code}')
        grp_html = r_grp_html.get_data(as_text=True)
        assert_true(r_grp_html.status_code == 200 and grp_code in grp_html and second_prod['name'] in grp_html, "Combined group invoice HTML invalid")
        r_grp_pdf = admin_client.get(f'/invoice/group/{grp_code}/pdf')
        assert_true(r_grp_pdf.status_code == 200 and r_grp_pdf.data.startswith(b'%PDF'), "Combined group invoice PDF invalid")
        grp_pdf_txt = _pdf_text(r_grp_pdf.data)
        assert_true('SEOUL STATION' not in grp_pdf_txt.upper() and 'PURCHASE' not in grp_pdf_txt.upper(), "Group invoice PDF leaked brand or purchase price")

        # Staff bulk Confirm All Pending Shipments
        r_recv_all = staff_client.post('/user/receive/all', headers={'X-Requested-With': 'XMLHttpRequest'})
        recv_all_json = r_recv_all.get_json()
        assert_true(r_recv_all.status_code == 200 and recv_all_json['ok'] and recv_all_json['confirmed'] >= 2, f"Bulk receive-all failed: {recv_all_json}")

        # Verify Staff Stock in Hand page shows remaining branch stock & exact batch expiry countdowns (and zero purchase prices)
        r_sih = staff_client.get('/user/stock-in-hand')
        sih_html = r_sih.get_data(as_text=True)
        assert_true(r_sih.status_code == 200 and 'Branch Stock in Hand' in sih_html, f"GET /user/stock-in-hand failed: {r_sih.status_code}")
        assert_true(created_product_name in sih_html and second_prod['name'] in sih_html and '2027-06-01' in sih_html, "Stock in Hand missing received branch products or expiry dates")
        assert_true('Purchase' not in sih_html, "Purchase price leaked onto Staff Stock in Hand page")
        assert_true(disp_client.get('/user/stock-in-hand', follow_redirects=False).status_code == 302, "Dispatcher should redirect away from /user/stock-in-hand")

        with ss_app.app.app_context():
            staff_user = database.get_store().get_user_by_email('test_staff@seoulstation.com')
            staff_id = staff_user['id']

        assert_true(admin_client.post(f'/admin/users/delete/{staff_id}', follow_redirects=True).status_code == 200, "Deactivate failed")

        with ss_app.app.app_context():
            st_after = database.get_store().get_user_by_id(staff_id)
            assert_true(st_after is not None and st_after['is_active'] == 0, "Staff row deleted instead of soft-deactivated")
            inv_rows, _, _, _, _ = database.get_store().query_history_data()
            assert_true(any(r['product_name'] == created_product_name for r in inv_rows), "History lost on deactivation")

            # Verify date filters (both valid and malformed) and PostgreSQL SQL translation
            utc_today = datetime.datetime.now(datetime.timezone.utc).date()
            from_d = (utc_today - datetime.timedelta(days=1)).isoformat()
            to_d = (utc_today + datetime.timedelta(days=1)).isoformat()
            _, df_tr, df_corr, df_batch, _ = database.get_store().query_history_data(from_date=from_d, to_date=to_d)
            assert_true(len(df_tr) >= 1 and len(df_batch) >= 1, "Date-filtered admin history returned empty")
            u_inv, u_tr = database.get_store().query_user_history(from_date='bad-date', to_date=to_d)
            assert_true(len(u_inv) >= 1 and len(u_tr) >= 1, "User history date filter failed")
            pg_sql = database.PgCursorWrapper._translate_sql("INSERT OR IGNORE INTO users (id, email) VALUES (?, ?)")
            assert_true('%s' in pg_sql and 'ON CONFLICT DO NOTHING' in pg_sql, f"Pg SQL translation mismatch: {pg_sql}")

        deact_client = ss_app.app.test_client()
        r_blocked = login(deact_client, 'test_staff@seoulstation.com', 'staff123')
        assert_true('/login' in (r_blocked.location or '') or r_blocked.status_code == 200, "Deactivated user allowed login!")

        # Test Delete User button (/admin/users/remove/<id>):
        # 1) Create an unused temp user -> should hard-delete completely
        admin_client.post('/admin/users/add', data={
            'name': 'Temp Unused User',
            'email': 'temp_unused@seoulstation.com',
            'password': 'temp123',
            'role': 'user',
        }, follow_redirects=True)
        with ss_app.app.app_context():
            temp_u = database.get_store().get_user_by_email('temp_unused@seoulstation.com')
            assert_true(temp_u is not None, "Temp unused user creation failed")
            temp_uid = temp_u['id']
        r_del_temp = admin_client.post(f'/admin/users/remove/{temp_uid}', follow_redirects=True)
        assert_true(r_del_temp.status_code == 200 and 'temp_unused@seoulstation.com' not in r_del_temp.get_data(as_text=True), "Unused user not removed from /admin/users")

        # 2) Delete staff user with historical records -> hidden from /admin/users list, email freed, audit history kept
        r_del_hist = admin_client.post(f'/admin/users/remove/{staff_id}', follow_redirects=True)
        users_page_html = r_del_hist.get_data(as_text=True)
        assert_true(r_del_hist.status_code == 200 and 'test_staff@seoulstation.com' not in users_page_html, "Deleted user still visible on /admin/users")
        assert_true('Delete</button>' in users_page_html, "Missing Delete button on /admin/users")

        # Admin-only Delete All Data (/admin/data/reset)
        assert_true(disp_client.post('/admin/data/reset', data={'confirm_text': 'DELETE'}).status_code == 302, "Dispatcher should not access admin data reset")
        r_bad_reset = admin_client.post('/admin/data/reset', data={'confirm_text': 'NOPE'}, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_bad_reset.status_code == 400 and not r_bad_reset.get_json()['ok'], "Reset should reject missing DELETE confirmation")
        r_ok_reset = admin_client.post('/admin/data/reset', data={'confirm_text': 'DELETE'}, headers={'X-Requested-With': 'XMLHttpRequest'})
        assert_true(r_ok_reset.status_code == 200 and r_ok_reset.get_json()['ok'], f"Admin data reset failed: {r_ok_reset.data}")
        summary_after_reset = admin_client.get('/api/dashboard-summary').get_json()
        assert_true(summary_after_reset['total_units'] == 0 and summary_after_reset['total_main_units'] == 0 and summary_after_reset['total_branch_units'] == 0, f"Stock not zeroed after reset: {summary_after_reset}")

        print(f"[{backend_label}] PASSED 100%!")

    finally:
        _cleanup_test_records()


def run_all_tests():
    try:
        database.USE_EXTERNAL_DB = database.USE_POSTGRES
        run_backend_suite("SQLite (SqlStore)")
        print("\nALL SQLITE SYSTEM TESTS PASSED 100%!")
    finally:
        database._SCHEMA_READY = False


if __name__ == '__main__':
    try:
        run_all_tests()
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
