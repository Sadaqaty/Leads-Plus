-- LeadPulse: insert-only RLS for the anon role
-- Run once in the Supabase SQL Editor. Safe to re-run (idempotent).
--
-- Why: the shipped GUI binary carries the anon key (safe to ship).
-- No service_role key is needed for normal operation.
-- With this migration anon can INSERT new leads but can NEVER
-- SELECT, UPDATE or DELETE existing data, so extracting the anon key
-- from the binary gains an attacker nothing but the ability to add
-- rows. The service_role key bypasses RLS and stays ONLY on machines
-- Sadaqat controls (env / local config.env) — never in the binary.
--
-- Dedup: inserts use ON CONFLICT (place_id) DO NOTHING semantics
-- (PostgREST resolution=ignore-duplicates), which needs a unique
-- index on place_id (step 2).

-- 0. BEFORE RUNNING: check for existing duplicate place_ids.
--    If this returns any rows, the unique index in step 2 will FAIL
--    until those duplicates are merged/removed. Dedupe first, then run.
--    SELECT place_id, COUNT(*) AS n
--    FROM public.leads
--    GROUP BY place_id
--    HAVING COUNT(*) > 1
--    ORDER BY n DESC;
--    SELECT lead_place_id, name, email, COUNT(*) AS n
--    FROM public.contacts
--    GROUP BY lead_place_id, name, email
--    HAVING COUNT(*) > 1
--    ORDER BY n DESC;

-- 1. Columns the app sends that older schemas may lack.
ALTER TABLE public.leads ADD COLUMN IF NOT EXISTS latitude TEXT;
ALTER TABLE public.leads ADD COLUMN IF NOT EXISTS longitude TEXT;

-- 2. Unique index for dedup-on-insert (no-op if place_id already UNIQUE
--    via the table definition; fails loudly if duplicates exist — see 0).
CREATE UNIQUE INDEX IF NOT EXISTS leads_place_id_unique_idx
    ON public.leads (place_id);
-- Contacts dedup-on-insert: ON CONFLICT (lead_place_id, name, email).
CREATE UNIQUE INDEX IF NOT EXISTS contacts_lead_name_email_unique_idx
    ON public.contacts (lead_place_id, name, email);

-- 3. RLS on.
ALTER TABLE public.leads ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.contacts ENABLE ROW LEVEL SECURITY;

-- 4. Remove the old allow-all policies if present.
DROP POLICY IF EXISTS "Allow all access to leads" ON public.leads;
DROP POLICY IF EXISTS "Allow all access to contacts" ON public.contacts;

-- 5. Grants: anon gets INSERT only. Explicitly revoke everything else
--    so a previous broader grant cannot linger.
REVOKE SELECT, UPDATE, DELETE ON public.leads FROM anon;
REVOKE SELECT, UPDATE, DELETE ON public.contacts FROM anon;
GRANT INSERT ON public.leads TO anon;
GRANT INSERT ON public.contacts TO anon;
-- Identity/serial sequences need USAGE for inserts to allocate ids.
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO anon;

-- 6. Insert-only policies. No SELECT/UPDATE/DELETE policy for anon
--    exists, so RLS denies those operations outright.
DROP POLICY IF EXISTS "anon insert only leads" ON public.leads;
CREATE POLICY "anon insert only leads"
    ON public.leads
    FOR INSERT
    TO anon
    WITH CHECK (
        place_id IS NOT NULL
        AND place_id <> ''
        AND place_id <> 'N/A'
    );

DROP POLICY IF EXISTS "anon insert only contacts" ON public.contacts;
CREATE POLICY "anon insert only contacts"
    ON public.contacts
    FOR INSERT
    TO anon
    WITH CHECK (
        lead_place_id IS NOT NULL
        AND lead_place_id <> ''
        AND lead_place_id <> 'N/A'
    );

-- 7. Verification (run after the above; expect exactly the two
--    insert-only policies for anon, and INSERT as the only anon grant).
--    SELECT tablename, policyname, cmd, roles
--    FROM pg_policies
--    WHERE schemaname = 'public' AND tablename IN ('leads', 'contacts');
--
--    SELECT table_name, privilege_type, grantee
--    FROM information_schema.role_table_grants
--    WHERE table_schema = 'public'
--      AND table_name IN ('leads', 'contacts')
--      AND grantee = 'anon';
