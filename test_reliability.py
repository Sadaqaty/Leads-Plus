"""Offline tests for silent-loss hardening (no network, no Playwright).

Run: python3 -m unittest test_reliability -v
"""
import os
import sqlite3
import sys
import tempfile
import types
import unittest

# Stub the supabase package before importing database (offline env).
fake_supabase = types.ModuleType("supabase")
fake_supabase.create_client = lambda url, key: None
fake_supabase.Client = object
sys.modules.setdefault("supabase", fake_supabase)

from reliability import (  # noqa: E402
    CheckpointStore,
    PlaceTimer,
    QueryRetryStore,
    atomic_write_text,
    classify_query_outcome,
    clean_contact,
    dedupe_contacts,
    derive_contacts,
    is_placeholder_name,
    recover_name_from_maps_url,
    resolve_place_name,
)


class TestPlaceholderGuard(unittest.TestCase):
    def test_placeholder_detected(self):
        self.assertTrue(is_placeholder_name("We're sorry..."))
        self.assertTrue(is_placeholder_name(""))
        self.assertTrue(is_placeholder_name("N/A"))
        self.assertFalse(is_placeholder_name("Abel's Bail Bonds"))

    def test_recover_from_slug(self):
        url = "https://www.google.com/maps/place/Abel's+Bail+Bonds+San+Diego/@32.7,-117.1,17z"
        self.assertEqual(recover_name_from_maps_url(url), "Abel's Bail Bonds San Diego")
        name, status = resolve_place_name("We're sorry...", url)
        self.assertEqual((name, status), ("Abel's Bail Bonds San Diego", "recovered"))

    def test_unresolvable_placeholder_flagged(self):
        name, status = resolve_place_name("We're sorry...", "https://www.google.com/maps/@32.7,-117.1")
        self.assertEqual(status, "placeholder")

    def test_good_name_untouched(self):
        self.assertEqual(resolve_place_name("Bestia", "x"), ("Bestia", "ok"))


class TestAtomicWrite(unittest.TestCase):
    def test_atomic_write_and_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "query_part_0")
            atomic_write_text(path, "a\nb\n")
            atomic_write_text(path, "c\n")
            with open(path) as f:
                self.assertEqual(f.read(), "c\n")
            self.assertEqual(os.listdir(d), ["query_part_0"])


class TestRetryStore(unittest.TestCase):
    def test_failure_retry_then_dead_letter_never_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            qf = os.path.join(d, "query_part_0")
            atomic_write_text(qf, "dentist in Lompoc, CA\n")
            store = QueryRetryStore(qf, max_attempts=3, base_backoff_s=60)
            self.assertEqual(store.record_failure("dentist in Lompoc, CA", "no feed", now=1000), "retry")
            self.assertFalse(store.is_due("dentist in Lompoc, CA", now=1030))
            self.assertTrue(store.is_due("dentist in Lompoc, CA", now=2000))
            self.assertEqual(store.record_failure("dentist in Lompoc, CA", "no feed", now=2000), "retry")
            self.assertEqual(store.record_failure("dentist in Lompoc, CA", "no feed", now=3000), "dead_letter")
            with open(qf + ".deadletter.txt") as f:
                self.assertIn("dentist in Lompoc, CA", f.read())
            # queue file itself untouched by the store
            with open(qf) as f:
                self.assertEqual(f.read(), "dentist in Lompoc, CA\n")
            # state survives a fresh instance (restart)
            store2 = QueryRetryStore(qf, max_attempts=3)
            self.assertEqual(store2.attempts("dentist in Lompoc, CA"), 3)

    def test_success_clears_retry(self):
        with tempfile.TemporaryDirectory() as d:
            qf = os.path.join(d, "q.txt")
            store = QueryRetryStore(qf)
            store.record_failure("x in Y", "boom", now=0)
            store.record_success("x in Y")
            self.assertEqual(store.attempts("x in Y"), 0)


