"""Awaytap command line.

Start a session:
  awaytap claude [args…]       start Claude Code through Awaytap (with state tracking)
  awaytap codex [args…]        start Codex through Awaytap
  awaytap gemini [args…]       start Gemini CLI through Awaytap (beta: reads its screen)
  awaytap aider [args…]        start Aider through Awaytap (beta: reads its screen)
  awaytap run -- CMD [args…]   start any tool through Awaytap
  awaytap try                  practice for one minute with a fake agent (nothing runs)

Control the current session (what the wristband does):
  awaytap send "text"          type the text and press Enter
  awaytap approve              approve the permission the agent asked for
  awaytap deny                 deny the requested permission
  awaytap stop                 interrupt the agent

Look:
  awaytap ls                   live sessions and their state
  awaytap status [--json]      detailed state of the current session
  awaytap history [--json]     history: projects, active time, favourite models
  awaytap app                  open the local Awaytap app (http://127.0.0.1:47800)
  awaytap watch [--off]        Apple Watch: background bridge, at login
  awaytap watch --shortcuts    Apple Watch shortcuts that work anywhere: prints their key
  awaytap remote               local network bridge for the Watch / Shortcuts (key required)
  awaytap messages enable      iMessage (prototype): text your session from the Messages app
  awaytap messages run         keep the iMessage bridge running (also: status, test, disable)

Account (optional, metadata only):
  awaytap connect              connect this Mac to your account (opens the dashboard, one click)
  awaytap sync [--watch]       send history and live state
  awaytap unlink               delete the local key
  awaytap privacy              private projects: exclude from sync or hide names
  awaytap doctor               check the installation
  awaytap uninstall            remove Awaytap from this Mac (--dry-run to see first)

Internal:
  awaytap transcribe F.wav     local transcription (Whisper), JSON output
  awaytap hook                 called by Claude Code / Codex hooks
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import history, hook, inject, launcher, outcomes, registry, transcribe

STATE_LABELS = {
    "starting": "starting",
    "idle": "waiting for your prompt",
    "working": "working",
    "permission": "WAITING FOR YOUR APPROVAL",
    "ended": "ended",
}


def _version_key(path: str):
    # …/claude-code/2.1.330/<hash>/claude.app/… → (2, 1, 330)
    part = path.split("/claude-code/")[1].split("/")[0]
    return tuple(int(x) if x.isdigit() else 0 for x in part.split("."))


def find_claude() -> str:
    """CLI `claude` du PATH, sinon la copie fournie avec Claude Desktop."""
    override = os.environ.get("AWAYTAP_CLAUDE_BIN")
    if override:
        return override
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    pattern = os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude"
    )
    bundled = sorted(glob.glob(pattern), key=_version_key)
    if bundled:
        return bundled[-1]
    sys.exit("awaytap: Claude Code not found. Install it or set AWAYTAP_CLAUDE_BIN.")


def claude_version(binary: str):
    """(2, 1, 332) pour `claude --version`, ou None si on ne peut pas le savoir (délai de 3 s)."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else None


def claude_argv(user_args) -> list:
    """`claude` + hooks Awaytap pour cette session seulement (--settings, rien de global)."""
    hook_cmd = f'"{sys.executable}" -m awaytap hook'
    binary = find_claude()
    version = claude_version(binary)
    settings = json.dumps(hook.claude_settings(
        hook_cmd, stop_failure=bool(version and version >= hook.STOP_FAILURE_MIN_VERSION),
        statusline=f'"{sys.executable}" -m awaytap statusline'))
    return [binary, "--settings", settings, *user_args]


def find_codex() -> str:
    found = os.environ.get("AWAYTAP_CODEX_BIN") or shutil.which("codex")
    if not found:
        sys.exit("awaytap: Codex not found. Install it: brew install --cask codex")
    return found


def codex_argv(user_args) -> list:
    """`codex` + hooks Awaytap pour cette session seulement (-c, rien de global)."""
    hook_cmd = f'"{sys.executable}" -m awaytap hook'
    return [find_codex(), *hook.codex_overrides(hook_cmd), *user_args]


def find_screen_tool(name: str) -> str:
    """Gemini CLI, Aider : le programme, ou comment l'installer (screen.py)."""
    from . import screen
    prof = screen.profile(name)
    found = os.environ.get(f"AWAYTAP_{name.upper()}_BIN") or shutil.which(prof.binary)
    if not found:
        sys.exit(f"awaytap: {prof.label} not found. Install it: {prof.install}")
    return found


def _describe(m: dict) -> str:
    if registry.is_outdated(m):
        return "old version: restart it"
    label = STATE_LABELS.get(m.get("state"), m.get("state") or "?")
    if m.get("state") == "permission" and m.get("pending"):
        label += f" → {m['pending']}"
    if m.get("state") == "limited" and isinstance(m.get("limit"), dict):
        from . import resume
        lim = m["limit"]
        label = f"usage limit, resets {resume.clock(lim['resets_at'])}"
        if lim.get("resume_at"):
            label += f", resumes on its own at {resume.clock(lim['resume_at'])}"
    return label


def cmd_queue(action: str, text: str, session) -> int:
    """File de tâches (Pro) : ajoutées une à une, envoyées à la fin de chaque tour."""
    try:
        res = inject.queue({"add": "add", "clear": "clear"}.get(action, "list"), text, session)
    except inject.InjectError as e:
        return _fail(e)
    q = res.get("queue") or []
    if action == "add":
        print(f"✓ Queued ({len(q)} in line). Sent when the current task is done.")
        if res.get("waits_for_turn_end"):
            print("  (This session has no terminal Awaytap can type in: the next prompt goes out as the turn ends.)")
    elif action == "clear":
        print("✓ Queue cleared.")
    if q:
        for i, t in enumerate(q, 1):
            print(f"  {i}. {t[:100]}")
    elif action != "clear":
        print("The queue is empty. Add a task: awaytap queue add \"run the tests and fix what fails\"")
    return 0


def cmd_alias(action: str) -> int:
    """`claude` et `codex` passent par Awaytap sans changer d'habitude (shellalias.py)."""
    from . import shellalias
    files = shellalias.rc_files()
    if action == "on":
        for f in files:
            print(f"✓ Added to {f}" if shellalias.turn_on(f) else f"  Already on in {f}")
        print("\nOpen a new terminal tab (or run: source ~/.zshrc). From then on `claude` and `codex` start through Awaytap.")
        print("Undo any time: awaytap alias off")
    elif action == "off":
        for f in files:
            print(f"✓ Removed from {f}" if shellalias.turn_off(f) else f"  Not set in {f}")
    else:
        on = [f for f in files if shellalias.is_on(f)]
        print("On: typing `claude` or `codex` starts it through Awaytap." if on
              else "Off. Turn it on: awaytap alias on  (then `claude` starts through Awaytap)")
    return 0


