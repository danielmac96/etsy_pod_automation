"""Make the folder that Claude's scheduled tasks run in.

    python scripts/setup_claude_tasks.py [FOLDER]     default: etsy-shop-claude in your home folder

The folder holds the five task instructions (skills), the shop tools and the limits.
It is outside this repository on purpose, so tasks do not pick up the settings,
connectors or notes used for developing. Run this again after every update of the
repository, and after moving it or its Python environment. It creates no task and
turns nothing on: see docs/claude_tasks.md.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from claude_tasks.guard import SKILLS  # noqa: E402

DEFAULT_FOLDER = Path.home() / "etsy-shop-claude"


def settings(python: str) -> dict:
    return {
        "permissions": {
            "defaultMode": "dontAsk",
            "allow": ["mcp__shop", "WebSearch", "WebFetch", *(f"Skill({s})" for s in sorted(SKILLS))],
            # A denied tool can't be allowed anywhere else, and Claude does not even see it.
            "deny": ["Bash", "PowerShell", "Monitor", "Read", "Edit", "Write", "NotebookEdit",
                     "Glob", "Grep", "LSP", "Agent", "Workflow",
                     "WebFetch(domain:etsy.com)", "WebFetch(domain:*.etsy.com)"],
        },
        "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{
            "type": "command", "command": python, "args": [str(ROOT / "claude_tasks" / "guard.py")],
            "timeout": 30}]}]},
        "enabledMcpjsonServers": ["shop"],
        "disableClaudeAiConnectors": True,
        "disableSkillShellExecution": True,
    }


def install(folder: Path, python: str = sys.executable) -> None:
    folder = folder.expanduser().resolve()
    if folder == ROOT or ROOT in folder.parents or folder in ROOT.parents:
        raise SystemExit("Choose a folder that does not contain this repository and is not in it.")
    if folder.exists() and any(folder.iterdir()) and not (folder / ".claude/skills/shop-ideas").is_dir():
        raise SystemExit(f"{folder} already holds other files. Choose an empty folder.")
    for name in sorted(SKILLS):
        target = folder / ".claude" / "skills" / name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "claude_tasks" / "skills" / name / "SKILL.md", target / "SKILL.md")
    servers = {"shop": {"command": python, "args": [str(ROOT / "scripts" / "claude_shop.py")]}}
    for path, data in ((folder / ".mcp.json", {"mcpServers": servers}),
                       (folder / ".claude" / "settings.json", settings(python))):
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def main() -> None:
    if len(sys.argv) > 2 or sys.argv[1:2] in (["-h"], ["--help"]):
        raise SystemExit(__doc__)
    try:
        import mcp.server.mcpserver, resvg_py  # noqa: E401, F401
    except ImportError as e:
        raise SystemExit(f"{e.name} is missing. Run: pip install -r requirements.txt") from None
    folder = Path(sys.argv[1]) if len(sys.argv) == 2 else DEFAULT_FOLDER
    install(folder)
    print(f"Ready: {folder.expanduser().resolve()}\nNo task was created. Next steps: docs/claude_tasks.md")


if __name__ == "__main__":
    main()
