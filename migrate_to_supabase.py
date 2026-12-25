import os
import csv
import sqlite3
import logging
import argparse
from database import DatabaseManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("MigrateToSupabase")

def migrate_to_supabase(csv_file=None, db_file=None, batch_size=25):
    """
    Import leads and contacts into Supabase Cloud Database.

    Works with the default anon insert-only key (no service key needed):
    leads/contacts go through DatabaseManager, so anon mode inserts
    missing rows with plain INSERT (duplicates = success, existing
    rows are left untouched — anon cannot UPDATE), while an optional owner
    service_role key additionally fill-merges existing rows. Contacts
    are cleaned/deduped the same way as live extraction. Nothing is
    ever deleted or overwritten with worse data.
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    db_manager = DatabaseManager(db_path=db_file) if db_file else DatabaseManager()
    
    if not db_manager.is_supabase_connected:
        logger.error("Supabase connection is NOT active. Please configure SUPABASE_URL and SUPABASE_KEY in config.env first!")
        return False

    lead_fields = [
        "place_id", "name", "query", "is_spending_on_ads", "reviews", 
        "rating", "first_review", "website", "phone", "can_claim", 
        "email", "linkedin", "twitter", "facebook", "youtube", 
        "instagram", "owner_name", "main_category", "workday_timing", 
        "is_temporarily_closed", "address", "review_keywords", "link",
        "contacts_count"
    ]

    total_inserted = 0
    total_skipped = 0

    # 1. Import from Mega CSV if provided
    csv_path = os.path.abspath(csv_file) if csv_file else os.path.join(base_dir, "mega_combined_leads.csv")
    if os.path.exists(csv_path):
        logger.info(f"Reading mega CSV file: {csv_path}")
        with open(csv_path, "r", encoding="utf-8-sig", errors="ignore") as fp:
            reader = csv.DictReader(fp)
            rows = list(reader)
            logger.info(f"Found {len(rows)} records in mega CSV. Starting Smart-Merge Import to Supabase...")

            for i, row in enumerate(rows, 1):
                place_id = str(row.get("place_id", "")).strip()
                if not place_id or place_id == "N/A":
                    total_skipped += 1
                    continue
                # DatabaseManager handles anon insert-only upsert and
                # optional service-key fill-merge; placeholder names
                # are recovered/flagged and never uploaded as-is.
                lead = {f: str(row.get(f, "N/A")).strip() for f in lead_fields}
                lead["place_id"] = place_id
                if db_manager.insert_lead(lead):
                    total_inserted += 1
                    # Contacts derived from the lead's own fields.
                    contacts = db_manager.build_contacts_for_lead(lead)
                    if contacts:
                        db_manager.insert_contacts(contacts)
                else:
                    total_skipped += 1
                if i % batch_size == 0 or i == len(rows):
                    logger.info(f"Processed [{i}/{len(rows)}] CSV records (Stored: {total_inserted}, Skipped: {total_skipped})...")

    # 2. Also sync local SQLite contacts table if available
    sqlite_file = os.path.abspath(db_file) if db_file else os.path.join(base_dir, "leads.db")
    if os.path.exists(sqlite_file):
        try:
            conn = sqlite3.connect(sqlite_file)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM contacts")
            contacts_rows = cursor.fetchall()
            cursor.execute("PRAGMA table_info(contacts)")
            contact_cols = [c[1] for c in cursor.fetchall()]

            logger.info(f"Syncing {len(contacts_rows)} contacts from local DB to Supabase...")
            contact_fields = ["lead_place_id", "name", "role", "email", "phone", "linkedin"]
            batch = []
            for row in contacts_rows:
                row_dict = dict(zip(contact_cols, row))
                batch.append({f: row_dict.get(f, "N/A") for f in contact_fields})
                if len(batch) >= 200:
                    db_manager.insert_contacts(batch)
                    batch = []
            if batch:
                db_manager.insert_contacts(batch)
            conn.close()
        except Exception as e:
            logger.warning(f"Contacts sync warning: {e}")

    logger.info("\n" + "="*50)
    logger.info("🎉 SUPABASE IMPORT COMPLETE!")
    logger.info(f"Leads Stored (insert-only: duplicates ignored server-side): {total_inserted}")
    logger.info(f"Skipped (no place_id / local failure): {total_skipped}")
    logger.info("="*50)
    return True

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Smart Import mega_combined_leads.csv into Supabase Cloud")
    parser.add_argument("--csv", type=str, default=None, help="Path to mega CSV file")
    parser.add_argument("--db", type=str, default=None, help="Path to local leads.db file")
    args = parser.parse_args()

    migrate_to_supabase(args.csv, args.db)
