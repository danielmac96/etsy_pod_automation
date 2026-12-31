"""Turn the shop's schedule on or off on this computer.

    python scripts/setup_schedule.py          show whether it is on, and what is missing
    python scripts/setup_schedule.py on       start scripts/run_schedule.py every hour
    python scripts/setup_schedule.py off      stop it

It uses Task Scheduler on Windows and a launch agent on a Mac, for your user only and
without administrator rights. It runs while you are signed in and the computer is awake,
and catches up after that. Run `on` again after moving this folder or its Python
environment. Publishing has its own switch: see docs/schedule.md.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import db, schedule  # noqa: E402

RUNNER = ROOT / "scripts" / "run_schedule.py"
NAME = os.environ.get("POD_SCHEDULE_NAME", "etsy-pod-shop")    # tests use another name

WINDOWS_TASK = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Etsy shop: Printify, publishing, orders and stats</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition><Interval>PT1H</Interval></Repetition>
      <StartBoundary>2026-01-01T00:05:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author">
    <LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT4H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{python}</Command><Arguments>"{runner}"</Arguments>
    <WorkingDirectory>{root}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def windows_task(python: str = sys.executable) -> str:
    quiet = Path(python).with_name("pythonw.exe")    # the same Python without a window
    return WINDOWS_TASK.format(python=escape(str(quiet if quiet.exists() else python)),
                               runner=escape(str(RUNNER)), root=escape(str(ROOT)))


def mac_agent(python: str = sys.executable) -> dict:
    log = str(ROOT / "data" / "schedule.log")
    return {"Label": NAME, "ProgramArguments": [python, str(RUNNER)],
            "WorkingDirectory": str(ROOT), "StartCalendarInterval": {"Minute": 5},
            "RunAtLoad": True, "ProcessType": "Background",
            "StandardOutPath": log, "StandardErrorPath": log}


def mac_folder_problem(root: Path = ROOT, home: Path | None = None) -> str | None:
    """macOS stops background programs from reading these folders."""
    home = home or Path.home()
    for name in ("Documents", "Desktop", "Downloads"):
        if home / name in root.parents:
            return (f"macOS does not let scheduled programs read your {name} folder. Move "
                    f"{root.name} directly into your home folder, then run this again.")
    return None


def _run(*command: str) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, errors="replace")


def _agent_file() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{NAME}.plist"


def is_on() -> bool:
    if sys.platform == "win32":
        return _run("schtasks", "/query", "/tn", NAME).returncode == 0
    return _run("launchctl", "print", f"gui/{os.getuid()}/{NAME}").returncode == 0


def turn_on() -> None:
    if sys.platform == "win32":
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "task.xml"
            file.write_text(windows_task(), encoding="utf-16")
            done = _run("schtasks", "/create", "/tn", NAME, "/xml", str(file), "/f")
    else:
        if problem := mac_folder_problem():
            raise SystemExit(problem)
        (ROOT / "data").mkdir(exist_ok=True)
        file = _agent_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(plistlib.dumps(mac_agent()))
        if is_on():
            _run("launchctl", "bootout", f"gui/{os.getuid()}/{NAME}")
        done = _run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(file))
    if done.returncode:
        raise SystemExit(f"It could not be turned on: {(done.stderr or done.stdout).strip()}")


def turn_off() -> None:
    if is_on():
        done = (_run("schtasks", "/delete", "/tn", NAME, "/f") if sys.platform == "win32"
                else _run("launchctl", "bootout", f"gui/{os.getuid()}/{NAME}"))
        if done.returncode:
            raise SystemExit(f"It could not be turned off: {(done.stderr or done.stdout).strip()}")
    if sys.platform == "darwin":
        _agent_file().unlink(missing_ok=True)


def status() -> str:
    """Names of missing settings are shown, never their values."""
    load_dotenv(ROOT / ".env")
    lines = [f"The schedule is {'on' if is_on() else 'off'}."]
    for job in schedule.JOBS:
        missing = [n for n in job.needs if not os.environ.get(n, "").strip()]
        skip = [n for n in job.optional if not os.environ.get(n, "").strip()]
        note = ("off, set " + job.switch + "=1 in .env to turn it on" if not job.enabled
                else "missing in .env: " + ", ".join(missing) if missing
                else "skipped until " + ", ".join(skip) + " is in .env (optional)" if skip
                else "ready")
        lines.append(f"  {job.when:<16} {job.title}: {note}")
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        seen = schedule.last_seen(conn)
    finally:
        conn.close()
    lines.append(f"Last started: {seen.astimezone():%Y-%m-%d %H:%M}" if seen else "It has never run.")
    return "\n".join(lines)


def main() -> None:
    action = sys.argv[1] if len(sys.argv) == 2 else "status" if len(sys.argv) == 1 else ""
    if action not in ("status", "on", "off"):
        raise SystemExit(__doc__)
    if sys.platform not in ("win32", "darwin"):
        raise SystemExit("This works on Windows and macOS. On Linux, add this line with "
                         f"crontab -e:\n5 * * * * cd '{ROOT}' && '{sys.executable}' '{RUNNER}'")
    if action == "on":
        turn_on()
    elif action == "off":
        turn_off()
    print(status())


if __name__ == "__main__":
    main()
