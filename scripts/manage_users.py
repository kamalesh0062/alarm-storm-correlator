"""Manage dashboard accounts from the command line (accounts live in data/users.json).

    python -m scripts.manage_users list
    python -m scripts.manage_users add alice --role admin --name "Alice Admin"
    python -m scripts.manage_users passwd alice            # reset (asks for the new password)
    python -m scripts.manage_users role bob lead
    python -m scripts.manage_users disable bob | enable bob | unlock bob | delete bob

Passwords are prompted for (not echoed) unless --password is given.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Optional, Sequence

from common import audit, auth


def _ask_password(given: Optional[str], username: str) -> str:
    if given:
        return given
    while True:
        p1 = getpass.getpass(f"New password for {username}: ")
        problems = auth.password_problems(p1, username)
        if problems:
            print("Password needs " + ", ".join(problems) + ".")
            continue
        if getpass.getpass("Repeat password: ") == p1:
            return p1
        print("Passwords do not match.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("add")
    a.add_argument("username")
    a.add_argument("--role", choices=auth.ROLES, default="operator")
    a.add_argument("--name", default=None)
    a.add_argument("--password", default=None)
    p = sub.add_parser("passwd")
    p.add_argument("username")
    p.add_argument("--password", default=None)
    r = sub.add_parser("role")
    r.add_argument("username")
    r.add_argument("role", choices=auth.ROLES)
    for name in ("disable", "enable", "unlock", "delete"):
        sub.add_parser(name).add_argument("username")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "list":
            users = auth.list_users()
            if not users:
                print("No users yet. Create the first admin: python -m scripts.manage_users add <name> --role admin")
            for u in users:
                state = "active" if u["active"] else "disabled"
                lock = " LOCKED" if u.get("locked_until") else ""
                print(f"{u['username']:<16} {u['role']:<9} {state:<9}{lock}  {u['display_name']}"
                      f"  last login: {u.get('last_login') or '-'}")
        elif args.cmd == "add":
            pw = _ask_password(args.password, args.username)
            u = auth.create_user(args.username, pw, args.role, args.name)
            audit.log_event("cli", "user_create", u["username"], {"role": u["role"]})
            print(f"Created {u['username']} ({auth.ROLE_LABELS[u['role']]}).")
        elif args.cmd == "passwd":
            pw = _ask_password(args.password, args.username)
            auth.change_password(args.username, None, pw)
            audit.log_event("cli", "password_reset", auth.normalise_username(args.username))
            print("Password reset. The user must choose a new one at next sign-in.")
        elif args.cmd == "role":
            auth.update_user(args.username, role=args.role)
            audit.log_event("cli", "user_update", auth.normalise_username(args.username), {"role": args.role})
            print(f"{args.username} is now {auth.ROLE_LABELS[args.role]}.")
        elif args.cmd in ("disable", "enable"):
            auth.update_user(args.username, active=args.cmd == "enable")
            audit.log_event("cli", "user_update", auth.normalise_username(args.username), {"active": args.cmd == "enable"})
            print(f"{args.username} {args.cmd}d.")
        elif args.cmd == "unlock":
            auth.update_user(args.username, unlock=True)
            print(f"{args.username} unlocked.")
        elif args.cmd == "delete":
            auth.delete_user(args.username)
            audit.log_event("cli", "user_delete", auth.normalise_username(args.username))
            print(f"{args.username} deleted.")
    except auth.AuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
