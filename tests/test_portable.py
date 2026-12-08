"""Portable tests: Linux only, no Windows, no browser, no GPU. Safe for CI.

Run: python3 -m unittest -v tests.test_portable   (each test class uses its own temporary state, config and bin dir)
"""
from __future__ import annotations

import base64
import importlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_TMP = tempfile.TemporaryDirectory(prefix="sg-portable-")
TMP = Path(_TMP.name)
os.environ.update(SG_STATE=str(TMP / "state"), SG_CONFIG=str(TMP / "guardian.toml"), SG_SERVICE="sg-portable-test",
                  SG_BIN_DIR=str(TMP / "bin"))
sys.path.insert(0, str(ROOT))
(TMP / "guardian.toml").write_text((ROOT / "config" / "guardian.example.toml").read_text())

from sg import core, gpulock, procs, scheduler, storage, web, winbridge as wb  # noqa: E402
from sg.daemon import Pressure  # noqa: E402

SGUARD = [sys.executable, str(ROOT / "bin" / "sguard")]


def write_config(extra: str = "", **sub):
    s = (ROOT / "config" / "guardian.example.toml").read_text()
    for k, v in sub.items():
        s = s.replace(k, v)
    Path(os.environ["SG_CONFIG"]).write_text(s + "\n" + textwrap.dedent(extra))
    core.cfg(reload=True)


def tearDownModule():
    _TMP.cleanup()


class T1Config(unittest.TestCase):
    def setUp(self):
        write_config()

    def test_safe_defaults(self):
        c = core.cfg()
        self.assertTrue(c["guardian"]["dry_run"])
        self.assertFalse(c["guardian"]["kill_legacy_browsers"])
        self.assertEqual(c["studios"], {})
        self.assertEqual(c["browser"]["legacy_profiles"], [])
        self.assertEqual(c["remote"]["glances_url"], "")

    def test_minimal_config_gets_defaults(self):
        Path(os.environ["SG_CONFIG"]).write_text("[guardian]\ndashboard_port = 9999\n")
        c = core.cfg(reload=True)
        self.assertEqual(c["guardian"]["dashboard_port"], 9999)
        self.assertTrue(c["guardian"]["dry_run"])
        self.assertEqual(c["scheduler"]["wsl_reserve_mb"], 1500)
        self.assertEqual(c["modes"]["performance"]["max_heavy"], 1)

    def test_legacy_oracle_section_maps_to_remote(self):
        Path(os.environ["SG_CONFIG"]).write_text('[oracle]\nglances_url = "http://127.0.0.1:9"\n')
        self.assertEqual(core.cfg(reload=True)["remote"]["glances_url"], "http://127.0.0.1:9")

    def test_no_private_values_in_repository(self):
        """Release hygiene: no personal paths, hostnames or private tools in shipped text files."""
        bad = ["/home/user", "C:\\Users\\MSI", "MSI\\AppData", "tail7ba0c9", "studio-cloud-server", "gpu-lock run",
               "DeenSnippets", "Muhsineen", "Abdulrahman", "Mukhbitoon", "MishSaysWhat", "CareerOS", "Ubuntu-24.04"]
        hits = []
        for p in ROOT.rglob("*"):
            if p.is_dir() or ".git" in p.parts or p.suffix in (".png", ".zip", ".pyc") or p.name == "test_portable.py":
                continue
            text = p.read_text(errors="replace")
            hits += [f"{p.relative_to(ROOT)}: {b}" for b in bad if b in text]
        self.assertEqual(hits, [])


