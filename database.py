import os
import sqlite3
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("ABC_DB_PATH", APP_DIR / "instance" / "abc_printing.sqlite3"))


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, factory=ClosingConnection, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('customer','staff','admin')),
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS machines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            processes TEXT NOT NULL DEFAULT '印刷,加工',
            capacity REAL NOT NULL DEFAULT 1.0,
            setup_minutes REAL NOT NULL DEFAULT 30,
            status TEXT NOT NULL DEFAULT '稼働可能',
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL REFERENCES users(id),
            product TEXT NOT NULL,
            dimensions TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            process TEXT NOT NULL,
            requested_date TEXT NOT NULL,
            notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT '申請中',
            return_reason TEXT DEFAULT '',
            machine_id INTEGER REFERENCES machines(id),
            planned_date TEXT DEFAULT '',
            current_process TEXT DEFAULT '',
            progress INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            approved_at TEXT DEFAULT '',
            approved_by INTEGER REFERENCES users(id),
            production_started_at TEXT DEFAULT '',
            production_completed_at TEXT DEFAULT '',
            production_completed_by INTEGER REFERENCES users(id),
            delivered_at TEXT DEFAULT '',
            completed_at TEXT DEFAULT '',
            completed_by TEXT DEFAULT '',
            predicted_at TEXT DEFAULT '',
            predictions TEXT DEFAULT '[]',
            actual_net REAL,
            actual_aux REAL,
            actual_recorded_at TEXT DEFAULT '',
            actual_source TEXT NOT NULL DEFAULT 'unverified'
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            recipient_id INTEGER NOT NULL REFERENCES users(id),
            message TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'info',
            created_at TEXT NOT NULL,
            reviewed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            action TEXT NOT NULL,
            target TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS order_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id),
            action TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS production_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            machine_id INTEGER REFERENCES machines(id),
            actual_net REAL NOT NULL,
            actual_aux REAL NOT NULL,
            recorded_by INTEGER REFERENCES users(id),
            recorded_at TEXT NOT NULL,
            raw_predicted_net REAL,
            raw_predicted_aux REAL,
            actual_source TEXT NOT NULL DEFAULT 'legacy_estimate'
        );
        CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
        CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_recipient ON notifications(recipient_id, reviewed);
        CREATE INDEX IF NOT EXISTS idx_order_history_order ON order_history(order_id, created_at);
        """)
        # Remove legacy PLC simulation data/tables; they are not used in this edition.
        db.execute("DROP TABLE IF EXISTS machine_events")
        db.execute("DROP TABLE IF EXISTS machine_commands")
        db.execute("DROP TABLE IF EXISTS app_settings")
        existing = {row[1] for row in db.execute("PRAGMA table_info(orders)").fetchall()}
        migrations = {
            "approved_by": "INTEGER REFERENCES users(id)",
            "production_started_at": "TEXT DEFAULT ''",
            "production_completed_at": "TEXT DEFAULT ''",
            "production_completed_by": "INTEGER REFERENCES users(id)",
            "completed_at": "TEXT DEFAULT ''",
            # 既存の自動転記値は現場実績ではないため、学習対象外として明示する。
            "actual_source": "TEXT NOT NULL DEFAULT 'legacy_estimate'",
        }
        for column, definition in migrations.items():
            if column not in existing:
                db.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
        record_columns = {row[1] for row in db.execute("PRAGMA table_info(production_records)").fetchall()}
        record_migrations = {
            "raw_predicted_net": "REAL",
            "raw_predicted_aux": "REAL",
            "actual_source": "TEXT NOT NULL DEFAULT 'legacy_estimate'",
        }
        for column, definition in record_migrations.items():
            if column not in record_columns:
                db.execute(f"ALTER TABLE production_records ADD COLUMN {column} {definition}")
        if db.execute("SELECT COUNT(*) FROM machines").fetchone()[0] == 0:
            rows = [
                ("2号機", "印刷,加工", 1.00, 35, "稼働可能"),
                ("4号機", "印刷,加工", 1.25, 40, "稼働可能"),
                ("6号機", "印刷", 0.90, 30, "稼働可能"),
                ("7号機", "加工", 1.10, 25, "点検中"),
                ("8号機", "印刷,加工", 1.35, 45, "稼働可能"),
                ("グルアー", "製函,加工,グルアー", 1.15, 30, "稼働可能"),
            ]
            db.executemany("INSERT INTO machines(name,processes,capacity,setup_minutes,status) VALUES(?,?,?,?,?)", rows)


def log_action(user_id, action, target):
    with connect() as db:
        db.execute("INSERT INTO audit_logs(user_id,action,target,created_at) VALUES(?,?,?,?)",
                   (user_id, action, str(target), datetime.now().isoformat(timespec="seconds")))


def add_notification(order_id, recipient_id, message, kind="info"):
    with connect() as db:
        db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)",
                   (order_id, recipient_id, message, kind, datetime.now().isoformat(timespec="seconds")))
