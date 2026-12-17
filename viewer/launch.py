"""Start-up checks for ``python -m viewer``: what to do when the port is taken.

A running server keeps the code it started with, so after an update the
desktop shortcut used to fail to bind (the old viewer still held the port)
and then open the browser on the OLD server anyway. Now, before binding:

- the port is free: start as usual;
- an up-to-date viewer holds it (same code fingerprint): open the browser on
  it and exit;
- an older (or otherwise different) viewer holds it: offer to stop it and
  start this one (``--replace`` does it without asking);
- another program holds it: say so and exit with an error.

``code_fingerprint`` is also reported by ``/api/config`` as ``build``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

PACKAGE_DIR = Path(__file__).resolve().parent
_FINGERPRINT: Optional[str] = None


def code_fingerprint() -> str:
    """12-hex sha1 of the viewer's own code (server .py files and static files), line endings ignored."""
    global _FINGERPRINT
    if _FINGERPRINT is None:
        h = hashlib.sha1()
        files = [p for p in PACKAGE_DIR.rglob("*") if p.is_file()
                 and (p.suffix == ".py" or PACKAGE_DIR / "static" in p.parents)
                 and "tests" not in p.relative_to(PACKAGE_DIR).parts and "__pycache__" not in p.parts]
        for p in sorted(files, key=lambda q: q.relative_to(PACKAGE_DIR).as_posix()):
            h.update(p.relative_to(PACKAGE_DIR).as_posix().encode())
            h.update(p.read_bytes().replace(b"\r\n", b"\n"))
        _FINGERPRINT = h.hexdigest()[:12]
    return _FINGERPRINT


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host if host not in ("0.0.0.0", "") else "127.0.0.1", port)) == 0


def probe_viewer(host: str, port: int, timeout: float = 3.0) -> Optional[dict]:
    """The /api/config of a viewer listening there, or None when it is not a viewer."""
    h = host if host not in ("0.0.0.0", "") else "127.0.0.1"
    try:
        with urllib.request.urlopen(f"http://{h}:{port}/api/config", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and "roots" in data and "version" in data else None


def listener_pid(port: int) -> Optional[int]:
    """PID listening on ``port`` (Windows netstat; None elsewhere or when not found)."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=15).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
            try:
                return int(parts[4])
            except ValueError:
                pass
    return None


def _processes() -> List[dict]:
    cmd = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine "
           "| ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=60).stdout
    data = json.loads(out or "[]")
    return data if isinstance(data, list) else [data]


def viewer_process_root(pid: int, procs: List[dict]) -> int:
    """Walk up from the listening process through its viewer launchers (venv python, run_viewer.bat's cmd)
    so stopping it also closes the window it runs in; never past this process's own ancestors."""
    by_pid = {p.get("ProcessId"): p for p in procs}
    mine, cur = set(), os.getpid()
    while cur in by_pid and cur not in mine:
        mine.add(cur)
        cur = by_pid[cur].get("ParentProcessId")
    root, cur = pid, by_pid.get(pid)
    while cur:
        parent = by_pid.get(cur.get("ParentProcessId"))
        if not parent or parent.get("ProcessId") in mine:
            break
        name = (parent.get("Name") or "").lower()
        cmdline = (parent.get("CommandLine") or "").lower()
        if (name.startswith("python") and "-m viewer" in cmdline) or (name == "cmd.exe" and "run_viewer" in cmdline):
            root, cur = parent["ProcessId"], parent
        else:
            break
    return root


def stop_viewer(pid: int) -> None:
    """Stop the viewer process ``pid`` and the launcher window it runs in (Windows)."""
    root = pid
    try:
        root = viewer_process_root(pid, _processes())
    except Exception:
        pass
    subprocess.run(["taskkill", "/PID", str(root), "/T", "/F"], capture_output=True, text=True, timeout=30)


def wait_port_free(host: str, port: int, seconds: float = 15.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if not port_in_use(host, port):
            return True
        time.sleep(0.3)
    return not port_in_use(host, port)


def resolve_port_conflict(host: str, port: int, *, replace: bool, open_url) -> Optional[int]:
    """None: go on and start. An int: exit with that code (0 = an up-to-date viewer was opened)."""
    if not port_in_use(host, port):
        return None
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/"
    info = probe_viewer(host, port)
    if info is None:
        print(f"Port {port} is in use by another program (not a NetCDF viewer). "
              f"Close it, or start the viewer on another port: run_viewer.bat --port {port + 1}")
        return 1
    if info.get("build") == code_fingerprint() and not replace:
        print(f"The viewer is already running on {url} with this version: opening it.")
        open_url(url)
        return 0
    pid = listener_pid(port)
    who = f"process {pid}" if pid else "unknown process"
    print(f"A viewer from a different version is still running on {url} ({who}).")
    print("It keeps the code it started with, so the page would show the old version.")
    if not replace:
        if not sys.stdin or not sys.stdin.isatty():
            print("Close its window (or start with --replace) and start the viewer again.")
            return 1
        try:
            answer = input("Stop it and start the updated viewer? [Y/n] ").strip().lower()
        except EOFError:
            answer = "n"
        if answer not in ("", "y", "yes"):
            print("Left it running. Close its window and start the viewer again to update.")
            return 1
    if pid is None:
        print("Cannot find its process: close its window and start the viewer again.")
        return 1
    stop_viewer(pid)
    if not wait_port_free(host, port):
        print(f"Port {port} is still in use: close the old viewer's window and try again.")
        return 1
    print("Stopped the old viewer.")
    return None
