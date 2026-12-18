import sqlite3
import os
import sys
import threading
from datetime import datetime
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # dotenv not available, assume env vars are set by system or not needed (local mode)
    pass

# Try importing psycopg2 for PostgreSQL support
try:
    import psycopg2
    import psycopg2.pool
    from psycopg2.extras import RealDictCursor
    POSTGRES_AVAILABLE = True
except ImportError:
    POSTGRES_AVAILABLE = False
    psycopg2 = None
    RealDictCursor = None




class PostgresRow:
    """Wrapper for Postgres dict rows to support both index and key access (like sqlite3.Row)"""
    def __init__(self, data):
        self._data = data
        self._values = list(data.values())
    
    def __getitem__(self, item):
        if isinstance(item, int):
            return self._values[item]
        return self._data[item]
    
    def __contains__(self, item):
        return item in self._data

    def get(self, key, default=None):
        """Dict-like .get() for compatibility with code that treats rows as dicts."""
        return self._data.get(key, default)

    def keys(self):
        return self._data.keys()

    def values(self):
        return self._data.values()

    def items(self):
        return self._data.items()
    
    def __iter__(self):
        # sqlite3.Row iterates over values
        return iter(self._values)

    def __len__(self):
        return len(self._values)

class PostgresCursorWrapper:
    """
    Wrapper to make psycopg2 cursor behave like sqlite3 cursor.
    - Replaces '?' placeholders with '%s' safely for this specific application context.
    - Supports row_factory style access (dict-like)
    """
    def __init__(self, cursor, conn=None):
        self.cursor = cursor
        self._conn = conn
        self.rowcount = -1

    def execute(self, sql, params=None):
        # Convert SQLite '?' placeholders to Postgres '%s'
        # NOTE: This is a basic string replacement. It assumes '?' is ONLY used as a placeholder.
        # In a generic library, this would be unsafe (e.g., "SELECT 'Where is he?'").
        # For this Application, we verify that no static SQL contains '?' literals.
        pg_sql = sql.replace('?', '%s')
        # Convert SQLite-specific functions to PostgreSQL equivalents
        pg_sql = pg_sql.replace('INSTR(', 'STRPOS(').replace('instr(', 'strpos(')
        
        try:
            if params:
                self.cursor.execute(pg_sql, params)
            else:
                self.cursor.execute(pg_sql)
            self.rowcount = self.cursor.rowcount
            return self.cursor
        except Exception as e:
            # Log error for debugging
            print(f"SQL Error in PostgresWrapper: {e}")
            print(f"Query: {pg_sql}")
            # Rollback to clear the aborted transaction state
            if self._conn:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
            raise e

    def fetchone(self):
        row = self.cursor.fetchone()
        return PostgresRow(row) if row else None

    def fetchall(self):
        rows = self.cursor.fetchall()
        return [PostgresRow(row) for row in rows] if rows else []
        
    def close(self):
        self.cursor.close()

class PostgresConnectionWrapper:
    """Wrapper for Postgres connection to mimic sqlite3 connection"""
    def __init__(self, conn, pool=None):
        self.conn = conn
        self._pool = pool  # Reference to pool for returning connection
    
    def cursor(self):
        return PostgresCursorWrapper(self.conn.cursor(cursor_factory=RealDictCursor), self.conn)
    
    def commit(self):
        self.conn.commit()
    
    def rollback(self):
        try:
            self.conn.rollback()
        except Exception:
            pass

    def close(self):
        if self._pool:
            # Return connection to pool instead of closing
            try:
                self.conn.reset()  # Clear any in-progress transaction
            except Exception:
                pass
            try:
                self._pool.putconn(self.conn)
            except Exception:
                try:
                    self.conn.close()
                except Exception:
                    pass
        else:
            self.conn.close()
        
    def execute(self, sql, params=None):
        # Shortcut execute support
        cursor = self.cursor()
        cursor.execute(sql, params)
        return cursor