class TestCheckpoint(unittest.TestCase):
    def test_resume_after_restart(self):
        with tempfile.TemporaryDirectory() as d:
            qf = os.path.join(d, "query_part_1")
            store = CheckpointStore(qf)
            store.mark_completed("a in A", index=1)
            store.mark_completed("b in B", index=2)
            resumed = CheckpointStore(qf)
            self.assertTrue(resumed.is_completed("a in A"))
            self.assertFalse(resumed.is_completed("c in C"))
            self.assertEqual(resumed.completed_count, 2)


class TestOutcomeAndTimer(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(classify_query_outcome(3, True), "stored")
        self.assertEqual(classify_query_outcome(0, True), "genuine_zero")
        self.assertEqual(classify_query_outcome(0, False), "technical_failure")
        self.assertEqual(classify_query_outcome(0, True, "No search feed found"), "technical_failure")
        self.assertEqual(classify_query_outcome(2, False, "partial"), "stored")

    def test_timer_budget(self):
        t = PlaceTimer(budget_s=30)
        t.mark("open")
        self.assertLessEqual(t.remaining_s(), 30)
        self.assertIn("open=", t.summary())


class _FailingTable:
    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def range(self, *a, **k):
        return self

    def execute(self):
        raise RuntimeError("permission denied for table leads (42501)")


class _FailingSupabase:
    def table(self, name):
        return _FailingTable()


class TestDatabaseHardening(unittest.TestCase):
    def _manager(self, d):
        os.environ.pop("SUPABASE_URL", None)
        os.environ.pop("SUPABASE_KEY", None)
        from database import DatabaseManager

        # Point config search away from any real config.env in cwd.
        cwd = os.getcwd()
        os.chdir(d)
        try:
            mgr = DatabaseManager(db_path=os.path.join(d, "leads.db"))
        finally:
            os.chdir(cwd)
        return mgr

    def test_supabase_failure_still_saves_locally_no_nameerror(self):
        """Regression: missing `import time` dropped 1,895 places here."""
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.supabase = _FailingSupabase()
            mgr.is_supabase_connected = True
            import database as db_mod

            orig_sleep = db_mod.time.sleep
            db_mod.time.sleep = lambda s: None
            try:
                ok = mgr.insert_lead({
                    "place_id": "pid1", "name": "Real Biz", "query": "q",
                    "link": "https://www.google.com/maps/place/Real+Biz/@1,2",
                })
            finally:
                db_mod.time.sleep = orig_sleep
            self.assertTrue(ok)
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                rows = conn.execute("SELECT name, name_status FROM leads").fetchall()
            self.assertEqual(rows, [("Real Biz", "ok")])

    def test_placeholder_recovered_and_unresolved_not_uploaded(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.supabase = _FailingSupabase()  # would raise if upload attempted
            mgr.is_supabase_connected = True
            ok = mgr.insert_lead({
                "place_id": "pid2", "name": "We're sorry...",
                "link": "https://www.google.com/maps/place/Abel's+Bail+Bonds/@32,-117",
            })
            self.assertTrue(ok)
            # Unresolved placeholder: no Supabase attempt, local flagged row.
            ok = mgr.insert_lead({
                "place_id": "pid3", "name": "We're sorry...",
                "link": "https://www.google.com/maps/@32,-117",
            })
            self.assertTrue(ok)
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                rows = dict(conn.execute("SELECT place_id, name_status FROM leads").fetchall())
                names = dict(conn.execute("SELECT place_id, name FROM leads").fetchall())
            self.assertEqual(names["pid2"], "Abel's Bail Bonds")
            self.assertEqual(rows["pid3"], "placeholder")

    def test_dedup_degraded_falls_back_to_local(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.insert_lead({"place_id": "local1", "name": "Local Biz", "link": "x"})
            mgr.supabase = _FailingSupabase()
            mgr.is_supabase_connected = True
            import database as db_mod

            orig_sleep = db_mod.time.sleep
            db_mod.time.sleep = lambda s: None
            try:
                ids = mgr.get_existing_place_ids()
            finally:
                db_mod.time.sleep = orig_sleep
            self.assertTrue(mgr.dedup_degraded)
            self.assertIn("local1", ids)

    def test_fill_only_never_overwrites_real_data(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.insert_lead({"place_id": "p1", "name": "Original", "phone": "+1 555", "link": "x"})
            mgr.insert_lead({"place_id": "p1", "name": "Changed", "phone": "N/A",
                             "email": "a@b.com", "link": "x"})
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                row = conn.execute("SELECT name, phone, email FROM leads WHERE place_id='p1'").fetchone()
            self.assertEqual(row, ("Original", "+1 555", "a@b.com"))




class TestSupabaseKeyHandling(unittest.TestCase):
    @staticmethod
    def _jwt(role):
        import base64
        import json as _json

        def enc(obj):
            return base64.urlsafe_b64encode(_json.dumps(obj).encode()).decode().rstrip("=")

        return f"{enc({'alg': 'HS256'})}.{enc({'role': role})}.fakesig"

    def test_key_kind_detection(self):
        from database import supabase_key_kind

        self.assertEqual(supabase_key_kind(self._jwt("service_role")), "service_role")
        self.assertEqual(supabase_key_kind(self._jwt("anon")), "anon")
        self.assertEqual(supabase_key_kind("sb_secret_xyz"), "service_role")
        self.assertEqual(supabase_key_kind("sb_publishable_xyz"), "anon")
        self.assertEqual(supabase_key_kind(""), "none")
        self.assertEqual(supabase_key_kind("garbage"), "unknown")

    def test_service_key_preferred_from_env(self):
        from database import load_supabase_config

        env = {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_KEY": self._jwt("anon"),
            "SUPABASE_SERVICE_KEY": self._jwt("service_role"),
        }
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            url, key, kind = load_supabase_config("/nonexistent", config_paths=[])
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual(kind, "service_role")
        self.assertEqual(key, env["SUPABASE_SERVICE_KEY"])

    def test_service_key_from_local_config_file(self):
        from database import load_supabase_config

        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.env")
            with open(cfg, "w") as f:
                f.write("SUPABASE_URL=https://example.supabase.co\n")
                f.write(f"SUPABASE_KEY={self._jwt('anon')}\n")
                f.write(f"SUPABASE_SERVICE_KEY={self._jwt('service_role')}\n")
            saved = {k: os.environ.pop(k, None) for k in
                     ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_KEY",
                      "SUPABASE_SERVICE_ROLE_KEY")}
            try:
                url, key, kind = load_supabase_config(d, config_paths=[cfg])
            finally:
                for k, v in saved.items():
                    if v is not None:
                        os.environ[k] = v
            self.assertEqual(kind, "service_role")


class _RecordingTable:
    """Stub PostgREST table recording calls; optionally raises on execute."""

    def __init__(self, recorder, error=None, data=None):
        self.recorder = recorder
        self.error = error
        self.data = data if data is not None else []

    def select(self, *a, **k):
        self.recorder.append(("select", a, k))
        return self

    def eq(self, *a, **k):
        return self

    def range(self, *a, **k):
        return self

    def insert(self, payload, **k):
        self.recorder.append(("insert", payload, k))
        return self

    def update(self, payload, **k):
        self.recorder.append(("update", payload, k))
        return self

    def upsert(self, payload, **k):
        self.recorder.append(("upsert", payload, k))
        return self

    def execute(self):
        if self.error is not None:
            raise self.error
        return types.SimpleNamespace(data=self.data, count=len(self.data))


class _RecordingSupabase:
    def __init__(self, error=None, data=None):
        self.calls = []
        self.error = error
        self.data = data

    def table(self, name):
        self.calls.append(("table", name, {}))
        return _RecordingTable(self.calls, error=self.error, data=self.data)


class TestAnonInsertOnlyMode(unittest.TestCase):
    def _manager(self, d, kind):
        os.environ.pop("SUPABASE_URL", None)
        os.environ.pop("SUPABASE_KEY", None)
        from database import DatabaseManager

        cwd = os.getcwd()
        os.chdir(d)
        try:
            mgr = DatabaseManager(db_path=os.path.join(d, "leads.db"))
        finally:
            os.chdir(cwd)
        mgr.is_supabase_connected = True
        mgr.supabase_key_kind = kind
        return mgr

    def test_anon_insert_uses_plain_insert_no_upsert_no_select(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, "anon")
            mgr.supabase = _RecordingSupabase()
            self.assertTrue(mgr.insert_only_mode)
            ok = mgr.insert_lead({"place_id": "a1", "name": "Anon Biz", "link": "x"})
            self.assertTrue(ok)
            kinds = [c[0] for c in mgr.supabase.calls]
            # Plain INSERT only: ON CONFLICT upsert needs SELECT on the
            # arbiter under RLS and fails 42501 (v1.0.3 live bug).
            self.assertIn("insert", kinds)
            self.assertNotIn("upsert", kinds)
            self.assertNotIn("select", kinds)
            self.assertNotIn("update", kinds)
            insert = [c for c in mgr.supabase.calls if c[0] == "insert"][0]
            self.assertNotIn("on_conflict", insert[2])
            # return=representation needs SELECT (RLS-denied for anon):
            # writes must request returning minimal (v1.0.2 live bug).
            from database import RETURNING_MINIMAL
            self.assertEqual(insert[2].get("returning"), RETURNING_MINIMAL)

    def test_anon_get_existing_ids_skips_select_not_degraded(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, "anon")
            mgr.supabase = _RecordingSupabase(
                error=RuntimeError("permission denied for table leads (42501)"))
            import database as db_mod

            orig_sleep = db_mod.time.sleep
            db_mod.time.sleep = lambda s: None
            try:
                mgr.insert_lead({"place_id": "local9", "name": "Local", "link": "x"})
            finally:
                db_mod.time.sleep = orig_sleep
            mgr.supabase.calls.clear()
            ids = mgr.get_existing_place_ids()
            self.assertIn("local9", ids)
            self.assertFalse(mgr.dedup_degraded)
            self.assertEqual([c for c in mgr.supabase.calls if c[0] == "select"], [])

    def test_duplicate_insert_409_treated_as_success(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, "anon")
            err = RuntimeError("duplicate key value violates unique constraint (23505)")
            mgr.supabase = _RecordingSupabase(error=err)
            import database as db_mod

            orig_sleep = db_mod.time.sleep
            db_mod.time.sleep = lambda s: None
            try:
                with self.assertLogs("database", level="INFO") as logs:
                    ok = mgr.insert_lead({"place_id": "dup1", "name": "Dup Biz", "link": "x"})
            finally:
                db_mod.time.sleep = orig_sleep
            self.assertTrue(ok)
            self.assertTrue(any("already in Supabase" in line for line in logs.output))
            # exactly one insert attempt: no retries on duplicate
            self.assertEqual(len([c for c in mgr.supabase.calls if c[0] == "insert"]), 1)
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM leads WHERE place_id='dup1'").fetchone()[0], 1)

    def test_permission_denied_42501_fails_fast_no_retry(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, "anon")
            err = RuntimeError(
                "permission denied for table leads (42501) "
                "hint: GRANT SELECT ON public.leads TO anon")
            mgr.supabase = _RecordingSupabase(error=err)
            ok = mgr.insert_lead({"place_id": "p1", "name": "Denied Biz", "link": "x"})
            self.assertTrue(ok)  # local persist still runs
            # exactly one attempt: permission errors are not retried
            self.assertEqual(len([c for c in mgr.supabase.calls if c[0] == "insert"]), 1)
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM leads WHERE place_id='p1'").fetchone()[0], 1)

    def test_is_permission_error(self):
        from database import is_permission_error

        self.assertTrue(is_permission_error(RuntimeError("42501 permission denied")))
        self.assertFalse(is_permission_error(RuntimeError("23505 duplicate key")))
        self.assertFalse(is_permission_error(RuntimeError("connection timed out")))

    def test_service_key_mode_unchanged_select_then_insert(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, "service_role")
            mgr.supabase = _RecordingSupabase(data=[])
            self.assertFalse(mgr.insert_only_mode)
            ok = mgr.insert_lead({"place_id": "s1", "name": "Svc Biz", "link": "x"})
            self.assertTrue(ok)
            kinds = [c[0] for c in mgr.supabase.calls]
            self.assertIn("select", kinds)
            self.assertIn("insert", kinds)
            self.assertNotIn("upsert", kinds)
            from database import RETURNING_MINIMAL
            insert = [c for c in mgr.supabase.calls if c[0] == "insert"][0]
            self.assertEqual(insert[2].get("returning"), RETURNING_MINIMAL)

    def test_is_duplicate_insert_error(self):
        from database import is_duplicate_insert_error

        self.assertTrue(is_duplicate_insert_error(RuntimeError("23505 duplicate key")))
        self.assertTrue(is_duplicate_insert_error(RuntimeError("HTTP 409 already exists")))
        self.assertFalse(is_duplicate_insert_error(RuntimeError("42501 permission denied")))

    def test_sql_insert_only_no_anon_read_write_grants(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for fname in ("supabase_insert_only_rls.sql", "supabase_schema.sql"):
            with open(os.path.join(here, fname)) as f:
                sql = f.read()
            upper = sql.upper()
            self.assertIn("FOR INSERT", upper, fname)
            self.assertIn("TO ANON", upper, fname)
            self.assertIn("GRANT INSERT ON PUBLIC.LEADS TO ANON", upper, fname)
            self.assertIn("REVOKE SELECT, UPDATE, DELETE ON PUBLIC.LEADS FROM ANON", upper, fname)
            self.assertNotIn("GRANT SELECT", upper, fname)
            self.assertNotIn("GRANT UPDATE", upper, fname)
            self.assertNotIn("GRANT DELETE", upper, fname)
            self.assertNotIn("FOR ALL", upper, fname)
        with open(os.path.join(here, "supabase_insert_only_rls.sql")) as f:
            migration = f.read()
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS", migration.upper())
        self.assertIn("HAVING COUNT(*) > 1", migration.upper())


class TestContacts(unittest.TestCase):
    def _manager(self, d, kind="anon"):
        for k in ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_KEY"):
            os.environ.pop(k, None)
        from database import DatabaseManager

        cwd = os.getcwd()
        os.chdir(d)
        try:
            mgr = DatabaseManager(db_path=os.path.join(d, "leads.db"))
        finally:
            os.chdir(cwd)
        mgr.is_supabase_connected = True
        mgr.supabase_key_kind = kind
        mgr.supabase = _RecordingSupabase()
        return mgr

    def test_derive_contacts_team_plus_business_junk_filtered(self):
        lead = {
            "place_id": "p1", "name": "Bestia", "owner_name": "N/A",
            "email": "info@bestiala.com, john@doe.com, %20hello@bestiala.com",
            "phone": "+1 213 514 5724",
            "linkedin": "https://linkedin.com/company/bestia",
        }
        team = [{"name": "Jane Smith", "role": "Manager",
                 "email": "jane@bestiala.com", "phone": "N/A", "linkedin": "N/A"},
                {"name": "Jane Smith", "role": "Manager",
                 "email": "jane@bestiala.com"}]  # duplicate team row
        contacts = derive_contacts(lead, team)
        emails = [c["email"] for c in contacts]
        self.assertEqual(
            emails,
            ["jane@bestiala.com", "info@bestiala.com", "hello@bestiala.com"])
        self.assertTrue(all(c["lead_place_id"] == "p1" for c in contacts))

    def test_derive_owner_contact_and_no_channel_no_contact(self):
        owner_lead = {"place_id": "p2", "name": "Cafe", "owner_name": "Ali Raza",
                      "email": "N/A", "phone": "+92 300 1234567", "linkedin": "N/A"}
        contacts = derive_contacts(owner_lead)
        self.assertEqual(len(contacts), 1)
        self.assertEqual((contacts[0]["name"], contacts[0]["role"]),
                         ("Ali Raza", "Owner"))
        empty = {"place_id": "p3", "name": "Cafe", "email": "test@example.com",
                 "phone": "N/A", "linkedin": "N/A", "owner_name": "N/A"}
        self.assertEqual(derive_contacts(empty), [])

    def test_clean_contact_rejects_junk_and_placeholder(self):
        self.assertIsNone(clean_contact(
            {"lead_place_id": "p1", "name": "We're sorry...",
             "email": "noreply@example.com", "phone": "1111111"}))
        self.assertIsNone(clean_contact({"name": "No Place", "email": "a@b.com"}))
        kept = clean_contact({"lead_place_id": "p1", "name": "We're sorry...",
                              "email": "real@biz.com"})
        self.assertEqual(kept["name"], "N/A")  # placeholder never stored
        self.assertEqual(kept["email"], "real@biz.com")

    def test_local_store_dedupe_and_contacts_count(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.insert_lead({"place_id": "c1", "name": "Cafe One", "link": "x",
                             "email": "hi@cafeone.com", "phone": "+1 555 010 2030"})
            contacts = mgr.build_contacts_for_lead(
                {"place_id": "c1", "name": "Cafe One",
                 "email": "hi@cafeone.com", "phone": "+1 555 010 2030"},
                [{"name": "Sam Lee", "role": "Manager", "email": "sam@cafeone.com"}])
            self.assertTrue(mgr.insert_contacts(contacts))
            self.assertTrue(mgr.insert_contacts(contacts))  # again: deduped
            stored = mgr.get_contacts("c1")
            self.assertEqual(len(stored), 2)
            with sqlite3.connect(os.path.join(d, "leads.db")) as conn:
                count = conn.execute(
                    "SELECT contacts_count FROM leads WHERE place_id='c1'"
                ).fetchone()[0]
            self.assertEqual(count, 2)

    def test_anon_contacts_sync_plain_insert_per_row_no_select(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, kind="anon")
            mgr.insert_lead({"place_id": "c2", "name": "Cafe Two", "link": "x"})
            mgr.supabase.calls.clear()
            ok = mgr.insert_contacts([
                {"lead_place_id": "c2", "name": "Cafe Two",
                 "role": "Business contact", "email": "hi@cafetwo.com"}])
            self.assertTrue(ok)
            kinds = [c[0] for c in mgr.supabase.calls]
            self.assertIn("insert", kinds)
            self.assertNotIn("upsert", kinds)
            self.assertNotIn("select", kinds)
            self.assertNotIn("update", kinds)
            insert = [c for c in mgr.supabase.calls if c[0] == "insert"][0]
            self.assertNotIn("on_conflict", insert[2])
            from database import RETURNING_MINIMAL
            self.assertEqual(insert[2].get("returning"), RETURNING_MINIMAL)
            self.assertEqual(insert[1]["email"], "hi@cafetwo.com")

    def test_anon_contact_duplicate_does_not_block_rest_of_batch(self):
        # Per-row plain insert: contact #1 already in Supabase (409)
        # must not stop contact #2 from syncing (a batch insert would).
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, kind="anon")
            mgr.insert_lead({"place_id": "c3", "name": "Cafe Three", "link": "x"})

            class _DupFirstTable:
                def __init__(self, calls):
                    self.calls = calls
                    self._payload = None

                def insert(self, payload, **k):
                    self.calls.append(("insert", payload, k))
                    self._payload = payload
                    return self

                def execute(self):
                    if self._payload["email"] == "dup@cafethree.com":
                        raise RuntimeError(
                            "duplicate key value violates unique "
                            "constraint (23505)")
                    return types.SimpleNamespace(data=[])

            class _DupFirstSupabase:
                def __init__(self):
                    self.calls = []

                def table(self, name):
                    self.calls.append(("table", name, {}))
                    return _DupFirstTable(self.calls)

            mgr.supabase = _DupFirstSupabase()
            ok = mgr.insert_contacts([
                {"lead_place_id": "c3", "name": "Dup Person",
                 "role": "Manager", "email": "dup@cafethree.com"},
                {"lead_place_id": "c3", "name": "New Person",
                 "role": "Owner", "email": "new@cafethree.com"}])
            self.assertTrue(ok)
            inserts = [c for c in mgr.supabase.calls if c[0] == "insert"]
            self.assertEqual([c[1]["email"] for c in inserts],
                             ["dup@cafethree.com", "new@cafethree.com"])
            self.assertEqual(len(mgr.get_contacts("c3")), 2)

    def test_should_deep_crawl_gate(self):
        from reliability import should_deep_crawl
        self.assertTrue(should_deep_crawl(True, "https://cafe.example"))
        self.assertFalse(should_deep_crawl(False, "https://cafe.example"))
        self.assertFalse(should_deep_crawl(True, "N/A"))
        self.assertFalse(should_deep_crawl(True, None))
        self.assertFalse(should_deep_crawl(False, None))

    def test_placeholder_lead_contacts_local_only_not_synced(self):
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, kind="anon")
            mgr.insert_lead({"place_id": "ph1", "name": "We're sorry...",
                             "link": "https://www.google.com/maps/@1,2"})
            mgr.supabase.calls.clear()
            ok = mgr.insert_contacts([
                {"lead_place_id": "ph1", "name": "N/A",
                 "role": "Business contact", "email": "hi@unknown.com"}])
            self.assertTrue(ok)
            self.assertEqual(len(mgr.get_contacts("ph1")), 1)  # kept locally
            self.assertEqual(
                [c for c in mgr.supabase.calls if c[0] in ("upsert", "insert")],
                [])  # never uploaded

    def test_anon_default_needs_no_service_key(self):
        # No env keys at all: config resolves to none, manager still works
        # locally; with an anon key it is insert-only and not degraded.
        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d, kind="anon")
            self.assertTrue(mgr.insert_only_mode)
            self.assertTrue(mgr.insert_lead(
                {"place_id": "a9", "name": "Anon Cafe", "link": "x",
                 "email": "hi@anoncafe.com"}))
            self.assertTrue(mgr.insert_contacts(
                mgr.build_contacts_for_lead(
                    {"place_id": "a9", "name": "Anon Cafe",
                     "email": "hi@anoncafe.com"})))
            self.assertFalse(mgr.dedup_degraded)
            self.assertIn("a9", mgr.get_existing_place_ids())
            stats = mgr.get_stats()  # local stats, no SELECT attempted
            self.assertEqual(stats["total_contacts"], 1)

    def test_contacts_sql_unique_and_insert_only(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "supabase_insert_only_rls.sql")) as f:
            migration = f.read().upper()
        self.assertIn("CONTACTS_LEAD_NAME_EMAIL_UNIQUE_IDX", migration)
        self.assertIn("GRANT INSERT ON PUBLIC.CONTACTS TO ANON", migration)
        self.assertIn("REVOKE SELECT, UPDATE, DELETE ON PUBLIC.CONTACTS FROM ANON",
                      migration)
        with open(os.path.join(here, "supabase_schema.sql")) as f:
            schema = f.read().upper()
        self.assertIn("UNIQUE (LEAD_PLACE_ID, NAME, EMAIL)", schema)


if __name__ == "__main__":
    unittest.main()