def cmd_loop(args) -> int:
    """Boucles de prompts (Pro) : enregistrées une fois, lancées d'un mot, depuis le Mac ou le poignet."""
    from . import loops, plan
    a = args.action
    try:
        if a == "new":
            if not args.name or not args.prompts:
                print('awaytap loop new <name> "first prompt" "second prompt" … [--rounds N]'); return 1
            loop = loops.save(args.name, args.prompts, args.rounds or 1)
            print(f"✓ Loop {loops.clean_name(args.name)} saved: {len(loop['prompts'])} prompts, "
                  f"{loop['rounds']} round{'s' if loop['rounds'] > 1 else ''}.")
            print(f"  Run it: awaytap loop run {loops.clean_name(args.name)}   or dictate \"loop {loops.clean_name(args.name)}\" on the Watch")
            return 0
        if a == "rm":
            if not args.name:
                print("awaytap loop rm <name>"); return 1
            print("✓ Removed." if loops.remove(args.name) else "No loop by that name."); return 0
        if a == "run":
            if not args.name:
                print("awaytap loop run <name> [--rounds N]"); return 1
            if not plan.pro_active():
                print("Loops are part of Awaytap Pro. Try it free for 14 days: awaytap pro trial"); return 1
            n = loops.start(args.name, args.session, args.rounds)
            if loops.last_waits_for_turn_end:
                print(f"✓ Loop {loops.clean_name(args.name)} queued: {n} prompts.")
                print("  This session wasn't started with `awaytap claude` (plugin, desktop app, VS Code):")
                print("  the prompts go out as each turn ends, so the first one starts when your current turn finishes.")
            else:
                print(f"✓ Loop {loops.clean_name(args.name)} started: {n} prompts, each sent when the previous one is done.")
            print("  Stop it: awaytap loop stop (or Stop on the Watch)")
            return 0
        if a == "stop":
            inject.queue("clear", "", args.session)
            print("✓ Loop stopped: nothing more will be sent. The current prompt finishes."); return 0
    except loops.LoopError as e:
        print(f"awaytap: {e}"); return 1
    except inject.InjectError as e:
        return _fail(e)
    mine = loops.load()
    shown = mine or loops.STARTER
    if not mine:
        print("No loop of yours yet. Here is one to start from (awaytap loop run polish saves it):\n")
    for name, loop in sorted(shown.items()):
        rounds = f" × {loop['rounds']}" if loop["rounds"] > 1 else ""
        print(f"{name}{rounds}")
        for i, p in enumerate(loop["prompts"], 1):
            print(f"  {i}. {p[:100]}")
    print('\nNew loop: awaytap loop new <name> "prompt 1" "prompt 2" … [--rounds N]')
    return 0


def cmd_night(args) -> int:
    """Night shift (Pro): une boucle planifiée pour cette nuit, le rapport au réveil."""
    from . import loops, night, plan
    a = args.action
    try:
        if a == "add":
            if not args.name:
                print("awaytap night add <loop> --at 02:00 [--every-night]"); return 1
            if not plan.pro_active():
                print("Night shift is part of Awaytap Pro. Try it free for 14 days: awaytap pro trial"); return 1
            job = night.add(args.name, args.at, args.every_night)
            when = "now" if args.at == "now" else f"at {args.at}"
            print(f"✓ Night shift planned: {job['loop']} {when} ({job['total']} prompts"
                  f"{', every night' if job['repeat'] else ''}).")
            live = [m for m in registry.list_live() if not registry.is_outdated(m)]
            if any(not m.get("attached") for m in live):
                print("  It starts by itself at that time in your open session. Keep the Mac plugged in: Awaytap keeps it awake.")
                print("  If your usage limit is reached, auto-resume carries on when it resets.")
            elif live:
                print("  Your open session wasn't started through Awaytap, so the shift begins at the end of the first")
                print("  turn after that time. To start by itself and resume after a usage limit, start Claude Code")
                print("  through Awaytap: awaytap alias on (once), then open a new terminal and type claude.")
            else:
                print("  No session is open. Start one through Awaytap and leave it open: awaytap claude in the project")
                print("  (or run awaytap alias on once, so that typing claude does it). Keep the Mac plugged in.")
            return 0
        if a == "rm":
            print("✓ Removed." if night.remove(args.name) else "No shift with that id (see awaytap night)."); return 0
    except loops.LoopError as e:
        print(f"awaytap: {e}"); return 1
    print(night.describe())
    return 0


def cmd_budget(value_arg: str) -> int:
    from . import value
    v = (value_arg or "").strip().lstrip("$").lower()
    if v in ("off", "none", "0"):
        value.set_budget(None); print("✓ Budget removed.")
    elif v:
        try:
            amount = float(v)
            if not 0 < amount <= 100000:
                raise ValueError
        except ValueError:
            print("awaytap budget 25   (dollars a day, at API prices)   or   awaytap budget off"); return 1
        value.set_budget(amount)
        print(f"✓ Daily budget {value.money(amount)}: loops, the queue and night shifts pause when it is reached.")
    b = value.budget()
    print(f"Today: {value.money(value.today_cost())} at API prices" + (f" (budget {value.money(b)})" if b else ""))
    return 0


FOCUS_GUIDE = """Make an "Awaytap" Focus on your iPhone (30 seconds). Apple only lets you create it yourself.

  1. iPhone: Settings › Focus › the + button › Custom.
  2. Name it Awaytap, pick an icon and a colour. Next.
  3. People: leave everyone silenced. Apps: add the Awaytap Watch app, so a request that waited too long
     can still buzz you. Next, then Done.
  4. Settings › Focus › turn on "Share Across Devices": your Mac and Apple Watch follow the same Focus.
  5. On the Mac: awaytap quiet health on, then awaytap quiet modes add awaytap
  6. Optional, in the Focus's settings: Set a Schedule, for example when you open your code editor or at a time.
     Awaytap stays quiet whenever this Focus is on.

Reading which Focus is on needs Full Disk Access for your terminal (System Settings › Privacy & Security).
Only the name of the Focus is read, never your notifications."""


def cmd_quiet(args) -> int:
    """Ne pas déranger : heures calmes, pause manuelle, escalade."""
    from . import quiet
    a, v = args.action, (args.value or "").strip()
    if a == "on":
        secs = quiet.parse_duration(args.for_ or "1h") if args.for_ else 3600.0
        if not secs:
            print("Duration like 45m, 2h or 1h30 (at most 24h)."); return 1
        quiet.save(until=time.time() + secs)
    elif a == "off":
        quiet.save(until=None)
    elif a == "hours":
        if v in ("off", "none", ""):
            quiet.save(**{"from": None, "to": None})
        else:
            h = quiet.parse_hours(v)
            if not h:
                print("Hours like 22:00-08:00."); return 1
            quiet.save(**{"from": h[0], "to": h[1]})
    elif a == "escalate":
        if not v.isdigit() or not 1 <= int(v) <= 240:
            print("Minutes between 1 and 240, e.g. awaytap quiet escalate 10"); return 1
        quiet.save(escalate_min=int(v))
    elif a in ("calendar", "health"):
        if v not in ("on", "off"):
            print(f"awaytap quiet {a} on|off"); return 1
        quiet.save(**{a: v == "on"})
        from . import context
        context.clear_cache()
        if v == "on":
            if a == "calendar":
                print("Calendar: the wrist stays quiet during a timed event. Only the time left is read, never a title or a guest.")
                print("  macOS asks once to let your terminal control Calendar: say OK.")
            else:
                print("Health: the wrist stays quiet during a Sleep or Workout Focus (your iPhone and Watch share them with the Mac).")
                print("  No Health data is read, only which Focus is on. It needs Full Disk Access for your terminal.")
                print("  Want your own \"Awaytap\" Focus? awaytap quiet guide  (then: awaytap quiet modes add awaytap)")
    elif a == "guide":
        print(FOCUS_GUIDE)
        return 0
    elif a == "modes":
        from . import context
        words = [w.strip() for w in v.replace(",", " ").split() if w.strip()]
        cur = quiet.settings()["modes"]
        have = list(context.DEFAULT_MODES) if cur == "all" else list(cur)
        if words[:1] == ["all"]:
            quiet.save(modes="all")
        elif words[:1] in (["default"], ["reset"]):
            quiet.save(modes=list(context.DEFAULT_MODES))
        elif words[:1] == ["add"] and len(words) > 1:
            quiet.save(modes=have + [w for w in words[1:] if w.lower() not in [h.lower() for h in have]])
        elif words[:1] in (["remove"], ["rm"]) and len(words) > 1:
            left = [h for h in have if h.lower() not in [w.lower() for w in words[1:]]]
            if not left:
                print("At least one mode has to stay (or use `awaytap quiet health off`)."); return 1
            quiet.save(modes=left)
        elif words:
            quiet.save(modes=words)
        modes = quiet.settings()["modes"]
        print("Quiet during: " + ("every Focus mode" if modes == "all" else ", ".join(modes)))
        defined = context.known_modes()
        print("  Focus modes on this Mac: " + (", ".join(defined) if defined else "not readable (needs Full Disk Access for your terminal)"))
        print("  Change it: awaytap quiet modes add awaytap   |   remove sleep   |   all   |   default")
        print("  No Awaytap mode yet? awaytap quiet guide")
        return 0
    elif a == "imessage":
        if v not in ("on", "off"):
            print("awaytap quiet imessage on|off"); return 1
        if v == "on" and not quiet.imessage_sender():
            print("First set your number with `awaytap messages enable` (it finds your own number or Apple ID)."); return 1
        quiet.save(imessage=v == "on")
    cfg = quiet.settings()
    now = time.time()
    end = quiet.ends_at(now, cfg)
    from . import resume
    why = quiet.reason(now, cfg)
    print("Do not disturb: " + ((f"on until {resume.clock(end)}" if end else "on") + f" ({why['text']})" if why else "off right now"))
    from . import context
    print("  Calendar: " + ("on" if cfg["calendar"] else "off (awaytap quiet calendar on)")
          + (f", not readable: {context.last_error['calendar']}" if cfg["calendar"] and "calendar" in context.last_error else ""))
    followed = "every Focus mode" if cfg["modes"] == "all" else ", ".join(cfg["modes"])
    print(f"  Focus modes ({followed}): " + ("on" if cfg["health"] else "off (awaytap quiet health on)")
          + (f", not readable: {context.last_error['focus']}" if cfg["health"] and "focus" in context.last_error else ""))
    print(f"  Quiet hours: {cfg['from']}-{cfg['to']}" if cfg["from"] else "  Quiet hours: none (awaytap quiet hours 22:00-08:00)")
    print(f"  A request still waiting after {cfg['escalate_min']} min buzzes anyway"
          + (", and you get an iMessage." if cfg["imessage"] else ". iMessage escalation: off (awaytap quiet imessage on)"))
    return 0


