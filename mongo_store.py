"""
Native MongoDB Backend for Seoul Station Stock Management System.
Uses sequential integer IDs (`counters`), unique indexes, atomic stock transfers,
and exact feature parity with SqlStore.
"""

import os
import datetime
from urllib.parse import urlparse
from pymongo import MongoClient, ReturnDocument, ASCENDING, DESCENDING
from werkzeug.security import generate_password_hash
import database


_MONGO_CLIENT = None
_CUSTOM_CLIENT = None
_CUSTOM_DB_NAME = None


def set_custom_client(client, db_name='seoul_station'):
    """Allows tests (e.g. mongomock) to inject an in-memory MongoClient."""
    global _CUSTOM_CLIENT, _CUSTOM_DB_NAME
    _CUSTOM_CLIENT = client
    _CUSTOM_DB_NAME = db_name


def _now_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _extract_db_name(uri):
    env_name = os.environ.get('MONGODB_DB', '').strip()
    if env_name:
        return env_name
    parsed = urlparse(uri)
    path = (parsed.path or '').lstrip('/')
    if path:
        return path.split('/')[0]
    return 'seoul_station'


def get_mongo_db():
    global _MONGO_CLIENT
    if _CUSTOM_CLIENT is not None:
        return _CUSTOM_CLIENT[_CUSTOM_DB_NAME or 'seoul_station']

    uri = database.MONGODB_URI or database._resolve_mongo_url()
    if not uri:
        raise RuntimeError("MONGODB_URI is not configured.")

    if _MONGO_CLIENT is None:
        client_kwargs = {
            'serverSelectionTimeoutMS': 8000,
            'connectTimeoutMS': 8000,
        }
        try:
            import certifi
            client_kwargs['tlsCAFile'] = certifi.where()
        except ImportError:
            pass
        _MONGO_CLIENT = MongoClient(uri, **client_kwargs)
    return _MONGO_CLIENT[_extract_db_name(uri)]


def ensure_indexes():
    db = get_mongo_db()
    db.users.create_index([('id', ASCENDING)], unique=True)
    db.users.create_index([('email', ASCENDING)], unique=True)
    db.categories.create_index([('id', ASCENDING)], unique=True)
    db.categories.create_index([('name', ASCENDING)], unique=True)
    db.products.create_index([('id', ASCENDING)], unique=True)
    db.stock_levels.create_index([('product_id', ASCENDING), ('location', ASCENDING)], unique=True)
    db.stock_batches.create_index([('id', ASCENDING)], unique=True)
    db.stock_batches.create_index([('product_id', ASCENDING), ('expiry_date', ASCENDING)])
    db.stock_transfers.create_index([('id', ASCENDING)], unique=True)
    db.stock_corrections.create_index([('id', ASCENDING)], unique=True)
    db.daily_inventory.create_index([('id', ASCENDING)], unique=True)
    db.daily_inventory.create_index([('date', ASCENDING), ('product_id', ASCENDING)], unique=True)
    db.notifications.create_index([('id', ASCENDING)], unique=True)
    db.notifications.create_index([('to_role', ASCENDING), ('is_read', ASCENDING)])
    db.activity_log.create_index([('id', ASCENDING)], unique=True)
    db.app_settings.create_index([('setting_key', ASCENDING)], unique=True)


