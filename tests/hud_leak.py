"""Find `ringer.py hud` processes from this checkout that a test run left alive.

A test that reaches ensure_hud_running without RINGER_NO_HUD=1 spawns a
detached HUD that outlives the suite. Take a snapshot before the tests, then
call stop_leaked_huds() after them: it stops only the HUDs that appeared in
between and fails, so a leak is never silent.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

HUD_SCRIPT = str(Path(__file__).resolve().parents[1] / "ringer.py")
# Windows has no ps; callers skip the check there and say so.
SUPPORTED = os.name == "posix"


def checkout_hud_pids() -> frozenset[int]:
    """Return the pids of live `<checkout>/ringer.py ... hud` processes.

    Never passes blind: a missing or failing ps, or an empty listing (ps always
    lists itself), raises instead of reporting no HUDs.
    """
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "args="],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("the HUD leak check needs `ps`, which is not installed") from exc
    if result.returncode != 0:
        raise RuntimeError(f"`ps` failed with exit {result.returncode}: {result.stderr.strip()}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("`ps` listed no processes, so the HUD leak check cannot run")
    pids: set[int] = set()
    for line in lines:
        pid_text, _, args = line.partition(" ")
        marker = args.find(HUD_SCRIPT + " ")
        if marker < 0 or "hud" not in args[marker + len(HUD_SCRIPT):].split():
            continue
        pids.add(int(pid_text))
    return frozenset(pids)


def stop_leaked_huds(before: frozenset[int]) -> None:
    """Stop each checkout HUD that started after `before`, then fail naming them."""
    leaked = sorted(checkout_hud_pids() - before)
    if not leaked:
        return
    for pid in leaked:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
    deadline = time.monotonic() + 3
    for pid in leaked:
        while time.monotonic() < deadline and pid in checkout_hud_pids():
            time.sleep(0.05)
        if pid in checkout_hud_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    raise AssertionError(
        f"tests left {len(leaked)} `ringer.py hud` process(es) running (pids {leaked}); "
        "they were stopped. Set RINGER_NO_HUD=1 for code paths that reach ensure_hud_running."
    )
