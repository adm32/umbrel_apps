"""Runs the video downloader where it can't touch the server.

yt-dlp, ffmpeg and Deno read whatever a website sends them, and yt-dlp is updated from the internet by
itself. Vitals is a privileged container, so a bad video or a poisoned update could take the whole
Umbrel. So all of it runs as a user that owns nothing, without any privilege, and without seeing
/host, /data, the Docker socket or other processes. It only gets two folders:

    /run/ytdl/lib    the updated yt-dlp (read-only while downloading)
    /run/ytdl/work   an empty folder for this one job

LEVEL is "full", or "user" where a new mount namespace isn't allowed (only the separate user is left),
or "none" where Vitals isn't root (a computer used for development).
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional

from . import config

UID = 7468                       # nobody else on the Umbrel uses it
BASE = config.DATA / "ytdl"
LIB = str(BASE / "lib")
IN = "/run/ytdl"
PRIVS = ["setpriv", f"--reuid={UID}", f"--regid={UID}", "--clear-groups", "--no-new-privs",
         "--inh-caps=-all", "--bounding-set=-all", "--pdeathsig=KILL", "--"]  # dies with unshare, e.g. on Cancel
SPACE = ["unshare", "--mount", "--pid", "--fork", "--kill-child", "--mount-proc", "--"]
SETUP = r'''set -e
mount --bind "$1" /run/ytdl/lib
if [ "$3" = ro ]; then mount -o remount,bind,ro /run/ytdl/lib; fi
mount --bind "$2" /run/ytdl/work
for d in "$4" "$5"; do if [ -d "$d" ] && [ "$d" != / ]; then mount -t tmpfs -o size=4k,mode=755 none "$d"; fi; done
if [ -e "$6" ]; then mount --bind /dev/null "$6"; fi
shift 6
cd /run/ytdl/work
exec "$@"
'''
_level: Optional[str] = None


def _setup(lib: str, work: str, writable: bool) -> List[str]:
    return ["sh", "-c", SETUP, "ytdl", lib, work, "rw" if writable else "ro",
            config.HOST or "/nothing", str(config.DATA), config.DOCKER_SOCK]


def level() -> str:
    global _level
    if _level is None:
        _level = "none"
        if config.IS_LINUX and os.geteuid() == 0 and shutil.which("setpriv"):
            _level = "user"
            prepare()
            work = new_work()
            try:
                if subprocess.run(SPACE + _setup(LIB, work, False) + PRIVS + ["true"], capture_output=True, timeout=20).returncode == 0:
                    _level = "full"
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                shutil.rmtree(work, ignore_errors=True)
    return _level


def prepare() -> None:
    os.makedirs(LIB, exist_ok=True)
    if os.geteuid() == 0:
        os.chown(LIB, UID, UID)
        for d in ("lib", "work"):
            os.makedirs(f"{IN}/{d}", exist_ok=True)


def new_work() -> str:
    os.makedirs(BASE, exist_ok=True)
    work = tempfile.mkdtemp(prefix="work-", dir=str(BASE))
    if os.geteuid() == 0:
        os.chown(work, UID, UID)
    return work


def lib_dir() -> str:
    return f"{IN}/lib" if level() == "full" else LIB


def work_dir(work: str) -> str:
    """The job's folder as the program inside sees it."""
    return f"{IN}/work" if level() == "full" else work


def command(cmd: List[str], work: str, writable_lib: bool = False) -> List[str]:
    if level() == "full":
        return SPACE + _setup(LIB, work, writable_lib) + PRIVS + cmd
    return PRIVS + cmd if level() == "user" else cmd


def env(work: str) -> Dict[str, str]:
    """Nothing of Vitals' own environment goes in."""
    home = work_dir(work)
    e = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8", "HOME": home, "TMPDIR": home,
         "XDG_CACHE_HOME": home + "/.cache", "DENO_DIR": home + "/.deno", "DENO_NO_UPDATE_CHECK": "1",
         "PYTHONPATH": lib_dir(), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE"):
        if os.environ.get(k):
            e[k] = os.environ[k]
    return e


def take_out(work: str, name: str, dest_dir: str) -> str:
    """Copies a finished file out of the job's folder. The program inside may have made anything there,
    so only a plain file with a plain name counts, and links are not followed."""
    name = os.path.basename(name)
    if not name or name.startswith("."):
        raise RuntimeError("The download made no file")
    folder = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as e:
        raise RuntimeError("The download made no file") from e
    finally:
        os.close(folder)
    dest = os.path.join(dest_dir, name)
    tmp = os.path.join(dest_dir, "." + os.path.basename(work) + ".part")
    try:
        if not stat.S_ISREG(os.fstat(src).st_mode):
            raise RuntimeError("The download made no file")
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o664)
        with os.fdopen(out, "wb") as w, os.fdopen(os.dup(src), "rb") as r:
            shutil.copyfileobj(r, w, 1 << 20)
        os.replace(tmp, dest)
    finally:
        os.close(src)
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return dest


def python() -> str:
    return sys.executable
