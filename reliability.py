"""Silent-loss hardening helpers for LeadPulse (stdlib only, offline-testable).

Covers the failure modes found in the 2026-12 worker logs:
- placeholder place names ("We're sorry...") being stored/uploaded as-is
- technically-failed queries being auto-removed from the queue forever
- queue/checkpoint files truncated by a kill mid-rewrite
- restarts re-running queries from index 1
- no per-place timing visibility (median was 45s/place)
"""
import json
import os
import re
import time
from urllib.parse import unquote

PLACEHOLDER_NAME_PATTERNS = [
    r"^we'?re sorry",
    r"^sorry[.…\s]*$",
    r"^something went wrong",
    r"^no connection",
    r"^google maps$",
    r"^unusual traffic",
    r"^before you continue",
]


def is_placeholder_name(name):
    if not name or not isinstance(name, str):
        return True
    cleaned = name.strip().lower()
    if cleaned in ("", "n/a", "none"):
        return True
    return any(re.search(p, cleaned) for p in PLACEHOLDER_NAME_PATTERNS)


def recover_name_from_maps_url(url):
    """Recover the real business name from a Google Maps place URL slug.

    e.g. https://www.google.com/maps/place/Abel's+Bail+Bonds+San+Diego/@...
    Returns None when the slug is missing or itself a placeholder/ID.
    """
    if not url or "/maps/place/" not in url:
        return None
    slug = url.split("/maps/place/", 1)[1].split("/")[0].split("?")[0]
    name = unquote(slug).replace("+", " ").strip()
    # Slugs that are really coordinates or opaque IDs are not names.
    if not name or re.fullmatch(r"[-0-9.,\s]+", name) or "!" in name:
        return None
    if is_placeholder_name(name):
        return None
    return name


def resolve_place_name(name, url):
    """Return (name, status): status is 'ok', 'recovered', or 'placeholder'."""
    if not is_placeholder_name(name):
        return name.strip(), "ok"
    recovered = recover_name_from_maps_url(url)
    if recovered:
        return recovered, "recovered"
    return (name or "N/A"), "placeholder"


