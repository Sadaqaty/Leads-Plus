import os
import sys
import time
import sqlite3
import logging
import traceback
from contextlib import closing
try:
    from supabase import create_client
except Exception:  # supabase is optional: local-only mode must still run
    create_client = None
try:
    from postgrest.types import ReturnMethod

    # supabase-py v2 defaults writes to Prefer: return=representation,
    # whose RETURNING clause needs SELECT. Anon insert-only RLS grants
    # INSERT only, so every write must ask for return=minimal or it
    # fails 42501 (verified live on v1.0.2). No caller uses returned
    # rows, so minimal is used in service-key mode too.
    RETURNING_MINIMAL = ReturnMethod.minimal
except Exception:  # postgrest absent: local-only mode, value never sent
    RETURNING_MINIMAL = "minimal"
import app_paths
from reliability import CONTACT_FIELDS, dedupe_contacts, derive_contacts, resolve_place_name

logger = logging.getLogger(__name__)

# Suppress verbose HTTP request logs from httpx and httpcore
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

def supabase_key_kind(key):
    """Classify a Supabase key without ever logging its value.

    Returns 'service_role', 'anon', 'unknown', or 'none'. Legacy keys are
    JWTs whose payload carries a `role` claim; newer keys use sb_secret_ /
    sb_publishable_ prefixes.
    """
    if not key:
        return "none"
    key = key.strip()
    if key.startswith("sb_secret_"):
        return "service_role"
    if key.startswith("sb_publishable_"):
        return "anon"
    parts = key.split(".")
    if len(parts) == 3:
        try:
            import base64
            import json as _json
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = _json.loads(base64.urlsafe_b64decode(payload))
            role = claims.get("role")
            if role in ("service_role", "anon"):
                return role
        except Exception:
            pass
    return "unknown"


def is_duplicate_insert_error(exc):
    """True for a unique-violation on insert (Postgres 23505 / HTTP 409).

    In anon insert-only mode a duplicate place_id means the lead is
    already in Supabase: that is success, not an error.
    """
    text = str(exc).lower()
    code = str(getattr(exc, "code", "") or "")
    status = str(getattr(exc, "status", "") or getattr(exc, "status_code", "") or "")
    return (
        code == "23505"
        or status == "409"
        or "23505" in text
        or "duplicate key" in text
        or "already exists" in text
    )


def is_permission_error(exc):
    """True for RLS/grant denial (Postgres 42501 / HTTP 401/403).

    Retrying cannot fix a permission denial; fail fast instead of
    burning ~32s/lead on retries that will never succeed.
    """
    text = str(exc).lower()
    code = str(getattr(exc, "code", "") or "")
    status = str(getattr(exc, "status", "") or getattr(exc, "status_code", "") or "")
    return (
        code == "42501"
        or status in ("401", "403")
        or "42501" in text
        or "permission denied" in text
    )


