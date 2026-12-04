"""
Seoul Station Stock Management System - Database Module
Supports shared PostgreSQL (via DATABASE_URL / POSTGRES_URL for cloud/Vercel)
and automatic SQLite fallback for local usage.
"""

import sqlite3
import os
import re
import tempfile
import datetime
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
from werkzeug.security import generate_password_hash


def _resolve_database_url():
    """Finds PostgreSQL URL across standard and Vercel Marketplace env var names."""
    candidates = [
        'DATABASE_URL',
        'POSTGRES_URL',
        'POSTGRES_URL_NON_POOLING',
        'DATABASE_URL_UNPOOLED',
        'POSTGRES_PRISMA_URL',
    ]
    raw = ''
    for key in candidates:
        val = os.environ.get(key, '').strip()
        if val:
            raw = val
            break

    if not raw:
        # Support prefixed variables from Vercel Marketplace integrations (e.g. STORAGE_DATABASE_URL)
        for key, val in sorted(os.environ.items()):
            if (key.endswith('_DATABASE_URL') or key.endswith('_POSTGRES_URL')) and val.strip():
                raw = val.strip()
                break

    if not raw:
        return ''

    if raw.startswith('postgres://'):
        raw = raw.replace('postgres://', 'postgresql://', 1)

    if not raw.startswith('postgresql://'):
        return raw

    # Strip libpq-incompatible query parameters (e.g. Prisma's pgbouncer=true)
    parsed = urlparse(raw)
    if parsed.query:
        filtered_qs = [
            (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k not in ('pgbouncer', 'supa', 'connection_limit')
        ]
        raw = urlunparse(parsed._replace(query=urlencode(filtered_qs)))
    return raw


DATABASE_URL = _resolve_database_url()
USE_POSTGRES = DATABASE_URL.startswith('postgresql://')
IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))

if USE_POSTGRES:
    DB_PATH = DATABASE_URL
elif IS_VERCEL:
    DB_PATH = os.path.join(tempfile.gettempdir(), 'seoul_station.db')
else:
    DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seoul_station.db')


