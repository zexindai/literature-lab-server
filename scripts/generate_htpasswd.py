#!/usr/bin/env python3
"""Generate or update a bcrypt ($2b$) htpasswd file without apache2-utils."""

from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    import crypt

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "deploy" / "auth" / "literature-lab.htpasswd"
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_username(username: str) -> str:
    cleaned = username.strip()
    if not USERNAME_RE.fullmatch(cleaned):
        raise ValueError("Username must match ^[A-Za-z0-9._-]+$ and cannot be empty or contain ':'.")
    return cleaned


def _validate_password(password: str) -> str:
    if not password:
        raise ValueError("Password cannot be empty.")
    if "\n" in password or "\r" in password or "\x00" in password:
        raise ValueError("Password cannot contain newlines or NUL bytes.")
    return password


def _read_password(password_stdin: bool) -> str:
    if password_stdin:
        raw = sys.stdin.readline()
        if not raw:
            raise ValueError("Expected a password line on stdin.")
        return _validate_password(raw.rstrip("\r\n"))

    first = _validate_password(getpass.getpass("Password: "))
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise ValueError("Passwords do not match.")
    return first


def _hash_bcrypt(password: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        salt = crypt.mksalt(crypt.METHOD_BLOWFISH)
        hashed = crypt.crypt(password, salt)
    if not isinstance(hashed, str) or not hashed.startswith("$2b$") or len(hashed) != 60:
        raise RuntimeError("System crypt() failed to produce a valid $2b$ bcrypt hash.")
    return hashed


def _build_entries(output: Path, username: str, hashed: str, append: bool) -> list[str]:
    entry = f"{username}:{hashed}"
    if not append or not output.exists():
        return [entry]

    entries: list[str] = []
    replaced = False
    for raw_line in output.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        existing_user, sep, _ = line.partition(":")
        if not sep:
            continue
        if existing_user == username:
            entries.append(entry)
            replaced = True
        else:
            entries.append(line)
    if not replaced:
        entries.append(entry)
    return entries


def _write_atomic(output: Path, lines: list[str]) -> None:
    parent = output.parent
    parent_existed = parent.exists()
    parent.mkdir(parents=True, mode=0o750, exist_ok=True)
    if not parent_existed:
        os.chmod(parent, 0o750)

    payload = "\n".join(lines) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(parent),
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o640)
        os.replace(tmp_path, output)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write a bcrypt ($2b$) htpasswd file for Nginx auth_basic."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Target htpasswd path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--user",
        default="",
        help="Username to create or update; prompts interactively if omitted.",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Preserve existing users in the target file and add/replace this user.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read one password line from stdin instead of prompting interactively.",
    )
    args = parser.parse_args(argv)

    try:
        raw_user = args.user if args.user else input("Username: ")
        username = _validate_username(raw_user)
        password = _read_password(args.password_stdin)
        hashed = _hash_bcrypt(password)
        lines = _build_entries(args.output, username, hashed, args.append)
        _write_atomic(args.output, lines)
    except (KeyboardInterrupt, EOFError) as exc:
        print(f"Aborted: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Updated bcrypt htpasswd entry for user '{username}' at {args.output} (mode 0640).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
