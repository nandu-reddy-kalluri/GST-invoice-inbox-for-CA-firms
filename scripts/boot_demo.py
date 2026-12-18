import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv

from app.auth import init_auth, upsert_staff
from app.db import connect, initialize
from scripts.generate_samples import generate

ROOT = Path(__file__).resolve().parents[1]


def seed_samples(samples: Path) -> None:
    manifest = samples / "manifest.json"
    if manifest.is_file():
        records = json.loads(manifest.read_text(encoding="utf-8"))
        names = [
            str(record[key]) for record in records
            for key in ("pdf", "photo", "scan") if key in record
        ]
        if records and len(names) >= 2 * len(records) and all(
            Path(name).name == name and (samples / name).is_file() for name in names
        ):
            print("Existing sample invoices are ready.")
            return

    samples.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=samples.parent) as directory:
        staged = Path(directory)
        generate(staged)
        for source in sorted(staged.iterdir(), key=lambda path: path.name == "manifest.json"):
            try:
                # Publish each complete file without replacing an existing sample.
                destination = samples / source.name
                if os.name == "nt":
                    source.rename(destination)
                else:
                    os.link(source, destination)
            except FileExistsError:
                continue
    print("Synthetic sample invoices are ready.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare the local GST Invoice Inbox.")
    parser.add_argument("--check-staff", action="store_true", help="Check for a staff account before starting the app.")
    parser.add_argument("--non-interactive", action="store_true", help="Initialize DB and samples without interactive prompts.")
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env")
    initialize()
    init_auth()
    with connect() as database:
        has_staff = database.execute(
            """SELECT 1 FROM staff_accounts a
               JOIN staff_client_access c ON c.staff_id = a.id LIMIT 1"""
        ).fetchone()
        has_accounts = database.execute("SELECT 1 FROM staff_accounts LIMIT 1").fetchone()
    if args.check_staff:
        if has_staff:
            return 0
        if has_accounts:
            print("No staff account has a client assignment. Restore access using scripts.manage_staff.", file=sys.stderr)
        else:
            print("No staff account exists in the configured database. Run .\\scripts\\setup.ps1 first.", file=sys.stderr)
        return 1

    if has_accounts and not has_staff:
        print("Existing staff accounts have no client assignments. Restore access using scripts.manage_staff.", file=sys.stderr)
        return 1
    seed_samples(ROOT / "samples")
    if has_staff:
        return 0
    admin_user = os.getenv("ADMIN_USERNAME", "").strip()
    admin_pass = os.getenv("ADMIN_PASSWORD", "")
    if admin_user and admin_pass:
        upsert_staff(admin_user, admin_pass, [1, 2], is_admin=True)
        print(f"Created initial admin account '{admin_user.lower()}' from environment variables.")
        return 0
    if args.non_interactive:
        print(
            "No staff account exists yet. Create one with: "
            "docker compose exec app python -m scripts.manage_staff admin --clients 1 2 --admin",
            file=sys.stderr,
        )
        return 0
    if not sys.stdin.isatty():
        print(
            "Complete first-time setup in an interactive PowerShell window to create the initial staff account.",
            file=sys.stderr,
        )
        return 1
    from scripts.manage_staff import main as manage_staff
    print("Create the local admin staff login for both sample clients.")
    return manage_staff(["admin", "--clients", "1", "2", "--admin"]) or 0


if __name__ == "__main__":
    raise SystemExit(main())