def cmd_focus(args) -> int:
    """Concentration : le poignet se tait N minutes, puis un bilan."""
    from . import quiet, resume
    v = (args.value or "").strip().lower()
    now = time.time()
    if v in ("off", "stop", "end"):
        r = quiet.end_focus(now, early=True)
        print(quiet.focus_summary(r) if r else "No focus session is running.")
        return 0
    if v:
        secs = quiet.parse_duration(v)
        if not secs:
            print("Duration like 25m, 50m or 1h30 (at most 24h), or `awaytap focus off`."); return 1
        quiet.start_focus(int(secs // 60), now)
        print(f"✓ Focus for {int(secs // 60)} min, until {resume.clock(now + secs)}. Your wrist only buzzes for a request that waits more than "
              f"{quiet.settings()['escalate_min']} min. A summary comes at the end.")
        return 0
    cfg = quiet.settings()
    if cfg["focus_since"] and not (cfg["focus_until"] and cfg["focus_until"] > now):
        r = quiet.end_focus(now)  # finished while nothing was running to say so
        if r:
            print(quiet.focus_summary(r))
        cfg = quiet.settings()
    if cfg["focus_until"] and cfg["focus_until"] > now:
        print(f"Focus until {resume.clock(cfg['focus_until'])} ({int((cfg['focus_until'] - now) // 60) + 1} min left).")
    else:
        print("No focus session. Start one: awaytap focus 50m")
    print(f"Focus today: {quiet.focus_minutes_today(now)} min")
    return 0


def cmd_resume(action: str, text: str) -> int:
    """Reprise auto après une limite d'usage (Pro) : on, off, ou le texte tapé."""
    from . import plan, resume
    if action == "on":
        resume.save(enabled=True)
    elif action == "off":
        resume.save(enabled=False)
    elif action == "text":
        if not text.strip():
            print("Give the text to type, e.g. awaytap resume text \"continue where you left off\"")
            return 1
        resume.save(text=text)
    cur = resume.settings()
    pro = plan.pro_active()
    print(f"Auto-resume after a usage limit: {'on' if cur['enabled'] else 'off'}"
          + ("" if pro else " (needs Awaytap Pro: awaytap pro trial)"))
    print(f"  Typed once the limit resets: \"{cur['text']}\"")
    print("  Only in sessions started with `awaytap claude`. If you type first, it doesn't.")
    return 0


def cmd_away(off: bool, show: bool) -> int:
    """Mode absent : les questions de toutes les sessions attendent le poignet jusqu'à ton retour."""
    from . import away
    if off:
        start = away.turn_off()
        print("Away mode is off." if start else "Away mode was not on.")
        return 0
    start = away.since() if show else away.turn_on()
    if start is None:
        print("Away mode is off.")
        return 0
    print(f"Away mode is on (since {time.strftime('%H:%M', time.localtime(start))}).")
    live = [m for m in registry.list_live() if not registry.is_outdated(m)]
    if live:
        names = ", ".join(f"{os.path.basename(m['cwd'].rstrip('/')) or m['cwd']}: {_describe(m)}" for m in live[:6])
        print(f"Sessions Awaytap is watching: {len(live)} ({names}).")
    else:
        print("Awaytap isn't watching any session yet: a session shows up at its next step.")
    print("Their permission requests now wait for your Apple Watch or iPhone instead of the screen. "
          "Away mode ends when you type your next prompt in any session, and that session gets a short "
          "summary of what happened while you were away.")
    return 0


def cmd_ls() -> int:
    live = registry.list_live()
    if not live:
        print("No Awaytap session running.")
        return 0
    for i, m in enumerate(live):
        mark = "*" if i == 0 else " "
        ago = int(time.time() - m.get("last_active", 0))
        print(f"{mark} {m['id']}  {m['tool']:<7} {_describe(m):<24} {m['cwd']}  (active {ago}s ago)")
    print("\n* = current session (default target of send / approve / deny / stop)")
    return 0


def _fail(e: Exception) -> int:
    print(f"awaytap: {e}", file=sys.stderr)
    return 1


def cmd_send(text: str, session, submit: bool) -> int:
    try:
        r = inject.send(text, session_id=session, submit=submit)
    except inject.InjectError as e:
        return _fail(e)
    print(f"Sent to {r['session']}: {r['text']}")
    return 0


def cmd_action(name: str, session) -> int:
    try:
        r = inject.action(name, session_id=session, via="cli")
    except inject.InjectError as e:
        return _fail(e)
    target = f" ({r['target']})" if r.get("target") else ""
    via = {"hook": "through the agent's hook", "keys": "through keystrokes"}.get(r.get("via"), "")
    print(f"{name} → {r['session']}{target} {via}".rstrip())
    return 0


def cmd_status(session, as_json: bool) -> int:
    try:
        r = inject.status(session_id=session)
    except inject.InjectError as e:
        return _fail(e)
    if as_json:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(f"{r['id']}  {r['tool']}  {_describe(r)}\n  folder: {r['cwd']}")
        if r.get("claude_session_id"):
            print(f"  Claude session: {r['claude_session_id']}")
    return 0


def _hours(seconds: float) -> str:
    h, m = divmod(int(seconds) // 60, 60)
    return f"{h} h {m:02d}" if h else f"{m} min"


def cmd_history(as_json: bool, limit: int) -> int:
    sessions = history.load_sessions()
    summary = history.summarize(sessions)
    week = outcomes.summarize(outcomes.daily_counts(days=7))
    if as_json:
        print(json.dumps({"summary": summary, "outcomes_7d": week, "sessions": sessions[:limit]}, ensure_ascii=False))
        return 0
    print(f"{summary['sessions']} sessions · {_hours(summary['active_s'])} active · "
          f"{summary['prompts']} prompts · current project: {summary['current_project']}\n")
    print("Last 7 days: " + " · ".join(f"{week[k]} {k}" for k in outcomes.KINDS if week[k]) + "\n"
          if any(week.values()) else "Last 7 days: no outcomes recorded yet.\n")
    print("Favourite models:")
    total = sum(m["messages"] for m in summary["favorite_models"]) or 1
    for m in summary["favorite_models"][:5]:
        print(f"  {m['model']:<22} {100 * m['messages'] / total:5.1f} %")
    print("\nProjects (active time):")
    for p in summary["projects"][:10]:
        day = time.strftime("%d/%m", time.localtime(p["last_at"]))
        print(f"  {p['project'][:30]:<30} {_hours(p['active_s']):>9}  {p['sessions']} session(s)  last: {day}")
    print("\nRecent sessions:")
    for s in sessions[:limit]:
        when = time.strftime("%d/%m %H:%M", time.localtime(s["started_at"]))
        top = max(s["models"], key=s["models"].get) if s["models"] else "-"
        print(f"  {when}  {s['project'][:24]:<24} {_hours(s['active_s']):>9}  {s['prompts']:>4} prompts  {top}")
    return 0


def cmd_rules(action: str, value, as_json: bool) -> int:
    from . import autopilot, plan
    rep = autopilot.report(7)
    if as_json:
        print(json.dumps({"plan": plan.status(), **rep}, ensure_ascii=False))
        return 0
    st = rep["stats"]
    if action == "add":
        if not plan.pro_active():
            return _fail(ValueError(f"Autopilot rules are part of Awaytap Pro: run `awaytap pro trial` "
                                    f"(14 days free) or see {plan.UPGRADE_URL}"))
        try:
            pick = rep["suggestions"][int(value) - 1]
        except (TypeError, ValueError, IndexError):
            return _fail(ValueError("give the number of a suggestion: awaytap rules add 1"))
        try:
            rule = autopilot.add_rule(pick["tool"], pick["kind"], pick["value"], pick.get("project"))
        except ValueError as e:
            return _fail(e)
        print(f"Autopilot rule added: {autopilot.describe(rule)}")
        return 0
    if action == "rm":
        if not value or not autopilot.remove_rule(str(value)):
            return _fail(ValueError("unknown rule id (see `awaytap rules`)"))
        print("Rule removed.")
        return 0
    print(f"Last 7 days: {st['interruptions']} interruptions, the agent waited {_hours(st['wait_s'])} "
          f"(median {round(st['median_wait_s'])} s per request).")
    if st["auto_approved"]:
        print(f"Autopilot approved {st['auto_approved']} requests: about {_hours(st['saved_s'])} saved.")
    print()
    print("Rules:" if rep["rules"] else "No rules yet.")
    for r in rep["rules"]:
        state = " (paused)" if r.get("paused") else ""
        print(f"  {r['id']}  {r['label']}{state}  · used {r.get('hits') or 0}×")
    if rep["suggestions"]:
        print("\nSuggested (you always approve these):")
        for i, sg in enumerate(rep["suggestions"], 1):
            print(f"  {i}. {sg['label']}  · approved {sg['approvals']}×, {_hours(sg['wait_s'])} waiting")
        print("\nAdd one with: awaytap rules add 1")
    if not plan.pro_active():
        print(f"\nRules run with Awaytap Pro ({plan.PRICE_MONTHLY}/month). Try it free for "
              f"{plan.TRIAL_DAYS} days: awaytap pro trial")
    return 0


def cmd_pro(action: str) -> int:
    from . import plan
    if action == "trial":
        try:
            st = plan.start_trial()
        except ValueError as e:
            return _fail(e)
        print(f"Awaytap Pro trial started: {st['days_left']} days. Open the app with `awaytap app`.")
        return 0
    from . import cloud
    creds = cloud.load_credentials()
    if creds:
        cloud.refresh_plan(creds, force=True)  # un mois gagné par parrainage compte tout de suite
    st = plan.status()
    label = {"pro": "Awaytap Pro" + (f", {st['days_left']} day(s) left" if st.get("days_left") else ""),
             "trial": f"Pro trial, {st['days_left']} day(s) left", "free": "Free"}[st["plan"]]
    print(f"Plan: {label}")
    if st["plan"] != "pro":
        print("\nAwaytap Pro adds:")
        for f in plan.PRO_FEATURES:
            print(f"  · {f}")
        if not st["trial_used"]:
            print("\nTry it free for 14 days: awaytap pro trial")
    print("\nInvite a developer: you both get a month of Pro when they connect their Mac.")
    print(f"Your invite link: {plan.UPGRADE_URL}" + ("" if creds else "  (connect this Mac first: awaytap connect)"))
    return 0


def cmd_recap(out: str) -> int:
    from . import recap
    data = recap.build(history.load_sessions())
    path = Path(out or Path.home() / "Desktop" / "awaytap-recap.svg").expanduser()
    path.write_text(recap.svg(data))
    print(f"{_hours(data['active_s'])} with your agent, {data['sessions']} sessions, "
          f"{data['streak']}-day streak. Card: {path}")
    return 0


def _open_browser(url: str) -> bool:
    """Open the page in the default browser (macOS `open`). False over SSH or without a display."""
    import subprocess
    if os.environ.get("SSH_CONNECTION") or os.environ.get("AWAYTAP_NO_BROWSER") or not shutil.which("open"):
        return False
    try:
        return subprocess.run(["open", url], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def cmd_cloud(args) -> int:
    from . import cloud
    if args.command == "unlink":
        print("This Mac is no longer connected (local key deleted)." if cloud.unlink() else "This Mac wasn't connected.")
        print("To remove it from your account too: dashboard › Devices.")
        return 0
    if args.command in ("link", "connect"):
        already = cloud.load_credentials()
        if args.command == "link" and already:
            print("This Mac is already connected. Run `awaytap connect` to choose which Claude and Codex")
            print("accounts it syncs, or `awaytap unlink` to start over.")
            return 0
        client = getattr(args, "client", "cli") or "cli"
        app = {"claude_code": "Claude Code", "codex": "Codex"}.get(client, "this Mac")
        found = cloud.accounts.discover()

        def show(code: str, ttl: float) -> None:
            url = cloud.connect_url(code)
            opened = not args.no_browser and _open_browser(url)
            print(f"\n  Code: {code}   (valid for {int(ttl // 60)} min)\n")
            if found:
                print("  Accounts found on this Mac:")
                for a in found:
                    print(f"    · {cloud.accounts.APPS[a['app']]}  {a.get('email') or a['key'].split(':', 1)[1]}")
                print()
            if opened:
                print(f"  Your browser is open on Awaytap: sign in if asked, then click Yes to connect {app}.")
            else:
                print(f"  Open {url}")
                print(f"  and click Yes to connect {app}.")
            print("  Only metadata is sent: project, durations, models, tokens, and the account email.\n")
            print("  Waiting for your answer…", flush=True)

        try:
            res = cloud.connect(show, client=client)
        except cloud.CloudError as e:
            return _fail(e)
        creds = res["creds"]
        if res["accounts"] is not None:
            names = [f"{cloud.accounts.APPS[a['app']]} ({a.get('email') or a['key'].split(':', 1)[1]})"
                     for a in res["accounts"]]
            print("✓ Connected accounts: " + (", ".join(names) if names else "none (nothing will sync)"))
        if res["status"] == "approved":
            print("  First sync with the new accounts…")
            try:
                n = cloud.sync_once(creds, full=True)
                print(f"✓ {n} session(s) synced.")
            except cloud.CloudError as e:
                return _fail(e)
            return 0
        print(f"✓ \"{creds['device_name']}\" is connected to your account. First sync…")
        if cloud.install_sync_agent():
            print("  Sync now runs in the background and starts with your Mac, even when the menu bar app is closed.")
        args.watch = False
        offer_watch = sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("AWAYTAP_NO_NOTIFY")
    else:
        offer_watch = False
    try:
        if args.command == "sync" and args.watch:
            cloud.watch()  # attend tout seul que ce Mac soit relié
            return 0
        creds = cloud.load_credentials()
        if not creds:
            print("This Mac isn't connected to an account: run `awaytap link`.")
            return 1
        n = cloud.sync_once(creds, full=True)
        print(f"✓ {n} session(s) synced.")
        if offer_watch:
            try:
                reply = input("\nSet up the Apple Watch now? It creates the key for the 3 shortcuts and copies it. [Y/n] ").strip().lower()
            except EOFError:
                reply = "n"
            if reply in ("", "y", "yes", "o", "oui"):
                return cmd_watch_shortcuts()
            print("  Later: awaytap watch --shortcuts")
        return 0
    except cloud.CloudError as e:
        return _fail(e)
    except KeyboardInterrupt:
        return 0


def cmd_privacy(args) -> int:
    """Projets privés : exclure de la synchro, ou masquer les noms."""
    from . import cloud
    s = cloud.load_privacy()
    action, value = args.action, (args.value or "").strip()
    if action in ("exclude", "include") and not value:
        print(f"usage: awaytap privacy {action} PATTERN   (e.g. 'client-*' or 'my-project')")
        return 1
    if action == "exclude":
        s["exclude"] = s["exclude"] + [value]
        cloud.save_privacy(s)
        print(f"✓ Projects matching '{value}' will never be sent again; any already sent are erased from your account at the next sync.")
    elif action == "include":
        if value not in s["exclude"]:
            print(f"'{value}' isn't in the list.")
            return 1
        s["exclude"] = [p for p in s["exclude"] if p != value]
        cloud.save_privacy(s)
        print(f"✓ '{value}' will be synced again.")
    elif action == "mask":
        on = value.lower() not in ("off", "non", "0", "false")
        s["mask_names"] = on
        cloud.save_privacy(s)
        print("✓ Project names are hidden (alias 'project-xxxxxx')." if on else "✓ Real project names are sent again.")
    s = cloud.load_privacy()
    print("\nProjects excluded from sync:", ", ".join(s["exclude"]) if s["exclude"] else "none")
    print("Names hidden:", "yes" if s["mask_names"] else "no")
    live = [os.path.basename((m.get("cwd") or "").rstrip("/")) for m in registry.list_live()]
    hidden = [p for p in live if cloud.is_excluded(p, s)]
    if hidden:
        print("Open sessions not synced:", ", ".join(hidden))
    return 0


def cmd_transcribe(wav: str, lang) -> int:
    try:
        text = transcribe.transcribe(wav, lang)
    except transcribe.TranscribeError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "text": text}, ensure_ascii=False))
    return 0


WATCH_LABEL = "com.awaytap.remote"


def cmd_watch(off: bool, port: int = 7779, quiet: bool = False, allow_prompt: bool = False) -> int:
    """Apple Watch : lance `awaytap remote` en arrière-plan (LaunchAgent), au démarrage du Mac."""
    import socket
    import subprocess
    from pathlib import Path
    from . import remote
    plist = Path.home() / "Library" / "LaunchAgents" / f"{WATCH_LABEL}.plist"
    uid = str(os.getuid())
    if plist.exists() or off:
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist)], capture_output=True)
    if off:
        plist.unlink(missing_ok=True)
        print("Apple Watch turned off: this Mac no longer listens on the local network.")
        return 0
    # The installed copy, so the service survives a Claude Code plugin update (the plugin's own
    # copy lives in a folder named after its version).
    bin_path = registry.awaytap_home() / "app" / "bin" / "awaytap"
    if not bin_path.exists():
        bin_path = Path(__file__).resolve().parents[2] / "bin" / "awaytap"
    log = registry.awaytap_home() / "remote.log"
    registry.awaytap_home().mkdir(mode=0o700, parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{WATCH_LABEL}</string>
  <key>ProgramArguments</key><array><string>{bin_path}</string><string>remote</string><string>--port</string><string>{port}</string>{'<string>--allow-prompt</string>' if allow_prompt else ''}</array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
""")
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True)
    if r.returncode != 0:
        return _fail(RuntimeError(f"launchctl : {r.stderr.strip() or r.returncode}"))
    if quiet:
        return 0
    name = socket.gethostname().split(".")[0]
    print("Apple Watch is on. The bridge runs in the background and restarts with your Mac.")
    print("  Best: run `awaytap watch --shortcuts` to add Approve, Deny and Status. They work anywhere and are encrypted.")
    print("  The same-Wi-Fi bridge below is not encrypted: use it on your home network only, not on cafe or office Wi-Fi.")
    print("  It never sends the command, only the tool name" + (", and accepts typed text." if allow_prompt else ", and doesn't accept typed text."))
    print("  On the same Wi-Fi only, enter:")
    print(f"  Mac: {name}.local")
    print(f"  Key: {remote.load_key()}")
    print("  Enter both once on your Apple Watch (or in each shortcut).")
    print("  Run `awaytap watch --off` to stop it.")
    return 0


def cmd_watch_pair(code: str, port: int = 7779) -> int:
    """Relie la Watch qui affiche CODE au compte de ce Mac, puis lance le pont en arrière-plan."""
    from . import cloud, relay
    if not cloud.load_credentials():
        print("First, connect this Mac to your Awaytap account (one click in the browser).")
        ns = argparse.Namespace(command="link", no_browser=False, watch=False)
        if cmd_cloud(ns) != 0:
            return 1
    try:
        dev = relay.claim_watch(code)
    except cloud.CloudError as e:
        return _fail(e)
    print(f"✓ {dev.get('device_name') or 'Your Watch'} is connected to this Mac's account.")
    print("  It works anywhere: same Wi-Fi, another Wi-Fi or 4G. Dictation is end-to-end encrypted.")
    cmd_watch(False, port, quiet=True)
    print("  The bridge runs in the background and starts with your Mac (`awaytap watch --off` to stop).")
    return 0


def cmd_watch_shortcuts(port: int = 7779) -> int:
    """Clé pour les 3 Raccourcis « anywhere » : ils passent par le relais, sans même Wi-Fi."""
    import subprocess
    from . import cloud, relay
    if not cloud.load_credentials():
        print("First, connect this Mac to your Awaytap account (one click in the browser).")
        ns = argparse.Namespace(command="link", no_browser=False, watch=False)
        if cmd_cloud(ns) != 0:
            return 1
    try:
        key = relay.pair_shortcuts()
    except cloud.CloudError as e:
        return _fail(e)
    cmd_watch(False, port, quiet=True)  # le relais tourne avec le pont, et démarre avec le Mac
    copied = subprocess.run(["pbcopy"], input=key, text=True, capture_output=True).returncode == 0
    print("✓ Shortcuts key created. It works anywhere: any Wi-Fi or mobile data.")
    print(f"  Key: {key}")
    if copied:
        print("  It is in your clipboard: paste it on your iPhone (same Apple ID, Handoff on).")
    print(f"  Add the 3 shortcuts from {cloud.site_url()}/shortcuts.html#anywhere and paste the key when asked.")
    print("  The shortcuts see the state (project, waiting or running), never your code or the command.")
    print("  Lost the phone? Remove \"iPhone Shortcuts\" from your devices on the dashboard.")
    return 0


_TYPES = {"watchos": "Apple Watch", "shortcuts": "iPhone Shortcuts", "sms": "Phone (SMS)"}


def cmd_devices(action, selector, yes: bool) -> int:
    """Appareils qui peuvent piloter ce Mac. Ceux appairés ailleurs attendent un « allow » ici."""
    from . import cloud, relay
    try:
        if action == "allow":
            waiting = [d for d in relay.list_devices() if d["status"] == "not allowed"]
            sel = (selector or "").strip()
            hit = [d for d in waiting if d["id"].startswith(sel.lower()) or d["name"] == sel] if sel else waiting
            if len(hit) != 1:
                print("No device waiting to be allowed." if not waiting else
                      "Several devices match: give the id shown by `awaytap devices`.")
                return 1
            d = hit[0]
            kind = _TYPES.get(d["platform"], d["platform"])
            print(f"\"{d['name']}\" ({kind}, id {d['id'][:8]}) will be able to send prompts and approve")
            print("permissions on this Mac. Only allow a device you set up yourself.")
            if not yes:
                try:
                    reply = input("Allow it? [y/N] ").strip().lower()
                except EOFError:
                    reply = ""
                if reply not in ("y", "yes", "o", "oui"):
                    print("Not allowed. Remove it from your dashboard if you don't know it.")
                    return 1
            relay.allow_device(d["id"])
            print(f"✓ \"{d['name']}\" is allowed on this Mac.")
            return 0
        if action == "forget":
            n = relay.forget_device(selector or "")
            print(f"✓ {n} device{'s' if n != 1 else ''} no longer allowed on this Mac.")
            return 0
        devs = relay.list_devices()
    except cloud.CloudError as e:
        return _fail(e)
    if not devs:
        print("No Apple Watch, Shortcuts or phone on your account yet. Add the Watch shortcuts with: awaytap watch --shortcuts")
        return 0
    for d in devs:
        print(f"  {d['id'][:8]}  {d['name']:<22} {_TYPES.get(d['platform'], d['platform']):<17} {d['status']}")
    if any(d["status"] == "not allowed" for d in devs):
        print("\n  \"not allowed\": this Mac ignores it. If it's yours: awaytap devices allow <id>")
    return 0


def cmd_uninstall(dry_run: bool, yes: bool, keep_data: bool) -> int:
    """Retire Awaytap de ce Mac (voir uninstall.py)."""
    from . import uninstall
    items = uninstall.plan(keep_data)
    if not items:
        print("Nothing to remove: Awaytap isn't installed on this Mac.")
        return 0
    print("This removes:")
    for label, path in items:
        print(f"  - {label}: {str(path).replace(str(uninstall._home()), '~', 1)}")
    if keep_data:
        print("  (keeping ~/.awaytap: keys, settings and the Whisper model)")
    print("Your account and synced history stay online: delete them from the dashboard › Settings.")
    if dry_run:
        print("\nDry run: nothing was removed.")
        return 0
    if not yes:
        if not sys.stdin.isatty():
            print("\nRun `awaytap uninstall --yes` to confirm.")
            return 1
        if input("\nRemove Awaytap? [y/N] ").strip().lower() not in ("y", "yes", "o", "oui"):
            print("Cancelled.")
            return 1
    for line in uninstall.run(keep_data):
        print(f"✓ {line}")
    print("Awaytap is uninstalled. Open a new terminal tab to refresh your PATH.")
    return 0


def cmd_setup_app(source: str) -> int:
    """Called by Awaytap.app on launch: prints one JSON line the app reads."""
    import json
    from . import update
    try:
        r = update.setup_from_app(Path(source))
    except (update.UpdateError, OSError) as e:
        print(json.dumps({"error": str(e)}))
        return 1
    print(json.dumps(r))
    return 0


def cmd_update(check_only: bool = False, back: bool = False, source: str = "",
               background: bool = False) -> int:
    from . import update
    try:
        if source and background:
            update.install_from_background(Path(source))  # hook: silent, never blocks the session
            return 0
        if source:
            r = update.install_from_locked(Path(source))
            if r is None:
                print("Another update is already running.")
                return 0
            if r["from"] == r["to"]:
                print(f"✓ Awaytap {r['to']} is already installed.")
                return 0
            print(f"✓ Updated Awaytap {r['from']} → {r['to']} from the Claude Code plugin.")
            print("  Undo with: awaytap update --rollback")
        elif back:
            r = update.rollback()
            print(f"✓ Back to Awaytap {r['to']} (was {r['from']}).")
        elif check_only:
            r = update.check()
            if r["current"] is None:
                print(f"Latest release: {r['latest']}. This copy wasn't installed with the installer.")
            elif r["available"]:
                print(f"Awaytap {r['latest']} is available (you have {r['current']}). Run: awaytap update")
            else:
                print(f"✓ Awaytap {r['current']} is up to date.")
            return 0
        else:
            print(f"Checking {update.site()} …")
            r = update.apply()
            if r["from"] == r["to"]:
                print(f"✓ Awaytap {r['to']} is already the latest.")
                return 0
            print(f"✓ Updated Awaytap {r['from']} → {r['to']} (checksum verified).")
            print("  Undo with: awaytap update --rollback")
        for note in r["notes"]:
            print(f"  · {note}")
        return 0
    except update.UpdateError as e:
        return _fail(e)


def cmd_try() -> int:
    """Une minute d'entraînement avec un faux agent, dans le lanceur (voir practice.py)."""
    from . import onboarding
    os.chdir(onboarding.practice_dir())  # le « projet » affiché partout : awaytap-practice
    return launcher.run([sys.executable, "-m", "awaytap.practice"], tool="practice")


def cmd_doctor() -> int:
    ok = True

    def line(good: bool, label: str, detail: str) -> None:
        nonlocal ok
        ok = ok and good
        print(f"{'✓' if good else '✗'} {label:<16} {detail}")

    try:
        line(True, "Claude Code", find_claude())
    except SystemExit as e:
        line(False, "Claude Code", str(e))
    codex = os.environ.get("AWAYTAP_CODEX_BIN") or shutil.which("codex")
    print(f"{'✓' if codex else '·'} {'Codex':<16} {codex or 'not installed (optional)'}")
    for name, label in (("gemini", "Gemini CLI"), ("aider", "Aider")):
        found = os.environ.get(f"AWAYTAP_{name.upper()}_BIN") or shutil.which(name)
        print(f"{'✓' if found else '·'} {label:<16} {found or 'not installed (optional, beta)'}")
    s = transcribe.status()
    line(bool(s["whisper"]), "whisper-cli", s["whisper"] or s.get("whisper_error", ""))
    line(bool(s["model"]), "Whisper model", s["model"] or s.get("model_error", ""))
    live = registry.list_live()
    print(f"  live sessions: {len(live)}" + (f" (current: {live[0]['id']})" if live else ""))
    from . import cloud
    creds = cloud.load_credentials()
    print(f"  account sync: {'connected (' + creds['device_name'] + ')' if creds else 'not connected (awaytap link)'}")
    if creds:
        st = cloud.load_sync_state()

        def ago(t):
            s = int(time.time() - t)
            return "just now" if s < 90 else f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago"
        if st.get("last_ok"):
            extra = f", {st['excluded']} excluded" if st.get("excluded") else ""
            print(f"  last sync: {ago(st['last_ok'])} ({st.get('sessions', 0)} session(s){extra})")
        else:
            print("  last sync: never (open Awaytap.app or run `awaytap sync`)")
        if st.get("last_error") and st.get("last_error_at", 0) > st.get("last_ok", 0):
            print(f"  ✗ last error: {st['last_error']} ({ago(st['last_error_at'])})")
    pv = cloud.load_privacy()
    if pv["exclude"] or pv["mask_names"]:
        print(f"  private projects: {', '.join(pv['exclude']) or 'none excluded'}" + (" · names hidden" if pv["mask_names"] else ""))
    from . import update
    v = update.installed_version()
    print(f"  version: {v or 'source checkout'}")
    print(f"  python: {sys.executable} ({sys.version.split()[0]})")
    if update.notice():
        print(f"  ↑ {update.notice()}")
    return 0 if ok else 1


def _tie_to_parent() -> None:
    """Lancé par Awaytap.app (AWAYTAP_PARENT_PID) : s'arrêter si l'app disparaît, même tuée
    brutalement, pour ne pas laisser de processus orphelins (ex. Whisper, ~675 Mo)."""
    import threading

    parent = os.environ.get("AWAYTAP_PARENT_PID")
    if not parent:
        return

    def watch() -> None:
        while True:
            if os.getppid() != int(parent):
                os._exit(0)
            time.sleep(1)

    threading.Thread(target=watch, daemon=True).start()


def _run_tied(argv_child) -> int:
    """Lance un programme externe et l'arrête si Awaytap.app disparaît."""
    import subprocess

    child = subprocess.Popen(argv_child)
    parent = os.environ.get("AWAYTAP_PARENT_PID")
    try:
        while child.poll() is None:
            if parent and os.getppid() != int(parent):
                break
            time.sleep(1)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
    return child.returncode or 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] != ["whisper-server"]:  # whisper-server : _run_tied arrête d'abord son enfant
        _tie_to_parent()
    # `claude`, `codex` et `run` transmettent tout le reste tel quel à l'outil.
    if argv and argv[0] == "claude":
        return launcher.run(claude_argv(argv[1:]), tool="claude")
    if argv and argv[0] == "codex":
        return launcher.run(codex_argv(argv[1:]), tool="codex")
    if argv and argv[0] in ("gemini", "aider"):
        return launcher.run([find_screen_tool(argv[0]), *argv[1:]], tool=argv[0])
    if argv and argv[0] == "run":
        rest = argv[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        if not rest:
            sys.exit("usage: awaytap run -- CMD [args…]")
        return launcher.run(rest, tool=os.path.basename(rest[0]))
    if argv and argv[0] == "hook":
        return hook.main(argv[1:])
    if argv and argv[0] == "attach-serve":  # suivi d'une session vue par le plugin (lancé par le hook)
        from . import attach
        sid, claude_sid, pid, cwd = argv[1:5]
        return attach.serve(sid, claude_sid, int(pid), cwd)

    p = argparse.ArgumentParser(prog="awaytap", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("ls", help="live sessions and their state")
    sub.add_parser("try", help="practice for one minute with a fake agent (nothing runs)")
    aw = sub.add_parser("away", help="you're leaving: permission requests wait for your wrist until your next prompt")
    aw.add_argument("--off", action="store_true", help="turn away mode off")
    aw.add_argument("--status", action="store_true", help="show whether away mode is on, without changing it")
    s = sub.add_parser("send", help="send text to a session")
    s.add_argument("text")
    s.add_argument("--no-submit", action="store_true", help="type the text without pressing Enter")
    for name, help_text in (("approve", "approve the requested permission"),
                            ("deny", "deny the requested permission"),
                            ("stop", "interrupt the agent")):
        sub.add_parser(name, help=help_text)
    stt = sub.add_parser("status", help="detailed state of the session")
    stt.add_argument("--json", action="store_true")
    lk = sub.add_parser("link", help="connect this Mac to your Awaytap account (metadata sync)")
    lk.add_argument("--no-browser", action="store_true", help="only print the code and the link")
    cn = sub.add_parser("connect", help="connect this Mac and choose its Claude and Codex accounts (opens Awaytap)")
    cn.add_argument("--no-browser", action="store_true", help="only print the code and the link")
    cn.add_argument("--client", choices=("claude_code", "codex", "cli"), default="cli",
                    help="the app asking, shown on the consent page")
    sub.add_parser("unlink", help="delete this Mac's local key (sync stops)")
    pv = sub.add_parser("privacy", help="private projects: exclude from sync or hide names")
    pv.add_argument("action", nargs="?", choices=("show", "exclude", "include", "mask"), default="show")
    pv.add_argument("value", nargs="?", help="project pattern (exclude/include) or on/off (mask)")
    sy = sub.add_parser("sync", help="send metadata to your account")
    sy.add_argument("--watch", action="store_true", help="continuously (used by Awaytap.app)")
    ap = sub.add_parser("app", help="open the Awaytap app (local server)")
    ap.add_argument("--port", type=int, default=47800)
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    wt = sub.add_parser("watch", help="Apple Watch: connect a Watch (CODE) and run the bridge at login")
    wt.add_argument("code", nargs="?", help="the code shown on the Watch")
    wt.add_argument("--port", type=int, default=7779)
    wt.add_argument("--off", action="store_true", help="stop the bridge and remove it from login")
    wt.add_argument("--shortcuts", action="store_true", help="key for the iPhone/Watch shortcuts that work anywhere")
    wt.add_argument("--allow-prompt", action="store_true",
                    help="let the same-Wi-Fi bridge accept typed text (unencrypted: home networks only)")
    dv = sub.add_parser("devices", help="devices that can control this Mac; allow one paired elsewhere")
    dv.add_argument("action", nargs="?", choices=["list", "allow", "forget"], default="list")
    dv.add_argument("selector", nargs="?", help="device id (start of it) or exact name")
    dv.add_argument("--yes", action="store_true", help="allow without asking")
    rm = sub.add_parser("remote", help="local network bridge for the Watch and Shortcuts (key required)")
    rm.add_argument("--port", type=int, default=7779)
    rm.add_argument("--new-key", action="store_true", help="generate a new key (the old one stops working)")
    rm.add_argument("--show-key", action="store_true", help="print the key and exit")
    rm.add_argument("--allow-prompt", action="store_true",
                    help="also accept typed text over the local network (unencrypted: home networks only)")
    ms = sub.add_parser("messages", help="iMessage bridge (prototype, opt-in): control the session from Messages")
    ms.add_argument("action", nargs="?", choices=("status", "enable", "run", "test", "disable"), default="status")
    ms.add_argument("--handle", help="your own phone number or Apple ID email (default: detected)")
    ms.add_argument("--prefix", help="message prefix (default: '@a' or 'away')")
    ms.add_argument("--notify", choices=("after_message", "always", "off"),
                    help="when to text you (default after_message: for 3 h after you last texted)")
    hs = sub.add_parser("history", help="session history")
    hs.add_argument("--json", action="store_true")
    hs.add_argument("--limit", type=int, default=10)
    ru = sub.add_parser("rules", help="Autopilot: interruptions, suggested and active rules (Pro)")
    ru.add_argument("action", nargs="?", choices=("list", "add", "rm"), default="list")
    ru.add_argument("value", nargs="?", help="suggestion number (add) or rule id (rm)")
    ru.add_argument("--json", action="store_true")
    pr = sub.add_parser("pro", help="your plan; start the 14-day Pro trial")
    pr.add_argument("action", nargs="?", choices=("status", "trial"), default="status")
    qu = sub.add_parser("queue", help="task queue (Pro): tasks sent one by one, each when the previous is done")
    qu.add_argument("action", nargs="?", choices=("list", "add", "clear"), default="list")
    qu.add_argument("text", nargs="?", default="")
    qu.add_argument("-s", "--session", default=None)
    qt = sub.add_parser("quiet", help="do not disturb: quiet hours, a pause, escalation after N minutes")
    qt.add_argument("action", nargs="?", choices=("show", "on", "off", "hours", "escalate", "imessage", "calendar", "health", "modes", "guide"), default="show")
    qt.add_argument("value", nargs="?", default="")
    qt.add_argument("--for", dest="for_", default="", help="with `on`: how long, e.g. 90m or 2h (default 1h)")
    fc = sub.add_parser("focus", help="focus session: quiet for N minutes, then a short summary")
    fc.add_argument("value", nargs="?", default="", help="how long (25m, 1h30), or `off` to stop; nothing shows the state")
    lp = sub.add_parser("loop", help="prompt loops (Pro): prompts you repeat, saved once, run with one word")
    lp.add_argument("action", nargs="?", choices=("list", "new", "run", "stop", "rm"), default="list")
    lp.add_argument("name", nargs="?", default="")
    lp.add_argument("prompts", nargs="*")
    lp.add_argument("--rounds", type=int, default=None, help="how many times to go through the prompts (1-10)")
    lp.add_argument("-s", "--session", default=None)
    ng = sub.add_parser("night", help="night shift (Pro): plan a loop for tonight, read the report in the morning")
    ng.add_argument("action", nargs="?", choices=("show", "add", "rm"), default="show")
    ng.add_argument("name", nargs="?", default="", help="loop name (add) or shift id (rm)")
    ng.add_argument("--at", default="02:00", help="start time, e.g. 02:00 (or `now`)")
    ng.add_argument("--every-night", action="store_true", help="plan it again each night")
    sub.add_parser("value", help="what your tokens would cost at API prices (an estimate)")
    bd = sub.add_parser("budget", help="daily budget at API prices: loops and night shifts pause when reached")
    bd.add_argument("amount", nargs="?", default="")
    al = sub.add_parser("alias", help="make `claude` and `codex` start through Awaytap, no new habit to learn")
    al.add_argument("action", nargs="?", choices=("status", "on", "off"), default="status")
    sub.add_parser("tokens", help="tokens spent today, this week, this month: every session and account")
    sub.add_parser("usage", help="limit radar: how much of your Claude 5-hour and weekly windows is used")
    sub.add_parser("statusline")  # status line of `awaytap claude` sessions (usage.py)
    rs = sub.add_parser("resume", help="auto-resume after a usage limit (Pro): on, off, or the text typed")
    rs.add_argument("action", nargs="?", choices=("show", "on", "off", "text"), default="show")
    rs.add_argument("text", nargs="?", default="", help="with `text`: what to type once the limit resets")
    rc = sub.add_parser("recap", help="your week with your agent, as a card to share")
    rc.add_argument("--out", default="", help="where to write the SVG (default: Desktop)")
    t = sub.add_parser("transcribe", help="transcribe a WAV file (JSON output)")
    t.add_argument("wav")
    t.add_argument("--lang", help="language (default: $AWAYTAP_LANG, or auto-detect)")
    sub.add_parser("doctor", help="check the installation")
    sub.add_parser("whisper-server", help="keep Whisper in memory (faster dictation)")
    up = sub.add_parser("update", help="install the latest release (keeps the previous one for --rollback)")
    up.add_argument("--check", action="store_true", help="only say whether a newer release exists")
    up.add_argument("--rollback", action="store_true", help="go back to the version before the last update")
    up.add_argument("--from", dest="source", default="", help=argparse.SUPPRESS)  # the plugin's copy
    up.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    sa = sub.add_parser("setup-app")  # first launch of the downloaded Awaytap.app; not listed
    sa.add_argument("source")
    sub.metavar = "{" + ",".join(c for c in sub.choices if c != "setup-app") + "}"
    un = sub.add_parser("uninstall", help="remove Awaytap from this Mac")
    un.add_argument("--dry-run", action="store_true", help="show what would be removed, change nothing")
    un.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    un.add_argument("--keep-data", action="store_true", help="keep ~/.awaytap (keys, settings, Whisper model)")
    for sp in sub.choices.values():
        if sp.prog.split()[-1] in ("send", "approve", "deny", "stop", "status"):
            sp.add_argument("--session", help="session id (default: the current session)")
    args = p.parse_args(argv)

    if args.command == "ls":
        return cmd_ls()
    if args.command == "try":
        return cmd_try()
    if args.command == "away":
        return cmd_away(args.off, args.status)
    if args.command == "send":
        return cmd_send(args.text, args.session, not args.no_submit)
    if args.command in ("approve", "deny", "stop"):
        return cmd_action(args.command, args.session)
    if args.command == "status":
        return cmd_status(args.session, args.json)
    if args.command == "history":
        return cmd_history(args.json, args.limit)
    if args.command == "rules":
        return cmd_rules(args.action, args.value, args.json)
    if args.command == "pro":
        return cmd_pro(args.action)
    if args.command == "queue":
        return cmd_queue(args.action, args.text, args.session)
    if args.command == "loop":
        return cmd_loop(args)
    if args.command == "night":
        return cmd_night(args)
    if args.command == "value":
        from . import value
        print(value.describe())
        return 0
    if args.command == "budget":
        return cmd_budget(args.amount)
    if args.command == "alias":
        return cmd_alias(args.action)
    if args.command == "tokens":
        from . import tokens
        print(tokens.describe())
        return 0
    if args.command == "quiet":
        return cmd_quiet(args)
    if args.command == "focus":
        return cmd_focus(args)
    if args.command == "usage":
        from . import usage
        print(usage.describe())
        return 0
    if args.command == "statusline":
        from . import usage
        sys.stdout.write(usage.statusline_main(sys.stdin.read()))
        return 0
    if args.command == "resume":
        return cmd_resume(args.action, args.text)
    if args.command == "recap":
        return cmd_recap(args.out)
    if args.command in ("link", "connect", "unlink", "sync"):
        return cmd_cloud(args)
    if args.command == "privacy":
        return cmd_privacy(args)
    if args.command == "watch":
        if args.shortcuts and not args.off:
            return cmd_watch_shortcuts(args.port)
        if args.code and not args.off:
            return cmd_watch_pair(args.code, args.port)
        return cmd_watch(args.off, args.port, allow_prompt=args.allow_prompt)
    if args.command == "devices":
        return cmd_devices(args.action, args.selector, args.yes)
    if args.command == "remote":
        from . import remote
        if args.show_key:
            print(remote.load_key(args.new_key))
            return 0
        return remote.serve(args.port, rotate=args.new_key, allow_prompt=args.allow_prompt)
    if args.command == "messages":
        from . import messages
        return messages.main(args)
    if args.command == "app":
        from . import server
        return server.serve(args.port, open_browser=not args.no_open)
    if args.command == "whisper-server":
        try:
            argv_ws = transcribe.server_argv()
        except transcribe.TranscribeError as e:
            return _fail(e)
        return _run_tied(argv_ws)
    if args.command == "transcribe":
        return cmd_transcribe(args.wav, args.lang)
    if args.command == "uninstall":
        return cmd_uninstall(args.dry_run, args.yes, args.keep_data)
    if args.command == "setup-app":
        return cmd_setup_app(args.source)
    if args.command == "update":
        return cmd_update(args.check, args.rollback, args.source, args.background)
    return cmd_doctor()


if __name__ == "__main__":
    sys.exit(main())