def _next_id(db, name):
    doc = db.counters.find_one_and_update(
        {'_id': name},
        {'$inc': {'seq': 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc['seq'])


def _clean(doc):
    if doc is None:
        return None
    out = dict(doc)
    out.pop('_id', None)
    return out


def generate_invoice_number(prefix, record_id):
    date_part = datetime.date.today().strftime('%Y%m%d')
    return f"{prefix}-{date_part}-{int(record_id):04d}"


def seed_initial_data():
    db = get_mongo_db()
    ts = _now_str()

    if db.users.find_one({'email': 'admin@seoulstation.com'}) is None:
        uid = _next_id(db, 'users')
        db.users.insert_one({
            'id': uid,
            'name': 'Admin',
            'email': 'admin@seoulstation.com',
            'password_hash': generate_password_hash('admin123', method='pbkdf2:sha256'),
            'role': 'admin',
            'is_active': 1,
            'created_at': ts,
        })

    cat_map = {}
    for name, order in database.SEED_CATEGORIES:
        existing_cat = db.categories.find_one({'name': name})
        if existing_cat is None:
            cid = _next_id(db, 'categories')
            db.categories.insert_one({'id': cid, 'name': name, 'display_order': order})
            cat_map[name] = cid
        else:
            cat_map[name] = existing_cat['id']

    for cat_name, prod_list in database.SEED_PRODUCTS.items():
        cid = cat_map[cat_name]
        for pname in prod_list:
            existing_prod = db.products.find_one({'name': pname, 'category_id': cid})
            if existing_prod is None:
                pid = _next_id(db, 'products')
                db.products.insert_one({
                    'id': pid,
                    'name': pname,
                    'category_id': cid,
                    'low_stock_threshold': 20,
                    'purchase_price': 0.0,
                    'sell_price': 0.0,
                    'is_active': 1,
                    'created_at': ts,
                })
            else:
                pid = existing_prod['id']

            for loc in ('main_warehouse', 'branch_warehouse'):
                if db.stock_levels.find_one({'product_id': pid, 'location': loc}) is None:
                    db.stock_levels.insert_one({
                        'product_id': pid,
                        'location': loc,
                        'quantity': 0,
                        'updated_at': ts,
                    })


class MongoStore:
    def __init__(self, db=None):
        self.db = db if db is not None else get_mongo_db()

    def reset_all_stock(self):
        ts = _now_str()
        self.db.notifications.delete_many({})
        self.db.stock_transfers.delete_many({})
        self.db.stock_corrections.delete_many({})
        self.db.daily_inventory.delete_many({})
        self.db.stock_batches.delete_many({})
        self.db.activity_log.delete_many({})
        self.db.stock_levels.update_many({}, {'$set': {'quantity': 0, 'updated_at': ts}})

    # ------------------------------------------
    # Helpers
    # ------------------------------------------
    def _cat_map(self):
        return {c['id']: _clean(c) for c in self.db.categories.find({})}

    def _user_map(self):
        return {u['id']: _clean(u) for u in self.db.users.find({})}

    def _prod_map(self):
        return {p['id']: _clean(p) for p in self.db.products.find({})}

    # ------------------------------------------
    # Users & Auth
    # ------------------------------------------
    def get_user_by_email(self, email):
        return _clean(self.db.users.find_one({'email': email.lower().strip()}))

    def get_user_by_id(self, user_id):
        return _clean(self.db.users.find_one({'id': int(user_id)}))

    def ensure_ephemeral_user(self, user_id, name, email, role):
        existing = self.get_user_by_id(user_id)
        if existing:
            return existing
        self.db.users.insert_one({
            'id': int(user_id),
            'name': name,
            'email': email.lower().strip(),
            'password_hash': '',
            'role': role,
            'is_active': 1,
            'created_at': _now_str(),
        })
        return self.get_user_by_id(user_id)

    def list_users(self):
        rows = [_clean(u) for u in self.db.users.find({})]
        rows.sort(key=lambda u: (u.get('role', ''), u.get('name', '')))
        return rows

    def create_user(self, name, email, password_hash, role, creator_id):
        email = email.strip().lower()
        if self.get_user_by_email(email):
            return False, "A user with this email already exists."

        uid = _next_id(self.db, 'users')
        self.db.users.insert_one({
            'id': uid,
            'name': name,
            'email': email,
            'password_hash': password_hash,
            'role': role,
            'is_active': 1,
            'created_at': _now_str(),
        })
        self.log_activity(creator_id, 'CREATE_USER', f"Created account {name} ({email}) as {role}")
        return True, f"User account for '{name}' created successfully."

    def toggle_user_active(self, user_id, actor_id=None):
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        new_status = 0 if user['is_active'] == 1 else 1
        self.db.users.update_one({'id': int(user_id)}, {'$set': {'is_active': new_status}})
        if actor_id:
            self.log_activity(actor_id, 'TOGGLE_USER', f"{'Activated' if new_status == 1 else 'Deactivated'} user {user['name']}")
        return {'name': user['name'], 'is_active': new_status}

    def update_user(self, user_id, new_password_hash=None, new_role=None, actor_id=None):
        updates = {}
        if new_password_hash:
            updates['password_hash'] = new_password_hash
        if new_role in ('admin', 'dispatcher', 'user'):
            updates['role'] = new_role
        if updates:
            self.db.users.update_one({'id': int(user_id)}, {'$set': updates})
            if actor_id:
                self.log_activity(actor_id, 'EDIT_USER', f"Updated user #{user_id}")

    def deactivate_user(self, user_id, actor_id=None):
        self.db.users.update_one({'id': int(user_id)}, {'$set': {'is_active': 0}})
        if actor_id:
            self.log_activity(actor_id, 'DEACTIVATE_USER', f"Deactivated user #{user_id}")

    def log_activity(self, user_id, action, details, commit=True):
        aid = _next_id(self.db, 'activity_log')
        self.db.activity_log.insert_one({
            'id': aid,
            'user_id': int(user_id),
            'action': action,
            'details': details,
            'created_at': _now_str(),
        })

    def list_activity_log(self, limit=1000):
        users = self._user_map()
        rows = [_clean(a) for a in self.db.activity_log.find({})]
        rows.sort(key=lambda a: (a.get('created_at', ''), a['id']), reverse=True)
        rows = rows[:limit]
        for a in rows:
            u = users.get(a.get('user_id'), {})
            a['user_name'] = u.get('name') or 'System'
            a['user_role'] = u.get('role') or '-'
        return rows

    # ------------------------------------------
    # Notifications & Expiry Helpers
    # ------------------------------------------
    def create_admin_alert(self, from_user_id, message, notif_type='activity', transfer_id=None, product_id=None, commit=False):
        nid = _next_id(self.db, 'notifications')
        self.db.notifications.insert_one({
            'id': nid,
            'transfer_id': int(transfer_id) if transfer_id is not None else None,
            'from_user': int(from_user_id),
            'to_role': 'admin',
            'message': message,
            'is_read': 0,
            'notif_type': notif_type,
            'product_id': int(product_id) if product_id is not None else None,
            'created_at': _now_str(),
        })

    def get_expiring_batches(self, days=14, only_undismissed=False):
        today = datetime.date.today()
        cutoff = (today + datetime.timedelta(days=days)).isoformat()
        cats = self._cat_map()
        prods = {p['id']: p for p in self.db.products.find({'is_active': 1})}
        stocks = {}
        for s in self.db.stock_levels.find({}):
            stocks.setdefault(s['product_id'], {})[s['location']] = max(0, int(s.get('quantity', 0)))

        batches = list(self.db.stock_batches.find({
            'remaining_quantity': {'$gt': 0},
            'expiry_date': {'$lte': cutoff},
        }))
        batches.sort(key=lambda b: (b['expiry_date'], b['id']))

        results = []
        for b in batches:
            if only_undismissed and b.get('is_alert_dismissed', 0) == 1:
                continue
            p = prods.get(b['product_id'])
            if not p:
                continue
            st = stocks.get(p['id'], {})
            main_qty = st.get('main_warehouse', 0)
            branch_qty = st.get('branch_warehouse', 0)
            total_stock = main_qty + branch_qty
            if total_stock <= 0:
                continue
            try:
                exp_date = datetime.date.fromisoformat(b['expiry_date'])
                days_left = (exp_date - today).days
            except ValueError:
                days_left = 0
            c = cats.get(p['category_id'], {})
            results.append({
                'id': b['id'],
                'product_id': p['id'],
                'product_name': p['name'],
                'category_name': c.get('name', ''),
                'expiry_date': b['expiry_date'],
                'days_left': days_left,
                'is_expired': days_left < 0,
                'remaining_quantity': min(int(b['remaining_quantity']), total_stock),
                'main_stock': main_qty,
                'branch_stock': branch_qty,
                'total_stock': total_stock,
                'invoice_number': b.get('invoice_number') or f"PO-{b['id']:04d}",
                'is_alert_dismissed': b.get('is_alert_dismissed', 0),
                'notes': b.get('notes') or '',
            })
        return results

    def _consume_product_batches(self, product_id, qty_sold):
        if qty_sold <= 0:
            return
        batches = list(self.db.stock_batches.find({
            'product_id': int(product_id),
            'remaining_quantity': {'$gt': 0},
        }))
        batches.sort(key=lambda b: (b['expiry_date'], b['id']))
        rem = qty_sold
        for b in batches:
            if rem <= 0:
                break
            take = min(int(b['remaining_quantity']), rem)
            new_rem = max(0, int(b['remaining_quantity']) - take)
            self.db.stock_batches.update_one({'id': b['id']}, {'$set': {'remaining_quantity': new_rem}})
            rem -= take

    def _sync_batches_with_total_stock(self, product_id):
        pid = int(product_id)
        total_qty = 0
        for s in self.db.stock_levels.find({'product_id': pid}):
            if s.get('location') in ('main_warehouse', 'branch_warehouse'):
                total_qty += max(0, int(s.get('quantity', 0)))
        batches = list(self.db.stock_batches.find({'product_id': pid, 'remaining_quantity': {'$gt': 0}}))
        batches.sort(key=lambda b: (b['expiry_date'], b['id']))
        batch_sum = sum(int(b['remaining_quantity']) for b in batches)
        if batch_sum > total_qty:
            excess = batch_sum - total_qty
            for b in batches:
                if excess <= 0:
                    break
                take = min(int(b['remaining_quantity']), excess)
                self.db.stock_batches.update_one(
                    {'id': b['id']},
                    {'$set': {'remaining_quantity': max(0, int(b['remaining_quantity']) - take)}},
                )
                excess -= take

    def count_unread_admin_alerts(self):
        notif_count = self.db.notifications.count_documents({'to_role': 'admin', 'is_read': 0})
        expiring = self.get_expiring_batches(days=14, only_undismissed=True)
        return notif_count + len(expiring)

    def get_pending_transfer_count(self):
        return self.db.stock_transfers.count_documents({'to_location': 'branch_warehouse', 'status': 'pending'})

    def list_admin_notifications(self, limit=1000):
        users = self._user_map()
        prods = self._prod_map()
        transfers = {t['id']: t for t in self.db.stock_transfers.find({})}
        rows = [_clean(n) for n in self.db.notifications.find({'to_role': 'admin'})]
        rows.sort(key=lambda n: (n.get('created_at', ''), n['id']), reverse=True)
        rows = rows[:limit]
        for n in rows:
            u = users.get(n.get('from_user'), {})
            n['sender_name'] = u.get('name')
            n['sender_role'] = u.get('role')
            tr = transfers.get(n.get('transfer_id'))
            n['transfer_product_id'] = tr['product_id'] if tr else None
            n['quantity'] = tr['quantity'] if tr else None
            pid = (tr['product_id'] if tr else None) or n.get('product_id')
            n['product_name'] = prods.get(pid, {}).get('name') if pid else None
        return rows

    def dismiss_batch_expiry_alert(self, batch_id):
        self.db.stock_batches.update_one({'id': int(batch_id)}, {'$set': {'is_alert_dismissed': 1}})

    def mark_notification_read(self, notif_id):
        self.db.notifications.update_one({'id': int(notif_id)}, {'$set': {'is_read': 1}})

    def mark_all_admin_notifications_read(self):
        self.db.notifications.update_many({'to_role': 'admin'}, {'$set': {'is_read': 1}})
        self.db.stock_batches.update_many({'is_alert_dismissed': 0}, {'$set': {'is_alert_dismissed': 1}})

    def get_live_status(self, role):
        max_tr_doc = self.db.stock_transfers.find_one({}, sort=[('id', DESCENDING)])
        max_act_doc = self.db.activity_log.find_one({}, sort=[('id', DESCENDING)])
        latest_tr = max_tr_doc['id'] if max_tr_doc else 0
        latest_act = max_act_doc['id'] if max_act_doc else 0

        if role == 'admin':
            unread_count = self.count_unread_admin_alerts()
            max_n_doc = self.db.notifications.find_one({'to_role': 'admin'}, sort=[('id', DESCENDING)])
            return {
                'role': 'admin',
                'unread_count': unread_count,
                'latest_notif_id': max_n_doc['id'] if max_n_doc else 0,
                'latest_transfer_id': latest_tr,
                'latest_activity_id': latest_act,
            }
        if role == 'dispatcher':
            return {
                'role': 'dispatcher',
                'latest_transfer_id': latest_tr,
                'latest_activity_id': latest_act,
            }
        return {
            'role': 'user',
            'pending_count': self.get_pending_transfer_count(),
            'latest_transfer_id': latest_tr,
            'latest_activity_id': latest_act,
        }

    # ------------------------------------------
    # Catalog & Stock
    # ------------------------------------------
    def list_categories(self):
        rows = [_clean(c) for c in self.db.categories.find({})]
        rows.sort(key=lambda c: c.get('display_order', 0))
        return rows

    def get_category_name(self, category_id):
        doc = self.db.categories.find_one({'id': int(category_id)})
        return doc['name'] if doc else 'All'

    def count_active_products(self):
        return self.db.products.count_documents({'is_active': 1})

    def list_products_with_stock(self, category_id=None, low_stock_only=False):
        cats = self._cat_map()
        query = {'is_active': 1}
        if category_id:
            query['category_id'] = int(category_id)
        prods = [_clean(p) for p in self.db.products.find(query)]

        stocks = {}
        for s in self.db.stock_levels.find({}):
            stocks.setdefault(s['product_id'], {})[s['location']] = max(0, int(s.get('quantity', 0)))

        next_exp = {}
        for b in self.db.stock_batches.find({'remaining_quantity': {'$gt': 0}}):
            pid = b['product_id']
            exp = b.get('expiry_date', '')
            if exp and (pid not in next_exp or exp < next_exp[pid]):
                next_exp[pid] = exp

        results = []
        for p in prods:
            st = stocks.get(p['id'], {})
            main_stock = st.get('main_warehouse', 0)
            branch_stock = st.get('branch_warehouse', 0)
            if low_stock_only and branch_stock > p.get('low_stock_threshold', 20):
                continue
            c = cats.get(p['category_id'], {})
            p['category_name'] = c.get('name', '')
            p['_cat_order'] = c.get('display_order', 0)
            p['main_stock'] = main_stock
            p['branch_stock'] = branch_stock
            p['next_expiry'] = next_exp.get(p['id'])
            results.append(p)

        results.sort(key=lambda r: (r['_cat_order'], r['name']))
        for r in results:
            r.pop('_cat_order', None)
        return results

    def create_product(self, name, category_id, threshold, purchase_price, sell_price, initial_main_stock, expiry_date, creator_id):
        if self.db.products.find_one({'name': name, 'category_id': int(category_id)}):
            return False, f"Product '{name}' already exists in this category.", None

        ts = _now_str()
        pid = _next_id(self.db, 'products')
        self.db.products.insert_one({
            'id': pid,
            'name': name,
            'category_id': int(category_id),
            'low_stock_threshold': int(threshold),
            'purchase_price': float(purchase_price),
            'sell_price': float(sell_price),
            'is_active': 1,
            'created_at': ts,
        })
        for loc in ('main_warehouse', 'branch_warehouse'):
            qty = int(initial_main_stock) if loc == 'main_warehouse' else 0
            self.db.stock_levels.insert_one({'product_id': pid, 'location': loc, 'quantity': qty, 'updated_at': ts})

        if initial_main_stock > 0:
            bid = _next_id(self.db, 'stock_batches')
            inv_num = generate_invoice_number('PO', bid)
            self.db.stock_batches.insert_one({
                'id': bid,
                'product_id': pid,
                'quantity_added': int(initial_main_stock),
                'remaining_quantity': int(initial_main_stock),
                'expiry_date': expiry_date,
                'purchase_price': float(purchase_price),
                'sell_price': float(sell_price),
                'invoice_number': inv_num,
                'notes': 'Initial Main Warehouse stock',
                'is_alert_dismissed': 0,
                'created_by': int(creator_id),
                'created_at': ts,
            })

        self.log_activity(creator_id, 'ADD_PRODUCT', f"Added product {name} (Purchase: {purchase_price}, Sell: {sell_price})")
        return True, f"Product '{name}' added successfully.", pid

    def add_main_stock_batch(self, product_id, quantity, expiry_date, purchase_price, sell_price, notes, creator_id):
        pid = int(product_id)
        prod = self.db.products.find_one({'id': pid, 'is_active': 1})
        if not prod:
            return False, "Product not found.", None, 404

        ts = _now_str()
        unit_purchase = purchase_price if (purchase_price is not None and purchase_price >= 0) else float(prod.get('purchase_price', 0) or 0)
        unit_sell = sell_price if (sell_price is not None and sell_price >= 0) else float(prod.get('sell_price', 0) or 0)

        self.db.products.update_one(
            {'id': pid},
            {'$set': {'purchase_price': float(unit_purchase), 'sell_price': float(unit_sell)}},
        )
        stock_doc = self.db.stock_levels.find_one_and_update(
            {'product_id': pid, 'location': 'main_warehouse'},
            {'$inc': {'quantity': int(quantity)}, '$set': {'updated_at': ts}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

        bid = _next_id(self.db, 'stock_batches')
        inv_num = generate_invoice_number('PO', bid)
        self.db.stock_batches.insert_one({
            'id': bid,
            'product_id': pid,
            'quantity_added': int(quantity),
            'remaining_quantity': int(quantity),
            'expiry_date': expiry_date,
            'purchase_price': float(unit_purchase),
            'sell_price': float(unit_sell),
            'invoice_number': inv_num,
            'notes': notes or 'Main Warehouse stock-in',
            'is_alert_dismissed': 0,
            'created_by': int(creator_id),
            'created_at': ts,
        })
        self.log_activity(creator_id, 'STOCK_IN', f"Added {quantity} units of {prod['name']} to Main Warehouse (Exp: {expiry_date}, {inv_num})")
        exp_dates = [b.get('expiry_date', '') for b in self.db.stock_batches.find({'product_id': pid, 'remaining_quantity': {'$gt': 0}}) if b.get('expiry_date')]
        next_exp = min(exp_dates) if exp_dates else expiry_date
        return True, f"Added {quantity} units of {prod['name']} to Main Warehouse ({inv_num}, Exp: {expiry_date}).", {
            'batch_id': bid,
            'product_id': pid,
            'product_name': prod['name'],
            'quantity': int(quantity),
            'expiry_date': expiry_date,
            'next_expiry': next_exp,
            'purchase_price': float(unit_purchase),
            'sell_price': float(unit_sell),
            'invoice_number': inv_num,
            'main_stock': int(stock_doc['quantity']) if stock_doc else int(quantity),
        }, 200

    def update_product(self, product_id, name, category_id, threshold, purchase_price, sell_price, actor_id=None):
        self.db.products.update_one(
            {'id': int(product_id)},
            {'$set': {
                'name': name,
                'category_id': int(category_id),
                'low_stock_threshold': int(threshold),
                'purchase_price': float(purchase_price),
                'sell_price': float(sell_price),
            }},
        )
        if actor_id:
            self.log_activity(actor_id, 'EDIT_PRODUCT', f"Edited product {name} (Buy: {purchase_price:.2f}, Sell: {sell_price:.2f})")

    def archive_product(self, product_id, actor_id=None):
        self.db.products.update_one({'id': int(product_id)}, {'$set': {'is_active': 0}})
        if actor_id:
            self.log_activity(actor_id, 'ARCHIVE_PRODUCT', f"Archived product #{product_id}")

    def list_recent_batches(self, limit=15):
        prods = self._prod_map()
        cats = self._cat_map()
        batches = [_clean(b) for b in self.db.stock_batches.find({})]
        batches.sort(key=lambda b: (b.get('created_at', ''), b['id']), reverse=True)
        batches = batches[:limit]
        for b in batches:
            p = prods.get(b['product_id'], {})
            c = cats.get(p.get('category_id'), {})
            b['product_name'] = p.get('name', '')
            b['category_name'] = c.get('name', '')
        return batches

    # ------------------------------------------
    # Dispatch & Transfers
    # ------------------------------------------
    def execute_main_to_branch_dispatch(self, product_id, quantity, notes, actor_id, actor_name, actor_role):
        pid = int(product_id)
        qty = int(quantity)
        prod = self.db.products.find_one({'id': pid, 'is_active': 1})
        if not prod:
            return False, "Product not found.", None

        ts = _now_str()
        updated_main = self.db.stock_levels.find_one_and_update(
            {'product_id': pid, 'location': 'main_warehouse', 'quantity': {'$gte': qty}},
            {'$inc': {'quantity': -qty}, '$set': {'updated_at': ts}},
            return_document=ReturnDocument.AFTER,
        )
        if updated_main is None:
            src_row = self.db.stock_levels.find_one({'product_id': pid, 'location': 'main_warehouse'})
            avail = max(0, int(src_row['quantity']) if src_row else 0)
            return False, f"Insufficient stock! Available at Main Warehouse: {avail} units. You requested {qty}.", None

        remaining_main = max(0, int(updated_main['quantity']))
        tid = _next_id(self.db, 'stock_transfers')
        inv_num = generate_invoice_number('TR', tid)
        self.db.stock_transfers.insert_one({
            'id': tid,
            'product_id': pid,
            'from_location': 'main_warehouse',
            'to_location': 'branch_warehouse',
            'quantity': qty,
            'status': 'pending',
            'unit_purchase_price': float(prod.get('purchase_price', 0) or 0),
            'unit_sell_price': float(prod.get('sell_price', 0) or 0),
            'invoice_number': inv_num,
            'notes': notes,
            'created_by': int(actor_id),
            'received_by': None,
            'created_at': ts,
            'received_at': None,
        })

        prod_name = prod['name']
        nid = _next_id(self.db, 'notifications')
        self.db.notifications.insert_one({
            'id': nid,
            'transfer_id': tid,
            'from_user': int(actor_id),
            'to_role': 'user',
            'message': f"Main Warehouse dispatched {qty} units of {prod_name} ({inv_num}). Please confirm receipt.",
            'is_read': 0,
            'notif_type': 'dispatch',
            'product_id': pid,
            'created_at': ts,
        })

        if actor_role == 'dispatcher':
            self.create_admin_alert(
                actor_id,
                f"Warehouse Manager {actor_name} dispatched {qty} units of {prod_name} to Branch ({inv_num}).",
                notif_type='dispatch', transfer_id=tid, product_id=pid,
            )

        self.log_activity(actor_id, 'DISPATCH', f"Dispatched {qty} units of {prod_name} Main -> Branch ({inv_num})")
        return True, f"Dispatched {qty} units of {prod_name} to Branch Warehouse ({inv_num}).", {
            'transfer_id': tid,
            'invoice_number': inv_num,
            'product_name': prod_name,
            'quantity': qty,
            'remaining_main': remaining_main,
        }

    def list_transfers(self, limit=50, to_location=None, statuses=None):
        prods = self._prod_map()
        cats = self._cat_map()
        users = self._user_map()
        q = {}
        if to_location:
            q['to_location'] = to_location
        if statuses:
            q['status'] = {'$in': list(statuses)}
        rows = [_clean(t) for t in self.db.stock_transfers.find(q)]
        rows.sort(key=lambda t: (t.get('received_at') or t.get('created_at') or '', t['id']), reverse=True)
        rows = rows[:limit]
        for t in rows:
            p = prods.get(t['product_id'], {})
            c = cats.get(p.get('category_id'), {})
            t['product_name'] = p.get('name', '')
            t['category_name'] = c.get('name', '')
            t['creator_name'] = users.get(t.get('created_by'), {}).get('name')
            t['receiver_name'] = users.get(t.get('received_by'), {}).get('name')
        return rows

    def _record_branch_receipt_in_daily_inventory(self, product_id, qty_received, user_id, new_branch_qty):
        today_str = datetime.date.today().isoformat()
        ts = _now_str()
        pid = int(product_id)
        existing = self.db.daily_inventory.find_one({'date': today_str, 'product_id': pid})
        if existing:
            new_day_rcv = max(0, int(existing['day_received']) + qty_received)
            sold_val = max(0, int(existing['sold']))
            night_rcv = max(0, int(existing['night_received']))
            computed_opening = max(0, new_branch_qty - new_day_rcv - night_rcv + sold_val)
            self.db.daily_inventory.update_one(
                {'id': existing['id']},
                {'$set': {
                    'opening_stock': computed_opening,
                    'day_received': new_day_rcv,
                    'closing_stock': new_branch_qty,
                    'updated_at': ts,
                }},
            )
            return new_day_rcv + night_rcv

        opening = max(0, new_branch_qty - qty_received)
        did = _next_id(self.db, 'daily_inventory')
        self.db.daily_inventory.insert_one({
            'id': did,
            'date': today_str,
            'product_id': pid,
            'opening_stock': opening,
            'day_received': int(qty_received),
            'sold': 0,
            'night_received': 0,
            'closing_stock': new_branch_qty,
            'notes': 'Auto-logged on receipt',
            'created_by': int(user_id),
            'updated_at': ts,
        })
        return int(qty_received)

    def confirm_transfer_receive(self, transfer_id, action, notes, staff_id, staff_name, is_ephemeral_vercel=False):
        tid = int(transfer_id)
        transfer = self.db.stock_transfers.find_one({'id': tid})
        if not transfer:
            msg = (
                "Transfer dispatch record not found because Vercel temporary storage (/tmp) reset across containers. Connect MONGODB_URI in Vercel Settings."
                if is_ephemeral_vercel
                else "Transfer dispatch record not found."
            )
            return False, msg, None, 404

        if transfer['status'] != 'pending':
            msg = f"Dispatch #{tid} has already been marked as {transfer['status'].replace('_', ' ')}."
            return False, msg, None, 400

        if action not in ('received', 'not_received'):
            return False, "Invalid receipt action.", None, 400

        ts = _now_str()
        note_text = notes or ('Confirmed by staff' if action == 'received' else 'Reported NOT received by staff')
        flipped = self.db.stock_transfers.find_one_and_update(
            {'id': tid, 'status': 'pending'},
            {'$set': {'status': action, 'received_by': int(staff_id), 'received_at': ts, 'notes': note_text}},
        )
        if not flipped:
            return False, f"Dispatch #{tid} was already processed.", None, 400

        pid = transfer['product_id']
        qty = int(transfer['quantity'])
        prod = self.db.products.find_one({'id': pid})
        prod_name = prod['name'] if prod else "Item"
        inv_num = transfer.get('invoice_number') or f"TR-{tid:04d}"

        if action == 'received':
            b_doc = self.db.stock_levels.find_one_and_update(
                {'product_id': pid, 'location': 'branch_warehouse'},
                {'$inc': {'quantity': qty}, '$set': {'updated_at': ts}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            new_branch_qty = max(0, int(b_doc['quantity']) if b_doc else qty)
            day_received_total = self._record_branch_receipt_in_daily_inventory(pid, qty, staff_id, new_branch_qty)

            self.create_admin_alert(
                staff_id,
                f"Staff {staff_name} confirmed receipt of {qty} units of {prod_name} ({inv_num}).",
                notif_type='delivery', transfer_id=tid, product_id=pid,
            )
            self.log_activity(staff_id, 'RECEIVE_STOCK', f"Confirmed receipt of {qty} units of {prod_name} ({inv_num})")
            msg = f"Confirmed receipt of {qty} units of {prod_name}. Added to Branch Stock!"
            return True, msg, {
                'status': 'received',
                'transfer_id': tid,
                'product_id': pid,
                'quantity': qty,
                'day_received': day_received_total,
                'branch_stock': new_branch_qty,
            }, 200

        self.db.stock_levels.find_one_and_update(
            {'product_id': pid, 'location': transfer['from_location']},
            {'$inc': {'quantity': qty}, '$set': {'updated_at': ts}},
            upsert=True,
        )
        self.create_admin_alert(
            staff_id,
            f"ALERT: Staff {staff_name} reported {qty} units of {prod_name} ({inv_num}) NOT received! Message: {notes}",
            notif_type='delivery', transfer_id=tid, product_id=pid,
        )
        self.log_activity(staff_id, 'NOT_RECEIVED', f"Reported {qty} units of {prod_name} NOT received ({inv_num}): {notes}")
        msg = f"Report submitted to Admin: {qty} units of {prod_name} marked as Not Received."
        return True, msg, {'status': 'not_received', 'transfer_id': tid}, 200

    # ------------------------------------------
    # Daily Inventory, Staff Sold, Short Alert & Corrections
    # ------------------------------------------
    def get_inventory_view_rows(self, date_str):
        products = self.list_products_with_stock()
        inv_map = {r['product_id']: _clean(r) for r in self.db.daily_inventory.find({'date': date_str})}
        today_str = datetime.date.today().isoformat()
        inventory_data = []
        for p in products:
            row = inv_map.get(p['id'])
            if row:
                inventory_data.append({
                    'product_id': p['id'],
                    'product_name': p['name'],
                    'category_id': p['category_id'],
                    'category_name': p['category_name'],
                    'low_stock_threshold': p['low_stock_threshold'],
                    'opening_stock': max(0, int(row['opening_stock'])),
                    'day_received': max(0, int(row['day_received'])),
                    'sold': max(0, int(row['sold'])),
                    'night_received': max(0, int(row['night_received'])),
                    'closing_stock': max(0, int(row['closing_stock'])),
                    'notes': row.get('notes') or '',
                })
            else:
                if date_str >= today_str:
                    opening_stock = p['branch_stock']
                else:
                    prev_docs = list(self.db.daily_inventory.find({'product_id': p['id'], 'date': {'$lt': date_str}}))
                    prev_docs.sort(key=lambda d: d['date'], reverse=True)
                    opening_stock = max(0, int(prev_docs[0]['closing_stock'])) if prev_docs else p['branch_stock']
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
        prods = self._prod_map()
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
                pname = prods.get(prod_id, {}).get('name', f'Product #{prod_id}')
                return False, f"Cannot save negative closing stock for {pname} (Available: {avail}, Sold: {sold})."
            validated.append((prod_id, opening, day_rcv, sold, night_rcv, closing, notes))

        ts = _now_str()
        today_str = datetime.date.today().isoformat()
        for prod_id, opening, day_rcv, sold, night_rcv, closing, notes in validated:
            existing = self.db.daily_inventory.find_one({'date': date_str, 'product_id': prod_id})
            prev_sold = int(existing['sold']) if existing else 0
            delta_sold = max(0, sold - prev_sold)

            if existing:
                self.db.daily_inventory.update_one(
                    {'id': existing['id']},
                    {'$set': {
                        'opening_stock': opening,
                        'day_received': day_rcv,
                        'sold': sold,
                        'night_received': night_rcv,
                        'closing_stock': closing,
                        'notes': notes,
                        'updated_at': ts,
                    }},
                )
            else:
                did = _next_id(self.db, 'daily_inventory')
                self.db.daily_inventory.insert_one({
                    'id': did,
                    'date': date_str,
                    'product_id': prod_id,
                    'opening_stock': opening,
                    'day_received': day_rcv,
                    'sold': sold,
                    'night_received': night_rcv,
                    'closing_stock': closing,
                    'notes': notes,
                    'created_by': int(actor_id),
                    'updated_at': ts,
                })

            if date_str >= today_str:
                self.db.stock_levels.update_one(
                    {'product_id': prod_id, 'location': 'branch_warehouse'},
                    {'$set': {'quantity': closing, 'updated_at': ts}},
                    upsert=True,
                )

            if delta_sold > 0:
                self._consume_product_batches(prod_id, delta_sold)

        if actor_role != 'admin':
            self.create_admin_alert(actor_id, f"Staff {actor_name} updated daily inventory for {date_str}.", notif_type='sales')
        self.log_activity(actor_id, 'ADMIN_INVENTORY', f"Saved daily inventory sheet for {date_str} ({len(validated)} products)")
        return True, f"Inventory for {date_str} saved permanently to history."

    def get_user_dashboard_data(self, today_str):
        all_products = self.list_products_with_stock()
        today_inv_map = {r['product_id']: _clean(r) for r in self.db.daily_inventory.find({'date': today_str})}

        stock_rows = []
        total_sold_today = 0
        for p in all_products:
            actual_branch = max(0, int(p['branch_stock']))
            inv = today_inv_map.get(p['id'])
            if inv:
                received_today = max(0, int(inv['day_received'])) + max(0, int(inv['night_received']))
                sold_today = max(0, int(inv['sold']))
                opening = max(0, actual_branch - received_today + sold_today)
                remaining = actual_branch
            else:
                opening = actual_branch
                received_today = 0
                sold_today = 0
                remaining = actual_branch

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
            })

        pending_transfers = self.list_transfers(limit=50, to_location='branch_warehouse', statuses=['pending'])
        categories = self.list_categories()
        return all_products, stock_rows, pending_transfers, categories, total_sold_today

    def save_staff_sold(self, today_str, items, staff_id, staff_name):
        prods = {p['id']: p for p in self.list_products_with_stock()}
        staged = []
        for item in items:
            prod_id = int(item['product_id'])
            sold = int(item.get('sold', 0))
            if sold < 0:
                return False, "Sold quantity cannot be negative.", None, 400
            prod_info = prods.get(prod_id)
            if not prod_info:
                return False, f"Product #{prod_id} not found.", None, 404

            actual_branch = max(0, int(prod_info['branch_stock']))
            existing = self.db.daily_inventory.find_one({'date': today_str, 'product_id': prod_id})
            if existing:
                day_rcv = max(0, int(existing['day_received']))
                night_rcv = max(0, int(existing['night_received']))
                prev_sold = max(0, int(existing['sold']))
                opening = max(0, actual_branch - day_rcv - night_rcv + prev_sold)
            else:
                day_rcv = 0
                night_rcv = 0
                prev_sold = 0
                opening = actual_branch

            avail = opening + day_rcv + night_rcv
            if sold > avail:
                return (
                    False,
                    f"Cannot sell {sold} units of {prod_info['name']} — only {avail} unit(s) available in Branch!",
                    None,
                    400,
                )

            closing = avail - sold
            delta_sold = max(0, sold - prev_sold)
            staged.append((prod_id, existing, opening, day_rcv, sold, night_rcv, closing, delta_sold))

        ts = _now_str()
        updated_summary = []
        for prod_id, existing, opening, day_rcv, sold, night_rcv, closing, delta_sold in staged:
            if existing:
                self.db.daily_inventory.update_one(
                    {'id': existing['id']},
                    {'$set': {
                        'opening_stock': opening,
                        'day_received': day_rcv,
                        'sold': sold,
                        'night_received': night_rcv,
                        'closing_stock': closing,
                        'updated_at': ts,
                    }},
                )
            else:
                did = _next_id(self.db, 'daily_inventory')
                self.db.daily_inventory.insert_one({
                    'id': did,
                    'date': today_str,
                    'product_id': prod_id,
                    'opening_stock': opening,
                    'day_received': day_rcv,
                    'sold': sold,
                    'night_received': night_rcv,
                    'closing_stock': closing,
                    'notes': 'Staff night closing sold',
                    'created_by': int(staff_id),
                    'updated_at': ts,
                })

            self.db.stock_levels.update_one(
                {'product_id': prod_id, 'location': 'branch_warehouse'},
                {'$set': {'quantity': closing, 'updated_at': ts}},
                upsert=True,
            )

            if delta_sold > 0:
                self._consume_product_batches(prod_id, delta_sold)

            updated_summary.append({'product_id': prod_id, 'sold': sold, 'remaining': closing})

        sold_parts = []
        total_sold_pcs = 0
        for s_item in staged:
            p_id, _, _, _, s_qty, _, rem_qty, _ = s_item
            total_sold_pcs += s_qty
            if s_qty > 0:
                p_nm = prods[p_id]['name']
                sold_parts.append(f"{p_nm}: Sold {s_qty} (Rem: {rem_qty})")

        if sold_parts:
            preview = ', '.join(sold_parts[:8])
            if len(sold_parts) > 8:
                preview += f" (+{len(sold_parts) - 8} more)"
            detail_msg = f"SALES REPORT: Staff {staff_name} ({today_str}) — {preview} | Total Sold: {total_sold_pcs} units."
        else:
            detail_msg = f"Staff {staff_name} saved daily sold sheet for {today_str} (Total Sold: 0 units across {len(updated_summary)} items)."

        self.create_admin_alert(staff_id, detail_msg, notif_type='sales')
        self.log_activity(staff_id, 'STAFF_SOLD', detail_msg)
        return True, f"Saved sold counts for {len(updated_summary)} item(s) into Admin History.", updated_summary, 200

    def send_staff_short_alert(self, product_id, note, staff_id, staff_name):
        pid = int(product_id)
        prod = self.db.products.find_one({'id': pid, 'is_active': 1})
        if not prod:
            return False, "Product not found", 0, 404

        b_row = self.db.stock_levels.find_one({'product_id': pid, 'location': 'branch_warehouse'})
        branch_qty = max(0, int(b_row['quantity']) if b_row else 0)

        alert_msg = (
            f"SHORTAGE ALERT: Staff {staff_name} flagged {prod['name']} as short — "
            f"Current Branch Stock on hand: {branch_qty} units."
        )
        if note:
            alert_msg += f" Note: {note}"

        self.create_admin_alert(staff_id, alert_msg, notif_type='shortage', product_id=pid)
        self.log_activity(staff_id, 'SHORT_ALERT', alert_msg)
        reply_msg = f"Shortage alert sent to Admin for {prod['name']} (Branch stock: {branch_qty} units)."
        return True, reply_msg, branch_qty, 200

    def apply_stock_correction(self, product_id, location, new_quantity, reason, admin_id):
        pid = int(product_id)
        qty = max(0, int(new_quantity))
        ts = _now_str()

        old_row = self.db.stock_levels.find_one({'product_id': pid, 'location': location})
        old_quantity = max(0, int(old_row['quantity']) if old_row else 0)

        self.db.stock_levels.update_one(
            {'product_id': pid, 'location': location},
            {'$set': {'quantity': qty, 'updated_at': ts}},
            upsert=True,
        )
        cid = _next_id(self.db, 'stock_corrections')
        self.db.stock_corrections.insert_one({
            'id': cid,
            'product_id': pid,
            'location': location,
            'old_quantity': old_quantity,
            'new_quantity': qty,
            'reason': reason,
            'created_by': int(admin_id),
            'created_at': ts,
        })

        if location == 'branch_warehouse':
            today_str = datetime.date.today().isoformat()
            inv = self.db.daily_inventory.find_one({'date': today_str, 'product_id': pid})
            if inv:
                day_rcv = max(0, int(inv['day_received']))
                night_rcv = max(0, int(inv['night_received']))
                sold_val = max(0, int(inv['sold']))
                new_opening = max(0, qty - day_rcv - night_rcv + sold_val)
                self.db.daily_inventory.update_one(
                    {'id': inv['id']},
                    {'$set': {'opening_stock': new_opening, 'closing_stock': qty, 'updated_at': ts}},
                )

        prod = self.db.products.find_one({'id': pid})
        prod_name = prod['name'] if prod else f"ID {pid}"
        self.log_activity(admin_id, 'CORRECTION', f"Corrected {prod_name} at {location} from {old_quantity} to {qty}. Reason: {reason}")
        self._sync_batches_with_total_stock(pid)
        return prod_name, old_quantity

    def list_corrections(self, limit=50):
        prods = self._prod_map()
        cats = self._cat_map()
        users = self._user_map()
        rows = [_clean(sc) for sc in self.db.stock_corrections.find({})]
        rows.sort(key=lambda r: (r.get('created_at', ''), r['id']), reverse=True)
        rows = rows[:limit]
        for r in rows:
            p = prods.get(r['product_id'], {})
            c = cats.get(p.get('category_id'), {})
            r['product_name'] = p.get('name', '')
            r['category_name'] = c.get('name', '')
            r['creator_name'] = users.get(r.get('created_by'), {}).get('name')
        return rows

    # ------------------------------------------
    # History, Invoices & Settings
    # ------------------------------------------
    def query_history_data(self, from_date='', to_date='', category_id=None, limit=2000):
        prods = self._prod_map()
        cats = self._cat_map()
        users = self._user_map()

        def _matches(p, date_part):
            if from_date and date_part < from_date:
                return False
            if to_date and date_part > to_date:
                return False
            if category_id and p.get('category_id') != int(category_id):
                return False
            return True

        inv_rows = []
        for r in self.db.daily_inventory.find({}):
            p = prods.get(r['product_id'], {})
            if not p or not _matches(p, r.get('date', '')):
                continue
            d = _clean(r)
            c = cats.get(p.get('category_id'), {})
            d['product_name'] = p.get('name', '')
            d['sell_price'] = p.get('sell_price', 0)
            d['purchase_price'] = p.get('purchase_price', 0)
            d['category_name'] = c.get('name', '')
            d['creator_name'] = users.get(d.get('created_by'), {}).get('name')
            d['_ord'] = c.get('display_order', 0)
            inv_rows.append(d)
        inv_rows.sort(key=lambda r: (r.get('date', ''), -r['_ord'], r['product_name']), reverse=True)
        inv_rows = inv_rows[:int(limit)]
        for r in inv_rows:
            r.pop('_ord', None)

        tr_rows = []
        for r in self.db.stock_transfers.find({}):
            p = prods.get(r['product_id'], {})
            if not p or not _matches(p, (r.get('created_at') or '')[:10]):
                continue
            d = _clean(r)
            c = cats.get(p.get('category_id'), {})
            d['product_name'] = p.get('name', '')
            d['category_name'] = c.get('name', '')
            d['creator_name'] = users.get(d.get('created_by'), {}).get('name')
            d['receiver_name'] = users.get(d.get('received_by'), {}).get('name')
            tr_rows.append(d)
        tr_rows.sort(key=lambda r: (r.get('created_at', ''), r['id']), reverse=True)
        tr_rows = tr_rows[:int(limit)]

        corr_rows = []
        for r in self.db.stock_corrections.find({}):
            p = prods.get(r['product_id'], {})
            if not p or not _matches(p, (r.get('created_at') or '')[:10]):
                continue
            d = _clean(r)
            c = cats.get(p.get('category_id'), {})
            d['product_name'] = p.get('name', '')
            d['category_name'] = c.get('name', '')
            d['creator_name'] = users.get(d.get('created_by'), {}).get('name')
            corr_rows.append(d)
        corr_rows.sort(key=lambda r: (r.get('created_at', ''), r['id']), reverse=True)
        corr_rows = corr_rows[:int(limit)]

        batch_rows = []
        for r in self.db.stock_batches.find({}):
            p = prods.get(r['product_id'], {})
            if not p or not _matches(p, (r.get('created_at') or '')[:10]):
                continue
            d = _clean(r)
            c = cats.get(p.get('category_id'), {})
            d['product_name'] = p.get('name', '')
            d['category_name'] = c.get('name', '')
            d['creator_name'] = users.get(d.get('created_by'), {}).get('name')
            batch_rows.append(d)
        batch_rows.sort(key=lambda r: (r.get('created_at', ''), r['id']), reverse=True)
        batch_rows = batch_rows[:int(limit)]

        short_items = self.list_products_with_stock(category_id=category_id, low_stock_only=True)
        return inv_rows, tr_rows, corr_rows, batch_rows, short_items

    def query_user_history(self, from_date='', to_date='', category_id=None):
        inv_rows, tr_rows, _, _, _ = self.query_history_data(from_date, to_date, category_id)
        tr_rows = [t for t in tr_rows if t.get('to_location') == 'branch_warehouse'][:150]
        return inv_rows[:150], tr_rows

    def get_invoice_payload(self, inv_type, record_id):
        rid = int(record_id)
        prods = self._prod_map()
        cats = self._cat_map()
        users = self._user_map()

        if inv_type == 'transfer':
            t = self.db.stock_transfers.find_one({'id': rid})
            if not t:
                return None
            p = prods.get(t['product_id'], {})
            c = cats.get(p.get('category_id'), {})
            inv_num = t.get('invoice_number') or f"TR-{t['id']:04d}"
            qty = int(t['quantity'])
            p_price = float(t.get('unit_purchase_price', 0) or 0)
            s_price = float(t.get('unit_sell_price', 0) or 0)
            return {
                'title': 'Dispatch Transfer Invoice',
                'invoice_number': inv_num,
                'inv_type': 'transfer',
                'record_id': rid,
                'meta': [
                    ('Date', (t.get('created_at') or '')[:16]),
                    ('From', t['from_location'].replace('_', ' ').title()),
                    ('To', t['to_location'].replace('_', ' ').title()),
                    ('Status', t['status'].replace('_', ' ').title()),
                    ('Dispatched By', users.get(t.get('created_by'), {}).get('name') or '-'),
                    ('Confirmed By', users.get(t.get('received_by'), {}).get('name') or 'Pending'),
                    ('Notes', t.get('notes') or '-'),
                ],
                'items': [{
                    'name': p.get('name', ''),
                    'category': c.get('name', ''),
                    'quantity': qty,
                    'purchase_price': p_price,
                    'sell_price': s_price,
                    'line_purchase': qty * p_price,
                    'line_sell': qty * s_price,
                }],
                'total_purchase': qty * p_price,
                'total_sell': qty * s_price,
            }

        b = self.db.stock_batches.find_one({'id': rid})
        if not b:
            return None
        p = prods.get(b['product_id'], {})
        c = cats.get(p.get('category_id'), {})
        inv_num = b.get('invoice_number') or f"PO-{b['id']:04d}"
        qty = int(b['quantity_added'])
        p_price = float(b.get('purchase_price', 0) or 0)
        s_price = float(b.get('sell_price', 0) or 0)
        return {
            'title': 'Main Warehouse Stock-In Invoice',
            'invoice_number': inv_num,
            'inv_type': 'batch',
            'record_id': rid,
            'meta': [
                ('Date', (b.get('created_at') or '')[:16]),
                ('Warehouse', 'Main Warehouse'),
                ('Expiry Date', b['expiry_date']),
                ('Added By', users.get(b.get('created_by'), {}).get('name') or '-'),
                ('Notes', b.get('notes') or '-'),
            ],
            'items': [{
                'name': p.get('name', ''),
                'category': c.get('name', ''),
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
        saved = {d['setting_key']: d['setting_value'] for d in self.db.app_settings.find({})}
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
            self.db.app_settings.update_one(
                {'setting_key': k},
                {'$set': {'setting_value': val}},
                upsert=True,
            )
