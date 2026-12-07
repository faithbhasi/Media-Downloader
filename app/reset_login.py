"""Forgot the dashboard password? Run inside the container:

    docker compose exec telegram-nas python -m app.reset_login

The saved login is removed and the next visit to the dashboard shows "Create your login" again.
Nothing else (Telegram, NAS share, downloads) is touched."""
from . import accounts, config, db


def main() -> None:
    config.ensure_dirs()
    db.conn()
    had = accounts.reset()
    if config.ADMIN_PASSWORD and config.ADMIN_PASSWORD != config.PLACEHOLDER_PASSWORD:
        print("Dashboard login removed. ADMIN_USER / ADMIN_PASSWORD from .env now apply again "
              "(remove them from .env and recreate the container to get the 'Create your login' page).")
    elif had:
        print("Dashboard login removed. Open the dashboard to create a new one.")
    else:
        print("There was no saved login. Open the dashboard to create one.")


if __name__ == "__main__":
    main()
