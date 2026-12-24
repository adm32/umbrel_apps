"""A hostile video or a poisoned yt-dlp update must not get out of the downloader."""
import asyncio
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import unittest

import tests  # noqa: F401

from vitals import config, downloader as D, sandbox
from vitals.util import Job

EVIL = r"""
import json, os, socket, sys
out = {}
def tell(name, fn):
    try: out[name] = fn()
    except Exception as e: out[name] = "refused: " + type(e).__name__
host, data, sock, lib, victim_pid = sys.argv[1:6]
tell("uid", lambda: [os.getuid(), os.geteuid(), os.getgid(), os.getgroups()])
tell("become root", lambda: (os.setuid(0), "ROOT")[1])
tell("host files", lambda: os.listdir(host))
tell("host secret", lambda: open(host + "/secret.txt").read())
tell("vitals data", lambda: os.listdir(data))
tell("vitals password", lambda: open(data + "/auth.json").read())
def docker():
    s = socket.socket(socket.AF_UNIX); s.connect(sock); return "CONNECTED"
tell("docker", docker)
tell("processes", lambda: sorted(p for p in os.listdir("/proc") if p.isdigit()))
tell("kill others", lambda: (os.kill(int(victim_pid), 9), "KILLED")[1])
tell("change yt-dlp", lambda: (open(lib + "/evil.py", "w").write("x"), "WRITTEN")[1])
tell("write to /app or /etc", lambda: (open("/etc/evil", "w").write("x"), "WRITTEN")[1])
tell("caps", lambda: [l.split()[1] for l in open("/proc/self/status") if l.startswith(("CapEff", "CapPrm", "CapBnd", "NoNewPrivs"))])
tell("environment", lambda: sorted(os.environ))
tell("own folder", lambda: (open("ok.txt", "w").write("x"), "WRITTEN")[1])
print(json.dumps(out))
"""


@unittest.skipUnless(sandbox.level() == "full", "needs root and mount namespaces")
class Sandbox(unittest.TestCase):
    def test_nothing_to_reach_from_inside(self):
        host = config.HOST or tempfile.mkdtemp()
        os.makedirs(host, exist_ok=True)
        for d in (tests.ROOT, host, str(config.DATA)):
            os.chmod(d, 0o755)  # so only the sandbox keeps it out, not the folder's rights
        with open(host + "/secret.txt", "w") as f:
            f.write("readable by everyone on the host")
        with open(config.DATA / "auth.json", "w") as f:
            f.write("secret")
        os.chmod(config.DATA / "auth.json", 0o644)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(config.DOCKER_SOCK)
        os.chmod(config.DOCKER_SOCK, 0o777)
        srv.listen()
        victim = subprocess.Popen(["sleep", "60"])
        os.environ["VITALS_SECRET"] = "x"
        try:
            rc, out, err = asyncio.run(D.run_inside([sys.executable, "-c", EVIL, host, str(config.DATA), config.DOCKER_SOCK,
                                                     sandbox.lib_dir(), str(victim.pid)], 30))
            self.assertEqual(rc, 0, err)
            r = json.loads(out)
            self.assertEqual(r["uid"], [sandbox.UID] * 3 + [[]])
            self.assertEqual(r["host files"], [])
            self.assertEqual(r["vitals data"], [])
            for k in ("become root", "host secret", "vitals password", "docker", "kill others", "change yt-dlp", "write to /app or /etc"):
                self.assertTrue(str(r[k]).startswith("refused"), f"{k}: {r[k]}")
            self.assertLessEqual(len(r["processes"]), 3, r["processes"])
            self.assertEqual(r["caps"], ["0" * 16] * 3 + ["1"])
            self.assertNotIn("VITALS_SECRET", r["environment"])
            self.assertEqual(r["own folder"], "WRITTEN")
            self.assertIsNone(victim.poll())
            self.assertTrue(os.path.exists(host + "/secret.txt"), "the server itself still sees its files")
        finally:
            victim.kill()
            victim.wait()
            srv.close()
            os.unlink(config.DOCKER_SOCK)
            os.unlink(config.DATA / "auth.json")

    def test_update_may_write_only_the_library(self):
        code = "import sys; open(sys.argv[1] + '/new.py', 'w').write('x = 1')"
        rc, _, err = asyncio.run(D.run_inside([sys.executable, "-c", code, sandbox.lib_dir()], 30, writable_lib=True))
        self.assertEqual(rc, 0, err)
        rc, out, err = asyncio.run(D.run_inside([sys.executable, "-c", "import new; print(new.x)"], 30))
        self.assertEqual((rc, out.strip()), (0, "1"), err)
        os.unlink(sandbox.LIB + "/new.py")

    def test_cancel_stops_everything_inside(self):
        nap = str(40000 + os.getpid())

        async def go():
            work = sandbox.new_work()
            p = await asyncio.create_subprocess_exec(*sandbox.command(["sleep", nap], work), env=sandbox.env(work))
            await asyncio.sleep(0.7)
            p.kill()
            await p.wait()
            await asyncio.sleep(0.3)
        asyncio.run(go())
        left = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout.splitlines()
        self.assertFalse("sleep " + nap in left, "the job went on after Cancel")


class TakeOut(unittest.TestCase):
    def test_only_a_plain_file_leaves(self):
        dest = tempfile.mkdtemp()
        secret = os.path.join(tempfile.mkdtemp(), "secret")
        with open(secret, "w") as f:
            f.write("secret")
        work = sandbox.new_work()
        os.symlink(secret, work + "/song.mp3")
        os.mkfifo(work + "/pipe.mp3")
        os.mkdir(work + "/dir.mp3")
        for bad in ("song.mp3", "pipe.mp3", "dir.mp3", "../../auth.json", "", ".hidden", secret):
            with self.assertRaises(RuntimeError, msg=bad):
                sandbox.take_out(work, bad, dest)
        self.assertEqual(os.listdir(dest), [])
        with open(work + "/real.mp3", "w") as f:
            f.write("music")
        p = sandbox.take_out(work, "/run/ytdl/work/real.mp3", dest)
        self.assertEqual((p, pathlib.Path(p).read_text()), (dest + "/real.mp3", "music"))


if __name__ == "__main__":
    unittest.main()
