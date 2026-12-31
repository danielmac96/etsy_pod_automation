"""Runs before every tool call in the folder of Claude's scheduled tasks.

Allows the shop's tools, its five skills and web research outside Etsy. Everything
else is refused, whatever the permission mode and whatever was allowed elsewhere on
this computer: commands, files, connectors, the browser and control of the screen.
Any error also refuses (exit code 2 blocks the call).

Etsy's terms bar using its data to prompt AI without permission, so web research
leaves out Etsy and the tools that resell its data.
"""
import json
import sys
from urllib.parse import urlsplit

SKILLS = {"shop-ideas", "shop-designs", "shop-copy", "shop-review", "shop-report"}
HARMLESS = {"ToolSearch", "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"}
NO_RESEARCH = (
    "etsy.com", "etsystatic.com", "etsy.me", "erank.com", "marmalead.com", "everbee.io",
    "alura.io", "etsyhunt.com", "salesamurai.io", "insightfactory.app", "koalanda.app",
)


def _barred(host: str) -> bool:
    host = host.lower().strip(".")
    return "etsy" in host or any(host == d or host.endswith("." + d) for d in NO_RESEARCH)


def decide(tool: str, given: dict) -> dict:
    """The hook's answer: permissionDecision, and a reason or a changed input."""
    def refuse(why: str) -> dict:
        return {"permissionDecision": "deny", "permissionDecisionReason": why}

    allow = {"permissionDecision": "allow"}
    if tool.startswith("mcp__shop__") or tool in HARMLESS:
        return allow
    if tool == "Skill":
        return allow if given.get("skill") in SKILLS else refuse("Only the shop's skills run here.")
    if tool == "WebSearch":
        if "etsy" in str(given.get("query", "")).lower():
            return refuse("Research may not use Etsy. Search for the topic itself.")
        if only := given.get("allowed_domains"):
            return refuse("That site is off limits.") if any(map(_barred, only)) else allow
        blocked = sorted({*(given.get("blocked_domains") or []), *NO_RESEARCH})
        return {**allow, "updatedInput": {**given, "blocked_domains": blocked}}
    if tool == "WebFetch":
        url = str(given.get("url", ""))
        host = urlsplit(url).hostname or ""
        # "etsy" anywhere also covers archived and cached copies.
        return refuse("That site is off limits.") if _barred(host) or "etsy" in url.lower() else allow
    return refuse(f"{tool} is not available to the shop's tasks. Use the shop tools.")


if __name__ == "__main__":
    try:
        call = json.load(sys.stdin)
        answer = decide(call["tool_name"], call.get("tool_input") or {})
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **answer}}))
    except Exception as e:
        print(f"The guard failed, so nothing is allowed: {type(e).__name__}", file=sys.stderr)
        sys.exit(2)
