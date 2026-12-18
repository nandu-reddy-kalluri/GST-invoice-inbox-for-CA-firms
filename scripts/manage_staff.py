import argparse
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv

from app.auth import ROLES, init_auth, upsert_staff
from app.db import initialize


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Create or reset a GST Invoice Inbox staff account.")
    parser.add_argument("username")
    parser.add_argument("--clients", type=int, nargs="+", required=True, help="Client IDs the account may access")
    parser.add_argument("--replace", action="store_true", help="Reset an existing account and sign out its sessions")
    parser.add_argument("--admin", action="store_true", help="Grant administrator role to this account")
    parser.add_argument("--role", choices=ROLES, help="Assign a role (admin, manager, employee, viewer)")
    args = parser.parse_args(argv)
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    try:
        password = getpass("Password (12–256 characters): ")
        if password != getpass("Confirm password: "):
            parser.exit(1, "The passwords do not match.\n")
        initialize()
        init_auth()
        is_admin = True if (args.admin or args.role == "admin") else (False if args.role else None)
        upsert_staff(args.username, password, args.clients, replace=args.replace, is_admin=is_admin, role=args.role)
    except (EOFError, KeyboardInterrupt, ValueError) as exc:
        parser.exit(1, f"{exc or 'Account setup canceled.'}\n")
    print(f"Staff account {args.username.strip().lower()} is ready.")


if __name__ == "__main__":
    main()
