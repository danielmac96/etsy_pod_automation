# The schedule on your computer

Runs everything that needs no AI and no decision: Printify products, publishing what you
approved, orders and stats. **It is off until you turn it on below.** Claude's tasks have
their own schedule, see [claude_tasks.md](claude_tasks.md).

| Job | Does | When |
|---|---|---|
| `stats` | Finds Etsy links, saves views and favorites. Skipped until the Etsy API keys are in `.env` (optional) | Daily at 6:00 |
| `recheck` | Repeats the policy and quality checks on unpublished products | Daily at 6:00 |
| `products` | Print files, Printify products with mockups, checks | Every hour, when something is ready |
| `publish` | Publishes products approved at Check 2 | Daily at 17:00, **off until you switch it on** |
| `confirm` | Follows up on products sent to Etsy | Every hour, when something was sent |
| `orders` | Reads orders from Printify | Every 3 hours |
| `check` | Checks that everything ran and what needs you | Daily at 18:00 |

The computer starts the schedule once an hour and it runs what is due. Claude writes listing
text at 11:00 and reviews it at 13:00 on weekdays, so a design is normally ready for Check 2
the same afternoon. Between your approval and 17:00 you can still undo it.

- **Computer asleep or off:** nothing runs. Each missed job runs once afterwards, usually
  within an hour. So after a missed 17:00, approved products are published then.
- **Failures:** a daily job is tried up to three times that day. An hourly job that fails three
  times in a row is tried once a day until it works.
- **One product that fails:** when Printify refuses a product (for example its title or tags),
  or its design can't be used, only that product waits. The others carry on every hour and the
  `products` job still counts as having worked. The product is tried again at the next runs
  and, after three failures in a row, once a day. The **Listings** page shows it with
  Printify's answer and has a button to try it at the next run; the daily check names it.
  The job itself only fails for problems that are not about one product: a wrong API key or
  shop, Printify not answering or overloaded, or no shirt matching your colors and sizes.
- **Skipped:** without `ETSY_API_KEY` the `stats` job is skipped once a day. That is shown as
  skipped, not as a failure, and the daily check sends no email about it.
- **Lost answers:** when Printify takes too long to answer a new product, the connection
  drops, or Printify answers with a server error, the product may have been made anyway. The
  run counts as failed, and the next run first looks in your Printify shop for a product with
  that design's uploaded image and uses it, so no second draft is made. If it finds several,
  the product waits on the **Listings** page until you leave one of them in Printify. If the
  one it finds is already published from Printify, it waits there too, until you unpublish
  or delete it in Printify. Nothing is ever deleted there for you.
- **One run at a time:** the dashboard's buttons and the schedule wait for each other, so a
  product is not created twice. Scripts started by hand in a terminal skip that protection;
  use `python scripts/run_schedule.py --now products` instead.
- **Nothing is published without Check 2.** The publish job only sees approved products, and
  `src/publishing.py` checks the approval again right before sending.

## Turn it on

1. Finish the setup in [local_shop.md](local_shop.md) and fill in `.env`. `PRINTIFY_API_KEY`
   needs permission to read orders (`orders.read`) as well as products and uploads.
2. Run `python scripts/setup_schedule.py`. It lists the jobs and names missing settings.
3. Run `python scripts/setup_schedule.py on`.
4. Open the dashboard's **Schedule** page. Use **Check now**, and look at each job's log.
5. Publish **one** product with the button under Check 2 and check the listing on Etsy.
6. Only then set `POD_SCHEDULE_PUBLISHING=1` in `.env`. If approved products are already
   waiting, they can be published at the next hourly start.

`python scripts/setup_schedule.py off` turns everything off. It needs no administrator rights.
On a Mac, keep this folder out of Documents, Desktop and Downloads, because macOS blocks
scheduled programs from reading them.

## The daily check

The result is on the **Schedule** page. It reports failed or interrupted jobs, work that waited
too long for Claude or Printify, publishing problems, orders that need you, and what waits
at both checks. With `GMAIL_USER` and `GMAIL_APP_PASSWORD` set, one email a day is sent, only
when something needs you.

A schedule that stopped can't report itself. The dashboard's sidebar shows a warning when it has
not started for 3 hours, so no email does not prove that all is well.

## Orders

The **Orders** page shows what sold per design, from Printify and not from Etsy. Buyer names,
addresses and emails are dropped before saving. The numbers are estimates: list price and
Printify cost, without discounts, Etsy fees and taxes. Claude's tasks don't get them.

Printify's answers were only simulated so far. Compare these with Printify when the first real
order arrives: the price and cost for an order with two of the same shirt (they are treated
as per item), the order type of an Etsy order, and the status names.
