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
| Print files, Printify, publishing, stats | Scripts on this computer, from the dashboard's buttons for now |
| Tests | GitHub Actions |

Local scheduled tasks run only while the computer is awake and the Claude app is open. A
missed run is made up once when the app starts or the computer wakes. Cloud tasks and GitHub
Actions cannot reach the database, so the GitHub schedules were removed.

## The command for Claude's tasks

`python scripts/claude_shop.py` is all a scheduled task needs. It lists the work, adds ideas,
saves a drawing for an approved idea and saves listing text. It cannot approve, reject or
publish. Run it without arguments for the format.

It leaves out views and favorites, because Etsy's terms bar using its data to prompt AI.

## From drawing to print file

1. Claude runs `work`, which lists the approved ideas and the drawing rules, then submits an
   SVG with `design`.
2. The command checks the drawing (`src/drawing.py`). It refuses art that is cut off, too
   small on the canvas, see-through or on a solid background, text that overlaps, is hidden,
   does not fit its curve or can't be read on white, and words that differ from the slogan.
   Text that crosses or nearly touches the edge of a shape, or prints very small, is saved
   with a warning, which is also shown at check 2.
3. It saves a preview image in `data/designs`. Claude should look at it and can submit a
   better version until the print file exists.
4. `python scripts/03_print_files.py`, or the button under Check 1, checks again and makes a
   transparent PNG, 4096 pixels on its longer side.
5. Once the listing text is there, `06` sends the file straight to Printify. No image hosting
   is needed. `09` repeats the layout checks and stores them for check 2.

A submitted SVG is untrusted. Only simple drawing elements are accepted, and the renderer
runs no scripts, has no network access and is stopped after 90 seconds.

These checks catch mistakes, not weak designs. They also can't recognize a logo that was
drawn as a shape, or a famous quote. Look for both at check 2.

**Fonts:** only the ones in `fonts/`, all under the SIL Open Font License, which allows
printing on products for sale. Each license is in `fonts/licenses`. To add a font, put a
`.ttf` and its license there, with the same naming.

**Limit of this protection:** the database file cannot tell who is writing to it. A task with
free access to the computer could still change it directly. Allow scheduled tasks to run only
this command, not every command, and keep the Printify key and connector away from them.