def atomic_write_text(path, text, encoding="utf-8"):
    """Write via temp file + fsync + rename so a kill cannot truncate path."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp-{os.getpid()}"
    with open(tmp_path, "w", encoding=encoding) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def classify_query_outcome(scraped_count, feed_seen, technical_error=None, dropped=0):
    """stored / genuine_zero leave the queue; technical_failure must not.

    Drops with nothing stored are a failure, not a genuine zero: the
    query stays queued for retry instead of being retired.
    """
    if scraped_count > 0:
        return "stored"
    if technical_error or not feed_seen or dropped > 0:
        return "technical_failure"
    return "genuine_zero"


class _JsonStore:
    def __init__(self, path):
        self.path = path
        self.data = {}
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception:
                # A corrupt sidecar must not crash the worker; start fresh
                # but keep the bad file for inspection.
                try:
                    os.replace(path, path + ".corrupt")
                except OSError:
                    pass
                self.data = {}

    def save(self):
        if self.path:
            atomic_write_text(self.path, json.dumps(self.data, indent=2, sort_keys=True))


class QueryRetryStore(_JsonStore):
    """Persistent retry/dead-letter tracking for technically-failed queries.

    A failed query stays in the queue file. Each failure increments its
    attempt count with exponential backoff; after max_attempts it is parked
    in the dead-letter file (append-only, never deleted) and reported as
    'dead_letter' so the caller may finally retire it from the queue.
    """

    def __init__(self, query_file, max_attempts=3, base_backoff_s=300):
        self.max_attempts = max_attempts
        self.base_backoff_s = base_backoff_s
        self.dead_letter_path = f"{query_file}.deadletter.txt" if query_file else None
        super().__init__(f"{query_file}.retry.json" if query_file else None)

    @staticmethod
    def _key(query):
        return query.strip().lower()

    def record_failure(self, query, error, now=None):
        now = time.time() if now is None else now
        key = self._key(query)
        entry = self.data.get(key, {"query": query, "attempts": 0})
        entry["attempts"] += 1
        entry["last_error"] = str(error)[:500]
        entry["last_failed_at"] = now
        entry["next_retry_at"] = now + min(
            self.base_backoff_s * (2 ** (entry["attempts"] - 1)), 86400
        )
        self.data[key] = entry
        self.save()
        if entry["attempts"] >= self.max_attempts:
            self._append_dead_letter(query, entry)
            return "dead_letter"
        return "retry"

    def _append_dead_letter(self, query, entry):
        if not self.dead_letter_path:
            return
        line = (
            f"{query}\t# attempts={entry['attempts']} "
            f"last_error={entry.get('last_error', '')}\n"
        )
        existing = ""
        if os.path.exists(self.dead_letter_path):
            with open(self.dead_letter_path, "r", encoding="utf-8") as f:
                existing = f.read()
        if query.strip().lower() not in existing.lower():
            atomic_write_text(self.dead_letter_path, existing + line)

    def record_success(self, query):
        if self.data.pop(self._key(query), None) is not None:
            self.save()

    def attempts(self, query):
        return self.data.get(self._key(query), {}).get("attempts", 0)

    def is_due(self, query, now=None):
        """True if the query may run now (never failed, or backoff elapsed)."""
        entry = self.data.get(self._key(query))
        if not entry:
            return True
        now = time.time() if now is None else now
        return now >= entry.get("next_retry_at", 0)


class CheckpointStore(_JsonStore):
    """Per-query-file progress so a restart resumes instead of query 1."""

    def __init__(self, query_file):
        super().__init__(f"{query_file}.checkpoint.json" if query_file else None)
        self.data.setdefault("completed", [])
        self.data.setdefault("current_index", 0)
        self._completed = {q.strip().lower() for q in self.data["completed"]}

    def is_completed(self, query):
        return query.strip().lower() in self._completed

    def mark_completed(self, query, index=None):
        key = query.strip().lower()
        if key not in self._completed:
            self._completed.add(key)
            self.data["completed"].append(query)
        if index is not None:
            self.data["current_index"] = index
        self.data["updated_at"] = time.time()
        self.save()

    @property
    def completed_count(self):
        return len(self._completed)


def should_deep_crawl(enabled, website):
    """Deep-crawl gate: --no-deep-crawl means the worker never visits a
    lead's own website (Maps + Supabase domains only). Default enabled
    preserves existing GUI/server behavior."""
    return bool(enabled) and isinstance(website, str) \
        and website.startswith("http")


class PlaceTimer:
    """Per-place stage timings + budget, for the <=15s median target."""

    def __init__(self, budget_s=None):
        if budget_s is None:
            try:
                budget_s = float(os.getenv("LEADPULSE_PLACE_BUDGET_S", "30"))
            except ValueError:
                budget_s = 30.0
        self.budget_s = budget_s
        self._start = time.monotonic()
        self._last = self._start
        self.stages = {}

    def mark(self, stage):
        now = time.monotonic()
        self.stages[stage] = round(now - self._last, 2)
        self._last = now
        return self.stages[stage]

    @property
    def elapsed_s(self):
        return time.monotonic() - self._start

    def remaining_s(self):
        return max(0.0, self.budget_s - self.elapsed_s)

    def summary(self):
        parts = " ".join(f"{k}={v}s" for k, v in self.stages.items())
        return f"total={self.elapsed_s:.2f}s {parts}".strip()


# ---------------------------------------------------------------- contacts
CONTACT_FIELDS = ["lead_place_id", "name", "role", "email", "phone", "linkedin"]

_JUNK_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "mysite.com",
    "yourdomain.com", "domain.com", "sample.com", "placeholder.com",
    "test.com", "email.com", "doe.com", "site.com", "sentry.io",
    "wixpress.com", "schema.org", "wordpress.org", "wordpress.com",
}
_JUNK_EMAIL_USERS = {
    "demo", "test", "user", "you", "yourname", "username", "name",
    "noreply", "no-reply", "donotreply", "sample",
    "placeholder", "preact",
}


def _clean_field(value):
    if value is None:
        return "N/A"
    text = unquote(str(value)).strip()
    return text if text and text.lower() not in ("n/a", "none", "null") else "N/A"


def clean_email(value):
    """Return a plausible email or 'N/A' (junk/placeholder filtered)."""
    email = _clean_field(value).lower().strip(" <>\"'")
    if email == "N/A" or len(email) >= 60:
        return "N/A"
    if not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", email):
        return "N/A"
    if re.search(r"\.(png|jpg|jpeg|gif|svg|webp|pdf|css|js|woff|ttf|eot)$", email):
        return "N/A"
    local, domain = email.split("@", 1)
    if local in _JUNK_EMAIL_USERS:
        return "N/A"
    if domain in _JUNK_EMAIL_DOMAINS or any(
            domain.endswith("." + d) for d in _JUNK_EMAIL_DOMAINS):
        return "N/A"
    return email


def clean_phone(value):
    phone = _clean_field(value)
    if phone == "N/A":
        return "N/A"
    digits = re.sub(r"\D", "", phone)
    if not (7 <= len(digits) <= 15) or len(set(digits)) == 1:
        return "N/A"
    return phone


def clean_linkedin(value):
    url = _clean_field(value)
    return url if "linkedin.com" in url.lower() else "N/A"


def clean_contact(contact, lead_place_id=None):
    """Normalize one contact dict; return None if it carries nothing real.

    A contact must link to a lead and carry an email, phone, LinkedIn,
    or a real name+role (team-member listing). Junk emails/phones and
    placeholder names are stripped, never stored as-is.
    """
    if not isinstance(contact, dict):
        return None
    place_id = _clean_field(lead_place_id or contact.get("lead_place_id"))
    if place_id == "N/A":
        return None
    name = _clean_field(contact.get("name"))
    if is_placeholder_name(name):
        name = "N/A"
    role = _clean_field(contact.get("role"))
    if is_placeholder_name(role):
        role = "N/A"
    clean = {
        "lead_place_id": place_id,
        "name": name,
        "role": role,
        "email": clean_email(contact.get("email")),
        "phone": clean_phone(contact.get("phone")),
        "linkedin": clean_linkedin(contact.get("linkedin")),
    }
    has_channel = any(clean[f] != "N/A" for f in ("email", "phone", "linkedin"))
    has_identity = clean["name"] != "N/A" and clean["role"] != "N/A"
    return clean if (has_channel or has_identity) else None


def contact_dedupe_key(contact):
    """Matches the Supabase unique index (lead_place_id, name, email)."""
    return (
        contact["lead_place_id"],
        contact["name"].strip().lower(),
        contact["email"].strip().lower(),
    )


def dedupe_contacts(contacts):
    """Clean + dedupe a contact list, preserving first occurrence order.

    Also drops a channel-less duplicate of a contact that has a channel
    (same place+name), keeping the richer row.
    """
    cleaned = []
    seen = {}
    for raw in contacts or []:
        clean = clean_contact(raw)
        if clean is None:
            continue
        key = contact_dedupe_key(clean)
        name_key = (clean["lead_place_id"], clean["name"].lower())
        if key in seen:
            continue
        # Same person already kept with an email: skip email-less twin.
        if clean["email"] == "N/A" and any(
                k[0] == name_key[0] and k[1] == name_key[1] and k[2] != "n/a"
                for k in seen):
            continue
        seen[key] = clean
        cleaned.append(clean)
    return cleaned


def derive_contacts(lead, team_contacts=None):
    """Contacts for a lead: team members + business/owner contact(s).

    Uses only data already collected (lead email/phone/LinkedIn/owner);
    no extra scraping. One contact per distinct valid lead email.
    """
    place_id = _clean_field((lead or {}).get("place_id"))
    if place_id == "N/A":
        return []
    contacts = []
    for member in team_contacts or []:
        if isinstance(member, dict):
            contacts.append({**member, "lead_place_id": place_id})

    owner = _clean_field(lead.get("owner_name"))
    if is_placeholder_name(owner):
        owner = "N/A"
    business = _clean_field(lead.get("name"))
    if is_placeholder_name(business):
        business = "N/A"
    name = owner if owner != "N/A" else business
    role = "Owner" if owner != "N/A" else "Business contact"
    emails = []
    for part in re.split(r"[,;]", str(lead.get("email") or "")):
        email = clean_email(part)
        if email != "N/A" and email not in emails:
            emails.append(email)
    phone = clean_phone(lead.get("phone"))
    linkedin = clean_linkedin(lead.get("linkedin"))
    if emails:
        for i, email in enumerate(emails):
            contacts.append({
                "lead_place_id": place_id, "name": name, "role": role,
                "email": email,
                "phone": phone if i == 0 else "N/A",
                "linkedin": linkedin if i == 0 else "N/A",
            })
    elif phone != "N/A" or linkedin != "N/A" or owner != "N/A":
        contacts.append({
            "lead_place_id": place_id, "name": name, "role": role,
            "email": "N/A", "phone": phone, "linkedin": linkedin,
        })
    return dedupe_contacts(contacts)
