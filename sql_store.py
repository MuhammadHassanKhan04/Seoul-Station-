"""
Unified SQL Repository for SQLite and PostgreSQL backends.
Enforces atomic stock transfers, double-confirm protection, and non-negative stock invariants.
"""

import os
import json
import datetime


def generate_invoice_number(prefix, record_id):
    date_part = datetime.date.today().strftime('%Y%m%d')
    return f"{prefix}-{date_part}-{int(record_id):04d}"


def _str_ts(val):
    if val is None:
        return ''
    if isinstance(val, datetime.datetime):
        return val.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(val, datetime.date):
        return val.isoformat()
    return str(val)


def _clean_iso_date(val):
    s = (val or '').strip()[:10]
    if not s:
        return ''
    try:
        return datetime.date.fromisoformat(s).isoformat()
    except ValueError:
        return ''


class SqlStore:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------
    # Users & Auth
    # ------------------------------------------
    def get_user_by_email(self, email):
        return self.db.execute(
            "SELECT * FROM users WHERE LOWER(email) = ?", (email.lower().strip(),)
        ).fetchone()

    def get_user_by_id(self, user_id):
        return self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def ensure_ephemeral_user(self, user_id, name, email, role):
        clean_email = (email or '').lower().strip()
        if not clean_email:
            return None
        existing = self.get_user_by_email(clean_email)
        if existing:
            return existing
        safe_role = role if role in ('admin', 'dispatcher', 'user') else 'user'
        self.db.execute(
            """INSERT OR IGNORE INTO users (id, name, email, password_hash, role, is_active)
               VALUES (?, ?, ?, '', ?, 1)""",
            (user_id, name or 'Staff', clean_email, safe_role),
        )
        self.db.commit()
        return self.get_user_by_email(clean_email) or self.get_user_by_id(user_id)

    def list_users(self):
        return self.db.execute(
            "SELECT id, name, email, role, is_active, created_at FROM users WHERE is_active >= 0 ORDER BY role, name"
        ).fetchall()

    def create_user(self, name, email, password_hash, role, creator_id):
        email = email.strip().lower()
        existing = self.get_user_by_email(email)
        if existing:
            return False, "A user with this email already exists."

        self.db.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, 1)",
            (name, email, password_hash, role),
        )
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'CREATE_USER', ?)",
            (creator_id, f"Created account {name} ({email}) as {role}"),
        )
        self.db.commit()
        return True, f"User account for '{name}' created successfully."

    def toggle_user_active(self, user_id, actor_id=None):
        user = self.db.execute("SELECT is_active, name FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            return None
        new_status = 0 if user['is_active'] == 1 else 1
        self.db.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'TOGGLE_USER', ?)",
                (actor_id, f"{'Activated' if new_status == 1 else 'Deactivated'} user {user['name']}"),
            )
        self.db.commit()
        return {'name': user['name'], 'is_active': new_status}

    def update_user(self, user_id, new_password_hash=None, new_role=None, actor_id=None):
        if new_password_hash:
            self.db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_password_hash, user_id))
        if new_role in ('admin', 'dispatcher', 'user'):
            self.db.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'EDIT_USER', ?)",
                (actor_id, f"Updated user #{user_id}"),
            )
        self.db.commit()

    def deactivate_user(self, user_id, actor_id=None):
        self.db.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'DEACTIVATE_USER', ?)",
                (actor_id, f"Deactivated user #{user_id}"),
            )
        self.db.commit()

    def delete_user_account(self, user_id, actor_id=None):
        """Hard-deletes an unused user, or hides & revokes access while freeing email if history exists."""
        user = self.db.execute("SELECT id, name, email FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            return False, "User not found."

        ref_checks = [
            ("stock_batches", "created_by"),
            ("stock_transfers", "created_by"),
            ("stock_transfers", "received_by"),
            ("stock_corrections", "created_by"),
            ("daily_inventory", "created_by"),
            ("closed_daily_sheets", "staff_id"),
            ("notifications", "from_user"),
            ("activity_log", "user_id"),
        ]
        has_refs = False
        for tbl, col in ref_checks:
            cnt = self.db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {col} = ?", (user_id,)).fetchone()[0]
            if cnt > 0:
                has_refs = True
                break

        if not has_refs:
            self.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
            if actor_id:
                self.db.execute(
                    "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'DELETE_USER', ?)",
                    (actor_id, f"Deleted unused user {user['name']} ({user['email']})"),
                )
            self.db.commit()
            return True, f"User '{user['name']}' permanently deleted."

        freed_email = f"deleted_{user_id}_{user['email']}"
        self.db.execute(
            "UPDATE users SET is_active = -1, email = ? WHERE id = ?",
            (freed_email, user_id),
        )
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'DELETE_USER', ?)",
                (actor_id, f"Deleted user {user['name']} ({user['email']}) (past records preserved)"),
            )
        self.db.commit()
        return True, f"User '{user['name']}' deleted from access list (past activity & records preserved)."

    def log_activity(self, user_id, action, details, commit=True):
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, ?, ?)",
            (user_id, action, details),
        )
        if commit:
            self.db.commit()

    def list_activity_log(self, limit=1000):
        rows = self.db.execute("""
            SELECT al.*, u.name as user_name, u.role as user_role
            FROM activity_log al
            LEFT JOIN users u ON al.user_id = u.id
            ORDER BY al.created_at DESC, al.id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------
    # Notifications & Expiry Helpers
    # ------------------------------------------
    def create_admin_alert(self, from_user_id, message, notif_type='activity', transfer_id=None, product_id=None, sheet_id=None, commit=False):
        self.db.execute(
            """INSERT INTO notifications (transfer_id, from_user, to_role, message, is_read, notif_type, product_id, sheet_id)
               VALUES (?, ?, 'admin', ?, 0, ?, ?, ?)""",
            (transfer_id, from_user_id, message, notif_type, product_id, sheet_id),
        )
        if commit:
            self.db.commit()

    def get_expiring_batches(self, days=14, only_undismissed=False):
        today = datetime.date.today()
        cutoff = (today + datetime.timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            SELECT sb.id, sb.product_id, sb.quantity_added, sb.remaining_quantity,
                   sb.expiry_date, sb.invoice_number, sb.notes, sb.is_alert_dismissed, sb.created_at,
                   p.name as product_name, c.name as category_name,
                   COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
                   COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
            FROM stock_batches sb
            JOIN products p ON sb.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN stock_levels sl ON p.id = sl.product_id
            WHERE p.is_active = 1
              AND sb.remaining_quantity > 0
              AND sb.expiry_date <= ?
            GROUP BY sb.id, p.id, c.id, p.name, c.name
            ORDER BY sb.expiry_date ASC, sb.id ASC
        """, (cutoff,)).fetchall()

        results = []
        for r in rows:
            if only_undismissed and r['is_alert_dismissed'] == 1:
                continue
            total_stock = max(0, r['main_stock']) + max(0, r['branch_stock'])
            if total_stock <= 0:
                continue
            try:
                exp_date = datetime.date.fromisoformat(r['expiry_date'])
                days_left = (exp_date - today).days
            except ValueError:
                days_left = 0
            results.append({
                'id': r['id'],
                'product_id': r['product_id'],
                'product_name': r['product_name'],
                'category_name': r['category_name'],
                'expiry_date': r['expiry_date'],
                'days_left': days_left,
                'is_expired': days_left < 0,
                'remaining_quantity': min(r['remaining_quantity'], total_stock),
                'main_stock': max(0, r['main_stock']),
                'branch_stock': max(0, r['branch_stock']),
                'total_stock': total_stock,
                'invoice_number': r['invoice_number'] or f"PO-{r['id']:04d}",
                'is_alert_dismissed': r['is_alert_dismissed'],
                'notes': r['notes'] or '',
            })
        return results

    def _consume_product_batches(self, product_id, qty_sold):
        if qty_sold <= 0:
            return
        # Prefer consuming Branch batches in FEFO order; fall back to remaining_quantity for unsplit legacy stock
        branch_batches = self.db.execute("""
            SELECT id, branch_remaining
            FROM stock_batches
            WHERE product_id = ? AND branch_remaining > 0
            ORDER BY expiry_date ASC, id ASC
        """, (product_id,)).fetchall()

        rem_b = qty_sold
        for b in branch_batches:
            if rem_b <= 0:
                break
            take = min(b['branch_remaining'], rem_b)
            self.db.execute(
                "UPDATE stock_batches SET branch_remaining = CASE WHEN branch_remaining >= ? THEN branch_remaining - ? ELSE 0 END WHERE id = ?",
                (take, take, b['id']),
            )
            rem_b -= take

        batches = self.db.execute("""
            SELECT id, remaining_quantity
            FROM stock_batches
            WHERE product_id = ? AND remaining_quantity > 0
            ORDER BY expiry_date ASC, id ASC
        """, (product_id,)).fetchall()

        rem = qty_sold
        for b in batches:
            if rem <= 0:
                break
            take = min(b['remaining_quantity'], rem)
            self.db.execute(
                "UPDATE stock_batches SET remaining_quantity = CASE WHEN remaining_quantity >= ? THEN remaining_quantity - ? ELSE 0 END WHERE id = ?",
                (take, take, b['id']),
            )
            rem -= take

    def _sync_batches_with_total_stock(self, product_id):
        row = self.db.execute(
            "SELECT COALESCE(SUM(quantity), 0) as total_qty FROM stock_levels WHERE product_id = ? AND location IN ('main_warehouse', 'branch_warehouse')",
            (product_id,),
        ).fetchone()
        total_qty = max(0, row['total_qty'] if row else 0)
        main_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
            (product_id,),
        ).fetchone()
        main_qty = max(0, main_row['quantity'] if main_row else 0)
        branch_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
            (product_id,),
        ).fetchone()
        branch_qty = max(0, branch_row['quantity'] if branch_row else 0)

        batches = self.db.execute("""
            SELECT id, remaining_quantity, main_remaining, branch_remaining
            FROM stock_batches
            WHERE product_id = ? AND (remaining_quantity > 0 OR main_remaining > 0 OR branch_remaining > 0)
            ORDER BY expiry_date ASC, id ASC
        """, (product_id,)).fetchall()

        main_sum = sum(max(0, b['main_remaining']) for b in batches)
        if main_sum > main_qty:
            excess_m = main_sum - main_qty
            for b in batches:
                if excess_m <= 0:
                    break
                cur_m = max(0, b['main_remaining'])
                if cur_m <= 0:
                    continue
                red_m = min(cur_m, excess_m)
                self.db.execute(
                    "UPDATE stock_batches SET main_remaining = main_remaining - ? WHERE id = ?",
                    (red_m, b['id']),
                )
                excess_m -= red_m

        branch_sum = sum(max(0, b['branch_remaining']) for b in batches)
        if branch_sum > branch_qty:
            excess_b = branch_sum - branch_qty
            for b in batches:
                if excess_b <= 0:
                    break
                cur_br = max(0, b['branch_remaining'])
                if cur_br <= 0:
                    continue
                red_b = min(cur_br, excess_b)
                self.db.execute(
                    "UPDATE stock_batches SET branch_remaining = branch_remaining - ? WHERE id = ?",
                    (red_b, b['id']),
                )
                excess_b -= red_b

        batch_sum = sum(max(0, b['remaining_quantity']) for b in batches)
        if batch_sum > total_qty:
            excess = batch_sum - total_qty
            for b in batches:
                if excess <= 0:
                    break
                cur_r = max(0, b['remaining_quantity'])
                if cur_r <= 0:
                    continue
                reduce_by = min(cur_r, excess)
                self.db.execute(
                    "UPDATE stock_batches SET remaining_quantity = remaining_quantity - ? WHERE id = ?",
                    (reduce_by, b['id']),
                )
                excess -= reduce_by

    def get_main_batches_by_product(self):
        rows = self.db.execute("""
            SELECT id, product_id, expiry_date, main_remaining, quantity_added, remaining_quantity, invoice_number
            FROM stock_batches
            WHERE main_remaining > 0
            ORDER BY expiry_date ASC, id ASC
        """).fetchall()
        grouped = {}
        for r in rows:
            pid = r['product_id']
            grouped.setdefault(pid, []).append({
                'id': r['id'],
                'expiry_date': r['expiry_date'],
                'main_remaining': int(r['main_remaining']),
                'quantity_added': int(r['quantity_added']),
                'invoice_number': r['invoice_number'] or f"PO-{r['id']:04d}",
            })
        return grouped

    def list_expiry_tracker_data(self, category_id=None, search='', status_filter='active'):
        today = datetime.date.today()
        soon_cutoff = (today + datetime.timedelta(days=14)).isoformat()
        query = """
            SELECT sb.id, sb.product_id, sb.quantity_added, sb.remaining_quantity, sb.main_remaining,
                   sb.expiry_date, sb.purchase_price, sb.sell_price, sb.invoice_number, sb.notes, sb.created_at,
                   p.name as product_name, p.category_id, c.name as category_name,
                   COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
                   COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock
            FROM stock_batches sb
            JOIN products p ON sb.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN stock_levels sl ON p.id = sl.product_id
            WHERE p.is_active = 1
        """
        params = []
        if category_id:
            query += " AND p.category_id = ?"
            params.append(category_id)
        query += """
            GROUP BY sb.id, p.id, p.name, p.category_id, c.id, c.name, c.display_order
            ORDER BY p.name ASC, sb.expiry_date ASC, sb.id ASC
        """
        rows = self.db.execute(query, params).fetchall()

        term = (search or '').strip().lower()
        products_map = {}
        first_main_seen = set()

        for r in rows:
            if term and term not in r['product_name'].lower() and term not in r['category_name'].lower():
                continue
            main_rem = max(0, int(r['main_remaining'] or 0))
            tot_rem = max(0, int(r['remaining_quantity'] or 0))
            if status_filter == 'main' and main_rem <= 0:
                continue
            if status_filter == 'active' and main_rem <= 0 and tot_rem <= 0:
                continue
            if status_filter == 'soon' and (r['expiry_date'] > soon_cutoff or (main_rem <= 0 and tot_rem <= 0)):
                continue

            try:
                days_left = (datetime.date.fromisoformat(r['expiry_date']) - today).days
            except ValueError:
                days_left = 0

            pid = r['product_id']
            is_next_fefo = False
            if main_rem > 0 and pid not in first_main_seen:
                first_main_seen.add(pid)
                is_next_fefo = True

            if pid not in products_map:
                products_map[pid] = {
                    'product_id': pid,
                    'product_name': r['product_name'],
                    'category_name': r['category_name'],
                    'main_stock': max(0, int(r['main_stock'] or 0)),
                    'branch_stock': max(0, int(r['branch_stock'] or 0)),
                    'batches': [],
                    'earliest_expiry': r['expiry_date'],
                    'main_batched_total': 0,
                }
            if r['expiry_date'] < products_map[pid]['earliest_expiry'] and main_rem > 0:
                products_map[pid]['earliest_expiry'] = r['expiry_date']

            products_map[pid]['main_batched_total'] += main_rem
            products_map[pid]['batches'].append({
                'id': r['id'],
                'expiry_date': r['expiry_date'],
                'days_left': days_left,
                'quantity_added': int(r['quantity_added'] or 0),
                'main_remaining': main_rem,
                'remaining_quantity': tot_rem,
                'dispatched_qty': max(0, int(r['quantity_added'] or 0) - main_rem),
                'invoice_number': r['invoice_number'] or f"PO-{r['id']:04d}",
                'notes': r['notes'] or '',
                'created_at': _str_ts(r['created_at']),
                'is_next_fefo': is_next_fefo,
            })

        grouped_list = list(products_map.values())
        grouped_list.sort(key=lambda x: (x['earliest_expiry'] or '9999-12-31', x['product_name']))
        return grouped_list

    def count_unread_admin_alerts(self):
        row = self.db.execute(
            "SELECT COUNT(*) FROM notifications WHERE to_role = 'admin' AND is_read = 0"
        ).fetchone()
        notif_count = row[0] if row else 0
        expiring = self.get_expiring_batches(days=14, only_undismissed=True)
        return notif_count + len(expiring)

    def get_pending_transfer_count(self):
        row = self.db.execute(
            "SELECT COUNT(*) FROM stock_transfers WHERE to_location = 'branch_warehouse' AND status = 'pending'"
        ).fetchone()
        return row[0] if row else 0

    def list_admin_notifications(self, limit=1000):
        rows = self.db.execute("""
            SELECT n.*, u.name as sender_name, u.role as sender_role,
                   st.product_id as transfer_product_id, st.quantity,
                   COALESCE(p.name, p2.name) as product_name
            FROM notifications n
            LEFT JOIN users u ON n.from_user = u.id
            LEFT JOIN stock_transfers st ON n.transfer_id = st.id
            LEFT JOIN products p ON st.product_id = p.id
            LEFT JOIN products p2 ON n.product_id = p2.id
            WHERE n.to_role = 'admin'
            ORDER BY n.created_at DESC, n.id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def dismiss_batch_expiry_alert(self, batch_id):
        self.db.execute("UPDATE stock_batches SET is_alert_dismissed = 1 WHERE id = ?", (batch_id,))
        self.db.commit()

    def mark_notification_read(self, notif_id):
        self.db.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (notif_id,))
        self.db.commit()

    def mark_all_admin_notifications_read(self):
        self.db.execute("UPDATE notifications SET is_read = 1 WHERE to_role = 'admin'")
        self.db.execute("UPDATE stock_batches SET is_alert_dismissed = 1 WHERE is_alert_dismissed = 0")
        self.db.commit()

    def get_live_status(self, role):
        latest_transfer_row = self.db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM stock_transfers"
        ).fetchone()
        latest_activity_row = self.db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM activity_log"
        ).fetchone()
        latest_transfer = latest_transfer_row[0] if latest_transfer_row else 0
        latest_activity = latest_activity_row[0] if latest_activity_row else 0

        if role == 'admin':
            unread_row = self.db.execute(
                "SELECT COUNT(*) FROM notifications WHERE to_role = 'admin' AND is_read = 0"
            ).fetchone()
            expiring_count = len(self.get_expiring_batches(days=14, only_undismissed=True))
            latest_notif = self.db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM notifications WHERE to_role = 'admin'"
            ).fetchone()
            return {
                'role': 'admin',
                'unread_count': (unread_row[0] if unread_row else 0) + expiring_count,
                'latest_notif_id': latest_notif[0] if latest_notif else 0,
                'latest_transfer_id': latest_transfer,
                'latest_activity_id': latest_activity,
            }

        if role == 'dispatcher':
            return {
                'role': 'dispatcher',
                'latest_transfer_id': latest_transfer,
                'latest_activity_id': latest_activity,
            }

        pending_count = self.get_pending_transfer_count()
        return {
            'role': 'user',
            'pending_count': pending_count,
            'latest_transfer_id': latest_transfer,
            'latest_activity_id': latest_activity,
        }

    # ------------------------------------------
    # Catalog & Stock
    # ------------------------------------------
    def list_categories(self):
        return self.db.execute("SELECT * FROM categories ORDER BY display_order").fetchall()

    def get_category_name(self, category_id):
        row = self.db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
        return row['name'] if row else 'All'

    def count_active_products(self):
        return self.db.execute("SELECT COUNT(*) FROM products WHERE is_active = 1").fetchone()[0]

    def list_products_with_stock(self, category_id=None, low_stock_only=False):
        query = """
            SELECT p.id, p.name, p.category_id, p.low_stock_threshold, p.is_active,
                   p.purchase_price, p.sell_price,
                   c.name as category_name,
                   COALESCE(MAX(CASE WHEN sl.location = 'main_warehouse' THEN sl.quantity END), 0) as main_stock,
                   COALESCE(MAX(CASE WHEN sl.location = 'branch_warehouse' THEN sl.quantity END), 0) as branch_stock,
                   MIN(CASE WHEN sb.remaining_quantity > 0 THEN sb.expiry_date END) as next_expiry
            FROM products p
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN stock_levels sl ON p.id = sl.product_id
            LEFT JOIN stock_batches sb ON p.id = sb.product_id
            WHERE p.is_active = 1
        """
        params = []
        if category_id:
            query += " AND p.category_id = ?"
            params.append(category_id)
        query += " GROUP BY p.id, c.id, c.name, c.display_order ORDER BY c.display_order, p.name"
        rows = self.db.execute(query, params).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d['main_stock'] = max(0, int(d['main_stock'] or 0))
            d['branch_stock'] = max(0, int(d['branch_stock'] or 0))
            if low_stock_only and d['branch_stock'] > d['low_stock_threshold']:
                continue
            results.append(d)
        return results

    def create_product(self, name, category_id, threshold, purchase_price, sell_price, initial_main_stock, expiry_date, creator_id):
        existing = self.db.execute(
            "SELECT id FROM products WHERE name = ? AND category_id = ?",
            (name, category_id),
        ).fetchone()
        if existing:
            return False, f"Product '{name}' already exists in this category.", None

        cursor = self.db.cursor()
        cursor.execute(
            """INSERT INTO products (name, category_id, low_stock_threshold, purchase_price, sell_price, is_active)
               VALUES (?, ?, ?, ?, ?, 1)""",
            (name, category_id, threshold, purchase_price, sell_price),
        )
        product_id = cursor.lastrowid

        for loc in ['main_warehouse', 'branch_warehouse']:
            qty = initial_main_stock if loc == 'main_warehouse' else 0
            cursor.execute(
                "INSERT INTO stock_levels (product_id, location, quantity) VALUES (?, ?, ?)",
                (product_id, loc, qty),
            )

        if initial_main_stock > 0:
            b_cursor = self.db.cursor()
            b_cursor.execute(
                """INSERT INTO stock_batches
                   (product_id, quantity_added, remaining_quantity, main_remaining, expiry_date, purchase_price, sell_price, notes, created_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (product_id, initial_main_stock, initial_main_stock, initial_main_stock, expiry_date, purchase_price, sell_price,
                 'Initial Main Warehouse stock', creator_id),
            )
            batch_id = b_cursor.lastrowid
            inv_num = generate_invoice_number('PO', batch_id)
            self.db.execute("UPDATE stock_batches SET invoice_number = ? WHERE id = ?", (inv_num, batch_id))

        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'ADD_PRODUCT', ?)",
            (creator_id, f"Added product {name} (Purchase: {purchase_price}, Sell: {sell_price})"),
        )
        self.db.commit()
        return True, f"Product '{name}' added successfully.", product_id

    def add_main_stock_batch(self, product_id, quantity, expiry_date, purchase_price, sell_price, notes, creator_id):
        prod = self.db.execute(
            "SELECT id, name, purchase_price, sell_price FROM products WHERE id = ? AND is_active = 1",
            (product_id,),
        ).fetchone()
        if not prod:
            return False, "Product not found.", None, 404

        unit_purchase = purchase_price if (purchase_price is not None and purchase_price >= 0) else float(prod['purchase_price'] or 0)
        unit_sell = sell_price if (sell_price is not None and sell_price >= 0) else float(prod['sell_price'] or 0)

        self.db.execute(
            "UPDATE products SET purchase_price = ?, sell_price = ? WHERE id = ?",
            (unit_purchase, unit_sell, product_id),
        )
        self.db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, 'main_warehouse', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = CASE WHEN stock_levels.quantity < 0 THEN excluded.quantity ELSE stock_levels.quantity + excluded.quantity END,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, quantity))

        b_cursor = self.db.cursor()
        b_cursor.execute("""
            INSERT INTO stock_batches
            (product_id, quantity_added, remaining_quantity, main_remaining, expiry_date, purchase_price, sell_price, notes, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (product_id, quantity, quantity, quantity, expiry_date, unit_purchase, unit_sell, notes or 'Main Warehouse stock-in', creator_id))
        batch_id = b_cursor.lastrowid
        inv_num = generate_invoice_number('PO', batch_id)
        self.db.execute("UPDATE stock_batches SET invoice_number = ? WHERE id = ?", (inv_num, batch_id))

        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'STOCK_IN', ?)",
            (creator_id, f"Added {quantity} units of {prod['name']} to Main Warehouse (Exp: {expiry_date}, {inv_num})"),
        )
        self.db.commit()

        new_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
            (product_id,),
        ).fetchone()
        next_exp_row = self.db.execute(
            "SELECT MIN(expiry_date) as min_exp FROM stock_batches WHERE product_id = ? AND remaining_quantity > 0",
            (product_id,),
        ).fetchone()
        return True, f"Added {quantity} units of {prod['name']} to Main Warehouse ({inv_num}, Exp: {expiry_date}).", {
            'batch_id': batch_id,
            'product_id': product_id,
            'product_name': prod['name'],
            'quantity': quantity,
            'expiry_date': expiry_date,
            'next_expiry': next_exp_row['min_exp'] if next_exp_row else expiry_date,
            'purchase_price': float(unit_purchase),
            'sell_price': float(unit_sell),
            'invoice_number': inv_num,
            'main_stock': new_row['quantity'] if new_row else quantity,
        }, 200

    def add_multiple_expiry_batches(self, product_id, entries, purchase_price, sell_price, notes, creator_id, assign_existing_only=False):
        prod = self.db.execute(
            "SELECT id, name, purchase_price, sell_price FROM products WHERE id = ? AND is_active = 1",
            (product_id,),
        ).fetchone()
        if not prod:
            return False, "Product not found.", None, 404

        clean_entries = []
        for entry in (entries or []):
            exp = (entry.get('expiry_date') or '').strip()
            qty = int(entry.get('quantity') or 0)
            b_note = (entry.get('notes') or notes or '').strip()
            if qty <= 0 or not exp:
                return False, "Every expiry row must have a valid expiry date and positive quantity.", None, 400
            try:
                datetime.date.fromisoformat(exp)
            except ValueError:
                return False, f"Invalid expiry date format: {exp}", None, 400
            clean_entries.append({'expiry_date': exp, 'quantity': qty, 'notes': b_note})

        if not clean_entries:
            return False, "Please add at least one expiry date row.", None, 400

        total_qty = sum(e['quantity'] for e in clean_entries)
        if assign_existing_only:
            m_row = self.db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
                (product_id,),
            ).fetchone()
            curr_main = max(0, m_row['quantity'] if m_row else 0)
            batched_row = self.db.execute(
                "SELECT COALESCE(SUM(main_remaining), 0) as s FROM stock_batches WHERE product_id = ?",
                (product_id,),
            ).fetchone()
            unbatched = max(0, curr_main - max(0, batched_row['s'] if batched_row else 0))
            if total_qty > unbatched:
                return False, f"Only {unbatched} unbatched units exist in Main Warehouse for {prod['name']}.", None, 400

        unit_purchase = purchase_price if (purchase_price is not None and purchase_price > 0) else float(prod['purchase_price'] or 0)
        unit_sell = sell_price if (sell_price is not None and sell_price > 0) else float(prod['sell_price'] or 0)
        if purchase_price is not None and purchase_price >= 0 and not assign_existing_only:
            unit_purchase = purchase_price
        if sell_price is not None and sell_price >= 0 and not assign_existing_only:
            unit_sell = sell_price

        if not assign_existing_only:
            self.db.execute(
                "UPDATE products SET purchase_price = ?, sell_price = ? WHERE id = ?",
                (unit_purchase, unit_sell, product_id),
            )
            self.db.execute("""
                INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                VALUES (?, 'main_warehouse', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id, location) DO UPDATE SET
                    quantity = CASE WHEN stock_levels.quantity < 0 THEN excluded.quantity ELSE stock_levels.quantity + excluded.quantity END,
                    updated_at = CURRENT_TIMESTAMP
            """, (product_id, total_qty))

        created_batches = []
        for item in clean_entries:
            b_cursor = self.db.cursor()
            b_cursor.execute("""
                INSERT INTO stock_batches
                (product_id, quantity_added, remaining_quantity, main_remaining, expiry_date, purchase_price, sell_price, notes, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                product_id, item['quantity'], item['quantity'], item['quantity'],
                item['expiry_date'], unit_purchase, unit_sell,
                item['notes'] or ('Assigned to existing Main stock' if assign_existing_only else 'Multi-expiry Main Warehouse stock-in'),
                creator_id,
            ))
            bid = b_cursor.lastrowid
            inv_num = generate_invoice_number('PO', bid)
            self.db.execute("UPDATE stock_batches SET invoice_number = ? WHERE id = ?", (inv_num, bid))
            created_batches.append({'batch_id': bid, 'expiry_date': item['expiry_date'], 'quantity': item['quantity'], 'invoice_number': inv_num})

        exp_summary = ', '.join(f"{b['expiry_date']} ({b['quantity']})" for b in created_batches)
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'EXPIRY_BATCH_ADD', ?)",
            (creator_id, f"{'Assigned' if assign_existing_only else 'Added'} {len(created_batches)} expiry batches for {prod['name']} ({total_qty} units: {exp_summary})"),
        )
        self.db.commit()
        return True, f"Saved {len(created_batches)} expiry batch(es) for {prod['name']} ({total_qty} total units).", {
            'product_id': product_id,
            'product_name': prod['name'],
            'batches': created_batches,
            'total_quantity': total_qty,
        }, 200

    def update_expiry_batch(self, batch_id, new_expiry_date, new_main_remaining, notes, actor_id):
        batch = self.db.execute(
            """SELECT sb.*, p.name as product_name
               FROM stock_batches sb JOIN products p ON sb.product_id = p.id
               WHERE sb.id = ?""",
            (batch_id,),
        ).fetchone()
        if not batch:
            return False, "Expiry batch not found.", 404
        try:
            datetime.date.fromisoformat(new_expiry_date)
        except ValueError:
            return False, "Invalid expiry date format.", 400
        if new_main_remaining < 0:
            return False, "Main remaining quantity cannot be negative.", 400

        old_main_rem = max(0, int(batch['main_remaining'] or 0))
        delta = new_main_remaining - old_main_rem
        new_tot_rem = max(new_main_remaining, max(0, int(batch['remaining_quantity'] or 0) + delta))
        new_added = max(int(batch['quantity_added'] or 0), new_main_remaining)

        self.db.execute(
            """UPDATE stock_batches
               SET expiry_date = ?, main_remaining = ?, remaining_quantity = ?, quantity_added = ?, notes = ?, is_alert_dismissed = 0
               WHERE id = ?""",
            (new_expiry_date, new_main_remaining, new_tot_rem, new_added, notes or batch['notes'], batch_id),
        )
        if delta != 0:
            m_row = self.db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
                (batch['product_id'],),
            ).fetchone()
            cur_main = max(0, m_row['quantity'] if m_row else 0)
            upd_main = max(0, cur_main + delta)
            self.db.execute("""
                INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                VALUES (?, 'main_warehouse', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id, location) DO UPDATE SET
                    quantity = excluded.quantity,
                    updated_at = CURRENT_TIMESTAMP
            """, (batch['product_id'], upd_main))

        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'EXPIRY_BATCH_EDIT', ?)",
            (actor_id, f"Updated {batch['product_name']} batch #{batch_id}: Exp {batch['expiry_date']}->{new_expiry_date}, Main Left {old_main_rem}->{new_main_remaining}"),
        )
        self.db.commit()
        return True, f"Updated {batch['product_name']} batch ({new_expiry_date}: {new_main_remaining} pcs in Main).", 200

    def update_product(self, product_id, name, category_id, threshold, purchase_price, sell_price, actor_id=None):
        self.db.execute(
            """UPDATE products
               SET name = ?, category_id = ?, low_stock_threshold = ?, purchase_price = ?, sell_price = ?
               WHERE id = ?""",
            (name, category_id, threshold, purchase_price, sell_price, product_id),
        )
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'EDIT_PRODUCT', ?)",
                (actor_id, f"Edited product {name} (Buy: {purchase_price:.2f}, Sell: {sell_price:.2f})"),
            )
        self.db.commit()

    def archive_product(self, product_id, actor_id=None):
        self.db.execute("UPDATE products SET is_active = 0 WHERE id = ?", (product_id,))
        if actor_id:
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'ARCHIVE_PRODUCT', ?)",
                (actor_id, f"Archived product #{product_id}"),
            )
        self.db.commit()

    def list_recent_batches(self, limit=15):
        return self.db.execute("""
            SELECT sb.*, p.name as product_name, c.name as category_name
            FROM stock_batches sb
            JOIN products p ON sb.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            ORDER BY sb.created_at DESC, sb.id DESC
            LIMIT ?
        """, (limit,)).fetchall()

    # ------------------------------------------
    # Dispatch & Transfers
    # ------------------------------------------
    def _allocate_main_batches(self, product_id, quantity, specific_batch_id=None):
        """Allocates Main Warehouse stock in FEFO order (earliest expiry first), or from a chosen batch."""
        breakdown = []
        if specific_batch_id:
            b = self.db.execute(
                "SELECT id, expiry_date, main_remaining FROM stock_batches WHERE id = ? AND product_id = ?",
                (specific_batch_id, product_id),
            ).fetchone()
            if not b:
                return False, "Selected expiry batch not found for this product.", [], ""
            avail_b = max(0, int(b['main_remaining'] or 0))
            if quantity > avail_b:
                return False, f"Batch Exp {b['expiry_date']} only has {avail_b} units left in Main Warehouse.", [], ""
            self.db.execute(
                "UPDATE stock_batches SET main_remaining = main_remaining - ? WHERE id = ?",
                (quantity, b['id']),
            )
            breakdown.append({'batch_id': b['id'], 'expiry_date': b['expiry_date'], 'qty': int(quantity)})
            return True, "", breakdown, f"{b['expiry_date']} ({quantity})"

        batches = self.db.execute("""
            SELECT id, expiry_date, main_remaining
            FROM stock_batches
            WHERE product_id = ? AND main_remaining > 0
            ORDER BY expiry_date ASC, id ASC
        """, (product_id,)).fetchall()

        rem = int(quantity)
        for b in batches:
            if rem <= 0:
                break
            avail_b = max(0, int(b['main_remaining'] or 0))
            if avail_b <= 0:
                continue
            take = min(avail_b, rem)
            self.db.execute(
                "UPDATE stock_batches SET main_remaining = CASE WHEN main_remaining >= ? THEN main_remaining - ? ELSE 0 END WHERE id = ?",
                (take, take, b['id']),
            )
            breakdown.append({'batch_id': b['id'], 'expiry_date': b['expiry_date'], 'qty': take})
            rem -= take

        summary = ', '.join(f"{x['expiry_date']} ({x['qty']})" for x in breakdown) if breakdown else ''
        return True, "", breakdown, summary

    def execute_main_to_branch_dispatch(self, product_id, quantity, notes, actor_id, actor_name, actor_role,
                                        batch_id=None, dispatch_group=None, commit=True):
        prod = self.db.execute(
            "SELECT id, name, purchase_price, sell_price FROM products WHERE id = ? AND is_active = 1",
            (product_id,),
        ).fetchone()
        if not prod:
            return False, "Product not found.", None

        # Atomic check-and-deduct prevents negative Main stock even on concurrent clicks
        cur = self.db.cursor()
        cur.execute(
            """UPDATE stock_levels
               SET quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
               WHERE product_id = ? AND location = 'main_warehouse' AND quantity >= ?""",
            (quantity, product_id, quantity),
        )
        if cur.rowcount != 1:
            src_row = self.db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
                (product_id,),
            ).fetchone()
            avail = max(0, src_row['quantity'] if src_row else 0)
            return False, f"Insufficient stock for {prod['name']}! Available at Main Warehouse: {avail} units. Requested: {quantity}.", None

        ok_b, err_b, breakdown, expiry_summary = self._allocate_main_batches(product_id, quantity, specific_batch_id=batch_id)
        if not ok_b:
            self.db.rollback()
            return False, f"{prod['name']}: {err_b}", None

        new_src_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'main_warehouse'",
            (product_id,),
        ).fetchone()
        remaining_main = max(0, new_src_row['quantity'] if new_src_row else 0)

        t_cursor = self.db.cursor()
        t_cursor.execute(
            """INSERT INTO stock_transfers
               (product_id, from_location, to_location, quantity, status, unit_purchase_price, unit_sell_price,
                expiry_summary, batch_breakdown_json, dispatch_group, notes, created_by)
               VALUES (?, 'main_warehouse', 'branch_warehouse', ?, 'pending', ?, ?, ?, ?, ?, ?, ?)""",
            (
                product_id, quantity, float(prod['purchase_price'] or 0), float(prod['sell_price'] or 0),
                expiry_summary or None, json.dumps(breakdown) if breakdown else None,
                dispatch_group or None, notes, actor_id,
            ),
        )
        transfer_id = t_cursor.lastrowid
        inv_num = generate_invoice_number('TR', transfer_id)
        self.db.execute("UPDATE stock_transfers SET invoice_number = ? WHERE id = ?", (inv_num, transfer_id))

        prod_name = prod['name']
        exp_tag = f" [Exp: {expiry_summary}]" if expiry_summary else ""
        self.db.execute(
            """INSERT INTO notifications (transfer_id, from_user, to_role, message, notif_type, product_id)
               VALUES (?, ?, 'user', ?, 'dispatch', ?)""",
            (transfer_id, actor_id,
             f"Main Warehouse dispatched {quantity} units of {prod_name}{exp_tag} ({inv_num}). Please confirm receipt.",
             product_id),
        )

        if actor_role == 'dispatcher':
            self.create_admin_alert(
                actor_id,
                f"Warehouse Manager {actor_name} dispatched {quantity} units of {prod_name}{exp_tag} to Branch ({inv_num}).",
                notif_type='dispatch', transfer_id=transfer_id, product_id=product_id,
            )

        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'DISPATCH', ?)",
            (actor_id, f"Dispatched {quantity} units of {prod_name}{exp_tag} Main -> Branch ({inv_num})"),
        )
        if commit:
            self.db.commit()

        return True, f"Dispatched {quantity} units of {prod_name} to Branch Warehouse ({inv_num}).", {
            'transfer_id': transfer_id,
            'invoice_number': inv_num,
            'dispatch_group': dispatch_group,
            'product_id': product_id,
            'product_name': prod_name,
            'quantity': quantity,
            'expiry_summary': expiry_summary,
            'remaining_main': remaining_main,
            'main_batches': self.get_main_batches_by_product().get(product_id, []),
        }

    def execute_multi_dispatch(self, items, notes, actor_id, actor_name, actor_role):
        """Atomically dispatches unlimited products with FEFO expiry allocation in one batch."""
        if not items or not isinstance(items, list):
            return False, "Please add at least one product to the dispatch list.", None

        clean_items = []
        for idx, raw in enumerate(items):
            try:
                pid = int(raw.get('product_id') or 0)
                qty = int(raw.get('quantity') or 0)
            except (TypeError, ValueError):
                return False, f"Invalid product or quantity on line {idx + 1}.", None
            bid = raw.get('batch_id')
            try:
                bid = int(bid) if bid not in (None, '', 0, '0', 'auto') else None
            except (TypeError, ValueError):
                bid = None
            if pid <= 0 or qty <= 0:
                return False, f"Line {idx + 1}: product and positive quantity required.", None
            clean_items.append({'product_id': pid, 'quantity': qty, 'batch_id': bid})

        group_code = f"DSP-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}"
        results = []
        for entry in clean_items:
            ok, msg, info = self.execute_main_to_branch_dispatch(
                entry['product_id'], entry['quantity'], notes,
                actor_id, actor_name, actor_role,
                batch_id=entry['batch_id'], dispatch_group=group_code, commit=False,
            )
            if not ok:
                self.db.rollback()
                return False, msg, None
            results.append(info)

        self.db.commit()
        total_units = sum(r['quantity'] for r in results)
        return True, f"Dispatched {len(results)} product(s) ({total_units} total units) to Branch Warehouse ({group_code}).", {
            'dispatch_group': group_code,
            'count': len(results),
            'total_units': total_units,
            'dispatches': results,
        }

    def list_transfers(self, limit=50, to_location=None, statuses=None):
        query = """
            SELECT st.*, p.name as product_name, c.name as category_name,
                   u1.name as creator_name, u2.name as receiver_name
            FROM stock_transfers st
            JOIN products p ON st.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u1 ON st.created_by = u1.id
            LEFT JOIN users u2 ON st.received_by = u2.id
            WHERE 1=1
        """
        params = []
        if to_location:
            query += " AND st.to_location = ?"
            params.append(to_location)
        if statuses:
            placeholders = ', '.join('?' for _ in statuses)
            query += f" AND st.status IN ({placeholders})"
            params.extend(statuses)
        query += " ORDER BY COALESCE(st.received_at, st.created_at) DESC, st.id DESC LIMIT ?"
        params.append(limit)
        return self.db.execute(query, params).fetchall()

    def _ensure_open_sheet_date(self, today_str):
        row = self.db.execute("SELECT MAX(sheet_date) FROM open_branch_sheet").fetchone()
        prev_date = row[0] if (row and row[0]) else None
        if prev_date and prev_date < today_str:
            self.db.execute(
                "UPDATE open_branch_sheet SET day_received = 0, sold = 0, sheet_date = ?, updated_at = CURRENT_TIMESTAMP",
                (today_str,),
            )
            self.db.commit()

    def _record_branch_receipt_in_daily_inventory(self, product_id, qty_received, user_id, new_branch_qty):
        today_str = datetime.date.today().isoformat()
        self._ensure_open_sheet_date(today_str)

        existing = self.db.execute(
            "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
            (today_str, product_id),
        ).fetchone()

        if existing:
            new_day_rcv = max(0, int(existing['day_received']) + qty_received)
            sold_val = max(0, int(existing['sold']))
            night_rcv = max(0, int(existing['night_received']))
            computed_opening = max(0, new_branch_qty - new_day_rcv - night_rcv + sold_val)
            self.db.execute("""
                UPDATE daily_inventory
                SET opening_stock = ?, day_received = ?, closing_stock = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (computed_opening, new_day_rcv, new_branch_qty, existing['id']))
        else:
            opening = max(0, new_branch_qty - qty_received)
            self.db.execute("""
                INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by)
                VALUES (?, ?, ?, ?, 0, 0, ?, 'Auto-logged on receipt', ?)
            """, (today_str, product_id, opening, qty_received, new_branch_qty, user_id))

        self.db.execute("""
            INSERT INTO open_branch_sheet (product_id, day_received, sold, sheet_date, updated_at)
            VALUES (?, ?, 0, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id) DO UPDATE SET
                day_received = open_branch_sheet.day_received + excluded.day_received,
                sheet_date = excluded.sheet_date,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, qty_received, today_str))

        open_row = self.db.execute(
            "SELECT day_received FROM open_branch_sheet WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        return max(0, int(open_row['day_received'])) if open_row else qty_received

    def confirm_transfer_receive(self, transfer_id, action, notes, staff_id, staff_name, is_ephemeral_vercel=False):
        transfer = self.db.execute(
            "SELECT * FROM stock_transfers WHERE id = ?", (transfer_id,)
        ).fetchone()
        if not transfer:
            msg = (
                "Transfer dispatch record not found because Vercel temporary storage (/tmp) reset across containers. Connect Cloud PostgreSQL (DATABASE_URL via Vercel Storage) in Vercel Settings."
                if is_ephemeral_vercel
                else "Transfer dispatch record not found."
            )
            return False, msg, None, 404

        if transfer['status'] != 'pending':
            msg = f"Dispatch #{transfer_id} has already been marked as {transfer['status'].replace('_', ' ')}."
            return False, msg, None, 400

        if action not in ('received', 'not_received'):
            return False, "Invalid receipt action.", None, 400

        # Atomic state transition so double-clicks never double-credit Branch stock
        note_text = notes or ('Confirmed by staff' if action == 'received' else 'Reported NOT received by staff')
        cur = self.db.cursor()
        cur.execute(
            """UPDATE stock_transfers
               SET status = ?, received_by = ?, received_at = CURRENT_TIMESTAMP, notes = ?
               WHERE id = ? AND status = 'pending'""",
            (action, staff_id, note_text, transfer_id),
        )
        if cur.rowcount != 1:
            return False, f"Dispatch #{transfer_id} was already processed.", None, 400

        prod = self.db.execute("SELECT name FROM products WHERE id = ?", (transfer['product_id'],)).fetchone()
        prod_name = prod['name'] if prod else "Item"
        inv_num = transfer['invoice_number'] or f"TR-{transfer_id:04d}"

        if action == 'received':
            self.db.execute("""
                INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id, location) DO UPDATE SET
                    quantity = CASE WHEN stock_levels.quantity < 0 THEN excluded.quantity ELSE stock_levels.quantity + excluded.quantity END,
                    updated_at = CURRENT_TIMESTAMP
            """, (transfer['product_id'], transfer['quantity']))

            b_row = self.db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
                (transfer['product_id'],),
            ).fetchone()
            new_branch_qty = max(0, b_row['quantity'] if b_row else transfer['quantity'])

            day_received_total = self._record_branch_receipt_in_daily_inventory(
                transfer['product_id'], transfer['quantity'], staff_id, new_branch_qty
            )

            if transfer['batch_breakdown_json']:
                try:
                    for b_item in json.loads(transfer['batch_breakdown_json']):
                        bid = int(b_item.get('batch_id') or 0)
                        bqty = int(b_item.get('qty') or 0)
                        if bid > 0 and bqty > 0:
                            self.db.execute(
                                "UPDATE stock_batches SET branch_remaining = branch_remaining + ? WHERE id = ?",
                                (bqty, bid),
                            )
                except Exception:
                    pass

            self.create_admin_alert(
                staff_id,
                f"Staff {staff_name} confirmed receipt of {transfer['quantity']} units of {prod_name} ({inv_num}).",
                notif_type='delivery', transfer_id=transfer_id, product_id=transfer['product_id'],
            )
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'RECEIVE_STOCK', ?)",
                (staff_id, f"Confirmed receipt of {transfer['quantity']} units of {prod_name} ({inv_num})"),
            )
            self.db.commit()

            msg = f"Confirmed receipt of {transfer['quantity']} units of {prod_name}. Added to Branch Stock!"
            return True, msg, {
                'status': 'received',
                'transfer_id': transfer_id,
                'product_id': transfer['product_id'],
                'quantity': transfer['quantity'],
                'day_received': day_received_total,
                'branch_stock': new_branch_qty,
            }, 200

        # action == 'not_received' -> restore Main stock & Main expiry batches atomically
        self.db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = CASE WHEN stock_levels.quantity < 0 THEN excluded.quantity ELSE stock_levels.quantity + excluded.quantity END,
                updated_at = CURRENT_TIMESTAMP
        """, (transfer['product_id'], transfer['from_location'], transfer['quantity']))

        if transfer['batch_breakdown_json']:
            try:
                for b_item in json.loads(transfer['batch_breakdown_json']):
                    bid = int(b_item.get('batch_id') or 0)
                    bqty = int(b_item.get('qty') or 0)
                    if bid > 0 and bqty > 0:
                        self.db.execute(
                            "UPDATE stock_batches SET main_remaining = main_remaining + ? WHERE id = ?",
                            (bqty, bid),
                        )
            except Exception:
                pass

        self.create_admin_alert(
            staff_id,
            f"ALERT: Staff {staff_name} reported {transfer['quantity']} units of {prod_name} ({inv_num}) NOT received! Message: {notes}",
            notif_type='delivery', transfer_id=transfer_id, product_id=transfer['product_id'],
        )
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'NOT_RECEIVED', ?)",
            (staff_id, f"Reported {transfer['quantity']} units of {prod_name} NOT received ({inv_num}): {notes}"),
        )
        self.db.commit()

        msg = f"Report submitted to Admin: {transfer['quantity']} units of {prod_name} marked as Not Received."
        return True, msg, {
            'status': 'not_received',
            'transfer_id': transfer_id,
        }, 200

    def confirm_all_pending_transfers(self, staff_id, staff_name):
        pending = self.db.execute(
            "SELECT id FROM stock_transfers WHERE to_location = 'branch_warehouse' AND status = 'pending' ORDER BY id ASC"
        ).fetchall()
        if not pending:
            return False, "No pending deliveries to confirm.", 0
        confirmed = 0
        for row in pending:
            ok, _, _, _ = self.confirm_transfer_receive(row['id'], 'received', 'Bulk confirmed by staff', staff_id, staff_name)
            if ok:
                confirmed += 1
        return True, f"Confirmed receipt of {confirmed} pending shipment(s)! Stock added to Branch.", confirmed

    # ------------------------------------------
    # Daily Inventory, Staff Sold, Short Alert & Corrections
    # ------------------------------------------
    def _get_opening_stock_for_date(self, product_id, date_str):
        today_str = datetime.date.today().isoformat()
        if date_str >= today_str:
            stock_row = self.db.execute(
                "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
                (product_id,),
            ).fetchone()
            return max(0, stock_row['quantity'] if stock_row else 0)

        prev_row = self.db.execute("""
            SELECT closing_stock FROM daily_inventory
            WHERE product_id = ? AND date < ?
            ORDER BY date DESC LIMIT 1
        """, (product_id, date_str)).fetchone()
        if prev_row:
            return max(0, prev_row['closing_stock'])

        stock_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
            (product_id,),
        ).fetchone()
        return max(0, stock_row['quantity'] if stock_row else 0)

    def get_inventory_view_rows(self, date_str):
        products = self.db.execute("""
            SELECT p.id, p.name, p.category_id, p.low_stock_threshold, c.name as category_name
            FROM products p
            JOIN categories c ON p.category_id = c.id
            WHERE p.is_active = 1
            ORDER BY c.display_order, p.name
        """).fetchall()

        inventory_data = []
        for p in products:
            row = self.db.execute(
                "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
                (date_str, p['id']),
            ).fetchone()
            if row:
                inventory_data.append({
                    'product_id': p['id'],
                    'product_name': p['name'],
                    'category_id': p['category_id'],
                    'category_name': p['category_name'],
                    'low_stock_threshold': p['low_stock_threshold'],
                    'opening_stock': max(0, row['opening_stock']),
                    'day_received': max(0, row['day_received']),
                    'sold': max(0, row['sold']),
                    'night_received': max(0, row['night_received']),
                    'closing_stock': max(0, row['closing_stock']),
                    'notes': row['notes'] or '',
                })
            else:
                opening_stock = self._get_opening_stock_for_date(p['id'], date_str)
                inventory_data.append({
                    'product_id': p['id'],
                    'product_name': p['name'],
                    'category_id': p['category_id'],
                    'category_name': p['category_name'],
                    'low_stock_threshold': p['low_stock_threshold'],
                    'opening_stock': opening_stock,
                    'day_received': 0,
                    'sold': 0,
                    'night_received': 0,
                    'closing_stock': opening_stock,
                    'notes': '',
                })
        return products, inventory_data

    def save_admin_daily_inventory(self, date_str, items, actor_id, actor_role, actor_name):
        prod_names = {r['id']: r['name'] for r in self.db.execute("SELECT id, name FROM products").fetchall()}
        validated = []
        for item in items:
            prod_id = int(item['product_id'])
            opening = max(0, int(item.get('opening_stock', 0)))
            day_rcv = max(0, int(item.get('day_received', 0)))
            sold = max(0, int(item.get('sold', 0)))
            night_rcv = max(0, int(item.get('night_received', 0)))
            notes = item.get('notes', '')
            avail = opening + day_rcv + night_rcv
            closing = avail - sold
            if closing < 0:
                pname = prod_names.get(prod_id, f'Product #{prod_id}')
                return False, f"Cannot save negative closing stock for {pname} (Available: {avail}, Sold: {sold})."
            validated.append((prod_id, opening, day_rcv, sold, night_rcv, closing, notes))

        today_str = datetime.date.today().isoformat()
        for prod_id, opening, day_rcv, sold, night_rcv, closing, notes in validated:
            existing_inv = self.db.execute(
                "SELECT sold FROM daily_inventory WHERE date = ? AND product_id = ?",
                (date_str, prod_id),
            ).fetchone()
            prev_sold = existing_inv['sold'] if existing_inv else 0
            delta_sold = max(0, sold - prev_sold)

            self.db.execute("""
                INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(date, product_id) DO UPDATE SET
                    opening_stock = excluded.opening_stock,
                    day_received = excluded.day_received,
                    sold = excluded.sold,
                    night_received = excluded.night_received,
                    closing_stock = excluded.closing_stock,
                    notes = excluded.notes,
                    updated_at = CURRENT_TIMESTAMP
            """, (date_str, prod_id, opening, day_rcv, sold, night_rcv, closing, notes, actor_id))

            if date_str >= today_str:
                self.db.execute("""
                    INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                    VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(product_id, location) DO UPDATE SET
                        quantity = excluded.quantity,
                        updated_at = CURRENT_TIMESTAMP
                """, (prod_id, closing))

            if delta_sold > 0:
                self._consume_product_batches(prod_id, delta_sold)

        if actor_role != 'admin':
            self.create_admin_alert(actor_id, f"Staff {actor_name} updated daily inventory for {date_str}.", notif_type='sales')
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'ADMIN_INVENTORY', ?)",
            (actor_id, f"Saved daily inventory sheet for {date_str} ({len(validated)} products)"),
        )
        self.db.commit()
        return True, f"Inventory for {date_str} saved permanently to history."

    def get_user_dashboard_data(self, today_str):
        self._ensure_open_sheet_date(today_str)
        all_products = self.list_products_with_stock()
        open_rows = self.db.execute("SELECT * FROM open_branch_sheet").fetchall()
        open_map = {r['product_id']: r for r in open_rows}

        stock_rows = []
        total_sold_today = 0
        for p in all_products:
            actual_branch = max(0, int(p['branch_stock']))
            open_row = open_map.get(p['id'])
            received_today = max(0, int(open_row['day_received'])) if open_row else 0
            sold_today = max(0, int(open_row['sold'])) if open_row else 0
            opening = max(0, actual_branch - received_today + sold_today)
            remaining = max(0, opening + received_today - sold_today)

            total_sold_today += sold_today
            stock_rows.append({
                'id': p['id'],
                'name': p['name'],
                'category_id': p['category_id'],
                'category_name': p['category_name'],
                'low_stock_threshold': p['low_stock_threshold'],
                'opening': opening,
                'received_today': received_today,
                'sold_today': sold_today,
                'remaining': remaining,
                'branch_stock': actual_branch,
                'sell_price': float(p.get('sell_price') or 0),
            })

        pending_transfers = self.list_transfers(limit=50, to_location='branch_warehouse', statuses=['pending'])
        categories = self.list_categories()
        return all_products, stock_rows, pending_transfers, categories, total_sold_today

    def get_user_stock_in_hand_data(self, today_str, category_id=None, search='', filter_mode='in_hand'):
        """Returns Branch Staff Stock-in-Hand rows with remaining qty & per-batch expiry countdowns."""
        _, stock_rows, _, categories, total_sold_today = self.get_user_dashboard_data(today_str)
        today = datetime.date.today()

        b_rows = self.db.execute("""
            SELECT id, product_id, expiry_date, branch_remaining, invoice_number
            FROM stock_batches
            WHERE branch_remaining > 0
            ORDER BY expiry_date ASC, id ASC
        """).fetchall()

        batches_by_prod = {}
        for r in b_rows:
            pid = r['product_id']
            try:
                days_left = (datetime.date.fromisoformat(r['expiry_date']) - today).days
            except ValueError:
                days_left = 0

            if days_left < 0:
                time_label = f"Expired {-days_left}d ago"
                urgency = 'danger'
            elif days_left == 0:
                time_label = "Expires today"
                urgency = 'danger'
            elif days_left <= 14:
                time_label = f"{days_left}d left"
                urgency = 'warning'
            elif days_left <= 60:
                time_label = f"{days_left}d left (~{days_left // 30 or 1} mo)"
                urgency = 'info'
            else:
                months = days_left // 30
                time_label = f"{days_left}d left (~{months} mo)"
                urgency = 'ok'

            batches_by_prod.setdefault(pid, []).append({
                'id': r['id'],
                'expiry_date': r['expiry_date'],
                'qty': int(r['branch_remaining']),
                'days_left': days_left,
                'time_label': time_label,
                'urgency': urgency,
            })

        total_in_hand_products = 0
        total_units_in_hand = 0
        total_sell_value = 0.0
        expiring_soon_batches = 0
        low_stock_count = 0

        enriched_all = []
        term = (search or '').strip().lower()

        for row in stock_rows:
            qty_left = max(0, int(row['branch_stock']))
            p_batches = batches_by_prod.get(row['id'], [])
            batched_sum = sum(b['qty'] for b in p_batches)
            # Cap shown batch quantities smoothly if branch stock is lower than raw sum
            if batched_sum > qty_left and qty_left >= 0:
                rem_cap = qty_left
                capped_batches = []
                for b in p_batches:
                    if rem_cap <= 0:
                        break
                    take = min(b['qty'], rem_cap)
                    capped_batches.append({**b, 'qty': take})
                    rem_cap -= take
                p_batches = capped_batches
                batched_sum = sum(b['qty'] for b in p_batches)

            unbatched_qty = max(0, qty_left - batched_sum)
            next_exp = p_batches[0] if p_batches else None
            has_expiring_soon = any(b['days_left'] <= 14 for b in p_batches)
            is_low = qty_left <= row['low_stock_threshold']

            if qty_left > 0:
                total_in_hand_products += 1
                total_units_in_hand += qty_left
                total_sell_value += qty_left * float(row['sell_price'] or 0)
            if is_low:
                low_stock_count += 1
            expiring_soon_batches += sum(1 for b in p_batches if b['days_left'] <= 14)

            if category_id and row['category_id'] != category_id:
                continue
            if term and term not in row['name'].lower() and term not in row['category_name'].lower():
                continue
            if filter_mode == 'in_hand' and qty_left <= 0:
                continue
            if filter_mode == 'soon' and not has_expiring_soon:
                continue
            if filter_mode == 'low_stock' and not is_low:
                continue

            enriched_all.append({
                **row,
                'batches': p_batches,
                'unbatched_qty': unbatched_qty,
                'next_expiry': next_exp['expiry_date'] if next_exp else None,
                'next_days_left': next_exp['days_left'] if next_exp else 999999,
                'has_expiring_soon': has_expiring_soon,
                'is_low_stock': is_low,
                'line_sell_value': qty_left * float(row['sell_price'] or 0),
            })

        enriched_all.sort(key=lambda x: (x['next_days_left'], -x['branch_stock'], x['name']))

        return {
            'items': enriched_all,
            'categories': categories,
            'summary': {
                'products_in_hand': total_in_hand_products,
                'total_units_in_hand': total_units_in_hand,
                'total_sold_today': total_sold_today,
                'expiring_soon_batches': expiring_soon_batches,
                'low_stock_count': low_stock_count,
                'total_sell_value': total_sell_value,
            },
        }

    def get_closed_sheet(self, sheet_id):
        row = self.db.execute(
            "SELECT * FROM closed_daily_sheets WHERE id = ?", (sheet_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d['created_at'] = _str_ts(d.get('created_at'))
        try:
            d['items'] = json.loads(d.get('items_json') or '[]')
        except Exception:
            d['items'] = []
        return d

    def list_closed_sheets(self, limit=200):
        rows = self.db.execute(
            "SELECT * FROM closed_daily_sheets ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d['created_at'] = _str_ts(d.get('created_at'))
            try:
                d['items'] = json.loads(d.get('items_json') or '[]')
            except Exception:
                d['items'] = []
            results.append(d)
        return results

    def get_latest_closed_sheet(self):
        row = self.db.execute(
            "SELECT * FROM closed_daily_sheets ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d['created_at'] = _str_ts(d.get('created_at'))
        try:
            d['items'] = json.loads(d.get('items_json') or '[]')
        except Exception:
            d['items'] = []
        return d

    def save_staff_sold(self, today_str, items, staff_id, staff_name, close_day=False):
        self._ensure_open_sheet_date(today_str)
        all_products = self.list_products_with_stock()
        prod_rows = {p['id']: p for p in all_products}
        open_map = {
            r['product_id']: r
            for r in self.db.execute("SELECT * FROM open_branch_sheet").fetchall()
        }

        staged_map = {}
        for item in items:
            prod_id = int(item['product_id'])
            sold = int(item.get('sold', 0))
            if sold < 0:
                return False, "Sold quantity cannot be negative.", None, 400
            prod_info = prod_rows.get(prod_id)
            if not prod_info:
                return False, f"Product #{prod_id} not found.", None, 404

            actual_branch = max(0, int(prod_info['branch_stock'] or 0))
            open_row = open_map.get(prod_id)
            day_rcv = max(0, int(open_row['day_received'])) if open_row else 0
            prev_open_sold = max(0, int(open_row['sold'])) if open_row else 0
            opening = max(0, actual_branch - day_rcv + prev_open_sold)
            avail = opening + day_rcv

            if sold > avail:
                return (
                    False,
                    f"Cannot sell {sold} units of {prod_info['name']} — only {avail} unit(s) available in Branch!",
                    None,
                    400,
                )

            closing = avail - sold
            delta_sold = sold - prev_open_sold
            staged_map[prod_id] = (opening, day_rcv, sold, closing, delta_sold)

        updated_summary = []
        for prod_id, (opening, day_rcv, sold, closing, delta_sold) in staged_map.items():
            existing_inv = self.db.execute(
                "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
                (today_str, prod_id),
            ).fetchone()

            if existing_inv:
                cum_day_rcv = max(0, int(existing_inv['day_received']))
                cum_night_rcv = max(0, int(existing_inv['night_received']))
                cum_sold = max(0, int(existing_inv['sold']) + delta_sold)
                inv_opening = max(0, closing - cum_day_rcv - cum_night_rcv + cum_sold)
                self.db.execute("""
                    UPDATE daily_inventory
                    SET opening_stock = ?, sold = ?, closing_stock = ?, notes = 'Staff sales saved', updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (inv_opening, cum_sold, closing, existing_inv['id']))
            else:
                self.db.execute("""
                    INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?, 'Staff sales saved', ?, CURRENT_TIMESTAMP)
                """, (today_str, prod_id, opening, day_rcv, sold, closing, staff_id))

            self.db.execute("""
                INSERT INTO open_branch_sheet (product_id, day_received, sold, sheet_date, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id) DO UPDATE SET
                    day_received = excluded.day_received,
                    sold = excluded.sold,
                    sheet_date = excluded.sheet_date,
                    updated_at = CURRENT_TIMESTAMP
            """, (prod_id, day_rcv, sold, today_str))

            self.db.execute("""
                INSERT INTO stock_levels (product_id, location, quantity, updated_at)
                VALUES (?, 'branch_warehouse', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_id, location) DO UPDATE SET
                    quantity = excluded.quantity,
                    updated_at = CURRENT_TIMESTAMP
            """, (prod_id, closing))

            if delta_sold > 0:
                self._consume_product_batches(prod_id, delta_sold)

            updated_summary.append({'product_id': prod_id, 'sold': sold, 'remaining': closing})

        if close_day:
            sheet_items = []
            total_opening = 0
            total_received = 0
            total_sold = 0
            total_closing = 0
            total_sell_value = 0.0
            sold_parts = []

            for p in all_products:
                pid = p['id']
                if pid in staged_map:
                    op, dr, sd, cl, _ = staged_map[pid]
                else:
                    actual_b = max(0, int(p['branch_stock']))
                    orow = open_map.get(pid)
                    dr = max(0, int(orow['day_received'])) if orow else 0
                    sd = max(0, int(orow['sold'])) if orow else 0
                    op = max(0, actual_b - dr + sd)
                    cl = max(0, op + dr - sd)
                    # Guarantee a calendar history row exists for every active product on close
                    existing_inv = self.db.execute(
                        "SELECT id FROM daily_inventory WHERE date = ? AND product_id = ?",
                        (today_str, pid),
                    ).fetchone()
                    if not existing_inv:
                        self.db.execute("""
                            INSERT INTO daily_inventory (date, product_id, opening_stock, day_received, sold, night_received, closing_stock, notes, created_by, updated_at)
                            VALUES (?, ?, ?, ?, ?, 0, ?, 'Day close sheet snapshot', ?, CURRENT_TIMESTAMP)
                        """, (today_str, pid, op, dr, sd, cl, staff_id))

                sp = float(p.get('sell_price') or 0)
                line_val = round(sd * sp, 2)
                total_opening += op
                total_received += dr
                total_sold += sd
                total_closing += cl
                total_sell_value += line_val
                if sd > 0 or dr > 0 or op > 0 or cl > 0:
                    sheet_items.append({
                        'product_id': pid,
                        'name': p['name'],
                        'category_name': p['category_name'],
                        'opening_stock': op,
                        'day_received': dr,
                        'sold': sd,
                        'closing_stock': cl,
                        'sell_price': sp,
                        'sell_value': line_val,
                    })
                if sd > 0:
                    sold_parts.append(f"{p['name']}: Sold {sd} (Rem: {cl})")

            if not sheet_items:
                # Keep full product snapshot even if all stock counts are zero so sheet PDF never lacks rows
                sheet_items = [{
                    'product_id': p['id'],
                    'name': p['name'],
                    'category_name': p['category_name'],
                    'opening_stock': 0,
                    'day_received': 0,
                    'sold': 0,
                    'closing_stock': 0,
                    'sell_price': float(p.get('sell_price') or 0),
                    'sell_value': 0.0,
                } for p in all_products]

            sc = self.db.cursor()
            sc.execute("""
                INSERT INTO closed_daily_sheets
                (sheet_date, staff_id, staff_name, total_opening, total_received, total_sold, total_closing, total_sell_value, items_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                today_str, staff_id, staff_name,
                total_opening, total_received, total_sold, total_closing, round(total_sell_value, 2),
                json.dumps(sheet_items),
            ))
            sheet_id = sc.lastrowid

            # Roll over immediately so closing_stock becomes next sheet Opening Stock with Day Receive=0, Sold=0
            self.db.execute(
                "UPDATE open_branch_sheet SET day_received = 0, sold = 0, sheet_date = ?, updated_at = CURRENT_TIMESTAMP",
                (today_str,),
            )

            preview = ', '.join(sold_parts[:8]) if sold_parts else f"{len(sheet_items)} item(s) checked"
            if len(sold_parts) > 8:
                preview += f" (+{len(sold_parts) - 8} more)"
            alert_msg = (
                f"DAILY SHEET CLOSED ({today_str}) by {staff_name} — "
                f"Opening: {total_opening} | Day Recv: {total_received} | Sold: {total_sold} | Closing Total: {total_closing} "
                f"({preview})"
            )
            self.create_admin_alert(staff_id, alert_msg, notif_type='daily_sheet', sheet_id=sheet_id)
            self.db.execute(
                "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'CLOSE_DAY_SHEET', ?)",
                (staff_id, f"Sheet #{sheet_id}: {alert_msg}"),
            )
            self.db.commit()
            return True, f"Day Sheet #{sheet_id} saved & shared with Admin! Next Opening Stock automatically set to Closing Total.", {
                'closed': True,
                'sheet_id': sheet_id,
                'updated': updated_summary,
                'total_closing': total_closing,
            }, 200

        sold_parts = []
        total_sold_pcs = 0
        for p_id, (_, _, s_qty, rem_qty, _) in staged_map.items():
            total_sold_pcs += s_qty
            if s_qty > 0:
                p_nm = prod_rows[p_id]['name']
                sold_parts.append(f"{p_nm}: Sold {s_qty} (Rem: {rem_qty})")

        if sold_parts:
            preview = ', '.join(sold_parts[:8])
            if len(sold_parts) > 8:
                preview += f" (+{len(sold_parts) - 8} more)"
            detail_msg = f"SALES REPORT: Staff {staff_name} ({today_str}) — {preview} | Total Sold: {total_sold_pcs} units."
        else:
            detail_msg = f"Staff {staff_name} saved daily sold sheet for {today_str} (Total Sold: 0 units across {len(updated_summary)} items)."

        self.create_admin_alert(staff_id, detail_msg, notif_type='sales')
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'STAFF_SOLD', ?)",
            (staff_id, detail_msg),
        )
        self.db.commit()
        return True, f"Saved sold counts for {len(updated_summary)} item(s) into Admin History.", updated_summary, 200

    def send_staff_short_alert(self, product_id, note, staff_id, staff_name):
        prod = self.db.execute(
            "SELECT id, name FROM products WHERE id = ? AND is_active = 1", (product_id,)
        ).fetchone()
        if not prod:
            return False, "Product not found", 0, 404

        b_row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = 'branch_warehouse'",
            (product_id,),
        ).fetchone()
        branch_qty = max(0, b_row['quantity'] if b_row else 0)

        alert_msg = (
            f"SHORTAGE ALERT: Staff {staff_name} flagged {prod['name']} as short — "
            f"Current Branch Stock on hand: {branch_qty} units."
        )
        if note:
            alert_msg += f" Note: {note}"

        self.create_admin_alert(staff_id, alert_msg, notif_type='shortage', product_id=product_id)
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'SHORT_ALERT', ?)",
            (staff_id, alert_msg),
        )
        self.db.commit()
        reply_msg = f"Shortage alert sent to Admin for {prod['name']} (Branch stock: {branch_qty} units)."
        return True, reply_msg, branch_qty, 200

    def apply_stock_correction(self, product_id, location, new_quantity, reason, admin_id):
        row = self.db.execute(
            "SELECT quantity FROM stock_levels WHERE product_id = ? AND location = ?",
            (product_id, location),
        ).fetchone()
        old_quantity = max(0, row['quantity'] if row else 0)

        self.db.execute("""
            INSERT INTO stock_levels (product_id, location, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, location) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
        """, (product_id, location, new_quantity))

        self.db.execute("""
            INSERT INTO stock_corrections (product_id, location, old_quantity, new_quantity, reason, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (product_id, location, old_quantity, new_quantity, reason, admin_id))

        # Keep today's daily_inventory aligned whenever branch stock is manually corrected
        if location == 'branch_warehouse':
            today_str = datetime.date.today().isoformat()
            inv = self.db.execute(
                "SELECT * FROM daily_inventory WHERE date = ? AND product_id = ?",
                (today_str, product_id),
            ).fetchone()
            if inv:
                day_rcv = max(0, int(inv['day_received']))
                night_rcv = max(0, int(inv['night_received']))
                sold_val = max(0, int(inv['sold']))
                new_opening = max(0, new_quantity - day_rcv - night_rcv + sold_val)
                self.db.execute("""
                    UPDATE daily_inventory
                    SET opening_stock = ?, closing_stock = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (new_opening, new_quantity, inv['id']))

            open_row = self.db.execute(
                "SELECT * FROM open_branch_sheet WHERE product_id = ?", (product_id,)
            ).fetchone()
            if open_row:
                o_rcv = max(0, int(open_row['day_received']))
                o_sold = max(0, int(open_row['sold']))
                if new_quantity - o_rcv + o_sold < 0:
                    o_rcv = max(0, new_quantity + o_sold)
                    self.db.execute(
                        "UPDATE open_branch_sheet SET day_received = ?, updated_at = CURRENT_TIMESTAMP WHERE product_id = ?",
                        (o_rcv, product_id),
                    )

        prod = self.db.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()
        prod_name = prod['name'] if prod else f"ID {product_id}"
        self.db.execute(
            "INSERT INTO activity_log (user_id, action, details) VALUES (?, 'CORRECTION', ?)",
            (admin_id, f"Corrected {prod_name} at {location} from {old_quantity} to {new_quantity}. Reason: {reason}"),
        )

        self._sync_batches_with_total_stock(product_id)
        self.db.commit()
        return prod_name, old_quantity

    def reset_all_operational_data(self):
        """Deletes all stock levels, batches, transfers, sheets, alerts, logs, and resets product prices."""
        import database
        database.reset_all_stock(self.db)
        self.db.execute("UPDATE products SET purchase_price = 0, sell_price = 0")
        self.db.commit()

    def list_corrections(self, limit=50):
        return self.db.execute("""
            SELECT sc.*, p.name as product_name, c.name as category_name, u.name as creator_name
            FROM stock_corrections sc
            JOIN products p ON sc.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u ON sc.created_by = u.id
            ORDER BY sc.created_at DESC
            LIMIT ?
        """, (limit,)).fetchall()

    # ------------------------------------------
    # History, Invoices & Settings
    # ------------------------------------------
    def query_history_data(self, from_date='', to_date='', category_id=None, limit=2000):
        from_date = _clean_iso_date(from_date)
        to_date = _clean_iso_date(to_date)
        inv_query = """
            SELECT di.*, p.name as product_name, p.sell_price, p.purchase_price,
                   c.name as category_name, u.name as creator_name
            FROM daily_inventory di
            JOIN products p ON di.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u ON di.created_by = u.id
            WHERE 1=1
        """
        inv_params = []
        if from_date:
            inv_query += " AND di.date >= ?"
            inv_params.append(from_date)
        if to_date:
            inv_query += " AND di.date <= ?"
            inv_params.append(to_date)
        if category_id:
            inv_query += " AND p.category_id = ?"
            inv_params.append(category_id)
        inv_query += f" ORDER BY di.date DESC, c.display_order, p.name LIMIT {int(limit)}"
        inventory_records = self.db.execute(inv_query, inv_params).fetchall()

        trans_query = """
            SELECT st.*, p.name as product_name, c.name as category_name,
                   u1.name as creator_name, u2.name as receiver_name
            FROM stock_transfers st
            JOIN products p ON st.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u1 ON st.created_by = u1.id
            LEFT JOIN users u2 ON st.received_by = u2.id
            WHERE 1=1
        """
        trans_params = []
        if from_date:
            trans_query += " AND DATE(st.created_at) >= ?"
            trans_params.append(from_date)
        if to_date:
            trans_query += " AND DATE(st.created_at) <= ?"
            trans_params.append(to_date)
        if category_id:
            trans_query += " AND p.category_id = ?"
            trans_params.append(category_id)
        trans_query += f" ORDER BY st.created_at DESC LIMIT {int(limit)}"
        transfer_records = self.db.execute(trans_query, trans_params).fetchall()

        corr_query = """
            SELECT sc.*, p.name as product_name, c.name as category_name, u.name as creator_name
            FROM stock_corrections sc
            JOIN products p ON sc.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u ON sc.created_by = u.id
            WHERE 1=1
        """
        corr_params = []
        if from_date:
            corr_query += " AND DATE(sc.created_at) >= ?"
            corr_params.append(from_date)
        if to_date:
            corr_query += " AND DATE(sc.created_at) <= ?"
            corr_params.append(to_date)
        if category_id:
            corr_query += " AND p.category_id = ?"
            corr_params.append(category_id)
        corr_query += f" ORDER BY sc.created_at DESC LIMIT {int(limit)}"
        correction_records = self.db.execute(corr_query, corr_params).fetchall()

        batch_query = """
            SELECT sb.*, p.name as product_name, c.name as category_name, u.name as creator_name
            FROM stock_batches sb
            JOIN products p ON sb.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u ON sb.created_by = u.id
            WHERE 1=1
        """
        batch_params = []
        if from_date:
            batch_query += " AND DATE(sb.created_at) >= ?"
            batch_params.append(from_date)
        if to_date:
            batch_query += " AND DATE(sb.created_at) <= ?"
            batch_params.append(to_date)
        if category_id:
            batch_query += " AND p.category_id = ?"
            batch_params.append(category_id)
        batch_query += f" ORDER BY sb.created_at DESC, sb.id DESC LIMIT {int(limit)}"
        batch_records = self.db.execute(batch_query, batch_params).fetchall()

        short_items = self.list_products_with_stock(category_id=category_id, low_stock_only=True)
        return inventory_records, transfer_records, correction_records, batch_records, short_items

    def query_user_history(self, from_date='', to_date='', category_id=None):
        from_date = _clean_iso_date(from_date)
        to_date = _clean_iso_date(to_date)
        inv_query = """
            SELECT di.*, p.name as product_name, c.name as category_name
            FROM daily_inventory di
            JOIN products p ON di.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            WHERE 1=1
        """
        inv_params = []
        if from_date:
            inv_query += " AND di.date >= ?"
            inv_params.append(from_date)
        if to_date:
            inv_query += " AND di.date <= ?"
            inv_params.append(to_date)
        if category_id:
            inv_query += " AND p.category_id = ?"
            inv_params.append(category_id)
        inv_query += " ORDER BY di.date DESC LIMIT 150"
        inventory_records = self.db.execute(inv_query, inv_params).fetchall()

        trans_query = """
            SELECT st.*, p.name as product_name, c.name as category_name
            FROM stock_transfers st
            JOIN products p ON st.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            WHERE st.to_location = 'branch_warehouse'
        """
        trans_params = []
        if from_date:
            trans_query += " AND DATE(st.created_at) >= ?"
            trans_params.append(from_date)
        if to_date:
            trans_query += " AND DATE(st.created_at) <= ?"
            trans_params.append(to_date)
        if category_id:
            trans_query += " AND p.category_id = ?"
            trans_params.append(category_id)
        trans_query += " ORDER BY st.created_at DESC LIMIT 150"
        transfer_records = self.db.execute(trans_query, trans_params).fetchall()
        return inventory_records, transfer_records

    def get_invoice_payload(self, inv_type, record_id):
        if inv_type == 'transfer':
            t = self.db.execute("""
                SELECT st.*, p.name as product_name, c.name as category_name,
                       u1.name as creator_name, u2.name as receiver_name
                FROM stock_transfers st
                JOIN products p ON st.product_id = p.id
                JOIN categories c ON p.category_id = c.id
                LEFT JOIN users u1 ON st.created_by = u1.id
                LEFT JOIN users u2 ON st.received_by = u2.id
                WHERE st.id = ?
            """, (record_id,)).fetchone()
            if not t:
                return None
            inv_num = t['invoice_number'] or f"TR-{t['id']:04d}"
            qty = int(t['quantity'])
            p_price = float(t['unit_purchase_price'] or 0)
            s_price = float(t['unit_sell_price'] or 0)
            return {
                'title': 'Dispatch Transfer Invoice',
                'invoice_number': inv_num,
                'inv_type': 'transfer',
                'record_id': record_id,
                'meta': [
                    ('Date', _str_ts(t['created_at'])[:16]),
                    ('From', t['from_location'].replace('_', ' ').title()),
                    ('To', t['to_location'].replace('_', ' ').title()),
                    ('Status', t['status'].replace('_', ' ').title()),
                    ('Expiry Batch', t['expiry_summary'] or '-'),
                    ('Dispatched By', t['creator_name'] or '-'),
                    ('Confirmed By', t['receiver_name'] or 'Pending'),
                    ('Notes', t['notes'] or '-'),
                ],
                'items': [{
                    'name': t['product_name'],
                    'category': t['category_name'],
                    'expiry_summary': t['expiry_summary'] or '-',
                    'quantity': qty,
                    'purchase_price': p_price,
                    'sell_price': s_price,
                    'line_purchase': qty * p_price,
                    'line_sell': qty * s_price,
                }],
                'total_purchase': qty * p_price,
                'total_sell': qty * s_price,
            }

        if inv_type == 'group':
            rows = self.db.execute("""
                SELECT st.*, p.name as product_name, c.name as category_name,
                       u1.name as creator_name, u2.name as receiver_name
                FROM stock_transfers st
                JOIN products p ON st.product_id = p.id
                JOIN categories c ON p.category_id = c.id
                LEFT JOIN users u1 ON st.created_by = u1.id
                LEFT JOIN users u2 ON st.received_by = u2.id
                WHERE st.dispatch_group = ?
                ORDER BY st.id ASC
            """, (str(record_id),)).fetchall()
            if not rows:
                return None
            first = rows[0]
            items = []
            tot_p = 0.0
            tot_s = 0.0
            for t in rows:
                q = int(t['quantity'])
                pp = float(t['unit_purchase_price'] or 0)
                sp = float(t['unit_sell_price'] or 0)
                tot_p += q * pp
                tot_s += q * sp
                items.append({
                    'name': t['product_name'],
                    'category': t['category_name'],
                    'expiry_summary': t['expiry_summary'] or '-',
                    'quantity': q,
                    'purchase_price': pp,
                    'sell_price': sp,
                    'line_purchase': q * pp,
                    'line_sell': q * sp,
                })
            return {
                'title': 'Combined Dispatch Invoice',
                'invoice_number': str(record_id),
                'inv_type': 'group',
                'record_id': str(record_id),
                'meta': [
                    ('Date', _str_ts(first['created_at'])[:16]),
                    ('From', 'Main Warehouse'),
                    ('To', 'Branch Warehouse'),
                    ('Total Items', str(len(items))),
                    ('Dispatched By', first['creator_name'] or '-'),
                    ('Notes', first['notes'] or '-'),
                ],
                'items': items,
                'total_purchase': tot_p,
                'total_sell': tot_s,
            }

        b = self.db.execute("""
            SELECT sb.*, p.name as product_name, c.name as category_name, u.name as creator_name
            FROM stock_batches sb
            JOIN products p ON sb.product_id = p.id
            JOIN categories c ON p.category_id = c.id
            LEFT JOIN users u ON sb.created_by = u.id
            WHERE sb.id = ?
        """, (record_id,)).fetchone()
        if not b:
            return None
        inv_num = b['invoice_number'] or f"PO-{b['id']:04d}"
        qty = int(b['quantity_added'])
        p_price = float(b['purchase_price'] or 0)
        s_price = float(b['sell_price'] or 0)
        return {
            'title': 'Main Warehouse Stock-In Invoice',
            'invoice_number': inv_num,
            'inv_type': 'batch',
            'record_id': record_id,
            'meta': [
                ('Date', _str_ts(b['created_at'])[:16]),
                ('Warehouse', 'Main Warehouse'),
                ('Expiry Date', b['expiry_date']),
                ('Added By', b['creator_name'] or '-'),
                ('Notes', b['notes'] or '-'),
            ],
            'items': [{
                'name': b['product_name'],
                'category': b['category_name'],
                'quantity': qty,
                'purchase_price': p_price,
                'sell_price': s_price,
                'line_purchase': qty * p_price,
                'line_sell': qty * s_price,
            }],
            'total_purchase': qty * p_price,
            'total_sell': qty * s_price,
        }

    def get_smtp_config(self):
        rows = self.db.execute("SELECT setting_key, setting_value FROM app_settings").fetchall()
        saved = {r['setting_key']: r['setting_value'] for r in rows}
        return {
            'smtp_host': saved.get('smtp_host') or os.environ.get('SMTP_HOST', 'smtp.gmail.com'),
            'smtp_port': saved.get('smtp_port') or os.environ.get('SMTP_PORT', '587'),
            'smtp_user': saved.get('smtp_user') or os.environ.get('SMTP_USER', ''),
            'smtp_pass': saved.get('smtp_pass') or os.environ.get('SMTP_PASS', ''),
            'smtp_from': saved.get('smtp_from') or os.environ.get('SMTP_FROM', ''),
        }

    def save_smtp_config(self, values_map):
        for k, val in values_map.items():
            if k == 'smtp_pass' and not val:
                continue
            self.db.execute("""
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES (?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value
            """, (k, val))
        self.db.commit()
