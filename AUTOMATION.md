# AUTOMATION.md — how hands-off is the pipeline now?

Everything runs on a schedule except two human checks in the dashboard. This
document maps each stage and lists the manual tasks that remain **your**
responsibility (marked TODO).

## Automation map (research → live Etsy listing)

| Stage | Script | Human check before it |
|---|---|---|
| Market research and prompts | 01, 02 (Mon) | none |
| Image generation (paid) | 03 (Wed) | **Check 1: Ideas** |
| Title, description, tags | 04 (Wed) | none |
| Printify product and mockups | 06 (Wed) | none |
| Publishing to Etsy ($0.20 listing fee) | 08 (Fri) | **Check 2: Final products** |
| Etsy links and stats, into next week's research | 07 (Sun + Wed) | none |
| Email after each phase, linking to the dashboard | 05 | none |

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

- [ ] **Mint an Etsy OAuth refresh token** and add it as the `ETSY_REFRESH_TOKEN`
      repo secret (plus `ETSY_ACCESS_TOKEN` if you want a static fallback).
      Etsy access tokens die after 1 hour — without the refresh token the
      Sunday/Wednesday stats syncs fail silently. Refresh tokens last 90 days:
      **re-mint quarterly** (calendar reminder recommended). Scope needed:
      `listings_r`.
- [ ] **Add the `GEMINI_API_KEY` secret to the Wednesday image workflow's
      scope** (already referenced in `weekly_images.yml`; the secret itself
      exists if Monday's workflow runs — nothing to do unless you scoped
      secrets per-environment).
- [ ] **Check Printify → Manage My Stores → Etsy connection settings** once:
      publish defaults (listing state, shipping profile, return policy) are
      taken from there when script 08 publishes via API.
- [ ] **(Optional) Deploy the approval app** to Streamlit Community Cloud
      (free) so approvals work from your phone: point it at this repo /
      `scripts/approve_app.py`, add `GIT_PUSH_TOKEN` to the app secrets, and
      set the `LOCAL_APP_URL` repo variable to the deployed URL so the email
      deep-links open it. Add Streamlit's built-in password protection or keep
      the app URL private — it can spend money (both checks).
- [ ] **(Optional) Install the community `etsy-mcp` server** (`npm i -g etsy-mcp`
      or equivalent) and set `ETSY_USE_MCP=1` if you want the MCP-backed
      research data layer locally.
- [ ] **Printify account funding / card on file** — fulfillment charges hit
      when orders come in; the API cannot manage billing.
