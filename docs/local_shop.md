# Running the shop from one computer

Decided December 30, 2026: the shop's database is a file on the owner's computer, not a
hosted service.

- **Database:** `data/shop.db`. The first run starts it from `pod.db`, the last copy kept in
  git, and never changes `pod.db`. Set `POD_DB_PATH` to use another file.
- **Backups:** the first run each day saves a copy in `data/backups` and keeps the newest 30.
  They are on the same disk, so back the folder up elsewhere too. To restore, close the
  dashboard and copy a backup to `data/shop.db`.
- **Git:** `data/` is ignored, so orders, decisions and drafts are never pushed.
- **Location:** keep this folder out of iCloud Drive, OneDrive or Dropbox. They can damage a
  database that is in use.

## What runs where

| Step | Runs |
|---|---|
| Both human checks | Dashboard on this computer: `streamlit run scripts/approve_app.py` |
| Ideas, drawings, listing text | Claude desktop scheduled tasks set to "Only on this computer" |
| Printify, publishing, stats | Scripts on this computer, from the dashboard's buttons for now |
| Tests | GitHub Actions |

Local scheduled tasks run only while the computer is awake and the Claude app is open. A
missed run is made up once when the app starts or the computer wakes. Cloud tasks and GitHub
Actions cannot reach the database, so the GitHub schedules were removed.

## The command for Claude's tasks

`python scripts/claude_shop.py` is all a scheduled task needs. It lists the work, adds ideas,
saves a drawing for an approved idea and saves listing text. It cannot approve, reject or
publish. Run it without arguments for the format.

It leaves out views and favorites, because Etsy's terms bar using its data to prompt AI.
Treat a submitted SVG as untrusted: turn it into the print file with a renderer that cannot
reach the network.

**Limit of this protection:** the database file cannot tell who is writing to it. A task with
free access to the computer could still change it directly. Allow scheduled tasks to run only
this command, not every command, and keep the Printify key and connector away from them.
