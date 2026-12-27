# DIABLO TCP BOT

## Run

```bash
pip install -r requirements.txt
python main.py
```

The web server binds to `0.0.0.0:$PORT` (defaults to port `25067`). The same `main.py` starts the web panel; bot workers are launched separately by the backend.

## Private bot account format

For a standalone bot run, place a private, untracked `bot.txt` beside `main.py`:

```ini
bot_uid=YOUR_BOT_UID
bot_password=YOUR_BOT_PASSWORD
```

Do not commit the real file. It is ignored by Git. In multi-user mode, each user's credentials are stored separately in `DIABLO_DATA_DIR/users/<user_id>/bot.txt`. Users can save their own account in the dashboard, and an admin can assign an account from the Admin panel's **BOT** action. Passwords are not returned to the browser after saving.

Each user runs in a separate Python worker process and has private logs, account files, and music cache. Use a different Free Fire account for each simultaneous user session; the same game account cannot safely be logged in by multiple workers at once.

## Admin setup

Recommended environment variables:

- `ADMIN_USERNAME=diablo`
- `ADMIN_PASSWORD=<a strong private password>`
- `SECRET_KEY=<a long random secret>`
- `DIABLO_DATA_DIR=/data` (use a persistent mounted volume)
- `PORT` (provided by the hosting platform)

If `ADMIN_PASSWORD` is not set, the backend generates a first-run password, writes it to `DIABLO_DATA_DIR/admin_credentials.txt`, and prints it once in the startup logs. Keep the data directory private.

New users start with 4 credits. One credit provides up to 2 hours of bot runtime. Stopping a worker pauses the remaining time; restarting within that window does not deduct another credit.

## Persistence and deployment

Mount a persistent volume and set `DIABLO_DATA_DIR` to its mount path. Keep a single web replica/worker for this SQLite + in-memory process manager; multiple replicas would not share process state. Run only `python main.py`.

## Security note

The old tracked `bot.txt` and a previously hardcoded bot login were removed from the current source tree. Because this repository was public, rotate any credentials that were ever committed; deleting a file in a new commit does not erase earlier Git history.