class FlexRow(dict):
    """Dict-like row that also supports integer indexing like sqlite3.Row."""

    def __init__(self, data):
        cleaned = {}
        for k, v in data.items():
            if isinstance(v, datetime.datetime):
                cleaned[k] = v.strftime('%Y-%m-%d %H:%M:%S')
            elif isinstance(v, datetime.date):
                cleaned[k] = v.isoformat()
            else:
                cleaned[k] = v
        super().__init__(cleaned)
        self._values = list(cleaned.values())

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class PgCursorWrapper:
    """Wraps a psycopg2 RealDictCursor to match sqlite3 cursor semantics."""

    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    @staticmethod
    def _translate_sql(sql):
        # Convert INSERT OR IGNORE INTO ... -> INSERT INTO ... ON CONFLICT DO NOTHING
        is_insert_or_ignore = bool(re.match(r'^\s*INSERT\s+OR\s+IGNORE\s+INTO\b', sql, re.IGNORECASE))
        if is_insert_or_ignore:
            sql = re.sub(r'^\s*INSERT\s+OR\s+IGNORE\s+INTO\b', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
            sql = sql.rstrip().rstrip(';') + ' ON CONFLICT DO NOTHING'

        # Replace ? parameter placeholders with %s
        sql = sql.replace('?', '%s')
        return sql

    def execute(self, sql, params=()):
        translated = self._translate_sql(sql)
        upper = translated.strip().upper()
        needs_id = (
            upper.startswith('INSERT INTO')
            and 'ON CONFLICT' not in upper
            and 'RETURNING' not in upper
        )
        if needs_id:
            translated = translated.rstrip().rstrip(';') + ' RETURNING id'

        self._cur.execute(translated, tuple(params) if params else None)
        if needs_id:
            row = self._cur.fetchone()
            self.lastrowid = row['id'] if row else None
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        return FlexRow(row) if row is not None else None

    def fetchall(self):
        return [FlexRow(r) for r in self._cur.fetchall()]


class PgConnectionWrapper:
    """Wraps a psycopg2 connection to match sqlite3 connection interface."""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        from psycopg2.extras import RealDictCursor
        return PgCursorWrapper(self._conn.cursor(cursor_factory=RealDictCursor))

    def execute(self, sql, params=()):
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def get_db():
    """Returns a database connection (PostgreSQL if DATABASE_URL set, else SQLite)."""
    if USE_POSTGRES:
        import psycopg2
        conn = psycopg2.connect(DATABASE_URL)
        return PgConnectionWrapper(conn)

    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


_SCHEMA_READY = False


def ensure_schema_updates():
    """Creates new tables (like stock_batches) on existing databases."""
    conn = get_db()
    if USE_POSTGRES:
        conn.execute("""CREATE TABLE IF NOT EXISTS stock_batches (
            id SERIAL PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id),
            quantity_added INTEGER NOT NULL,
            remaining_quantity INTEGER NOT NULL,
            expiry_date TEXT NOT NULL,
            notes TEXT,
            is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
    else:
        conn.execute("""CREATE TABLE IF NOT EXISTS stock_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            quantity_added INTEGER NOT NULL,
            remaining_quantity INTEGER NOT NULL,
            expiry_date TEXT NOT NULL,
            notes TEXT,
            is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        )""")
    conn.commit()
    conn.close()


def ensure_db_ready():
    """Initializes schema and seeds data if tables are missing."""
    global _SCHEMA_READY
    if USE_POSTGRES:
        if _SCHEMA_READY:
            return
        try:
            conn = get_db()
            row = conn.execute(
                "SELECT to_regclass('public.users') AS tbl"
            ).fetchone()
            conn.close()
            if not row or row['tbl'] is None:
                init_db()
                seed_data()
            else:
                ensure_schema_updates()
            _SCHEMA_READY = True
        except Exception:
            init_db()
            seed_data()
            _SCHEMA_READY = True
        return

    needs_init = not os.path.exists(DB_PATH)
    if not needs_init:
        try:
            conn = get_db()
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
            ).fetchone()
            conn.close()
            if row is None:
                needs_init = True
        except sqlite3.Error:
            needs_init = True

    if needs_init:
        init_db()
        seed_data()
    elif not _SCHEMA_READY:
        ensure_schema_updates()
    _SCHEMA_READY = True


def reset_all_stock(conn=None):
    """Resets all stock quantities to 0 and clears transactional history while keeping users & products."""
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    conn.execute("DELETE FROM notifications")
    conn.execute("DELETE FROM stock_transfers")
    conn.execute("DELETE FROM stock_corrections")
    conn.execute("DELETE FROM daily_inventory")
    conn.execute("DELETE FROM stock_batches")
    conn.execute("DELETE FROM activity_log")
    conn.execute("UPDATE stock_levels SET quantity = 0, updated_at = CURRENT_TIMESTAMP")
    conn.commit()
    if own_conn:
        conn.close()


def init_db():
    """Creates all tables if they don't exist."""
    conn = get_db()

    if USE_POSTGRES:
        statements = [
            """CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS categories (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                display_order INTEGER NOT NULL DEFAULT 0
            )""",
            """CREATE TABLE IF NOT EXISTS products (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                category_id INTEGER NOT NULL REFERENCES categories(id),
                low_stock_threshold INTEGER NOT NULL DEFAULT 20,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS stock_levels (
                id SERIAL PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                location TEXT NOT NULL CHECK(location IN ('main_warehouse', 'branch_warehouse', 'floor')),
                quantity INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(product_id, location)
            )""",
            """CREATE TABLE IF NOT EXISTS stock_transfers (
                id SERIAL PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                from_location TEXT NOT NULL,
                to_location TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'received', 'not_received')),
                notes TEXT,
                created_by INTEGER NOT NULL REFERENCES users(id),
                received_by INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                received_at TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS stock_corrections (
                id SERIAL PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                location TEXT NOT NULL,
                old_quantity INTEGER NOT NULL,
                new_quantity INTEGER NOT NULL,
                reason TEXT,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS daily_inventory (
                id SERIAL PRIMARY KEY,
                date TEXT NOT NULL,
                product_id INTEGER NOT NULL REFERENCES products(id),
                opening_stock INTEGER NOT NULL DEFAULT 0,
                day_received INTEGER NOT NULL DEFAULT 0,
                sold INTEGER NOT NULL DEFAULT 0,
                night_received INTEGER NOT NULL DEFAULT 0,
                closing_stock INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                created_by INTEGER NOT NULL REFERENCES users(id),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(date, product_id)
            )""",
            """CREATE TABLE IF NOT EXISTS notifications (
                id SERIAL PRIMARY KEY,
                transfer_id INTEGER NOT NULL REFERENCES stock_transfers(id),
                from_user INTEGER NOT NULL REFERENCES users(id),
                to_role TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS activity_log (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                action TEXT NOT NULL,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS stock_batches (
                id SERIAL PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                quantity_added INTEGER NOT NULL,
                remaining_quantity INTEGER NOT NULL,
                expiry_date TEXT NOT NULL,
                notes TEXT,
                is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        ]
        for stmt in statements:
            conn.execute(stmt)
        conn.commit()
        conn.close()
        return

    cursor = conn.cursor()
    cursor.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            display_order INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category_id INTEGER NOT NULL,
            low_stock_threshold INTEGER NOT NULL DEFAULT 20,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (category_id) REFERENCES categories(id)
        );

        CREATE TABLE IF NOT EXISTS stock_levels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            location TEXT NOT NULL CHECK(location IN ('main_warehouse', 'branch_warehouse', 'floor')),
            quantity INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(product_id, location),
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS stock_transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            from_location TEXT NOT NULL,
            to_location TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'received', 'not_received')),
            notes TEXT,
            created_by INTEGER NOT NULL,
            received_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            received_at TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id),
            FOREIGN KEY (received_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS stock_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            location TEXT NOT NULL,
            old_quantity INTEGER NOT NULL,
            new_quantity INTEGER NOT NULL,
            reason TEXT,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS daily_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            product_id INTEGER NOT NULL,
            opening_stock INTEGER NOT NULL DEFAULT 0,
            day_received INTEGER NOT NULL DEFAULT 0,
            sold INTEGER NOT NULL DEFAULT 0,
            night_received INTEGER NOT NULL DEFAULT 0,
            closing_stock INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_by INTEGER NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(date, product_id),
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id INTEGER NOT NULL,
            from_user INTEGER NOT NULL,
            to_role TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transfer_id) REFERENCES stock_transfers(id),
            FOREIGN KEY (from_user) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS stock_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            quantity_added INTEGER NOT NULL,
            remaining_quantity INTEGER NOT NULL,
            expiry_date TEXT NOT NULL,
            notes TEXT,
            is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );
    """)

    conn.commit()
    conn.close()


def seed_data():
    """Inserts default admin, categories, products, and initial stock levels."""
    conn = get_db()
    cursor = conn.cursor()

    # --- Default Admin ---
    cursor.execute("SELECT id FROM users WHERE email = ?", ('admin@seoulstation.com',))
    if cursor.fetchone() is None:
        cursor.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, ?)",
            (
                'Admin',
                'admin@seoulstation.com',
                generate_password_hash('admin123', method='pbkdf2:sha256'),
                'admin',
                1,
            ),
        )

    # --- Categories ---
    categories = [
        ('Ramen', 1),
        ('Drinks', 2),
        ('Condiments', 3),
        ('Snacks', 4),
    ]
    for name, order in categories:
        cursor.execute(
            "INSERT OR IGNORE INTO categories (name, display_order) VALUES (?, ?)",
            (name, order),
        )

    # Fetch category IDs
    cursor.execute("SELECT id, name FROM categories")
    cat_map = {row[1]: row[0] for row in cursor.fetchall()}

    # --- Products ---
    products = {
        'Ramen': [
            'ROSE CARBONARA', 'CARBONARA', 'CHEESE', 'CREAMY CARBONARA',
            'HABANERO LIME', 'HOT CHICKEN', '2X', '3X', 'JJAJANG',
            'KIMCHI RAMEN', 'QUATTRO CHEESE', 'SAMYANG SPICY',
            'SAMYANG EXTRA SPICY', 'SHIN RAMEN', 'STEW TYPE',
            'HOT POT BROTH', 'HOT POT NOODLE', 'INSTANT NOODLE',
            'HWA RAMEN', 'VOLCANO CHICKEN', 'OTOKI STIRFRY',
            'OTOKI CHEDAR CHEESE', 'OTOKI CHEESE', 'OTOKI JIN SPICY',
            'OTOKI JIN MILD', 'COCONUT BROTH',
        ],
        'Drinks': [
            'BOBA DRINK', 'OKF COFFEE CAN', 'OKF REGULAR COFFEE',
            'OKF LARGE COFFEE', 'OKF SPARKLING DRINK', 'WATER', 'ICE CUPS',
        ],
        'Condiments': [
            'BOLOGNA SLICE', 'BROCCOLI', 'CHILLI OIL', 'CORN DOG ALL CHEESE',
            'CORNDOG CHEESE SAUSAGE', 'CORNS', 'DUMPLINGS', 'EGGS', 'KIMBAP',
            'KIMCHI', 'KOREAN CHICKEN CHILLI', 'MOZZARELLA CRUSH CHEESE',
            'RICE CAKE', 'SAUSAGE', 'SHITAKI MUSHROOMS', 'SLICED CORN',
            'SPRING ONION', 'WHITE CHEESE SLICE', 'YELLOW CHEESE SLICE',
            'SESAME SEEDS', 'OLIVES', 'BEEF SAUSAGE', 'BEEF MORTADELLA',
            'PEPPERONI', 'WHITE MUSHROOMS',
        ],
        'Snacks': [
            'CHOCO LAKE KUNAFA', 'DIAMOND TWIST BISCO',
            'DIAMOND TWIST BONELLO', 'DIAMOND TWIST PISTACIO',
        ],
    }

    locations = ['main_warehouse', 'branch_warehouse', 'floor']

    for category_name, product_list in products.items():
        cat_id = cat_map[category_name]
        for product_name in product_list:
            cursor.execute(
                "SELECT id FROM products WHERE name = ? AND category_id = ?",
                (product_name, cat_id),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    "INSERT INTO products (name, category_id, low_stock_threshold, is_active) "
                    "VALUES (?, ?, 20, 1)",
                    (product_name, cat_id),
                )
                product_id = cursor.lastrowid
            else:
                product_id = row[0]

            for loc in locations:
                cursor.execute(
                    "INSERT OR IGNORE INTO stock_levels (product_id, location, quantity) "
                    "VALUES (?, ?, 0)",
                    (product_id, loc),
                )

    conn.commit()
    conn.close()


if __name__ == '__main__':
    print("Initializing database...")
    init_db()
    print("Seeding data...")
    seed_data()
    print(f"Database ready ({'PostgreSQL' if USE_POSTGRES else DB_PATH})")
