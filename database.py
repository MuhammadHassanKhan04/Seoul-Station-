"""
Seoul Station Stock Management System - Database Module
Supports shared Cloud PostgreSQL (DATABASE_URL / POSTGRES_URL) and local SQLite fallback.
"""

import sqlite3
import os
import re
import tempfile
import datetime
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
from werkzeug.security import generate_password_hash


def _load_dotenv():
    """Loads environment variables from a local .env file if present (without overriding existing env)."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, 'r', encoding='utf-8') as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                    v = v[1:-1]
                if k:
                    os.environ.setdefault(k, v)
    except OSError:
        pass


if os.environ.get('SEOUL_STATION_TEST_MODE') != '1':
    _load_dotenv()


def _resolve_database_url():
    """Finds PostgreSQL URL across standard and Vercel Storage/Marketplace env var names."""
    candidates = [
        'DATABASE_URL',
        'POSTGRES_URL',
        'POSTGRES_URL_NON_POOLING',
        'DATABASE_URL_UNPOOLED',
        'POSTGRES_PRISMA_URL',
    ]
    raw = ''
    for key in candidates:
        val = os.environ.get(key, '').strip().strip('"').strip("'").strip()
        if val:
            raw = val
            break

    if not raw:
        for key, val in sorted(os.environ.items()):
            cleaned = val.strip().strip('"').strip("'").strip()
            if (key.endswith('_DATABASE_URL') or key.endswith('_POSTGRES_URL')) and cleaned:
                raw = cleaned
                break

    if not raw:
        return ''

    if raw.startswith('postgres://'):
        raw = raw.replace('postgres://', 'postgresql://', 1)

    if not raw.startswith('postgresql://'):
        return ''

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
USE_EXTERNAL_DB = USE_POSTGRES
IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))

SQLITE_DB_PATH = (
    os.path.join(tempfile.gettempdir(), 'seoul_station.db')
    if IS_VERCEL
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seoul_station.db')
)

DB_PATH = DATABASE_URL if USE_POSTGRES else SQLITE_DB_PATH

SEED_CATEGORIES = [
    ('Ramen', 1),
    ('Drinks', 2),
    ('Condiments', 3),
    ('Snacks', 4),
]

SEED_PRODUCTS = {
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


class FlexRow(dict):
    """Dict-like row that supports attribute-style lookup via key and integer indexing like sqlite3.Row."""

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
        self.rowcount = 0

    @staticmethod
    def _translate_sql(sql):
        is_insert_or_ignore = bool(re.match(r'^\s*INSERT\s+OR\s+IGNORE\s+INTO\b', sql, re.IGNORECASE))
        if is_insert_or_ignore:
            sql = re.sub(r'^\s*INSERT\s+OR\s+IGNORE\s+INTO\b', 'INSERT INTO', sql, count=1, flags=re.IGNORECASE)
            sql = sql.rstrip().rstrip(';') + ' ON CONFLICT DO NOTHING'

        sql = sql.replace('?', '%s')
        return sql

    def execute(self, sql, params=()):
        translated = self._translate_sql(sql)
        upper = translated.strip().upper()
        needs_id = (
            upper.startswith('INSERT INTO')
            and 'ON CONFLICT' not in upper
            and 'RETURNING' not in upper
            and 'APP_SETTINGS' not in upper
            and 'OPEN_BRANCH_SHEET' not in upper
        )
        if needs_id:
            translated = translated.rstrip().rstrip(';') + ' RETURNING id'

        self._cur.execute(translated, tuple(params) if params else None)
        self.rowcount = self._cur.rowcount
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
    """Returns SQL connection for Cloud PostgreSQL or local SQLite."""
    if USE_POSTGRES:
        import psycopg2
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
        return PgConnectionWrapper(conn)

    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    if not IS_VERCEL:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.Error:
            pass
    return conn


def get_store(conn=None):
    """Returns unified repository store for active database backend (PostgreSQL or SQLite)."""
    import sql_store
    return sql_store.SqlStore(conn or get_db())


_SCHEMA_READY = False


def ensure_schema_updates():
    """Safely migrates existing SQLite/PostgreSQL databases without losing any data."""
    conn = get_db()
    if USE_POSTGRES:
        conn.execute("""CREATE TABLE IF NOT EXISTS stock_batches (
            id SERIAL PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id),
            quantity_added INTEGER NOT NULL,
            remaining_quantity INTEGER NOT NULL,
            main_remaining INTEGER NOT NULL DEFAULT 0,
            branch_remaining INTEGER NOT NULL DEFAULT 0,
            expiry_date TEXT NOT NULL,
            purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0,
            sell_price DOUBLE PRECISION NOT NULL DEFAULT 0,
            invoice_number TEXT,
            notes TEXT,
            is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS open_branch_sheet (
            product_id INTEGER PRIMARY KEY REFERENCES products(id),
            day_received INTEGER NOT NULL DEFAULT 0,
            sold INTEGER NOT NULL DEFAULT 0,
            sheet_date TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS closed_daily_sheets (
            id SERIAL PRIMARY KEY,
            sheet_date TEXT NOT NULL,
            staff_id INTEGER NOT NULL REFERENCES users(id),
            staff_name TEXT NOT NULL,
            total_opening INTEGER NOT NULL DEFAULT 0,
            total_received INTEGER NOT NULL DEFAULT 0,
            total_sold INTEGER NOT NULL DEFAULT 0,
            total_closing INTEGER NOT NULL DEFAULT 0,
            total_sell_value DOUBLE PRECISION NOT NULL DEFAULT 0,
            items_json TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
        conn.execute("ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('admin', 'dispatcher', 'user'))")
        conn.execute("ALTER TABLE notifications ALTER COLUMN transfer_id DROP NOT NULL")
        has_pg_main_rem = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'stock_batches' AND column_name = 'main_remaining'"
        ).fetchone()
        has_pg_branch_rem = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'stock_batches' AND column_name = 'branch_remaining'"
        ).fetchone()
        pg_alters = [
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS sell_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS unit_purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS unit_sell_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS invoice_number TEXT",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS expiry_summary TEXT",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS batch_breakdown_json TEXT",
            "ALTER TABLE stock_transfers ADD COLUMN IF NOT EXISTS dispatch_group TEXT",
            "ALTER TABLE stock_batches ADD COLUMN IF NOT EXISTS purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE stock_batches ADD COLUMN IF NOT EXISTS sell_price DOUBLE PRECISION NOT NULL DEFAULT 0",
            "ALTER TABLE stock_batches ADD COLUMN IF NOT EXISTS invoice_number TEXT",
            "ALTER TABLE stock_batches ADD COLUMN IF NOT EXISTS main_remaining INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE stock_batches ADD COLUMN IF NOT EXISTS branch_remaining INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS notif_type TEXT NOT NULL DEFAULT 'general'",
            "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS product_id INTEGER",
            "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS sheet_id INTEGER",
        ]
        for stmt in pg_alters:
            conn.execute(stmt)
        if not has_pg_main_rem:
            conn.execute(
                "UPDATE stock_batches SET main_remaining = CASE WHEN remaining_quantity > 0 THEN remaining_quantity ELSE 0 END WHERE main_remaining = 0"
            )
        if not has_pg_branch_rem:
            conn.execute(
                "UPDATE stock_batches SET branch_remaining = CASE WHEN remaining_quantity > main_remaining THEN remaining_quantity - main_remaining ELSE 0 END WHERE branch_remaining = 0"
            )
        conn.commit()
        conn.close()
        return

    conn.execute("""CREATE TABLE IF NOT EXISTS stock_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        quantity_added INTEGER NOT NULL,
        remaining_quantity INTEGER NOT NULL,
        main_remaining INTEGER NOT NULL DEFAULT 0,
        branch_remaining INTEGER NOT NULL DEFAULT 0,
        expiry_date TEXT NOT NULL,
        purchase_price REAL NOT NULL DEFAULT 0,
        sell_price REAL NOT NULL DEFAULT 0,
        invoice_number TEXT,
        notes TEXT,
        is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
        created_by INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (product_id) REFERENCES products(id),
        FOREIGN KEY (created_by) REFERENCES users(id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS app_settings (
        setting_key TEXT PRIMARY KEY,
        setting_value TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS open_branch_sheet (
        product_id INTEGER PRIMARY KEY,
        day_received INTEGER NOT NULL DEFAULT 0,
        sold INTEGER NOT NULL DEFAULT 0,
        sheet_date TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (product_id) REFERENCES products(id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS closed_daily_sheets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sheet_date TEXT NOT NULL,
        staff_id INTEGER NOT NULL,
        staff_name TEXT NOT NULL,
        total_opening INTEGER NOT NULL DEFAULT 0,
        total_received INTEGER NOT NULL DEFAULT 0,
        total_sold INTEGER NOT NULL DEFAULT 0,
        total_closing INTEGER NOT NULL DEFAULT 0,
        total_sell_value REAL NOT NULL DEFAULT 0,
        items_json TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (staff_id) REFERENCES users(id)
    )""")

    def _has_col(table, col):
        cols = [r['name'] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        return col in cols

    had_sqlite_main_rem = _has_col("stock_batches", "main_remaining")
    had_sqlite_branch_rem = _has_col("stock_batches", "branch_remaining")
    sqlite_alters = [
        ("products", "purchase_price", "REAL NOT NULL DEFAULT 0"),
        ("products", "sell_price", "REAL NOT NULL DEFAULT 0"),
        ("stock_transfers", "unit_purchase_price", "REAL NOT NULL DEFAULT 0"),
        ("stock_transfers", "unit_sell_price", "REAL NOT NULL DEFAULT 0"),
        ("stock_transfers", "invoice_number", "TEXT"),
        ("stock_transfers", "expiry_summary", "TEXT"),
        ("stock_transfers", "batch_breakdown_json", "TEXT"),
        ("stock_transfers", "dispatch_group", "TEXT"),
        ("stock_batches", "purchase_price", "REAL NOT NULL DEFAULT 0"),
        ("stock_batches", "sell_price", "REAL NOT NULL DEFAULT 0"),
        ("stock_batches", "invoice_number", "TEXT"),
        ("stock_batches", "main_remaining", "INTEGER NOT NULL DEFAULT 0"),
        ("stock_batches", "branch_remaining", "INTEGER NOT NULL DEFAULT 0"),
        ("notifications", "notif_type", "TEXT NOT NULL DEFAULT 'general'"),
        ("notifications", "product_id", "INTEGER"),
        ("notifications", "sheet_id", "INTEGER"),
    ]
    for tbl, col, definition in sqlite_alters:
        if not _has_col(tbl, col):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {definition}")
    if not had_sqlite_main_rem:
        conn.execute(
            "UPDATE stock_batches SET main_remaining = CASE WHEN remaining_quantity > 0 THEN remaining_quantity ELSE 0 END WHERE main_remaining = 0"
        )
    if not had_sqlite_branch_rem:
        conn.execute(
            "UPDATE stock_batches SET branch_remaining = CASE WHEN remaining_quantity > main_remaining THEN remaining_quantity - main_remaining ELSE 0 END WHERE branch_remaining = 0"
        )

    user_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
    ).fetchone()
    if user_sql_row and "'dispatcher'" not in (user_sql_row['sql'] or ''):
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript("""
            CREATE TABLE users_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'dispatcher', 'user')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO users_new (id, name, email, password_hash, role, is_active, created_at)
            SELECT id, name, email, password_hash, role, is_active, created_at FROM users;
            DROP TABLE users;
            ALTER TABLE users_new RENAME TO users;
        """)
        conn.execute("PRAGMA foreign_keys = ON")

    notif_cols = conn.execute("PRAGMA table_info(notifications)").fetchall()
    transfer_col = next((c for c in notif_cols if c['name'] == 'transfer_id'), None)
    if transfer_col and transfer_col['notnull'] == 1:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript("""
            CREATE TABLE notifications_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transfer_id INTEGER,
                from_user INTEGER NOT NULL,
                to_role TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                notif_type TEXT NOT NULL DEFAULT 'general',
                product_id INTEGER,
                sheet_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (transfer_id) REFERENCES stock_transfers(id),
                FOREIGN KEY (from_user) REFERENCES users(id)
            );
            INSERT INTO notifications_new (id, transfer_id, from_user, to_role, message, is_read, notif_type, product_id, created_at)
            SELECT id, transfer_id, from_user, to_role, message, is_read,
                   COALESCE(notif_type, 'general'), product_id, created_at
            FROM notifications;
            DROP TABLE notifications;
            ALTER TABLE notifications_new RENAME TO notifications;
        """)
        conn.execute("PRAGMA foreign_keys = ON")

    conn.commit()
    conn.close()


