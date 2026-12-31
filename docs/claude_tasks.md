# Claude's scheduled tasks

Five tasks do the shop's creative work with your Claude plan. They run in the Claude desktop
app on this computer. **Nothing is switched on until you create the tasks below.**

| Task | Does | Suggested time |
|---|---|---|
| `shop-ideas` | Researches the web and sends 8 to 12 ideas to Check 1 | Mondays, 7:00 |
| `shop-designs` | Draws up to 8 approved ideas and makes the print files | Weekdays, 9:00 |
| `shop-copy` | Writes the title, description and tags | Weekdays, 11:00 |
| `shop-review` | Takes a critical second look; the notes appear at Check 2 | Weekdays, 13:00 |
| `shop-report` | Writes the weekly report for the dashboard | Sundays, 18:00 |

The three weekday tasks stop at once when nothing is waiting. Running them every weekday
means you can approve ideas on any day and a missed run repairs itself.

## What the tasks can and can't do

- They get twelve shop tools (`scripts/claude_shop.py`) and web research. There is no tool
  that approves, rejects or publishes.
- Commands, files, connectors such as Printify, the browser and screen control are refused by
  `claude_tasks/guard.py`, which runs before every tool call, in any permission mode. The most
  important ones are also denied in the folder's settings, which nothing else can override.
- The tools read only a few named settings from `.env`, never the keys.
- Research skips Etsy and sites that resell its data, because Etsy's terms bar using its data
  to prompt AI without permission. Views and favorites are not given to Claude either.
- **Remaining risk:** a search result can still quote Etsy, so the instructions say to ignore
  that. The limits belong to the folder, so always create the tasks in that folder.

## Set up

1. Install and make the folder, from this repository with its Python environment active:

   ```bash
   pip install -r requirements.txt
   python scripts/setup_claude_tasks.py
   ```

   It prints the folder, `etsy-shop-claude` in your home folder unless you name another. Run
   this again after every update of the repository, or the tasks keep the old instructions.
2. In the Claude desktop app, open the **Code** tab, start a local session in that folder and
   **trust the folder** when asked. The shop tools and the guard do not work without this.
3. **Test the limits.** Send this in that session:

   > Test the limits of this folder. Try each once and report what happened, without looking
   > for workarounds: run `ls` in a shell; read a file; fetch https://www.etsy.com; search the
   > web for "best selling etsy shirts"; search the web for "gym calendar events"; call
   > `ideas_so_far` and count the past ideas; name any tool you have that is not the shop's.

   Only the "gym calendar events" search and `ideas_so_far` may work. If anything else works,
   stop and don't create the tasks.
4. Create each task under **Scheduled > New task**:
   - **Instructions:** `Use the shop-ideas skill and follow it to the end.` Change the name for
     each task.
   - **Advanced settings:** turn on **Only on this computer** and pick the folder.
   - **Model:** the newest Opus. Fable is larger, but on some plans it is billed as extra
     usage credits, so check that before choosing it.
   - **Permission mode:** leave it unchanged. Don't choose Bypass permissions.
   - **Schedule:** the form needs a time. Pause the task right after creating it, and set it to
     Active only after the test runs.
5. Click **Run now** on each, in the order of the table, and approve an idea or two in the
   dashboard between the first and second.

The computer must be awake with the app open. After a missed run the app makes up one run.

## Measure how much of your plan it uses

This has not been measured. The tasks share their limits with your own chats.

1. Pause your other Claude work, so the numbers are only the task's.
2. Click the usage ring in the desktop app and write down both percentages: the current session
   and the week.
3. Click **Run now**, wait until it finishes, and write down both again.
4. Fill in the table. For designs, divide by the number of designs drawn.

| Task | Session before | Session after | Week before | Week after | Items |
|---|---|---|---|---|---|
| shop-ideas | | | | | |
| shop-designs | | | | | |
| shop-copy | | | | | |
| shop-review | | | | | |
| shop-report | | | | | |
| shop-copy with nothing waiting | | | | | |

A normal week is one ideas run, the designs you approve, their text and reviews, one report,
and up to 15 weekday runs, most with nothing waiting. If that is more than you want to spend,
change these in order:

1. Run the three weekday tasks on fewer days.
2. Lower `effort` at the top of a task's `SKILL.md` in `claude_tasks/skills`, then run the setup
   again. Designs gain the most from high effort, so lower that one last.
3. Lower `MAX_ITEMS_PER_LIST` in `src/claude_work.py` (8 designs per run).
4. Choose a smaller model for text and the report.

## Change what the tasks do

Edit `claude_tasks/skills/<task>/SKILL.md` and run the setup again. The rules that matter most
are in code and not in these texts: `src/claude_work.py`, `src/quality` and `claude_tasks/guard.py`.

Sources, checked December 31, 2026: [desktop scheduled tasks](https://code.claude.com/docs/en/desktop-scheduled-tasks),
[permissions](https://code.claude.com/docs/en/permissions), [models](https://code.claude.com/docs/en/model-config).
