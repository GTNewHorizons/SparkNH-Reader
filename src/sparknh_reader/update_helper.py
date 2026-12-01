"""Runs an update once the app has exited: `python -I update_helper.py JOB.json`. Standard library only.

update.start_helper() copies this file out of the reader's environment, since the update replaces that environment,
and writes the job: the process to wait for, the uv command, what to start afterwards, and where the log and the
result go. The app reads the result at its next start.
"""

import json
import subprocess
import sys
import time

WINDOWS = sys.platform == "win32"


def _alive(pid: int) -> bool:
    if WINDOWS:
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE, QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel.CloseHandle(handle)
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # Linux: an exited process its parent hasn't reaped yet (a zombie) still answers, but it's done
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rpartition(")")[2].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def main(job_path: str) -> int:
    with open(job_path, encoding="utf-8") as f:
        job = json.load(f)
    deadline = time.monotonic() + 120
    while _alive(job["pid"]) and time.monotonic() < deadline:
        time.sleep(0.25)
    time.sleep(0.5)  # the last handles to the environment's files close just after the process
    flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
    with open(job["log"], "w", encoding="utf-8") as log:
        log.write("$ " + " ".join(job["command"]) + "\n")
        log.flush()
        try:
            code = subprocess.call(job["command"], stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
        except OSError as e:
            log.write(f"could not run it: {e}\n")
            code = -1
    with open(job["result"], "w", encoding="utf-8") as f:
        json.dump({"code": code, "log": job["log"]}, f)
    if job.get("restart"):
        import os

        env = {**os.environ, **job.get("restart_env", {})}  # the windowless start on Windows: see shortcut.py
        try:
            subprocess.Popen(
                job["restart"], close_fds=True, creationflags=flags, start_new_session=not WINDOWS, env=env
            )
        except OSError:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