def ensure_db_ready():
    """Initializes schema/indexes and seeds data if missing."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return

    if USE_POSTGRES:
        conn = None
        try:
            conn = get_db()
            row = conn.execute("SELECT to_regclass('public.users') AS tbl").fetchone()
            conn.close()
            conn = None
            if not row or row['tbl'] is None:
                init_db()
                seed_data()
            else:
                ensure_schema_updates()
            _SCHEMA_READY = True
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            init_db()
            seed_data()
            _SCHEMA_READY = True
        return

    needs_init = not os.path.exists(SQLITE_DB_PATH)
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
    else:
        ensure_schema_updates()
    _SCHEMA_READY = True


def reset_all_stock(conn=None):
    """Resets all stock quantities to 0 and clears transactional history while keeping users & products."""
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    conn.execute("DELETE FROM notifications")
    conn.execute("DELETE FROM closed_daily_sheets")
    conn.execute("DELETE FROM open_branch_sheet")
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
    """Creates all tables/indexes if they don't exist."""
    conn = get_db()

    if USE_POSTGRES:
        statements = [
            """CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'dispatcher', 'user')),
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
                purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0,
                sell_price DOUBLE PRECISION NOT NULL DEFAULT 0,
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
                unit_purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0,
                unit_sell_price DOUBLE PRECISION NOT NULL DEFAULT 0,
                invoice_number TEXT,
                expiry_summary TEXT,
                batch_breakdown_json TEXT,
                dispatch_group TEXT,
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
                transfer_id INTEGER REFERENCES stock_transfers(id),
                from_user INTEGER NOT NULL REFERENCES users(id),
                to_role TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                notif_type TEXT NOT NULL DEFAULT 'general',
                product_id INTEGER,
                sheet_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS open_branch_sheet (
                product_id INTEGER PRIMARY KEY REFERENCES products(id),
                day_received INTEGER NOT NULL DEFAULT 0,
                sold INTEGER NOT NULL DEFAULT 0,
                sheet_date TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS closed_daily_sheets (
                id SERIAL PRIMARY KEY,
                sheet_date TEXT NOT NULL,
                staff_id INTEGER NOT NULL REFERENCES users(id),
                staff_name TEXT NOT NULL,
                total_opening INTEGER NOT NULL DEFAULT 0,
                total_received INTEGER NOT NULL DEFAULT 0,
                total_sold INTEGER NOT NULL DEFAULT 0,
                total_closing INTEGER NOT NULL DEFAULT 0,
                total_sell_value DOUBLE PRECISION NOT NULL DEFAULT 0,
                items_json TEXT NOT NULL,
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
                main_remaining INTEGER NOT NULL DEFAULT 0,
                branch_remaining INTEGER NOT NULL DEFAULT 0,
                expiry_date TEXT NOT NULL,
                purchase_price DOUBLE PRECISION NOT NULL DEFAULT 0,
                sell_price DOUBLE PRECISION NOT NULL DEFAULT 0,
                invoice_number TEXT,
                notes TEXT,
                is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT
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
            role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'dispatcher', 'user')),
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
            purchase_price REAL NOT NULL DEFAULT 0,
            sell_price REAL NOT NULL DEFAULT 0,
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
            unit_purchase_price REAL NOT NULL DEFAULT 0,
            unit_sell_price REAL NOT NULL DEFAULT 0,
            invoice_number TEXT,
            expiry_summary TEXT,
            batch_breakdown_json TEXT,
            dispatch_group TEXT,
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
            transfer_id INTEGER,
            from_user INTEGER NOT NULL,
            to_role TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            notif_type TEXT NOT NULL DEFAULT 'general',
            product_id INTEGER,
            sheet_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transfer_id) REFERENCES stock_transfers(id),
            FOREIGN KEY (from_user) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS open_branch_sheet (
            product_id INTEGER PRIMARY KEY,
            day_received INTEGER NOT NULL DEFAULT 0,
            sold INTEGER NOT NULL DEFAULT 0,
            sheet_date TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS closed_daily_sheets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sheet_date TEXT NOT NULL,
            staff_id INTEGER NOT NULL,
            staff_name TEXT NOT NULL,
            total_opening INTEGER NOT NULL DEFAULT 0,
            total_received INTEGER NOT NULL DEFAULT 0,
            total_sold INTEGER NOT NULL DEFAULT 0,
            total_closing INTEGER NOT NULL DEFAULT 0,
            total_sell_value REAL NOT NULL DEFAULT 0,
            items_json TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (staff_id) REFERENCES users(id)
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
            main_remaining INTEGER NOT NULL DEFAULT 0,
            branch_remaining INTEGER NOT NULL DEFAULT 0,
            expiry_date TEXT NOT NULL,
            purchase_price REAL NOT NULL DEFAULT 0,
            sell_price REAL NOT NULL DEFAULT 0,
            invoice_number TEXT,
            notes TEXT,
            is_alert_dismissed INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT
        );
    """)

    conn.commit()
    conn.close()


def seed_data():
    """Inserts default admin, categories, products, and initial zero stock levels."""
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT id FROM users WHERE email = ?", ('admin@seoulstation.com',))
    if cursor.fetchone() is None:
        cursor.execute(
            "INSERT OR IGNORE INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, ?)",
            (
                'Admin',
                'admin@seoulstation.com',
                generate_password_hash('admin123', method='pbkdf2:sha256'),
                'admin',
                1,
            ),
        )

    for name, order in SEED_CATEGORIES:
        cursor.execute(
            "INSERT OR IGNORE INTO categories (name, display_order) VALUES (?, ?)",
            (name, order),
        )

    cursor.execute("SELECT id, name FROM categories")
    cat_map = {row[1]: row[0] for row in cursor.fetchall()}

    locations = ['main_warehouse', 'branch_warehouse']

    for category_name, product_list in SEED_PRODUCTS.items():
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
    backend_name = 'PostgreSQL' if USE_POSTGRES else DB_PATH
    print(f"Database ready ({backend_name})")