class Database:


    def __init__(self, force_local=False):
        # LOCAL-FIRST ARCHITECTURE: Always use local SQLite for speed.
        # Background SyncManager handles bidirectional sync with Supabase.
        
        self.database_url = os.getenv('DATABASE_URL')
        # Ensure sslmode is set for Supabase
        if self.database_url and 'sslmode' not in self.database_url:
            separator = '&' if '?' in self.database_url else '?'
            self.database_url = self.database_url + separator + 'sslmode=require'
        
        self.db_path = ""
        
        # Determine local DB path
        if hasattr(sys, '_MEIPASS'):
            self.db_path = os.path.join(os.path.dirname(sys.executable), 'library.db')
        else:
            self.db_path = os.path.join(os.path.dirname(__file__), 'library.db')

        # Always use local SQLite — cloud sync happens in background via SyncManager
        self.use_cloud = False
        if self.database_url and POSTGRES_AVAILABLE:
            print(f"[OK] Database: LOCAL SQLite (primary) at {self.db_path}")
            print(f"     Cloud sync enabled — SyncManager will sync with Supabase in background.")
        else:
            print(f"[OK] Database: LOCAL SQLite at {self.db_path} (no cloud sync configured)")
            
        self._pg_pool = None

        self.init_database()
    
    def _push_to_cloud(self, sql, params=None):
        """Fire-and-forget: replicate a write to Supabase in a background thread.
        Failures are silent — the periodic SyncManager will catch up."""
        if not self.database_url or not POSTGRES_AVAILABLE:
            return
        def _do_push():
            try:
                pg_sql = sql.replace('?', '%s')
                pg_sql = pg_sql.replace('INSTR(', 'STRPOS(').replace('instr(', 'strpos(')
                conn = psycopg2.connect(self.database_url, connect_timeout=5)
                cur = conn.cursor()
                cur.execute(pg_sql, params)
                conn.commit()
                conn.close()
            except Exception as e:
                print(f"[Cloud Push] Failed (will retry on next sync): {e}")
        threading.Thread(target=_do_push, daemon=True).start()

    def get_connection(self):
        """Always returns a local SQLite connection for fast, lag-free operation.
        WAL mode + busy_timeout allow concurrent readers + 1 writer without deadlocking.
        """
        conn = sqlite3.connect(self.db_path, timeout=30)  # wait up to 30s for a lock
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')      # concurrent readers + 1 writer
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA busy_timeout = 10000')  # retry for up to 10s before raising
        return conn
    
    def create_table_safe(self, cursor, table_name, pg_sql, sqlite_sql):
        """Execute appropriate CREATE TABLE based on backend"""
        if self.use_cloud:
            try:
                cursor.execute(pg_sql)
            except Exception as e:
                # Postgres might throw error if valid table exists but we try to create it?
                # IF NOT EXISTS should handle it.
                print(f"Warning creating table {table_name}: {e}")
        else:
            cursor.execute(sqlite_sql)
            
    def init_database(self):
        """Initialize the database with required tables"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # Create tables
        self.create_table_safe(cursor, 'students', '''
            CREATE TABLE IF NOT EXISTS students (
                id SERIAL PRIMARY KEY,
                enrollment_no TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                department TEXT,
                year TEXT,
                date_registered DATE DEFAULT CURRENT_DATE,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                enrollment_no TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                department TEXT,
                year TEXT,
                date_registered DATE DEFAULT CURRENT_DATE,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        self.create_table_safe(cursor, 'books', '''
             CREATE TABLE IF NOT EXISTS books (
                id SERIAL PRIMARY KEY,
                book_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                isbn TEXT,
                category TEXT,
                total_copies INTEGER DEFAULT 1,
                available_copies INTEGER DEFAULT 1,
                date_added DATE DEFAULT CURRENT_DATE,
                barcode TEXT,
                price REAL DEFAULT 0,
                cover_url TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''', sqlite_sql='''
             CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                isbn TEXT,
                category TEXT,
                total_copies INTEGER DEFAULT 1,
                available_copies INTEGER DEFAULT 1,
                date_added DATE DEFAULT CURRENT_DATE,
                barcode TEXT,
                price REAL DEFAULT 0,
                cover_url TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        self.create_table_safe(cursor, 'transactions', '''
            CREATE TABLE IF NOT EXISTS transactions (
                id SERIAL PRIMARY KEY,
                enrollment_no TEXT NOT NULL,
                book_id TEXT NOT NULL,
                borrow_date DATE NOT NULL,
                due_date DATE NOT NULL,
                return_date DATE,
                fine INTEGER DEFAULT 0,
                status TEXT DEFAULT 'active',
                FOREIGN KEY (enrollment_no) REFERENCES students(enrollment_no),
                FOREIGN KEY (book_id) REFERENCES books(book_id)
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                enrollment_no TEXT NOT NULL,
                book_id TEXT NOT NULL,
                borrow_date DATE NOT NULL,
                due_date DATE NOT NULL,
                return_date DATE,
                fine INTEGER DEFAULT 0,
                status TEXT DEFAULT 'active',
                FOREIGN KEY (enrollment_no) REFERENCES students(enrollment_no),
                FOREIGN KEY (book_id) REFERENCES books(book_id)
            )
        ''')

        # borrow_records (active system)
        self.create_table_safe(cursor, 'borrow_records', '''
             CREATE TABLE IF NOT EXISTS borrow_records (
                id SERIAL PRIMARY KEY,
                enrollment_no TEXT NOT NULL,
                book_id TEXT NOT NULL,
                borrow_date DATE NOT NULL,
                due_date DATE NOT NULL,
                return_date DATE,
                status TEXT DEFAULT 'borrowed',
                fine INTEGER DEFAULT 0,
                academic_year TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (enrollment_no) REFERENCES students (enrollment_no) ON DELETE RESTRICT ON UPDATE CASCADE,
                FOREIGN KEY (book_id) REFERENCES books (book_id) ON DELETE RESTRICT ON UPDATE CASCADE
            )
        ''', sqlite_sql='''
             CREATE TABLE IF NOT EXISTS borrow_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                enrollment_no TEXT NOT NULL,
                book_id TEXT NOT NULL,
                borrow_date DATE NOT NULL,
                due_date DATE NOT NULL,
                return_date DATE,
                status TEXT DEFAULT 'borrowed',
                fine INTEGER DEFAULT 0,
                academic_year TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (enrollment_no) REFERENCES students (enrollment_no) ON DELETE RESTRICT ON UPDATE CASCADE,
                FOREIGN KEY (book_id) REFERENCES books (book_id) ON DELETE RESTRICT ON UPDATE CASCADE
            )
        ''')
        
        self.create_table_safe(cursor, 'promotion_history', '''
            CREATE TABLE IF NOT EXISTS promotion_history (
                id SERIAL PRIMARY KEY,
                enrollment_no TEXT NOT NULL,
                student_name TEXT NOT NULL,
                old_year TEXT NOT NULL,
                new_year TEXT NOT NULL,
                letter_number TEXT,
                academic_year TEXT,
                promotion_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (enrollment_no) REFERENCES students (enrollment_no) ON DELETE RESTRICT ON UPDATE CASCADE
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS promotion_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                enrollment_no TEXT NOT NULL,
                student_name TEXT NOT NULL,
                old_year TEXT NOT NULL,
                new_year TEXT NOT NULL,
                letter_number TEXT,
                academic_year TEXT,
                promotion_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (enrollment_no) REFERENCES students (enrollment_no) ON DELETE RESTRICT ON UPDATE CASCADE
            )
        ''')

        self.create_table_safe(cursor, 'academic_years', '''
             CREATE TABLE IF NOT EXISTS academic_years (
                id SERIAL PRIMARY KEY,
                year_name TEXT UNIQUE NOT NULL,
                start_date DATE,
                end_date DATE,
                is_active INTEGER DEFAULT 0,
                created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''', sqlite_sql='''
             CREATE TABLE IF NOT EXISTS academic_years (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                year_name TEXT UNIQUE NOT NULL,
                start_date DATE,
                end_date DATE,
                is_active INTEGER DEFAULT 0,
                created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Shared runtime settings synced across local/cloud (e.g., fine_per_day)
        self.create_table_safe(cursor, 'system_settings', '''
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Tombstones for robust bidirectional sync of deletions (prevents "deleted row comes back")
        # NOTE: synced_remote is local-only bookkeeping; on Postgres it is omitted.
        self.create_table_safe(cursor, 'sync_deletions', '''
            CREATE TABLE IF NOT EXISTS sync_deletions (
                id SERIAL PRIMARY KEY,
                table_name TEXT NOT NULL,
                pk_value TEXT NOT NULL,
                deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                source TEXT DEFAULT 'desktop',
                UNIQUE(table_name, pk_value)
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS sync_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_name TEXT NOT NULL,
                pk_value TEXT NOT NULL,
                deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                source TEXT DEFAULT 'desktop',
                synced_remote INTEGER DEFAULT 0,
                UNIQUE(table_name, pk_value)
            )
        ''')

        # Admin activity log — tracks all admin actions locally and syncs to cloud
        self.create_table_safe(cursor, 'admin_activity', '''
            CREATE TABLE IF NOT EXISTS admin_activity (
                id SERIAL PRIMARY KEY,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                action TEXT NOT NULL,
                details TEXT,
                admin_user TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''', sqlite_sql='''
            CREATE TABLE IF NOT EXISTS admin_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                action TEXT NOT NULL,
                details TEXT,
                admin_user TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        conn.commit()

        # Migration: admin_activity schema update (description→details, add admin_user)
        # This is needed for databases created before the column rename.
        # CREATE TABLE IF NOT EXISTS never alters existing tables, so we do it manually.
        try:
            cursor.execute("PRAGMA table_info(admin_activity)")
            admin_cols = {row[1] for row in cursor.fetchall()}
            if 'description' in admin_cols and 'details' not in admin_cols:
                # SQLite <3.25 doesn't support RENAME COLUMN — use table-rebuild
                cursor.execute("""
                    CREATE TABLE admin_activity_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        action TEXT NOT NULL,
                        details TEXT,
                        admin_user TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    INSERT INTO admin_activity_new (id, timestamp, action, details, updated_at)
                    SELECT id, timestamp, action, description, CURRENT_TIMESTAMP FROM admin_activity
                """)
                cursor.execute("DROP TABLE admin_activity")
                cursor.execute("ALTER TABLE admin_activity_new RENAME TO admin_activity")
                conn.commit()
                print("Migration: admin_activity — renamed 'description' to 'details'")
            elif 'admin_activity' in {r[1] for r in []} or True:  # always check
                if 'admin_user' not in admin_cols and 'details' in admin_cols:
                    cursor.execute("ALTER TABLE admin_activity ADD COLUMN admin_user TEXT")
                    conn.commit()
                    print("Migration: admin_activity — added 'admin_user' column")
        except Exception as _e:
            print(f"Migration warning (admin_activity schema): {_e}")

        # Migration: Add fine column if it doesn't exist
        # Migration: Add fine column if it doesn't exist (SQLite specific logic usually, but let's check basic columns)
        # For Cloud DB, we assume schema is managed or initially created correct. 
        # But if we need to migrate schema on existing Cloud DB, we check too.
        
        # Check column existence safely
        has_fine = False
        try:
            if self.use_cloud:
                # Postgres check
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='borrow_records' AND column_name='fine'")
                if cursor.fetchone():
                    has_fine = True
            else:
                # SQLite check
                cursor.execute("PRAGMA table_info(borrow_records)")
                columns = [col[1] for col in cursor.fetchall()]
                if 'fine' in columns:
                    has_fine = True

            if not has_fine:
                cursor.execute("ALTER TABLE borrow_records ADD COLUMN fine INTEGER DEFAULT 0")
                conn.commit()
                print("Migration: Added 'fine' column to borrow_records table")

        except Exception as e:
            print(f"Migration check warning: {e}")

        # Migration: ensure date_registered exists on students
        try:
            has_date_registered = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='students' AND column_name='date_registered'"
                )
                if cursor.fetchone():
                    has_date_registered = True
            else:
                cursor.execute("PRAGMA table_info(students)")
                columns = [col[1] for col in cursor.fetchall()]
                has_date_registered = 'date_registered' in columns

            if not has_date_registered:
                # SQLite: ADD COLUMN with a constant default is safest across versions
                cursor.execute("ALTER TABLE students ADD COLUMN date_registered DATE")
                try:
                    cursor.execute("UPDATE students SET date_registered = DATE('now') WHERE date_registered IS NULL")
                except Exception:
                    pass
                conn.commit()
                print("Migration: Added 'date_registered' column to students table")
        except Exception as e:
            print(f"Migration check warning (date_registered): {e}")

        # Migration: ensure date_added exists on books
        try:
            has_date_added = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='books' AND column_name='date_added'"
                )
                if cursor.fetchone():
                    has_date_added = True
            else:
                cursor.execute("PRAGMA table_info(books)")
                columns = [col[1] for col in cursor.fetchall()]
                has_date_added = 'date_added' in columns

            if not has_date_added:
                cursor.execute("ALTER TABLE books ADD COLUMN date_added DATE")
                try:
                    cursor.execute("UPDATE books SET date_added = DATE('now') WHERE date_added IS NULL")
                except Exception:
                    pass
                conn.commit()
                print("Migration: Added 'date_added' column to books table")
        except Exception as e:
            print(f"Migration check warning (date_added): {e}")

        # Migration: ensure barcode column exists on books
        try:
            has_barcode = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='books' AND column_name='barcode'"
                )
                if cursor.fetchone():
                    has_barcode = True
            else:
                cursor.execute("PRAGMA table_info(books)")
                columns = [col[1] for col in cursor.fetchall()]
                has_barcode = 'barcode' in columns

            if not has_barcode:
                cursor.execute("ALTER TABLE books ADD COLUMN barcode TEXT")
                conn.commit()
                print("Migration: Added 'barcode' column to books table")
        except Exception as e:
            print(f"Migration check warning (barcode): {e}")

        # Migration: ensure price column exists on books
        try:
            has_price = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='books' AND column_name='price'"
                )
                if cursor.fetchone():
                    has_price = True
            else:
                cursor.execute("PRAGMA table_info(books)")
                columns = [col[1] for col in cursor.fetchall()]
                has_price = 'price' in columns

            if not has_price:
                cursor.execute("ALTER TABLE books ADD COLUMN price REAL DEFAULT 0")
                conn.commit()
                print("Migration: Added 'price' column to books table")
        except Exception as e:
            print(f"Migration check warning (price): {e}")

        # Migration: ensure cover_url column exists on books
        try:
            has_cover = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='books' AND column_name='cover_url'"
                )
                if cursor.fetchone():
                    has_cover = True
            else:
                cursor.execute("PRAGMA table_info(books)")
                columns = [col[1] for col in cursor.fetchall()]
                has_cover = 'cover_url' in columns

            if not has_cover:
                cursor.execute("ALTER TABLE books ADD COLUMN cover_url TEXT")
                conn.commit()
                print("Migration: Added 'cover_url' column to books table")
        except Exception as e:
            print(f"Migration check warning (cover_url): {e}")

        # Migration: ensure updated_at exists on tables used for delta sync
        for table_name in ('students', 'books', 'borrow_records', 'promotion_history', 'academic_years'):
            try:
                has_updated_at = False
                if self.use_cloud:
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_name=? AND column_name='updated_at'",
                        (table_name,)
                    )
                    if cursor.fetchone():
                        has_updated_at = True
                else:
                    cursor.execute(f"PRAGMA table_info({table_name})")
                    columns = [col[1] for col in cursor.fetchall()]
                    has_updated_at = 'updated_at' in columns

                if not has_updated_at:
                    cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN updated_at TIMESTAMP")
                    try:
                        cursor.execute(f"UPDATE {table_name} SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL")
                    except Exception:
                        pass
                    conn.commit()
                    print(f"Migration: Added 'updated_at' column to {table_name} table")
            except Exception as e:
                print(f"Migration check warning (updated_at:{table_name}): {e}")

        # Migration: ensure accession_no column exists on borrow_records
        # Stores the originally-entered book identifier (individual accession number)
        # so display shows e.g. "5" instead of the range "5-14" stored in book_id
        try:
            has_accession_no = False
            if self.use_cloud:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='borrow_records' AND column_name='accession_no'"
                )
                if cursor.fetchone():
                    has_accession_no = True
            else:
                cursor.execute("PRAGMA table_info(borrow_records)")
                columns = [col[1] for col in cursor.fetchall()]
                has_accession_no = 'accession_no' in columns

            if not has_accession_no:
                cursor.execute("ALTER TABLE borrow_records ADD COLUMN accession_no TEXT")
                conn.commit()
                print("Migration: Added 'accession_no' column to borrow_records table")
            
            # Always backfill NULL accession_no from book_id (extract first number of range)
            # e.g. "5-14" -> "5", "12" -> "12" for old records
            cursor.execute("""
                UPDATE borrow_records
                SET accession_no = CASE
                    WHEN INSTR(book_id, '-') > 0
                        THEN SUBSTR(book_id, 1, INSTR(book_id, '-') - 1)
                    ELSE book_id
                END
                WHERE accession_no IS NULL OR accession_no = ''
            """)
            conn.commit()
        except Exception as e:
            print(f"Migration check warning (accession_no): {e}")

        # Indexes: improve performance of common dashboard/report queries
        try:
            # These are safe to run repeatedly
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_borrow_records_status_due ON borrow_records(status, due_date)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_borrow_records_enroll_status ON borrow_records(enrollment_no, status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_borrow_records_book_status ON borrow_records(book_id, status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_borrow_records_borrow_date ON borrow_records(borrow_date)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_category ON books(category)")
            conn.commit()
        except Exception as e:
            print(f"Index creation warning: {e}")

        # Migration: audit fix columns for borrow_records
        for _audit_col in [
            "ALTER TABLE borrow_records ADD COLUMN fine_paid INTEGER DEFAULT 0",
            "ALTER TABLE borrow_records ADD COLUMN fine_paid_at TEXT",
            "ALTER TABLE borrow_records ADD COLUMN fine_waived INTEGER DEFAULT 0",
            "ALTER TABLE borrow_records ADD COLUMN renewal_count INTEGER DEFAULT 0",
            "ALTER TABLE borrow_records ADD COLUMN fine_rate_at_borrow INTEGER",
        ]:
            try:
                cursor.execute(_audit_col)
                conn.commit()
            except Exception:
                pass  # Column already exists

        
        conn.close()

        # BUG A4 FIX: Recalculate available_copies on every startup.
        # The sync_manager correctly skips pulling available_copies from Supabase
        # (cloud value may be corrupted by old concurrent _push_to_cloud bugs).
        # But without a local recalculation, a corrupted count stays forever.
        self.recalculate_available_copies()

    def recalculate_available_copies(self):
        """Recompute available_copies from actual borrow_records (source of truth).

        available_copies = total_copies - COUNT(currently borrowed for that book_id).
        This heals any corruption from prior sync bugs, manual edits, or interrupted
        transactions that left available_copies out of sync with reality.
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # First: fix total_copies from barcode (accession CSV is the source of truth)
            cursor.execute("""
                UPDATE books
                SET total_copies = (
                    LENGTH(barcode) - LENGTH(REPLACE(barcode, ',', '')) + 1
                )
                WHERE barcode IS NOT NULL AND TRIM(barcode) != ''
                AND total_copies != (LENGTH(barcode) - LENGTH(REPLACE(barcode, ',', '')) + 1)
            """)
            conn.commit()

            cursor.execute("""
                UPDATE books
                SET available_copies = total_copies - COALESCE((
                    SELECT COUNT(*) FROM borrow_records
                    WHERE borrow_records.book_id = books.book_id
                      AND borrow_records.status = 'borrowed'
                ), 0)
                WHERE total_copies IS NOT NULL
            """)
            # Clamp: never let available_copies go negative
            cursor.execute("UPDATE books SET available_copies = 0 WHERE available_copies < 0")
            conn.commit()
            print("[Startup] available_copies recalculated from borrow_records.")
        except Exception as e:
            print(f"[Startup] available_copies recalculation warning: {e}")
        finally:
            conn.close()

    def _log_deletion_in_tx(self, cursor, table_name, pk_value, source='desktop'):
        """Log a deletion tombstone within an existing SQLite transaction."""
        try:
            cursor.execute(
                "INSERT OR REPLACE INTO sync_deletions (table_name, pk_value, deleted_at, source, synced_remote) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, ?, 0)",
                (str(table_name), str(pk_value), str(source))
            )
        except Exception:
            # Table might not exist yet (very old DB) or other non-fatal issues.
            pass

    def log_deletion(self, table_name, pk_value, source='desktop'):
        """Log a deletion tombstone (outside of another transaction)."""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            self._log_deletion_in_tx(cursor, table_name, pk_value, source=source)
            conn.commit()
        finally:
            conn.close()
        
    # No automatic sample data insertion (clean production build)
    
    def add_teacher(self, teacher_id, name, email='', phone='', department=''):
        """Add a teacher record (stored in students with year='Teacher' for FK/sync compatibility)."""
        clean_id = (teacher_id or '').strip()
        clean_name = (name or '').strip()
        if not clean_id:
            return False, "Teacher ID is required"
        if not clean_name:
            return False, "Teacher name is required"

        clean_email = (email or '').strip()
        clean_phone = (phone or '').strip()
        clean_dept = (department or '').strip()

        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO students (enrollment_no, name, email, phone, department, year)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (clean_id, clean_name, clean_email, clean_phone, clean_dept, 'Teacher'))
            conn.commit()
            return True, "Teacher added successfully"
        except sqlite3.IntegrityError:
            return False, "Teacher ID already exists"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()

    def add_student(self, enrollment_no, name, email='', phone='', department='', year=''):
        """Add a new student to the database"""
        # Validate required fields
        if not enrollment_no or not enrollment_no.strip():
            return False, "Enrollment number is required"
        if not name or not name.strip():
            return False, "Student name is required"
        
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO students (enrollment_no, name, email, phone, department, year)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (enrollment_no, name, email, phone, department, year))
            conn.commit()
            return True, "Student added successfully"
        except sqlite3.IntegrityError:
            return False, "Enrollment Number already exists"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def update_student(self, enrollment_no, name, email='', phone='', department='', year=''):
        """Update an existing student's information"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Check if student exists and get current year
            cursor.execute("SELECT id, year FROM students WHERE enrollment_no = ?", (enrollment_no,))
            existing = cursor.fetchone()
            if not existing:
                return False, "Student not found"
            
            # FIX 2.11 (E3): Block graduation if student has active loans
            new_year = (year or '').strip().lower()
            old_year = (existing[1] or '').strip().lower()
            graduation_values = ('pass out', 'passout', 'passed out', 'alumni', 'graduate')
            if new_year in graduation_values and old_year not in graduation_values:
                cursor.execute(
                    "SELECT COUNT(*) FROM borrow_records WHERE enrollment_no = ? AND status = 'borrowed'",
                    (enrollment_no,)
                )
                active_loans = cursor.fetchone()[0]
                if active_loans > 0:
                    return False, f"Cannot change to '{year}': Student has {active_loans} active loan(s). Please return all books first."
            
            # Update student information
            cursor.execute('''
                UPDATE students 
                SET name=?, email=?, phone=?, department=?, year=?, updated_at=CURRENT_TIMESTAMP
                WHERE enrollment_no=?
            ''', (name, email, phone, department, year, enrollment_no))
            conn.commit()
            return True, "Student updated successfully"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def remove_student(self, enrollment_no):
        """Remove a student from the database"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Check if student has any borrowed books
            cursor.execute("SELECT COUNT(*) FROM borrow_records WHERE enrollment_no = ? AND status = 'borrowed'", (enrollment_no,))
            borrowed_count = cursor.fetchone()[0]
            
            if borrowed_count > 0:
                return False, "Cannot remove student with borrowed books. Please return all books first."
            
            # Check if student exists
            cursor.execute("SELECT name FROM students WHERE enrollment_no = ?", (enrollment_no,))
            student = cursor.fetchone()
            if not student:
                return False, "Student not found"
            
            student_name = student[0]
            
            # Remove student
            cursor.execute("DELETE FROM students WHERE enrollment_no = ?", (enrollment_no,))
            conn.commit()
            
            if cursor.rowcount > 0:
                # Log deletion for sync (SyncManager will handle cloud propagation)
                self.log_deletion('students', enrollment_no)
                return True, f"Student '{student_name}' removed successfully"
            else:
                return False, "Failed to remove student"
                
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def add_book(self, book_id, title, author='', isbn='', category='', total_copies=1, barcode='', price=0.0, cover_url=None):
        """Add a new book to the database"""
        # Validate required fields
        if not book_id or not book_id.strip():
            return False, "Book ID is required"
        if not title or not title.strip():
            return False, "Book title is required"
        # Author is optional - no validation needed
        
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO books (book_id, title, author, isbn, category, total_copies, available_copies, barcode, price, cover_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ''', (book_id, title, author, isbn, category, total_copies, total_copies, barcode or None, price or 0, cover_url))
            conn.commit()
            # NOTE: No immediate _push_to_cloud here.
            # Bug fix: _push_to_cloud + SyncManager writing simultaneously caused race-condition
            # duplicates in Supabase (Bug 2 + Bug 5). SyncManager periodic sync is the sole
            # authoritative writer. Books will appear in Supabase within the next sync cycle.
            return True, "Book added successfully"
        except sqlite3.IntegrityError:
            return False, "Book ID already exists"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def update_book(self, book_id, title, author, isbn='', category='', total_copies=1, barcode='', price=0.0, cover_url=None):
        """Update an existing book's information"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Check if book exists
            cursor.execute("SELECT available_copies, total_copies FROM books WHERE book_id = ?", (book_id,))
            result = cursor.fetchone()
            if not result:
                return False, "Book not found"
            
            old_available, old_total = result
            
            # Calculate new available copies maintaining the difference
            borrowed_count = old_total - old_available
            new_available = total_copies - borrowed_count
            
            # Prevent setting total copies less than borrowed count
            if new_available < 0:
                return False, f"Cannot set total copies to {total_copies}. {borrowed_count} copies are currently borrowed."
            
            # Update book information
            cursor.execute('''
                UPDATE books 
                SET title=?, author=?, isbn=?, category=?, total_copies=?, available_copies=?, barcode=?, price=?, cover_url=?, updated_at=CURRENT_TIMESTAMP
                WHERE book_id=?
            ''', (title, author, isbn, category, total_copies, new_available, barcode or None, price or 0, cover_url, book_id))
            conn.commit()
            # NOTE: No immediate _push_to_cloud here (Bug 2 fix — see add_book).
            # SyncManager will sync the update in the next periodic cycle.
            return True, "Book updated successfully"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def _resolve_book_id(self, cursor, book_id_input):
        """Resolve user-supplied book ID (may be a single accession number or a range)
        to the actual book_id stored in the DB. Returns None if not found."""
        bid = str(book_id_input).strip()
        # 1. Exact match on book_id column
        cursor.execute('SELECT book_id FROM books WHERE book_id = ?', (bid,))
        row = cursor.fetchone()
        if row:
            return row[0]
        # 2. Match as an individual accession number inside the barcode CSV field
        #    barcode stores "12792,12793,12794" — use SQLite string trick to avoid partial hits
        cursor.execute(
            "SELECT book_id FROM books WHERE ','||COALESCE(barcode,'')||',' LIKE ?",
            (f'%,{bid},%',)
        )
        row = cursor.fetchone()
        if row:
            return row[0]
        # 3. Range-format book_id: check if the input number falls within START-END
        #    e.g. book_id='6835-6839' and user typed '6835', '6836', ..., '6839'
        try:
            bid_int = int(bid)
            cursor.execute("SELECT book_id FROM books WHERE book_id LIKE '%-%'")
            for (stored_id,) in cursor.fetchall() or []:
                parts = str(stored_id).lstrip('.').split('-')
                if len(parts) == 2:
                    try:
                        lo, hi = int(parts[0]), int(parts[1])
                        if lo <= bid_int <= hi:
                            return stored_id
                    except ValueError:
                        pass
        except (ValueError, TypeError):
            pass
        return None

    def borrow_book(self, enrollment_no, book_id, borrow_date, due_date):
        """Record a book borrowing with academic year tracking.
        borrow_date: string YYYY-MM-DD (user-selected or default today)
        due_date: string YYYY-MM-DD
        """
        conn = self.get_connection()
        # Fix: explicitly manage transactions using BEGIN IMMEDIATE to prevent WAL deadlocks
        # with background SyncManager threads holding SHARED locks.
        conn.isolation_level = None 
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN IMMEDIATE')

            # Check student's eligibility: Pass Out students cannot borrow
            cursor.execute('SELECT year FROM students WHERE enrollment_no = ?', (enrollment_no,))
            srow = cursor.fetchone()
            if not srow:
                cursor.execute('ROLLBACK')
                return False, "Student not found"
            year_val = (srow[0] or '').strip().lower()
            if year_val in ("pass out", "passout"):
                cursor.execute('ROLLBACK')
                return False, "Pass Out students cannot borrow books"

            # Resolve book_id: support single accession number OR range string
            original_book_id = str(book_id).strip()  # remember original input for display
            real_book_id = self._resolve_book_id(cursor, book_id)
            if not real_book_id:
                cursor.execute('ROLLBACK')
                return False, f"Book not found (ID: {book_id})"
            book_id = real_book_id  # use the stored key for all subsequent queries

            # Check if book is available
            cursor.execute('SELECT available_copies FROM books WHERE book_id = ?', (book_id,))
            result = cursor.fetchone()
            if not result or result[0] <= 0:
                cursor.execute('ROLLBACK')
                return False, "Book not available"

            # Check if this student already has this exact copy borrowed (not yet returned)
            cursor.execute(
                "SELECT COUNT(*) FROM borrow_records WHERE enrollment_no = ? AND accession_no = ? AND status = 'borrowed'",
                (enrollment_no, original_book_id)
            )
            if cursor.fetchone()[0] > 0:
                cursor.execute('ROLLBACK')
                return False, "This student already has this exact copy borrowed. It must be returned before borrowing again."
            
            # Check max books per student limit (enforced at database level for consistency)
            cursor.execute("SELECT COUNT(*) FROM borrow_records WHERE enrollment_no = ? AND status = 'borrowed'", (enrollment_no,))
            current_books = cursor.fetchone()[0]
            if current_books >= 20:
                cursor.execute('ROLLBACK')
                return False, f"Maximum borrow limit reached ({current_books} books currently borrowed)"
            
            # Validate provided dates
            try:
                bd_obj = datetime.strptime(borrow_date, '%Y-%m-%d')
                dd_obj = datetime.strptime(due_date, '%Y-%m-%d')
                diff_days = (dd_obj - bd_obj).days
                if diff_days < 0:
                    cursor.execute('ROLLBACK')
                    return False, "Due date cannot be before borrow date"
                if diff_days < 1 or diff_days > 30:
                    cursor.execute('ROLLBACK')
                    return False, "Loan period must be between 1 and 30 days"
            except ValueError:
                cursor.execute('ROLLBACK')
                return False, "Invalid date format (expected YYYY-MM-DD)"

            # Get active academic year
            academic_year = self.get_active_academic_year()

            # FIX C2: Capture fine rate at borrow time to prevent retroactive changes
            import os as _os_borrow
            _fine_rate = int(_os_borrow.getenv('FINE_PER_DAY', 5))

            # Add borrow record using provided borrow_date and academic year
            cursor.execute('''
                INSERT INTO borrow_records (enrollment_no, book_id, accession_no, borrow_date, due_date, academic_year, fine_rate_at_borrow)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (enrollment_no, book_id, original_book_id, borrow_date, due_date, academic_year, _fine_rate))
            
            # Update available copies — guard ensures atomic check-and-decrement
            # even if two threads passed the availability check simultaneously.
            cursor.execute('''
                UPDATE books SET available_copies = available_copies - 1, updated_at=CURRENT_TIMESTAMP 
                WHERE book_id = ? AND available_copies > 0
            ''', (book_id,))
            if cursor.rowcount == 0:
                cursor.execute('ROLLBACK')
                return False, "Book not available (concurrent reservation detected)"
            
            cursor.execute('COMMIT')
            return True, "Book borrowed successfully"
        except Exception as e:
            try:
                cursor.execute('ROLLBACK')
            except Exception:
                pass
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def return_book(self, enrollment_no, book_id, return_date=None):
        """Record a book return.
        return_date: optional string YYYY-MM-DD; if None uses today.
        """
        conn = self.get_connection()
        conn.isolation_level = None
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN IMMEDIATE')

            if return_date is None or not return_date.strip():
                return_date = datetime.now().strftime('%Y-%m-%d')
            # Validate date format
            try:
                datetime.strptime(return_date, '%Y-%m-%d')
            except ValueError:
                cursor.execute('ROLLBACK')
                return False, "Invalid return date format"

            # --- Return-by-accession resolution ---
            # The user may type an accession number (e.g. "5") that _resolve_book_id maps to
            # a completely different book range (e.g. "5-24"), while the actual borrow record
            # stores book_id="41-42" with accession_no="5". We must check the borrow table
            # first by accession_no before falling back to the resolved book_id.
            original_input = str(book_id).strip()

            # Try to find an active borrow record by accession_no directly
            cursor.execute(
                "SELECT book_id, due_date, fine_rate_at_borrow FROM borrow_records WHERE enrollment_no = ? AND accession_no = ? AND status = 'borrowed'",
                (enrollment_no, original_input)
            )
            accs_row = cursor.fetchone()

            if accs_row:
                # Found by accession number — use the book_id stored in the borrow record
                book_id = accs_row[0]
                accs_due_date = accs_row[1]
                _borrow_fine_rate = accs_row[2]  # FIX C2: rate at time of borrowing
            else:
                # Fall back: resolve via book range / direct book_id lookup
                real_book_id = self._resolve_book_id(cursor, original_input)
                if not real_book_id:
                    cursor.execute('ROLLBACK')
                    return False, f"Book not found (ID: {original_input})"
                book_id = real_book_id
                # Look up due date via book_id
                cursor.execute(
                    "SELECT due_date, fine_rate_at_borrow FROM borrow_records WHERE enrollment_no = ? AND book_id = ? AND status = 'borrowed'",
                    (enrollment_no, book_id)
                )
                fb_row = cursor.fetchone()
                accs_due_date = fb_row[0] if fb_row else None
                _borrow_fine_rate = fb_row[1] if fb_row else None  # FIX C2

            # Calculate fine if overdue
            import os
            fine_amount = 0
            if accs_due_date:
                try:
                    due_dt = datetime.strptime(accs_due_date, '%Y-%m-%d')
                    ret_dt = datetime.strptime(return_date, '%Y-%m-%d')
                    days_late = (ret_dt - due_dt).days
                    if days_late > 0:
                        # FIX C2: Use borrow-time rate if available, else current env rate
                        fine_per_day = float(_borrow_fine_rate) if _borrow_fine_rate else float(os.getenv('FINE_PER_DAY', 5))
                        fine_amount = int(days_late * fine_per_day)
                except Exception as e:
                    print(f"Error calculating fine during return: {e}")

            # Update the borrow record — match by (enrollment_no, book_id) OR also try accession_no
            if accs_row:
                # Matched by accession_no: update that specific record
                cursor.execute('''
                    UPDATE borrow_records
                    SET return_date = ?, status = 'returned', fine = ?, updated_at=CURRENT_TIMESTAMP
                    WHERE enrollment_no = ? AND accession_no = ? AND status = 'borrowed'
                ''', (return_date, fine_amount, enrollment_no, original_input))
            else:
                cursor.execute('''
                    UPDATE borrow_records 
                    SET return_date = ?, status = 'returned', fine = ?, updated_at=CURRENT_TIMESTAMP
                    WHERE enrollment_no = ? AND book_id = ? AND status = 'borrowed'
                ''', (return_date, fine_amount, enrollment_no, book_id))

            if cursor.rowcount == 0:
                cursor.execute('ROLLBACK')
                return False, "No active borrowing record found"
            
            # Update available copies — guard prevents exceeding total_copies
            cursor.execute('''
                UPDATE books SET available_copies = available_copies + 1, updated_at=CURRENT_TIMESTAMP 
                WHERE book_id = ? AND available_copies < total_copies
            ''', (book_id,))
            # Note: if rowcount is 0 (already at max), it's a data integrity issue — proceed anyway
            
            cursor.execute('COMMIT')

            # Notify waitlist (post-transaction)
            try:
                cursor.execute('SELECT title FROM books WHERE book_id = ?', (book_id,))
                book_row = cursor.fetchone()
                if book_row:
                    book_title = book_row[0]
                    self._notify_waitlist(book_id, book_title)
            except Exception as e:
                print(f"Waitlist notification failed: {e}")
            
            return True, "Book returned successfully"
        except Exception as e:
            try:
                cursor.execute('ROLLBACK')
            except Exception:
                pass
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def _notify_waitlist(self, book_id, book_title):
        """Notify first person on waitlist when book becomes available."""
        import sqlite3
        import os
        
        # Connect to portal.db - handle both exe and script mode
        if hasattr(sys, '_MEIPASS'):
            base_path = os.path.dirname(sys.executable)
        else:
            base_path = os.path.dirname(__file__)
        portal_db_path = os.path.join(base_path, 'Web-Extension', 'portal.db')
        if not os.path.exists(portal_db_path):
            return
        
        try:
            portal_conn = sqlite3.connect(portal_db_path)
            portal_conn.row_factory = sqlite3.Row
            portal_cursor = portal_conn.cursor()
            
            # Get first person on waitlist who hasn't been notified
            portal_cursor.execute("""
                SELECT id, enrollment_no, book_title 
                FROM book_waitlist 
                WHERE book_id = ? AND notified = 0 
                ORDER BY created_at ASC 
                LIMIT 1
            """, (book_id,))
            
            waitlist_entry = portal_cursor.fetchone()
            if not waitlist_entry:
                portal_conn.close()
                return
            
            waitlist_id = waitlist_entry['id']
            enrollment_no = waitlist_entry['enrollment_no']
            
            # Create notification
            portal_cursor.execute("""
                INSERT INTO user_notifications (enrollment_no, type, title, message, link)
                VALUES (?, 'system', ?, ?, ?)
            """, (
                enrollment_no,
                'Book Available',
                f'"{book_title}" is now available for borrowing!',
                f'/catalogue'
            ))
            
            # Mark as notified
            portal_cursor.execute("""
                UPDATE book_waitlist SET notified = 1, notified_at = CURRENT_TIMESTAMP WHERE id = ?
            """, (waitlist_id,))
            
            portal_conn.commit()
            portal_conn.close()
            
            print(f"Notified {enrollment_no} about available book: {book_title}")
            
        except Exception as e:
            print(f"Error notifying waitlist: {e}")

    def mark_book_lost_or_damaged(self, enrollment_no, book_identifier, status='lost'):
        """Mark an active borrow as lost or damaged.

        - Sets borrow_records.status to 'lost' or 'damaged'
        - Applies a replacement fine (LOST_BOOK_FINE env var, default 500)
        - Decrements total_copies and available_copies on the books table
        - Does NOT trigger waitlist notifications (copy is permanently gone)

        Returns (success: bool, message: str)
        """
        if status not in ('lost', 'damaged'):
            return False, "Status must be 'lost' or 'damaged'"

        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN IMMEDIATE')

            # Resolve the book and borrow record
            original_input = str(book_identifier).strip()
            cursor.execute(
                "SELECT book_id, accession_no FROM borrow_records WHERE enrollment_no = ? AND accession_no = ? AND status = 'borrowed'",
                (enrollment_no, original_input)
            )
            accs_row = cursor.fetchone()

            if accs_row:
                book_id = accs_row[0]
            else:
                real_book_id = self._resolve_book_id(cursor, original_input)
                if not real_book_id:
                    cursor.execute('ROLLBACK')
                    return False, f"Book not found (ID: {original_input})"
                book_id = real_book_id

            import os
            replacement_fine = int(os.getenv('LOST_BOOK_FINE', 500))

            # Update the borrow record
            if accs_row:
                cursor.execute('''
                    UPDATE borrow_records
                    SET return_date = date('now'), status = ?, fine = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE enrollment_no = ? AND accession_no = ? AND status = 'borrowed'
                ''', (status, replacement_fine, enrollment_no, original_input))
            else:
                cursor.execute('''
                    UPDATE borrow_records
                    SET return_date = date('now'), status = ?, fine = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE enrollment_no = ? AND book_id = ? AND status = 'borrowed'
                ''', (status, replacement_fine, enrollment_no, book_id))

            if cursor.rowcount == 0:
                cursor.execute('ROLLBACK')
                return False, "No active borrowing record found"

            # Decrement total_copies since the physical copy is gone
            cursor.execute('''
                UPDATE books SET total_copies = MAX(total_copies - 1, 0), updated_at = CURRENT_TIMESTAMP
                WHERE book_id = ?
            ''', (book_id,))

            cursor.execute('COMMIT')
            return True, f"Book marked as {status}. Replacement fine of ₹{replacement_fine} applied."
        except Exception as e:
            try:
                cursor.execute('ROLLBACK')
            except Exception:
                pass
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def get_students(self, search_term=''):
        """Get list of students with optional search - newest first"""
        conn = self.get_connection()
        cursor = conn.cursor()
        if search_term:
            cursor.execute('''
                SELECT * FROM students 
                WHERE enrollment_no LIKE ? OR name LIKE ? OR email LIKE ? OR department LIKE ?
                ORDER BY id DESC
            ''', (f'%{search_term}%', f'%{search_term}%', f'%{search_term}%', f'%{search_term}%'))
        else:
            cursor.execute('SELECT * FROM students ORDER BY id DESC')
        result = cursor.fetchall()
        conn.close()
        return result

    def get_student_by_enrollment(self, enrollment_no):
        """Get specific student details by enrollment number"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT * FROM students WHERE enrollment_no = ?', (enrollment_no,))
            return cursor.fetchone()
        except:
            return None
        finally:
            conn.close()

    def get_books(self, search_term=''):
        """Get list of books with optional search (also searches barcode)"""
        conn = self.get_connection()
        cursor = conn.cursor()
        if search_term:
            cursor.execute('''
                SELECT * FROM books 
                WHERE book_id LIKE ? OR title LIKE ? OR author LIKE ? OR category LIKE ? OR barcode LIKE ?
            ''', (f'%{search_term}%', f'%{search_term}%', f'%{search_term}%', f'%{search_term}%', f'%{search_term}%'))
        else:
            cursor.execute('SELECT * FROM books')
        result = cursor.fetchall()
        conn.close()
        return result

    def get_book_by_id(self, book_id):
        """Get specific book details by Book ID or individual accession number"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Exact match first
            cursor.execute('SELECT * FROM books WHERE book_id = ?', (book_id,))
            row = cursor.fetchone()
            if row:
                return row
            # Fallback: individual accession number in barcode CSV
            bid = str(book_id).strip()
            cursor.execute(
                "SELECT * FROM books WHERE ','||COALESCE(barcode,'')||',' LIKE ?",
                (f'%,{bid},%',)
            )
            row = cursor.fetchone()
            if row:
                return row
            # Fallback: range-format book_id (e.g. '6835-6839') — check if input falls in range
            try:
                bid_int = int(bid)
                cursor.execute("SELECT * FROM books WHERE book_id LIKE '%-%'")
                for r in cursor.fetchall() or []:
                    stored_id = str(r[1])  # book_id is column index 1
                    parts = stored_id.lstrip('.').split('-')
                    if len(parts) == 2:
                        try:
                            lo, hi = int(parts[0]), int(parts[1])
                            if lo <= bid_int <= hi:
                                return r
                        except ValueError:
                            pass
            except (ValueError, TypeError):
                pass
            return None
        except:
            return None
        finally:
            conn.close()
    
    def get_borrowed_books(self, include_teachers=True):
        """Get list of currently borrowed books"""
        conn = self.get_connection()
        cursor = conn.cursor()
        teacher_filter = "" if include_teachers else "AND COALESCE(s.year, '') != 'Teacher'"
        cursor.execute(f'''
            SELECT br.enrollment_no, s.name, s.department, s.year,
                   COALESCE(
                       NULLIF(br.accession_no, ''),
                       CASE WHEN INSTR(br.book_id, '-') > 0
                            THEN SUBSTR(br.book_id, 1, INSTR(br.book_id, '-') - 1)
                            ELSE br.book_id END
                   ) as display_book_id,
                   b.title, b.author, 
                   br.borrow_date, br.due_date
            FROM borrow_records br
            JOIN students s ON br.enrollment_no = s.enrollment_no
            JOIN books b ON br.book_id = b.book_id
            WHERE br.status = 'borrowed' {teacher_filter}
            ORDER BY br.due_date
        ''')
        result = cursor.fetchall()
        conn.close()
        return result
    
    def delete_student(self, enrollment_no):
        """Delete a student with proper cascade handling"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Check if student has CURRENTLY borrowed books (not returned)
            cursor.execute('''
                SELECT COUNT(*) FROM borrow_records 
                WHERE enrollment_no = ? AND status = 'borrowed'
            ''', (enrollment_no,))
            active_borrows = cursor.fetchone()[0]
            
            if active_borrows > 0:
                return False, "Cannot delete student with currently borrowed books. Please return all books first."
            
            # Check if student exists
            cursor.execute('SELECT name FROM students WHERE enrollment_no = ?', (enrollment_no,))
            student = cursor.fetchone()
            if not student:
                return False, "Student not found"
            
            student_name = student[0]

            # Record a deletion tombstone for sync BEFORE deleting the row.
            self._log_deletion_in_tx(cursor, 'students', enrollment_no, source='desktop')
            
            # CASCADE DELETE: Delete all related records first
            # 1. Delete promotion history
            cursor.execute('DELETE FROM promotion_history WHERE enrollment_no = ?', (enrollment_no,))
            promo_deleted = cursor.rowcount
            
            # 2. Delete borrow history (only returned books)
            cursor.execute('DELETE FROM borrow_records WHERE enrollment_no = ? AND status = "returned"', (enrollment_no,))
            borrow_deleted = cursor.rowcount
            
            # 3. Delete waitlist entries
            try:
                cursor.execute('DELETE FROM waitlist WHERE enrollment_no = ?', (enrollment_no,))
            except:
                pass  # Waitlist table might not exist
            
            # 4. Finally delete the student
            cursor.execute('DELETE FROM students WHERE enrollment_no = ?', (enrollment_no,))
            
            conn.commit()

            # Log deletion tombstone for sync (SyncManager will handle cloud propagation)
            self._push_to_cloud(
                "INSERT INTO sync_deletions (table_name, pk_value, deleted_at, source) VALUES (?, ?, CURRENT_TIMESTAMP, ?) "
                "ON CONFLICT (table_name, pk_value) DO UPDATE SET deleted_at=EXCLUDED.deleted_at, source=EXCLUDED.source",
                ('students', str(enrollment_no), 'desktop')
            )
            
            # Build detailed success message
            details = []
            if promo_deleted > 0:
                details.append(f"{promo_deleted} promotion record(s)")
            if borrow_deleted > 0:
                details.append(f"{borrow_deleted} borrow history record(s)")
            
            if details:
                return True, f"Student '{student_name}' deleted successfully along with {', '.join(details)}"
            else:
                return True, f"Student '{student_name}' deleted successfully"
                
        except Exception as e:
            conn.rollback()
            # Provide user-friendly error message
            error_msg = str(e).lower()
            if 'foreign key' in error_msg or 'constraint' in error_msg:
                return False, (
                    "Cannot delete student due to database constraints.\n\n"
                    "Please ensure:\n"
                    "• All books are returned (check Records tab)\n"
                    "• No pending fines or issues\n\n"
                    f"Technical error: {str(e)}"
                )
            else:
                return False, f"Error deleting student: {str(e)}"
        finally:
            conn.close()
    
    def delete_book(self, book_id):
        """Delete a book with safe dependency cleanup.

        Rules:
        - If currently borrowed, block deletion.
        - If only historical rows reference the book, remove those rows first,
          then delete the book.
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Check if book exists
            cursor.execute('SELECT title FROM books WHERE book_id = ?', (book_id,))
            row = cursor.fetchone()
            if not row:
                return False, "Book not found"
            book_title = row[0] if row else str(book_id)

            # Record tombstone BEFORE deleting.
            self._log_deletion_in_tx(cursor, 'books', book_id, source='desktop')

            # Block delete if there are active borrows
            cursor.execute('''
                SELECT COUNT(*) FROM borrow_records 
                WHERE book_id = ? AND status = 'borrowed'
            ''', (book_id,))
            active_borrows = cursor.fetchone()[0]
            if active_borrows > 0:
                return False, "Cannot delete book that is currently borrowed"

            # Remove historical dependencies first to satisfy FK constraints
            cursor.execute('DELETE FROM borrow_records WHERE book_id = ? AND status != "borrowed"', (book_id,))
            deleted_borrow_history = cursor.rowcount

            # Legacy table cleanup (if used)
            try:
                cursor.execute('DELETE FROM transactions WHERE book_id = ?', (book_id,))
                deleted_transactions = cursor.rowcount
            except Exception:
                deleted_transactions = 0

            # Optional local portal table cleanup (same SQLite connection if table exists)
            try:
                cursor.execute('DELETE FROM book_waitlist WHERE book_id = ?', (book_id,))
            except Exception:
                pass
            try:
                cursor.execute('DELETE FROM book_ratings WHERE book_id = ?', (book_id,))
            except Exception:
                pass

            # Now delete the book row
            cursor.execute('DELETE FROM books WHERE book_id = ?', (book_id,))
            if cursor.rowcount == 0:
                return False, "Book not found"
            
            conn.commit()
            
            # Log deletion tombstone for sync (SyncManager will handle cloud propagation)
            self._push_to_cloud(
                "INSERT INTO sync_deletions (table_name, pk_value, deleted_at, source) VALUES (?, ?, CURRENT_TIMESTAMP, ?) "
                "ON CONFLICT (table_name, pk_value) DO UPDATE SET deleted_at=EXCLUDED.deleted_at, source=EXCLUDED.source",
                ('books', str(book_id), 'desktop')
            )
            
            details = []
            if deleted_borrow_history > 0:
                details.append(f"{deleted_borrow_history} borrow history record(s)")
            if deleted_transactions > 0:
                details.append(f"{deleted_transactions} legacy transaction record(s)")
            if details:
                return True, f"Book '{book_title}' deleted successfully (also removed {', '.join(details)})"
            return True, f"Book '{book_title}' deleted successfully"
        except Exception as e:
            conn.rollback()
            error_text = str(e)
            if 'foreign key' in error_text.lower() or 'constraint' in error_text.lower():
                return False, (
                    "Cannot delete this book due to linked records in database.\n\n"
                    "If this book is still referenced, return all active issues first and try again.\n"
                    f"Technical error: {error_text}"
                )
            return False, f"Error: {error_text}"
        finally:
            conn.close()
    
    # Alias for backward compatibility
    def remove_book(self, book_id):
        """Alias for delete_book for backward compatibility"""
        return self.delete_book(book_id)
    
    # Removed add_sample_data_if_empty to keep production database empty on first run

    def get_next_book_id(self):
        """Generate next book ID automatically as simple numbers (1, 2, 3, etc.)"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Get all existing Book IDs
            cursor.execute('SELECT book_id FROM books')
            all_ids = cursor.fetchall()
            
            # Extract numeric IDs
            numeric_ids = []
            for row in all_ids:
                try:
                    numeric_ids.append(int(row[0]))
                except:
                    pass
            
            # Find the smallest available number starting from 1
            if not numeric_ids:
                return "1"
            
            # Sort and find first gap
            numeric_ids.sort()
            for i in range(1, max(numeric_ids) + 2):
                if i not in numeric_ids:
                    return str(i)
            
            return str(max(numeric_ids) + 1)
        except:
            return "1"
        finally:
            conn.close()
    
    def add_promotion_history(self, enrollment_no, student_name, old_year, new_year, letter_number, academic_year):
        """Add a record to promotion history"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO promotion_history (enrollment_no, student_name, old_year, new_year, letter_number, academic_year)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (enrollment_no, student_name, old_year, new_year, letter_number, academic_year))
            conn.commit()
            return True, "Promotion recorded"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def get_promotion_history(self):
        """Get all promotion history records"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                SELECT enrollment_no, student_name, old_year, new_year, letter_number, 
                       academic_year, promotion_date
                FROM promotion_history
                ORDER BY promotion_date DESC
            ''')
            return cursor.fetchall()
        except:
            return []
        finally:
            conn.close()
    
    def undo_last_promotion(self):
        """Undo the last promotion activity (revert ALL students promoted in the last batch)"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Get the most recent promotion date/time
            cursor.execute('''
                SELECT promotion_date
                FROM promotion_history
                ORDER BY promotion_date DESC
                LIMIT 1
            ''')
            last_promo_time = cursor.fetchone()
            
            if not last_promo_time:
                return False, "No promotion to undo"
            
            last_time = last_promo_time[0]
            
            # Get ALL promotion records from that batch (same timestamp)
            cursor.execute('''
                SELECT enrollment_no, old_year, new_year
                FROM promotion_history
                WHERE promotion_date = ?
            ''', (last_time,))
            
            all_last_promos = cursor.fetchall()
            
            if not all_last_promos:
                return False, "No promotion records found"
            
            # Revert all students from that promotion
            count = 0
            for enrollment_no, old_year, new_year in all_last_promos:
                cursor.execute('''
                    UPDATE students
                    SET year = ?
                    WHERE enrollment_no = ?
                ''', (old_year, enrollment_no))
                count += 1
            
            # Delete all promotion records from that batch
            cursor.execute('''
                DELETE FROM promotion_history
                WHERE promotion_date = ?
            ''', (last_time,))
            
            conn.commit()
            return True, f"Undone promotion for {count} student(s) from last activity"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def create_academic_year(self, year_name):
        """Create a new academic year"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            # Deactivate all other academic years
            cursor.execute('UPDATE academic_years SET is_active = 0')
            
            # Insert new academic year as active
            cursor.execute('''
                INSERT INTO academic_years (year_name, is_active)
                VALUES (?, 1)
            ''', (year_name,))
            conn.commit()
            return True, f"Academic year {year_name} created"
        except sqlite3.IntegrityError:
            # Year already exists, just activate it
            cursor.execute('''
                UPDATE academic_years SET is_active = 1, updated_at=CURRENT_TIMESTAMP WHERE year_name = ?
            ''', (year_name,))
            cursor.execute('''
                UPDATE academic_years SET is_active = 0, updated_at=CURRENT_TIMESTAMP WHERE year_name != ?
            ''', (year_name,))
            conn.commit()
            return True, f"Academic year {year_name} activated"
        except Exception as e:
            return False, f"Error: {str(e)}"
        finally:
            conn.close()
    
    def get_active_academic_year(self):
        """Get the current active academic year"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT year_name FROM academic_years WHERE is_active = 1 LIMIT 1')
            result = cursor.fetchone()
            return result[0] if result else None
        except:
            return None
        finally:
            conn.close()
    
    def get_all_academic_years(self):
        """Get all academic years"""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT year_name FROM academic_years ORDER BY created_date DESC')
            return [row[0] for row in cursor.fetchall()]
        except:
            return []
        finally:
            conn.close()

    def set_system_setting(self, key, value):
        """Upsert a runtime setting and push it to cloud."""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            sval = str(value)
            cursor.execute('''
                INSERT INTO system_settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=CURRENT_TIMESTAMP
            ''', (key, sval))
            conn.commit()

            self._push_to_cloud('''
                INSERT INTO system_settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (key) DO UPDATE SET
                    value=EXCLUDED.value,
                    updated_at=CURRENT_TIMESTAMP
            ''', (key, sval))
            return True
        except Exception as e:
            print(f"Error setting system setting {key}: {e}")
            return False
        finally:
            conn.close()

    def get_system_setting(self, key, default=None):
        """Get a runtime setting by key."""
        conn = self.get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT value FROM system_settings WHERE key = ?', (key,))
            row = cursor.fetchone()
            return row[0] if row else default
        except Exception:
            return default
        finally:
            conn.close()


    def clear_all_data(self):
        """Clear ALL rows from ALL local SQLite tables used by the app.

        This is a LOCAL wipe only. For local + Supabase wipe, use clear_all_data_everywhere().
        Returns (success: bool, message: str).
        """
        conn = self.get_connection()
        try:
            ok, msg = self._wipe_sqlite_connection(conn)
            return ok, msg
        except Exception as e:
            return False, f"Error clearing local data: {e}"
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _wipe_sqlite_connection(self, conn):
        """Delete all rows from all user tables in a SQLite connection."""
        cursor = conn.cursor()
        try:
            # Disable foreign keys so we can delete in any order
            try:
                cursor.execute('PRAGMA foreign_keys = OFF;')
            except Exception:
                pass

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            tables = [r[0] for r in cursor.fetchall()]

            for t in tables:
                try:
                    cursor.execute(f'DELETE FROM "{t}"')
                except Exception:
                    # ignore missing/problem tables (defensive)
                    pass

            conn.commit()
            return True, f"Local: cleared {len(tables)} tables"
        finally:
            try:
                cursor.execute('PRAGMA foreign_keys = ON;')
            except Exception:
                pass

    def _wipe_sqlite_file(self, db_path, label='SQLite DB'):
        """Wipe an on-disk SQLite file if it exists."""
        try:
            import sqlite3
            if not db_path or not os.path.exists(db_path):
                return True, f"{label}: not found (skipped)"
            c = sqlite3.connect(db_path, timeout=30)
            try:
                ok, msg = self._wipe_sqlite_connection(c)
                return ok, f"{label}: {msg}"
            finally:
                try:
                    c.close()
                except Exception:
                    pass
        except Exception as e:
            return False, f"{label}: failed - {e}"

    def _wipe_supabase(self):
        """Synchronously wipe Supabase/Postgres tables used by this app.

        Returns (ok: bool, message: str)
        """
        db_url = (self.database_url or os.getenv('DATABASE_URL') or '').strip()
        if not db_url:
            return False, "Supabase: DATABASE_URL is missing"
        if not POSTGRES_AVAILABLE or psycopg2 is None:
            return False, "Supabase: psycopg2 is not installed/available"

        # Tables we may use across desktop + portal
        target_tables = [
            'borrow_records',
            'transactions',
            'books',
            'students',
            'promotion_history',
            'academic_years',
            'system_settings',
            'sync_deletions',
            # Portal / extended features (only cleared if they exist)
            'admin_activity',
            'requests',
            'deletion_requests',
            'student_auth',
            'notices',
            'password_reset_requests',
            'study_materials',
            'email_queue',
            'email_history',
        ]

        conn = None
        try:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
            cur = conn.cursor()

            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                  AND table_type = 'BASE TABLE'
                """
            )
            existing = {r[0] for r in cur.fetchall()}
            to_clear = [t for t in target_tables if t in existing]

            if not to_clear:
                return True, "Supabase: no matching tables found (nothing to clear)"

            cleared = 0
            failed = []
            for t in to_clear:
                try:
                    cur.execute(f'TRUNCATE TABLE "public"."{t}" RESTART IDENTITY CASCADE')
                    cleared += 1
                except Exception as e1:
                    try:
                        cur.execute(f'DELETE FROM "public"."{t}"')
                        cleared += 1
                    except Exception as e2:
                        failed.append(f"{t}: {e2}")

            if failed:
                return False, f"Supabase: cleared {cleared} tables, failed: {failed[0]}"
            return True, f"Supabase: cleared {cleared} tables"
        except Exception as e:
            return False, f"Supabase: failed - {e}"
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    def clear_all_data_everywhere(self, clear_supabase=True, clear_portal_db=True):
        """Clear data from local SQLite + (optionally) Supabase + (optionally) portal.db.

        This preserves schema; it removes only rows.
        Returns (success: bool, message: str)
        """
        msgs = []
        ok_all = True

        # 1) Local main DB
        conn = self.get_connection()
        try:
            ok, msg = self._wipe_sqlite_connection(conn)
            ok_all = ok_all and ok
            msgs.append(msg)
        except Exception as e:
            ok_all = False
            msgs.append(f"Local: failed - {e}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

        # 2) Optional portal DB (Web-Extension)
        if clear_portal_db:
            try:
                base_dir = os.path.dirname(__file__)
                portal_db_path = os.path.join(base_dir, 'Web-Extension', 'portal.db')
                ok, msg = self._wipe_sqlite_file(portal_db_path, label='Local portal.db')
                ok_all = ok_all and ok
                msgs.append(msg)
            except Exception as e:
                ok_all = False
                msgs.append(f"Local portal.db: failed - {e}")

        # 3) Optional Supabase wipe
        if clear_supabase:
            ok, msg = self._wipe_supabase()
            ok_all = ok_all and ok
            msgs.append(msg)

        return ok_all, "\n".join(msgs)
    
    def verify_data_integrity(self):
        """Verify and fix data integrity issues - CODD's Rules enforcement"""
        conn = self.get_connection()
        cursor = conn.cursor()
        issues_found = []
        issues_fixed = []
        
        try:
            # 1. Check for orphaned borrow_records (student doesn't exist)
            cursor.execute("""
                SELECT DISTINCT br.enrollment_no 
                FROM borrow_records br 
                LEFT JOIN students s ON br.enrollment_no = s.enrollment_no 
                WHERE s.enrollment_no IS NULL
            """)
            orphaned_students = cursor.fetchall()
            if orphaned_students:
                issues_found.append(f"Found {len(orphaned_students)} orphaned borrow records with non-existent students")
            
            # 2. Check for orphaned borrow_records (book doesn't exist)
            cursor.execute("""
                SELECT DISTINCT br.book_id 
                FROM borrow_records br 
                LEFT JOIN books b ON br.book_id = b.book_id 
                WHERE b.book_id IS NULL
            """)
            orphaned_books = cursor.fetchall()
            if orphaned_books:
                issues_found.append(f"Found {len(orphaned_books)} orphaned borrow records with non-existent books")
            
            # 3. Verify available_copies consistency with actual borrow_records
            cursor.execute("SELECT book_id, total_copies, available_copies FROM books")
            books = cursor.fetchall()
            
            for book in books:
                book_id = book['book_id']
                total = book['total_copies']
                available = book['available_copies']
                
                # Count actual borrowed copies
                cursor.execute("SELECT COUNT(*) FROM borrow_records WHERE book_id = ? AND status = 'borrowed'", (book_id,))
                actual_borrowed = cursor.fetchone()[0]
                calculated_available = total - actual_borrowed
                
                if available != calculated_available:
                    issues_found.append(f"Book {book_id}: Database shows {available} available, but should be {calculated_available}")
                    # Fix it
                    cursor.execute("UPDATE books SET available_copies = ? WHERE book_id = ?", (calculated_available, book_id))
                    issues_fixed.append(f"Fixed available_copies for book {book_id}: {available} -> {calculated_available}")
            
            # 4. Check for duplicate student enrollment numbers
            cursor.execute("""
                SELECT enrollment_no, COUNT(*) as count 
                FROM students 
                GROUP BY enrollment_no 
                HAVING COUNT(*) > 1
            """)
            duplicates = cursor.fetchall()
            if duplicates:
                issues_found.append(f"Found {len(duplicates)} duplicate enrollment numbers")
            
            # 5. Check for duplicate book IDs
            cursor.execute("""
                SELECT book_id, COUNT(*) as count 
                FROM books 
                GROUP BY book_id 
                HAVING COUNT(*) > 1
            """)
            dup_books = cursor.fetchall()
            if dup_books:
                issues_found.append(f"Found {len(dup_books)} duplicate book IDs")
            
            # 6. Check for invalid status values in borrow_records
            cursor.execute("""
                SELECT COUNT(*) FROM borrow_records 
                WHERE status NOT IN ('borrowed', 'returned')
            """)
            invalid_status = cursor.fetchone()[0]
            if invalid_status > 0:
                issues_found.append(f"Found {invalid_status} borrow records with invalid status")
            
            # 7. Check for books with negative available_copies
            cursor.execute("SELECT book_id, available_copies FROM books WHERE available_copies < 0")
            negative_books = cursor.fetchall()
            if negative_books:
                for book in negative_books:
                    issues_found.append(f"Book {book['book_id']} has negative available_copies: {book['available_copies']}")
            
            # 8. Check for books where available_copies > total_copies
            cursor.execute("SELECT book_id, total_copies, available_copies FROM books WHERE available_copies > total_copies")
            over_available = cursor.fetchall()
            if over_available:
                for book in over_available:
                    issues_found.append(f"Book {book['book_id']}: available ({book['available_copies']}) > total ({book['total_copies']})")
            
            conn.commit()
            
            return {
                'status': 'ok' if not issues_found else 'issues_found',
                'issues': issues_found,
                'fixes_applied': issues_fixed,
                'total_issues': len(issues_found),
                'total_fixes': len(issues_fixed)
            }
            
        except Exception as e:
            return {
                'status': 'error',
                'error': str(e),
                'issues': issues_found,
                'fixes_applied': issues_fixed
            }
        finally:
            conn.close()