def load_supabase_config(base_dir, config_paths=None):
    """Load (url, key, kind). Anon insert-only is the default mode.

    Anon (RLS: INSERT policy, no SELECT/UPDATE/DELETE) is all the
    shipped GUI binary and workers need: dedup is local IDs plus
    plain INSERT (duplicate 409 = already stored). A service_role key
    is OPTIONAL, owner-only
    (full SELECT dedup / fill-only merge), and must only come from
    environment or a local config.env — never commit it, never log it,
    never embed it in a distributed binary. Nothing requires it.
    """
    url = os.getenv("SUPABASE_URL", "")
    service_key = os.getenv("SUPABASE_SERVICE_KEY", "") or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    anon_key = os.getenv("SUPABASE_KEY", "")

    if config_paths is None:
        # Operator config (cwd / exe dir / data dir) beats bundled config.
        config_paths = app_paths.config_search_paths()
        legacy = os.path.join(base_dir, "config.env") if base_dir else None
        if legacy and legacy not in config_paths:
            config_paths.insert(0, legacy)

    for config_path in config_paths:
        if not os.path.exists(config_path):
            continue
        with open(config_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('\"\'')
                if k == "SUPABASE_URL" and not url:
                    url = v
                elif k in ("SUPABASE_SERVICE_KEY", "SUPABASE_SERVICE_ROLE_KEY") and not service_key:
                    service_key = v
                elif k == "SUPABASE_KEY" and not anon_key:
                    anon_key = v
        if url and service_key:
            break

    key = service_key or anon_key
    return url, key, supabase_key_kind(key)


class DatabaseManager:
    """
    Supabase Database Manager for LeadPulse Enterprise.
    Supports both remote Supabase cloud storage (primary) and local SQLite fallback.
    """
    def __init__(self, db_path=None):
        base_dir = app_paths.exe_dir()
        # Writable state never lives in the PyInstaller bundle/temp dir.
        self.db_path = os.path.abspath(db_path) if db_path else app_paths.default_db_path()
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        
        # Load Supabase credentials from env or local config.env.
        # Default: anon insert-only. Service key optional, owner-only.
        self.supabase_url, self.supabase_key, self.supabase_key_kind = \
            load_supabase_config(base_dir)

        self.supabase = None
        self.is_supabase_connected = False
        # True when existing place-ID load failed: dedup is degraded and
        # must be reported loudly instead of silently treating DB as empty.
        self.dedup_degraded = False
        self._anon_mode_logged = False
        
        # Try initializing Supabase client
        if create_client is None and self.supabase_url and self.supabase_key:
            logger.warning("supabase package not installed; running local-only (SQLite).")
        if create_client is not None and self.supabase_url and self.supabase_key and "your-project-id" not in self.supabase_url:
            try:
                self.supabase = create_client(self.supabase_url, self.supabase_key)
                self.is_supabase_connected = True
                logger.info(f"Connected to Supabase Cloud Database. (key kind: {self.supabase_key_kind})")
                if self.insert_only_mode:
                    self._log_anon_insert_only_mode()
            except Exception as e:
                logger.warning(f"Supabase connection failed: {e}. Falling back to SQLite.")
                self.is_supabase_connected = False

        # Always initialize local SQLite database as fallback/cache
        self._init_local_db()

    @property
    def insert_only_mode(self):
        """Anon key: RLS allows INSERT only (no SELECT/UPDATE/DELETE).

        This is the shipped-GUI mode. Dedup is a plain INSERT whose
        duplicate-place_id 409 counts as stored, plus the local ID set;
        the existing-place-IDs SELECT is skipped instead of failing.
        (ON CONFLICT upserts need SELECT under RLS -> 42501.)
        """
        return self.is_supabase_connected and self.supabase_key_kind == "anon"

    def _log_anon_insert_only_mode(self):
        if not self._anon_mode_logged:
            self._anon_mode_logged = True
            logger.info(
                "anon insert-only mode: plain-insert dedup (409 = stored), "
                "local ID fallback active"
            )

    def _connect(self):
        # WAL + busy timeout: several server workers may share one DB file.
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_local_db(self):
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS leads (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        place_id TEXT UNIQUE,
                        name TEXT,
                        query TEXT,
                        is_spending_on_ads TEXT,
                        reviews TEXT,
                        rating TEXT,
                        first_review TEXT,
                        website TEXT,
                        phone TEXT,
                        can_claim TEXT,
                        email TEXT,
                        linkedin TEXT,
                        twitter TEXT,
                        facebook TEXT,
                        youtube TEXT,
                        instagram TEXT,
                        owner_name TEXT,
                        main_category TEXT,
                        workday_timing TEXT,
                        is_temporarily_closed TEXT,
                        address TEXT,
                        latitude TEXT,
                        longitude TEXT,
                        review_keywords TEXT,
                        link TEXT,
                        contacts_count INTEGER DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS contacts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        lead_place_id TEXT,
                        name TEXT,
                        role TEXT,
                        email TEXT,
                        phone TEXT,
                        linkedin TEXT,
                        FOREIGN KEY (lead_place_id) REFERENCES leads (place_id)
                    )
                """)
                
                # Auto-migrate: ensure any newly added columns exist in SQLite leads table
                cursor.execute("PRAGMA table_info(leads)")
                existing_cols = {c[1] for c in cursor.fetchall()}
                expected_cols = {
                    "place_id": "TEXT", "name": "TEXT", "query": "TEXT",
                    "is_spending_on_ads": "TEXT", "reviews": "TEXT", "rating": "TEXT",
                    "first_review": "TEXT", "website": "TEXT", "phone": "TEXT",
                    "can_claim": "TEXT", "email": "TEXT", "linkedin": "TEXT",
                    "twitter": "TEXT", "facebook": "TEXT", "youtube": "TEXT",
                    "instagram": "TEXT", "owner_name": "TEXT", "main_category": "TEXT",
                    "workday_timing": "TEXT", "is_temporarily_closed": "TEXT",
                    "address": "TEXT", "latitude": "TEXT", "longitude": "TEXT",
                    "review_keywords": "TEXT", "link": "TEXT", "contacts_count": "INTEGER DEFAULT 0",
                    "created_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                    "name_status": "TEXT DEFAULT 'ok'"
                }
                for col, col_type in expected_cols.items():
                    if col not in existing_cols:
                        logger.info(f"Auto-migrating SQLite leads table: adding missing column '{col}'")
                        cursor.execute(f"ALTER TABLE leads ADD COLUMN {col} {col_type}")

                # Contacts auto-migrate + dedup unique index. Legacy DBs
                # may hold duplicate contacts; index creation then fails
                # and code-level dedup still applies (never delete rows
                # silently to force the index).
                cursor.execute("PRAGMA table_info(contacts)")
                contact_cols = {c[1] for c in cursor.fetchall()}
                for col, col_type in {
                    "lead_place_id": "TEXT", "name": "TEXT", "role": "TEXT",
                    "email": "TEXT", "phone": "TEXT", "linkedin": "TEXT",
                    "created_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                }.items():
                    if col not in contact_cols:
                        logger.info(f"Auto-migrating SQLite contacts table: adding '{col}'")
                        cursor.execute(f"ALTER TABLE contacts ADD COLUMN {col} {col_type}")
                try:
                    cursor.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_contacts_unique "
                        "ON contacts (lead_place_id, name, email)")
                except sqlite3.IntegrityError:
                    logger.warning(
                        "Contacts unique index not created: legacy duplicate "
                        "contacts exist; code-level dedup remains active.")

                conn.commit()
        except Exception as e:
            logger.error(f"Local SQLite initialization failed: {e}")

    def insert_lead(self, lead_data):
        place_id = lead_data.get("place_id", "N/A")
        if not place_id or place_id == "N/A":
            logger.warning(f"Skipping lead with no place_id: {lead_data.get('name')}")
            return False

        # Placeholder-name guard: recover from the Maps slug when possible;
        # unresolved placeholders are stored locally flagged and never
        # uploaded to Supabase as-is.
        resolved_name, name_status = resolve_place_name(
            lead_data.get("name"), lead_data.get("link")
        )
        if name_status == "recovered":
            logger.info(f"Recovered placeholder name from Maps slug: {resolved_name}")
            lead_data = {**lead_data, "name": resolved_name}
        lead_data = {**lead_data, "name_status": name_status}
        if name_status == "placeholder":
            logger.warning(
                f"Placeholder name unresolved for place_id={place_id}; "
                "storing locally flagged, excluding from Supabase upload."
            )

        fields = [
            "place_id", "name", "query", "is_spending_on_ads", "reviews", 
            "rating", "first_review", "website", "phone", "can_claim", 
            "email", "linkedin", "twitter", "facebook", "youtube", 
            "instagram", "owner_name", "main_category", "workday_timing", 
            "is_temporarily_closed", "address", "latitude", "longitude", "review_keywords", "link",
            "contacts_count"
        ]

        # 1. Push to Supabase if connected (with 3-attempt network retry).
        # Any failure here must never drop the lead: local persist below
        # always runs (the missing `import time` in this retry path used
        # to raise NameError and silently drop 1,895 extracted places).
        if self.is_supabase_connected and name_status != "placeholder":
            for attempt in range(1, 4):
                try:
                    if self.insert_only_mode:
                        # Anon cannot SELECT/UPDATE (RLS insert-only).
                        # Plain INSERT only: an ON CONFLICT upsert needs
                        # SELECT on the arbiter under RLS and fails 42501
                        # (proven live on v1.0.3). A duplicate place_id
                        # returns 409/23505, treated as success below;
                        # already-known leads are never overwritten.
                        clean_lead = {}
                        for f in fields:
                            val = lead_data.get(f, "N/A")
                            if f == "contacts_count":
                                try:
                                    clean_lead[f] = int(val) if str(val).strip() not in ["N/A", "", "None"] else 0
                                except (ValueError, TypeError):
                                    clean_lead[f] = 0
                            else:
                                clean_lead[f] = val
                        self.supabase.table("leads").insert(
                            clean_lead,
                            returning=RETURNING_MINIMAL,
                        ).execute()
                        logger.info(f"Stored lead (anon insert-only): {lead_data.get('name')}")
                        break

                    res = self.supabase.table("leads").select("*").eq("place_id", place_id).execute()
                    existing = res.data[0] if res.data else None
                    
                    if existing:
                        merged = {}
                        for f in fields:
                            new_val = lead_data.get(f, "N/A")
                            old_val = existing.get(f, "N/A")
                            if f == "email":
                                new_emails = [e.strip() for e in str(new_val).split(',') if e.strip() and e.strip() != "N/A"]
                                old_emails = [e.strip() for e in str(old_val).split(',') if e.strip() and e.strip() != "N/A"]
                                combined = list(dict.fromkeys(old_emails + new_emails))
                                merged["email"] = ", ".join(combined) if combined else "N/A"
                            elif str(old_val).strip() not in ["N/A", "", "None", "0"]:
                                merged[f] = old_val  # fill-only: never overwrite real data
                            else:
                                merged[f] = new_val
                        
                        try:
                            merged["contacts_count"] = int(merged["contacts_count"]) if str(merged.get("contacts_count")).strip() not in ["N/A", "", "None"] else 0
                        except (ValueError, TypeError):
                            merged["contacts_count"] = 0

                        self.supabase.table("leads").update(merged, returning=RETURNING_MINIMAL).eq("place_id", place_id).execute()
                        logger.info(f"Merged lead in Supabase: {lead_data.get('name')}")
                    else:
                        clean_lead = {}
                        for f in fields:
                            val = lead_data.get(f, "N/A")
                            if f == "contacts_count":
                                try:
                                    clean_lead[f] = int(val) if str(val).strip() not in ["N/A", "", "None"] else 0
                                except (ValueError, TypeError):
                                    clean_lead[f] = 0
                            else:
                                clean_lead[f] = val

                        self.supabase.table("leads").insert(clean_lead, returning=RETURNING_MINIMAL).execute()
                        logger.info(f"Stored lead: {lead_data.get('name')}")
                    break  # Success, exit retry loop
                except Exception as e:
                    if is_duplicate_insert_error(e):
                        # place_id already in Supabase: dedup working as
                        # designed, not a failure. Local persist still runs.
                        logger.info(
                            f"Lead already in Supabase (duplicate place_id={place_id}); "
                            "treating as stored."
                        )
                        break
                    if is_permission_error(e):
                        # RLS/grant denial: retries cannot succeed.
                        # Fail fast, keep the lead locally.
                        logger.error(
                            f"Supabase lead insert denied ({e}); not retrying. "
                            "Check insert-only RLS policy / key kind. "
                            "Lead kept locally.")
                        break
                    if attempt == 3:
                        logger.error(f"Supabase lead insert failed after 3 retries: {e}. Falling back to local SQL.")
                    else:
                        try:
                            time.sleep(1.0 * attempt)
                        except Exception:
                            pass

        # 2. Always persist locally
        return self._insert_lead_local(lead_data, fields, place_id)

    def get_existing_place_ids(self) -> set:
        """Fetch set of all place_ids already present in Supabase or local SQLite DB."""
        place_ids = set()
        self.dedup_degraded = False
        if self.insert_only_mode:
            # Anon cannot SELECT (RLS insert-only) — don't attempt it and
            # don't call this degraded: duplicate-409 dedup +
            # local IDs below are the designed behavior.
            self._log_anon_insert_only_mode()
        elif self.is_supabase_connected:
            last_err = None
            for attempt in range(1, 4):
                try:
                    start = 0
                    step = 1000
                    while True:
                        res = self.supabase.table("leads").select("place_id").range(start, start + step - 1).execute()
                        if not res or not res.data:
                            break
                        for row in res.data:
                            pid = row.get("place_id")
                            if pid and pid != "N/A":
                                place_ids.add(pid)
                        if len(res.data) < step:
                            break
                        start += step
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    logger.warning(f"Existing place_id load attempt {attempt}/3 failed: {e}")
                    if attempt < 3:
                        time.sleep(2.0 * attempt)
            if last_err is not None:
                # Fail loud, not silent: proceeding as if the DB were empty
                # re-extracts everything. Fall back to the local ID set.
                self.dedup_degraded = True
                hint = (
                    "Check the configured key: an anon key runs insert-only "
                    "mode (no SELECT needed); a service_role key is optional "
                    "and owner-only (SUPABASE_SERVICE_KEY env or local "
                    "config.env, never committed)."
                    if self.supabase_key_kind in ("unknown", "none")
                    else "A service_role key is configured but was still denied; "
                         "check it belongs to this Supabase project."
                )
                logger.error(
                    "DEDUP DEGRADED: could not load existing place_ids from "
                    f"Supabase ({last_err}). Falling back to local SQLite "
                    f"place IDs only; known leads may be re-checked. {hint}"
                )

        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT place_id FROM leads WHERE place_id IS NOT NULL AND place_id != 'N/A'")
                rows = cursor.fetchall()
                for r in rows:
                    if r[0]:
                        place_ids.add(r[0])
        except Exception as e:
            logger.warning(f"Error fetching existing place_ids from local SQLite: {e}")

        return place_ids

    def _insert_lead_local(self, lead_data, fields, place_id):
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM leads WHERE place_id = ?", (place_id,))
                existing = cursor.fetchone()

                if existing:
                    cursor.execute("PRAGMA table_info(leads)")
                    cols = [c[1] for c in cursor.fetchall()]
                    existing_dict = dict(zip(cols, existing))
                    merged_data = {}
                    for field in fields:
                        new_val = lead_data.get(field, "N/A")
                        old_val = existing_dict.get(field, "N/A")
                        if field == "email":
                            new_emails = [e.strip() for e in str(new_val).split(',') if e.strip() and e.strip() != "N/A"]
                            old_emails = [e.strip() for e in str(old_val).split(',') if e.strip() and e.strip() != "N/A"]
                            combined = list(dict.fromkeys(old_emails + new_emails))
                            merged_data["email"] = ", ".join(combined) if combined else "N/A"
                        elif str(old_val).strip() not in ["N/A", "", "None", "0"]:
                            merged_data[field] = old_val  # fill-only
                        else:
                            merged_data[field] = new_val
                    set_clause = ", ".join([f"{f} = ?" for f in fields])
                    if "name_status" in cols:
                        set_clause += ", name_status = ?"
                        params = tuple(merged_data[f] for f in fields) + (
                            lead_data.get("name_status", "ok"), place_id)
                    else:
                        params = tuple(merged_data[f] for f in fields) + (place_id,)
                    query = f"UPDATE leads SET {set_clause} WHERE place_id = ?"
                    cursor.execute(query, params)
                else:
                    cursor.execute("PRAGMA table_info(leads)")
                    cols = [c[1] for c in cursor.fetchall()]
                    insert_fields = list(fields)
                    if "name_status" in cols:
                        insert_fields.append("name_status")
                    placeholders = ", ".join(["?"] * len(insert_fields))
                    columns = ", ".join(insert_fields)
                    values = tuple(
                        lead_data.get(field, "ok" if field == "name_status" else "N/A")
                        for field in insert_fields
                    )
                    cursor.execute(f"INSERT INTO leads ({columns}) VALUES ({placeholders})", values)
                conn.commit()
                return True
        except Exception as e:
            logger.error(f"Local SQL insert failed: {e}")
            return False

    def build_contacts_for_lead(self, lead_data, team_contacts=None):
        """Cleaned, deduped contacts for a lead (team + business/owner)."""
        return derive_contacts(lead_data, team_contacts)

    def insert_contact(self, contact_data):
        return self.insert_contacts([contact_data])

    def insert_contacts(self, contacts_list):
        """Store contacts locally (always) and sync insert-only to Supabase.

        Cleaning/dedup via reliability.dedupe_contacts (junk emails and
        placeholder names stripped). Local persist runs first and its
        result is the return value; Supabase sync failure is logged,
        never fatal, and never overwrites/deletes. Anon insert-only
        sync is a plain INSERT per contact (ON CONFLICT needs SELECT
        under RLS -> 42501); a duplicate contact is success and never
        blocks the rest of the batch. Service-key mode keeps the
        ignore-duplicates upsert. Contacts of
        unresolved-placeholder leads are kept locally but excluded
        from upload, matching the lead itself (also avoids FK failure
        since that lead is not in Supabase).
        """
        valid_contacts = dedupe_contacts(contacts_list)
        if not valid_contacts:
            return True

        placeholder_place_ids = set()
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                placeholders = ", ".join(["?"] * len(CONTACT_FIELDS))
                columns = ", ".join(CONTACT_FIELDS)
                inserted = 0
                for c in valid_contacts:
                    cursor.execute(
                        f"INSERT OR IGNORE INTO contacts ({columns}) VALUES ({placeholders})",
                        tuple(c[f] for f in CONTACT_FIELDS),
                    )
                    inserted += cursor.rowcount if cursor.rowcount > 0 else 0
                # contacts_count reflects real local contacts, not emails.
                for place_id in {c["lead_place_id"] for c in valid_contacts}:
                    cursor.execute(
                        "UPDATE leads SET contacts_count = ("
                        "SELECT COUNT(*) FROM contacts WHERE lead_place_id = ?"
                        ") WHERE place_id = ?",
                        (place_id, place_id),
                    )
                    try:
                        row = cursor.execute(
                            "SELECT name_status FROM leads WHERE place_id = ?",
                            (place_id,),
                        ).fetchone()
                    except sqlite3.OperationalError:
                        row = None
                    if row and row[0] == "placeholder":
                        placeholder_place_ids.add(place_id)
                conn.commit()
            logger.info(
                f"Contacts stored locally: {inserted} new, "
                f"{len(valid_contacts) - inserted} duplicate(s) skipped")
        except Exception as e:
            logger.error(f"Local contacts insert failed: {e}")
            return False

        sync_contacts = [
            c for c in valid_contacts
            if c["lead_place_id"] not in placeholder_place_ids
        ]
        if placeholder_place_ids:
            logger.info(
                "Contacts for placeholder lead(s) kept local only: "
                f"{sorted(placeholder_place_ids)}")
        if self.is_supabase_connected and sync_contacts and self.insert_only_mode:
            synced = duplicates = 0
            for contact in sync_contacts:
                try:
                    self.supabase.table("contacts").insert(
                        contact, returning=RETURNING_MINIMAL).execute()
                    synced += 1
                except Exception as e:
                    if is_duplicate_insert_error(e):
                        duplicates += 1  # already synced: success
                    else:
                        logger.error(
                            f"contacts sync failed (kept locally): {e}")
            logger.info(
                f"Contacts synced (anon plain insert): {synced} new, "
                f"{duplicates} duplicate(s) already present")
        elif self.is_supabase_connected and sync_contacts:
            try:
                self.supabase.table("contacts").upsert(
                    sync_contacts,
                    on_conflict="lead_place_id,name,email",
                    ignore_duplicates=True,
                    returning=RETURNING_MINIMAL,
                ).execute()
                logger.info(f"Contacts synced (insert-only): {len(sync_contacts)}")
            except Exception as e:
                if is_duplicate_insert_error(e):
                    logger.info("Contacts already in Supabase (duplicates ignored).")
                elif "42P10" in str(e) or "no unique" in str(e).lower():
                    # Older DB without the contacts unique index yet:
                    # plain insert; duplicates are success, rest logged.
                    try:
                        self.supabase.table("contacts").insert(sync_contacts, returning=RETURNING_MINIMAL).execute()
                    except Exception as e2:
                        if not is_duplicate_insert_error(e2):
                            logger.error(
                                f"contacts sync failed (kept locally): {e2}. "
                                "Run supabase_insert_only_rls.sql for the "
                                "contacts unique index.")
                else:
                    logger.error(f"contacts sync failed (kept locally): {e}")
        return True

    def get_contacts(self, lead_place_id=None):
        """Local contacts (all, or for one lead), newest last."""
        try:
            with closing(self._connect()) as conn:
                conn.row_factory = sqlite3.Row
                if lead_place_id:
                    rows = conn.execute(
                        "SELECT * FROM contacts WHERE lead_place_id = ? ORDER BY id",
                        (lead_place_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM contacts ORDER BY id").fetchall()
                return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"get_contacts failed: {e}")
            return []

    def get_stats(self):
        # Anon insert-only cannot SELECT counts; use local stats quietly.
        if self.is_supabase_connected and not self.insert_only_mode:
            try:
                total_leads = self.supabase.table("leads").select("id", count="exact").execute().count or 0
                with_email = self.supabase.table("leads").select("id", count="exact").neq("email", "N/A").execute().count or 0
                with_phone = self.supabase.table("leads").select("id", count="exact").neq("phone", "N/A").execute().count or 0
                total_contacts = self.supabase.table("contacts").select("id", count="exact").execute().count or 0
                return {
                    "total_leads": total_leads,
                    "with_email": with_email,
                    "with_phone": with_phone,
                    "total_contacts": total_contacts
                }
            except Exception as e:
                logger.error(f"Supabase stats query failed: {e}")

        # SQLite Fallback
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM leads")
                total_leads = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM leads WHERE email IS NOT NULL AND email != 'N/A' AND email != ''")
                with_email = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM leads WHERE phone IS NOT NULL AND phone != 'N/A' AND phone != ''")
                with_phone = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM contacts")
                total_contacts = cursor.fetchone()[0]
                return {
                    "total_leads": total_leads,
                    "with_email": with_email,
                    "with_phone": with_phone,
                    "total_contacts": total_contacts
                }
        except Exception:
            return {"total_leads": 0, "with_email": 0, "with_phone": 0, "total_contacts": 0}

    def export_to_csv(self, filepath):
        """Export all leads stored in local SQLite database to CSV."""
        import csv
        try:
            with closing(self._connect()) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM leads ORDER BY id DESC")
                rows = cursor.fetchall()
                if rows:
                    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
                    with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
                        writer = csv.writer(f)
                        headers = list(rows[0].keys())
                        writer.writerow(headers)
                        for r in rows:
                            writer.writerow(list(r))
                    logger.info(f"Exported {len(rows)} leads to CSV: {filepath}")
                    return True
        except Exception as e:
            logger.error(f"Failed to export CSV: {e}")
        return False

