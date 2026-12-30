# The shop database on Supabase

`supabase/migrations/` defines it. Tables and columns match `pod.db`, and `src/db.py`
works with either one: set `POD_DB_PATH` to a file or to a `postgresql://` address.
`pod.db` stays the default until the new setup has published its first product.

## Who can do what

| Who | Signs in as | Can do | Cannot do |
|---|---|---|---|
| Dan, on the approval page | `authenticated`, listed in `private.approvers` | Read everything, decide both checks, edit text and price under review, paste an Etsy link, allow a stuck listing another try | Change a published product |
| Scheduled Claude work | `anon`, plus the `x-shop-key` header | Call the four `claude_*` functions | Read or write tables, approve, publish |
| Code on GitHub Actions | `pod_pipeline` | Run the pipeline, withdraw an approval, record that an approved product is live | Approve, reject, delete designs |
| Supabase's `service_role` key | not used | Nothing | |

The `guard_lineage` trigger enforces the two checks for every login. An approval counts
only for the version it was given for: changing the product withdraws it.

This protects against scheduled work, not against the database owner. Anyone who can use
Dan's Supabase account, including a chat with the Supabase connector, can change the
rules. So scheduled Claude tasks must not have the Supabase or Printify connector.

## Entry point for Claude

`POST https://<project>.supabase.co/rest/v1/rpc/<function>` with the headers `apikey`
(the publishable key, not a secret) and `x-shop-key` (a network secret).

| Function | Body | Result |
|---|---|---|
| `claude_work` | `{}` | What needs a design or listing text, and past ideas with Dan's decisions |
| `claude_submit_ideas` | `{"p_ideas": [{headline, theme, category, visual_concept, target_buyer, why_different, design_prompt}]}`, 1 to 20 | New ideas at check 1. Known headlines are skipped, so a repeat is safe |
| `claude_submit_design` | `{"p_lineage_id", "p_svg"}` | Saves the drawing in `designs`, for approved ideas only |
| `claude_submit_copy` | `{"p_lineage_id", "p_title", "p_description", "p_tags": [...]}` | Saves listing text once the image exists |

`claude_work` leaves out views and favorites, because Etsy's terms bar using its data to
prompt AI. Treat a submitted SVG as untrusted: show it in an `<img>`, and turn it into the
print file with a renderer that cannot reach the network.

## For the approval page

Read `lineage` with `select=*,review_problems`; approval is possible only when
`review_problems` is empty. Send every decision or edit with both `lineage_id` and the
`revision` that was on screen. Zero rows changed means the product changed: reload it.

Changing the title, description, tags, image or prompt clears the quality results, so
`09_quality_checks.py` must run again before check 2 can be approved.

## Setup

1. Apply the migration, then run the output of `python scripts/copy_to_supabase.py` as the
   database owner. `pod.db` is only read.
2. In the Supabase SQL editor run `select private.new_pipeline_password();`. Put this in the
   GitHub secret `POD_DATABASE_URL`, using the Session pooler host from Supabase's Connect
   button: `postgresql://pod_pipeline.<project>:<password>@<pooler host>:5432/postgres`.
   Then run the "Check shop database" workflow.
3. With the approval page: create Dan's user under Authentication, turn off new sign-ups, and
   run `insert into private.approvers (user_id) select id from auth.users where email = '...';`.
   Until then nobody can approve anything.
4. With the Claude tasks: run `select private.new_claude_key();` and save the result as a
   network secret. Running it again replaces the key.

## Tests

`TEST_POSTGRES_URL=postgresql://postgres:<password>@localhost:5432/postgres pytest` runs the
database tests against a local Postgres 16 or newer. Without it they are skipped.