class T2GpuLock(unittest.TestCase):
    def setUp(self):
        write_config()

    def _holder(self, seconds: float, extra: str = "") -> subprocess.Popen:
        code = (f"import sys,time; sys.path.insert(0,{str(ROOT)!r}); from sg import gpulock\n"
                f"lk = gpulock.acquire('test', 'hold'{extra})\nprint('held', flush=True); time.sleep({seconds})")
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=os.environ)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline().strip(), "held")
        return p

    def test_exclusive_and_released_on_sigkill(self):
        p = self._holder(300)
        try:
            st = gpulock.status()
            self.assertTrue(st["locked"])
            self.assertEqual(st["holder"]["pid"], p.pid)
            with self.assertRaises(TimeoutError):
                gpulock.acquire("me", "t", timeout_s=0.5)
            p.kill()
            p.wait()
            t0 = time.time()
            lk = gpulock.acquire("me", "t", timeout_s=5)
            self.assertLess(time.time() - t0, 1, "lock not released by the kernel after SIGKILL")
            lk.release()
            self.assertFalse(gpulock.status()["locked"])
        finally:
            p.kill()

    def test_wait_reports_holder_and_acquires_after_release(self):
        p = self._holder(2)
        msgs = []
        t0 = time.time()
        lk = gpulock.acquire("me", "t", timeout_s=30, on_wait=msgs.append)
        lk.release()
        self.assertGreater(time.time() - t0, 0.5)
        self.assertTrue(msgs and "test" in msgs[0], msgs)
        p.wait()

    def test_cli_run_inherits_lock_to_child_until_child_ends(self):
        """`sguard gpu run` wrapper killed: the job keeps the lock (it still uses the GPU), released when it ends."""
        w = subprocess.Popen(SGUARD + ["gpu", "run", "--owner", "t", "--", "sleep", "3"], env=os.environ,
                             start_new_session=True)
        deadline = time.time() + 10
        while time.time() < deadline and not gpulock.status()["locked"]:
            time.sleep(0.1)
        self.assertTrue(gpulock.status()["locked"])
        w.send_signal(signal.SIGKILL)     # wrapper dies; `sleep 3` (same session) keeps running
        w.wait()
        time.sleep(0.3)
        self.assertTrue(gpulock.status()["locked"], "lock dropped while the GPU job was still running")
        lk = gpulock.acquire("me", "t", timeout_s=10)
        lk.release()

    def test_extra_lock_files_joined_and_missing_dirs_skipped(self):
        other = TMP / "other-tool" / "gpu.lock"
        other.parent.mkdir(exist_ok=True)
        write_config(**{'extra_lock_files = []':
                                         f'extra_lock_files = ["{other}", "{TMP}/not-installed/x.lock"]'})
        import fcntl
        fd = os.open(other, os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with self.assertRaises(TimeoutError):
                gpulock.acquire("me", "t", timeout_s=0.3)
        finally:
            os.close(fd)
        lk = gpulock.acquire("me", "t", timeout_s=2)
        self.assertEqual(len(lk.fds), 2)
        self.assertFalse((TMP / "not-installed").exists(), "foreign lock directory must not be created")
        lk.release()


class T3Scheduler(unittest.TestCase):
    def setUp(self):
        write_config()
        con = core.db()
        con.execute("DELETE FROM jobs")
        core.set_setting(con, "paused", False)
        core.set_setting(con, "mode_override", None)
        core.set_setting(con, "latest", None)

    def _bg(self, *args, cmd=("true",)):
        return subprocess.Popen(SGUARD + ["run", "--quiet", *args, "--", *cmd], env=os.environ)

    def test_gpu_jobs_serialised(self):
        log = TMP / "gpu.log"
        log.write_text("")
        script = f"echo start $(date +%s.%N) >> {log}; sleep 2; echo end $(date +%s.%N) >> {log}"
        core.set_setting(core.db(), "mode_override", "balanced")   # max_heavy=2: only the GPU lock serialises
        a = self._bg("--studio", "t", "--type", "transcribe", "--gpu", cmd=("bash", "-c", script))
        time.sleep(0.5)
        b = self._bg("--studio", "t", "--type", "transcribe", "--gpu", cmd=("bash", "-c", script))
        self.assertEqual(a.wait(60), 0)
        self.assertEqual(b.wait(60), 0)
        ev = [x.split() for x in log.read_text().splitlines()]
        self.assertEqual([e[0] for e in ev], ["start", "end", "start", "end"], ev)
        self.assertFalse(gpulock.status()["locked"])

    def test_low_memory_holds_then_admits(self):
        write_config(**{"wsl_reserve_mb = 1500": "wsl_reserve_mb = 100000000"})
        p = self._bg("--studio", "t", "--type", "render", "--ram-mb", "500")
        time.sleep(6)
        con = core.db()
        j = con.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 1").fetchone()
        self.assertEqual(j["status"], "queued")
        self.assertIn("WSL room", j["wait_reason"])
        write_config()
        self.assertEqual(p.wait(30), 0)

    def test_pause_holds_heavy_not_light(self):
        con = core.db()
        core.set_setting(con, "paused", True)
        heavy = self._bg("--studio", "t", "--type", "render", "--ram-mb", "100")
        light = self._bg("--studio", "t", "--type", "upload")
        self.assertEqual(light.wait(20), 0)
        time.sleep(6)
        self.assertIsNone(heavy.poll())
        core.set_setting(con, "paused", False)
        self.assertEqual(heavy.wait(20), 0)

    def test_job_timeout_kills_whole_group_and_releases_gpu(self):
        marker = TMP / "child.pid"
        p = self._bg("--studio", "t", "--type", "render", "--gpu", "--timeout", "2",
                     cmd=("bash", "-c", f"sleep 300 & echo $! > {marker}; wait"))
        self.assertEqual(p.wait(40), 124)
        child = int(marker.read_text())
        time.sleep(0.5)
        self.assertFalse(procs.alive(child), "grandchild survived the job timeout")
        self.assertFalse(gpulock.status()["locked"])
        st = core.db().execute("SELECT status FROM jobs ORDER BY created DESC LIMIT 1").fetchone()[0]
        self.assertEqual(st, "timeout")

    def test_missing_command_fails_cleanly(self):
        p = self._bg("--studio", "t", "--type", "render", "--gpu", cmd=("/nonexistent/cmd",))
        self.assertEqual(p.wait(30), 127)
        self.assertFalse(gpulock.status()["locked"])

    def test_vram_budget_uses_measured_total(self):
        con = core.db()
        row = {"id": "x", "type": "transcribe", "ram_mb": 0, "vram_mb": 3000, "priority": 5, "created": time.time()}
        ok, why = scheduler.admit(con, row, {"wsl_avail_mb": 10**6, "vram_used_mb": 1500, "vram_total_mb": 4096})
        self.assertFalse(ok)
        self.assertIn("VRAM", why)
        ok, _ = scheduler.admit(con, row, {"wsl_avail_mb": 10**6, "vram_used_mb": 500, "vram_total_mb": 4096})
        self.assertTrue(ok)


class T4Pressure(unittest.TestCase):
    def test_hysteresis(self):
        write_config()
        p = Pressure()
        good, low, crit = ({"wsl_avail_mb": 6000, "win_avail_mb": w} for w in (3000, 1000, 400))
        levels = []
        for m in [low, low, good, low, good, good, good, crit, crit, low, low, low, good, good, good]:
            p.update(dict(m))
            levels.append(p.level)
        self.assertEqual(levels[0], "normal")
        self.assertEqual(levels[1], "constrained")
        self.assertEqual(levels[3], "constrained")
        self.assertEqual(levels[6], "normal")
        self.assertEqual(levels[8], "critical")
        self.assertEqual(levels[11], "constrained")
        self.assertEqual(levels[14], "normal")

    def test_linux_only_pressure(self):
        write_config()
        p = Pressure()
        for _ in range(2):
            p.update({"wsl_avail_mb": 500})
        self.assertEqual(p.level, "critical")


class T5Safety(unittest.TestCase):
    def setUp(self):
        write_config()

    def test_retention_protection(self):
        ret = TMP / "ret"
        write_config(f'[[retention]]\nname = "t"\npath = "{ret}"\nmax_age_days = 1\naction = "delete"\n',
                     **{"delete_roots = []": f'delete_roots = ["{ret}"]'})
        (ret / "old").mkdir(parents=True, exist_ok=True)
        (ret / "exports").mkdir(exist_ok=True)
        (ret / "x.db").write_text("db")
        old = time.time() - 3 * 86400
        for n in ("old", "exports", "x.db"):
            os.utime(ret / n, (old, old))
        res = [r for r in storage.run_retention(core.db(), dry_run=False) if r["rule"] == "t"][0]
        self.assertFalse((ret / "old").exists())
        self.assertTrue((ret / "exports").exists())
        self.assertTrue((ret / "x.db").exists())
        self.assertEqual(res["refused"], 2)

    def test_dry_run_deletes_nothing(self):
        ret = TMP / "ret2"
        write_config(f'[[retention]]\nname = "t2"\npath = "{ret}"\nmax_age_days = 1\naction = "delete"\n',
                     **{"delete_roots = []": f'delete_roots = ["{ret}"]'})
        (ret / "old").mkdir(parents=True, exist_ok=True)
        old = time.time() - 3 * 86400
        os.utime(ret / "old", (old, old))
        storage.run_retention(core.db(), dry_run=True)
        self.assertTrue((ret / "old").exists())

    def test_refuses_outside_roots_and_shallow_roots(self):
        write_config(**{"delete_roots = []": 'delete_roots = ["/", "/home", "/tmp/x/../"]'})
        self.assertFalse(storage.deletable(Path("/etc/passwd"))[0])
        self.assertFalse(storage.deletable(Path("/home/someone/file"))[0])

    def test_guarded_kill_refuses_user_apps(self):
        calls = []
        with mock.patch.object(wb, "process_cmdline", return_value=("brave.exe", "brave.exe --headless")), \
                mock.patch.object(wb.subprocess, "run", side_effect=lambda *a, **k: calls.append(a)):
            self.assertTrue(wb.kill_tree_guarded(1, ["--headless"], ("brave.exe",)).startswith("refused"))
        with mock.patch.object(wb, "process_cmdline", return_value=("chrome.exe", "chrome.exe --profile-directory=Default")), \
                mock.patch.object(wb.subprocess, "run", side_effect=lambda *a, **k: calls.append(a)):
            self.assertTrue(wb.kill_tree_guarded(1, ["--headless"], ("chrome.exe",)).startswith("refused"))
        self.assertEqual(calls, [])

    def test_redaction(self):
        write_config(**{"redact_commands = false": "redact_commands = true"})
        out = web._redact([{"cmd": "/home/alice/app/.venv/bin/python /home/alice/app/run.py --secret x",
                            "msg": "pid 3 at C:\\Users\\alice\\x.exe failed"}])[0]
        self.assertNotIn("alice", json.dumps(out))

    def test_studio_start_uses_own_scope_under_systemd(self):
        s = {"ctl": "ctl.sh", "path": "/x", "memory_max": "4G"}
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "abc"}), mock.patch.object(web.shutil, "which",
                                                                                      return_value="/usr/bin/systemd-run"):
            cmd = web.studio_command("app", s, "start")
            self.assertEqual(cmd[:3], ["systemd-run", "--user", "--scope"])
            self.assertIn("--property=MemoryMax=4G", cmd)
            self.assertEqual(cmd[-3:], ["bash", "ctl.sh", "start"])
            self.assertEqual(web.studio_command("app", s, "stop"), ["bash", "ctl.sh", "stop"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INVOCATION_ID", None)
            self.assertEqual(web.studio_command("app", s, "start"), ["bash", "ctl.sh", "start"])


class T6Windows(unittest.TestCase):
    """Pure functions of the Windows bridge (no Windows needed)."""

    def test_paths(self):
        with mock.patch.object(wb, "_wslpath", return_value=None):
            self.assertEqual(str(wb.to_wsl("C:\\Example\\Dir")), "/mnt/c/Example/Dir")
            self.assertEqual(wb.to_win("/mnt/d/a/b"), "D:\\a\\b")

    def test_encoded_command_round_trip_and_marker(self):
        write_config(**{'win_root = ""': 'win_root = "C:\\\\Example\\\\It\'s Here"'})
        args = wb.sgjob_args("lease-1", ["--timeout", "5"], "C:\\B\\chrome.exe", ["--x=a b", "it's"])
        self.assertEqual(args[1:4], ["-NoProfile", "-NonInteractive", "-EncodedCommand"])
        self.assertNotIn("Bypass", " ".join(args))
        script = base64.b64decode(args[-1]).decode("utf-16-le")
        self.assertTrue(script.startswith(f"# {wb.MARKER} lease-1 C:\\Example\\It's Here\n"))
        self.assertIn("'it''s'", script)
        self.assertIn("Add-Type -Path 'C:\\Example\\It''s Here\\sgjob.cs'", script)

    def test_named_instance_gets_own_windows_folder(self):
        self.assertEqual(wb.default_folder_name(), "StudioGuardian-sg-portable-test")


class T7Install(unittest.TestCase):
    def test_wrappers_written_and_foreign_files_untouched(self):
        bindir = Path(os.environ["SG_BIN_DIR"])
        bindir.mkdir(parents=True, exist_ok=True)
        foreign = bindir / "sg-shot-sg-portable-test"
        foreign.write_text("#!/bin/sh\necho mine\n")
        env = dict(os.environ, WSL_DISTRO_NAME="", SG_NO_WINDOWS="1")
        r = subprocess.run(SGUARD + ["install"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        w = bindir / "sguard-sg-portable-test"
        self.assertIn(f"SG_STATE='{os.environ['SG_STATE']}'", w.read_text())
        self.assertEqual(foreign.read_text(), "#!/bin/sh\necho mine\n", "installer overwrote a file it did not create")
        r = subprocess.run([str(w), "gpu", "status"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(os.environ["SG_STATE"], json.loads(r.stdout)["lock_file"])
        r = subprocess.run(SGUARD + ["uninstall"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(w.exists())
        self.assertTrue(foreign.exists())

    def test_daemon_serves_dashboard_without_windows(self):
        port = 18000 + os.getpid() % 1000
        write_config(**{"dashboard_port = 8820": f"dashboard_port = {port}", "wsl_interval_s = 15": "wsl_interval_s = 1"})
        env = dict(os.environ, SG_NO_WINDOWS="1")
        d = subprocess.Popen(SGUARD + ["daemon"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            import urllib.request
            st = None
            for _ in range(60):
                try:
                    st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3).read())
                    if st["metrics"].get("wsl_avail_mb"):
                        break
                except OSError:
                    pass
                time.sleep(0.5)
            self.assertIsNotNone(st)
            self.assertGreater(st["metrics"]["wsl_avail_mb"], 0)
            html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3).read().decode()
            self.assertIn("Studio Resource Guardian", html)
        finally:
            d.terminate()
            d.wait(20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
