"""Offline, one-time provisioning for the private hosted owner account."""
from getpass import getpass

from . import auth
from .database import initialize
from .config import IS_PRODUCTION


def main():
    if not IS_PRODUCTION:
        raise SystemExit("Set UAD_ENV=production before provisioning the private owner account.")
    initialize()
    username = input("Owner username: ").strip()
    password = getpass("Owner password (12–256 characters): ")
    confirmation = getpass("Repeat owner password: ")
    if password != confirmation:
        raise SystemExit("Passwords did not match; no account was created.")
    try:
        user_id, normalized = auth.provision_owner(username, password)
    except auth.AuthInputError as exc:
        raise SystemExit(str(exc)) from None
    print(f"Provisioned private owner '{normalized}' (id {user_id}).")


if __name__ == "__main__":
    main()
