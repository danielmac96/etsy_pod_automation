# AUTOMATION.md — how hands-off is the pipeline now?

Everything runs on a schedule except two human checks in the dashboard. This
document maps each stage and lists the manual tasks that remain **your**
responsibility (marked TODO).

## Automation map

| Stage | Runs | Human check before it |
|---|---|---|
| Ideas, drawings, listing text, review, report | [Claude's tasks](docs/claude_tasks.md) | drawings: **Check 1: Ideas** |
| Print files, Printify products, checks | [the schedule](docs/schedule.md), hourly | none |
| Publishing to Etsy ($0.20 listing fee) | the schedule, daily, when switched on | **Check 2: Final products** |
| Orders, stats, daily check | the schedule | none |

The checks can't be skipped. The former `AUTO_APPROVE_PROMPTS`,
`AUTO_APPROVE_IMAGES` and `AUTO_PUBLISH` switches were removed, along with bulk
approval, because Etsy requires individual human review of each item
([AI creations policy](https://www.etsy.com/seller-handbook/article/1275449912004)).
Repository variables with those names no longer do anything.

## MCP findings

- **No Etsy or Printify MCP server exists in the Claude connector registry** —
  the pipeline's direct REST integrations (scripts/etsy_client.py,
  src/printify.py) remain the right approach for unattended CI runs.
- A community `etsy-mcp` stdio server is already optionally wired in
  (`ETSY_USE_MCP=1`, src/etsy_mcp_client.py) as a richer research data layer.
- A **Shopify MCP** exists in the registry if the shop ever expands to
  Shopify; today nothing here uses Shopify (drafting is Printify → Etsy).

## TODO — manual/user tasks (cannot be done from code)

Things that require your accounts, browsers, or one-time setup:

- [ ] **Mint an Etsy OAuth refresh token** with scope `listings_r` and put it in `.env` as
      `ETSY_REFRESH_TOKEN`. It lasts 90 days and each daily stats run renews it. If the
      computer is off for longer, mint a new one.
- [ ] **Check Printify → Manage My Stores → Etsy connection settings** once:
      publish defaults (listing state, shipping profile, return policy) are
      taken from there when script 08 publishes via API.
- [ ] **(Optional) Install the community `etsy-mcp` server** (`npm i -g etsy-mcp`
      or equivalent) and set `ETSY_USE_MCP=1` if you want the MCP-backed
      research data layer locally.
- [ ] **Printify account funding / card on file** — fulfillment charges hit
      when orders come in; the API cannot manage billing.
