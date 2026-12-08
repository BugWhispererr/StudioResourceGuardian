"""Integration tests on a real WSL2 + Windows machine (Chrome or Edge, PowerShell, processes, SQLite).

Run: tests/run_integration.sh   (never in CI). Isolation: its own SG_STATE, config, SG_SERVICE (so its own Windows
folder <LocalAppData>\\StudioGuardian-<service>), dashboard port 8831 and GPU lock file. It launches and kills only
processes it started itself, and leaves no browser or profile behind.
"""
from __future__ import annotations

import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(os.environ["SG_STATE"]).parent
sys.path.insert(0, str(ROOT))

from sg import browser, core, detectors, gpulock, procs, scheduler, winbridge as wb  # noqa: E402

FAKE = TMP / "fakeapp"
SGUARD = [sys.executable, str(ROOT / "bin" / "sguard")]
PORT = 8831
RESULTS: dict = {}


def write_config(**over):
    s = (ROOT / "config" / "guardian.example.toml").read_text()
    s = s.replace("dry_run = true", f"dry_run = {str(over.get('dry_run', False)).lower()}")
    s = s.replace("dashboard_port = 8820", f"dashboard_port = {PORT}")
    s = s.replace("wsl_reserve_mb = 1500", f"wsl_reserve_mb = {over.get('wsl_reserve_mb', 1500)}")
    s = s.replace('glances_url = ""', f'glances_url = "{over.get("glances", "http://127.0.0.1:9")}"')
    s = s.replace("wsl_interval_s = 15", "wsl_interval_s = 2").replace("scan_interval_s = 60", "scan_interval_s = 3")
    s = s.replace("health_interval_s = 120", "health_interval_s = 600")
    if over.get("legacy"):
        s = s.replace("kill_legacy_browsers = false", "kill_legacy_browsers = true")
    s += f'''
[studios.fakeapp]
name = "Fake App (tests)"
path = "{FAKE}"
port = 18999
health = "/"
data_env = "FAKE_DATA"
port_env = "FAKE_PORT"
singletons = ['fakeworker\\.py']
'''
    Path(os.environ["SG_CONFIG"]).write_text(s)
    core.cfg(reload=True)


class Site:
    def __init__(self):
        d = TMP / "site"
        d.mkdir(exist_ok=True)
        (d / "index.html").write_text("<html><body style='background:#284'><h1>guardian test</h1></body></html>")
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(d), **k)  # noqa: E731
        http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def hang_server() -> tuple[subprocess.Popen, int]:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    p = subprocess.Popen([sys.executable, str(ROOT / "tests" / "hang_server.py"), str(port), "300"])
    time.sleep(0.5)
    return p, port


def browsers_dir() -> list[str]:
    d = wb.win_root_wsl() / "browsers"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def setUpModule():
    if not wb.available():
        raise unittest.SkipTest("needs WSL2 with Windows interop")
    FAKE.mkdir(parents=True, exist_ok=True)
    write_config()
    wb.install_windows_files()
    global SITE
    SITE = Site()


def tearDownModule():
    (TMP / "results.json").write_text(json.dumps(RESULTS, indent=1))
    print("\nRESULTS", json.dumps(RESULTS))


class T01Browser(unittest.TestCase):
    def test_00_discovery_and_isolated_folder(self):
        b = wb.find_browser()
        self.assertTrue(wb.to_wsl(b).exists(), b)
        self.assertTrue(wb.win_root().endswith("\\StudioGuardian-" + core.SERVICE), wb.win_root())
        RESULTS["browser"] = b.rsplit("\\", 1)[-1]

    def test_01_twenty_screenshots_no_accumulation(self):
        times = []
        for i in range(20):
            out = TMP / "shots" / f"s{i:02d}.png"
            r = browser.screenshot(f"http://127.0.0.1:{SITE.port}/", out, owner="test", size="800,600")
            self.assertTrue(out.exists() and out.stat().st_size > 1000)
            self.assertTrue(out.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n")
            self.assertTrue(r["profile_removed"])
            times.append(r["seconds"])
        time.sleep(2)
        self.assertEqual(wb.managed_processes(), [], "managed processes left after 20 screenshots")
        self.assertEqual(browsers_dir(), [], "profiles left behind")
        RESULTS["twenty_screenshots"] = {"mean_s": round(sum(times) / 20, 2), "max_s": max(times)}

    def test_02_cleanup_after_timeout(self):
        hs, port = hang_server()
        try:
            t0 = time.time()
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                browser.screenshot(f"http://127.0.0.1:{port}/", TMP / "never.png", owner="test", timeout=6)
            RESULTS["timeout_cleanup_s"] = round(time.time() - t0, 1)
        finally:
            hs.kill()
        time.sleep(1)
        self.assertEqual(wb.managed_processes(), [])
        self.assertEqual(browsers_dir(), [])

    def test_03_cleanup_after_simulated_failure(self):
        import shutil as _sh
        orig = _sh.move
        _sh.move = lambda *a, **k: (_ for _ in ()).throw(OSError("simulated failure"))
        try:
            with self.assertRaisesRegex(OSError, "simulated"):
                browser.screenshot(f"http://127.0.0.1:{SITE.port}/", TMP / "fail.png", owner="test")
        finally:
            _sh.move = orig
        self.assertEqual(wb.managed_processes(), [])
        self.assertEqual(browsers_dir(), [])

    def test_04_cleanup_after_caller_sigkill(self):
        hs, port = hang_server()
        code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from sg import browser; "
                f"browser.screenshot('http://127.0.0.1:{port}/', {str(TMP / 'k.png')!r}, owner='killtest', timeout=120)")
        p = subprocess.Popen([sys.executable, "-c", code], env=os.environ)
        try:
            deadline = time.time() + 40
            while time.time() < deadline and len(wb.managed_processes()) < 3:
                time.sleep(1)
            n_running = len(wb.managed_processes())
            self.assertGreaterEqual(n_running, 3, "browser did not start")
            p.send_signal(signal.SIGKILL)
            p.wait()
            t0 = time.time()
            while time.time() - t0 < 20 and wb.managed_processes():
                time.sleep(1)
            self.assertEqual(wb.managed_processes(), [], "browser survived its killed WSL caller")
            RESULTS["sigkill_cleanup"] = {"processes_before_kill": n_running, "seconds": round(time.time() - t0, 1)}
        finally:
            hs.kill()
            for d in browsers_dir():   # a killed caller cannot remove its profile; retention does (tested below)
                browser._remove_profile(d)

    def test_05_cdp_lease_ttl_stop_and_origin_check(self):
        a = browser.cdp_start("test", ttl_s=600)
        lo, hi = core.cfg()["browser"]["cdp_port_min"], core.cfg()["browser"]["cdp_port_max"]
        self.assertTrue(lo <= a["port"] <= hi)
        # a real CDP command over the websocket (no Origin header, like Puppeteer/Playwright), and the same
        # connection with a web-page Origin, which Chrome must refuse (no --remote-allow-origins=*)
        script = (
            f"$v = Invoke-RestMethod http://127.0.0.1:{a['port']}/json/version; $u = $v.webSocketDebuggerUrl;"
            "function Try-Ws($origin) { $ws = New-Object System.Net.WebSockets.ClientWebSocket;"
            " if ($origin) { $ws.Options.SetRequestHeader('Origin', $origin) };"
            " try { $ws.ConnectAsync([Uri]$u, [Threading.CancellationToken]::None).Wait(10000) | Out-Null } catch { return 'refused' };"
            " if ($ws.State -ne 'Open') { return 'refused' };"
            " $m = [Text.Encoding]::UTF8.GetBytes('{\"id\":1,\"method\":\"Browser.getVersion\"}');"
            " $ws.SendAsync([ArraySegment[byte]]$m, 'Text', $true, [Threading.CancellationToken]::None).Wait();"
            " $buf = New-Object byte[] 65536; $r = $ws.ReceiveAsync([ArraySegment[byte]]$buf, [Threading.CancellationToken]::None);"
            " $r.Wait(); return [Text.Encoding]::UTF8.GetString($buf, 0, $r.Result.Count) }"
            "'NOORIGIN=' + (Try-Ws $null); 'EVIL=' + (Try-Ws 'https://evil.example')")
        r = wb.ps(script, timeout=60)
        out = r.stdout
        self.assertIn('"id":1', out.split("NOORIGIN=", 1)[1].split("\n")[0], out + r.stderr)
        self.assertIn("EVIL=refused", out, "a web page origin could drive the managed browser")
        b = browser.cdp_start("test2", ttl_s=8)
        self.assertNotEqual(a["port"], b["port"], "two leases got the same CDP port")
        self.assertEqual(browser.cdp_stop(a["lease"]), "killed")
        time.sleep(10)   # b reaches its TTL: the Job Object kills it without anyone calling stop
        self.assertEqual(wb.managed_processes(), [], "CDP browser outlived stop/TTL")
        lp = wb.listening_ports()
        self.assertNotIn(a["port"], lp)
        self.assertNotIn(b["port"], lp)
        core.db().execute("UPDATE leases SET status='ended' WHERE id=?", (b["lease"],))
        browser._remove_profile(b["lease"])
        self.assertEqual(browsers_dir(), [])

    def test_06_old_profile_retention_dry_run_then_enforced(self):
        d = wb.win_root_wsl() / "browsers" / "shot-left-by-killed-caller"
        d.mkdir(parents=True)
        (d / "x").write_text("x")
        old = time.time() - 3 * 86400
        os.utime(d, (old, old))
        from sg import storage
        storage.run_retention(core.db(), dry_run=True)
        self.assertTrue(d.exists(), "dry-run deleted a profile")
        storage.run_retention(core.db(), dry_run=False)
        self.assertFalse(d.exists(), "expired owned profile not removed")


class T02Detectors(unittest.TestCase):
    def test_07_duplicate_worker_detection(self):
        (FAKE / "fakeworker.py").write_text("import time\ntime.sleep(120)\n")
        env = dict(os.environ, FAKE_DATA="/tmp/fake-data-A", FAKE_PORT="18999")
        ps = [subprocess.Popen([sys.executable, "fakeworker.py"], cwd=FAKE, env=env) for _ in range(2)]
        other = subprocess.Popen([sys.executable, "fakeworker.py"], cwd=FAKE, env=dict(env, FAKE_DATA="/tmp/fake-data-B"))
        try:
            time.sleep(0.5)
            found = detectors.duplicate_workers(detectors.attribute(procs.scan()), set())
            dup = [f for f in found if f["kind"] == "duplicate-worker" and f["studio"] == "fakeapp"]
            self.assertEqual(len(dup), 1, found)
            self.assertEqual(sorted(dup[0]["pids"]), sorted(p.pid for p in ps))
            self.assertNotIn(other.pid, dup[0]["pids"])
            for p in ps + [other]:
                self.assertIsNone(p.poll(), "detector must not terminate processes")
        finally:
            for p in ps + [other]:
                p.kill()

    def test_08_unregistered_browser_never_killed_even_when_enforcing(self):
        write_config(dry_run=False, legacy=True)
        tmp_w = wb.ps("[IO.Path]::GetTempPath()").stdout.strip().rstrip("\\")
        prof = f"{tmp_w}\\sgtest-unknown-{os.getpid()}"
        p = subprocess.Popen([wb.to_wsl(wb.find_browser()).as_posix(), "--headless=new", "--disable-gpu",
                              f"--user-data-dir={prof}", "--remote-debugging-port=9488", "about:blank"],
                             cwd=wb.WIN_CWD, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(5)
            w = wb.sample()
            mine = [a for a in w["automation"] if prof.lower() in (a["udd"] or "").lower()]
            self.assertEqual(len(mine), 1, "test browser not seen")
            mine[0].update(age_h=999, parent_alive=False)   # looks abandoned: only ownership protects it
            f = detectors.browsers({"automation": mine, "listen": [], "established": []}, core.db(), dry_run=False)
            self.assertEqual(f[0]["kind"], "browser-unknown", f)
            time.sleep(1)
            self.assertTrue(any(prof.lower() in (a["udd"] or "").lower() for a in wb.sample()["automation"]),
                            "unknown browser was terminated")
            res = wb.kill_tree_guarded(mine[0]["pid"], [wb.win_root() + "\\browsers"], ("chrome.exe", "msedge.exe"))
            self.assertTrue(res.startswith("refused"), res)
        finally:
            wb.ps(f"Get-CimInstance Win32_Process | ? {{ $_.CommandLine -like '*sgtest-unknown-{os.getpid()}*' -and "
                  "$_.ProcessId -ne $PID } | % { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
            p.kill()
            time.sleep(1)
            import shutil as _sh
            _sh.rmtree(wb.to_wsl(prof), ignore_errors=True)
            write_config()

    def test_09_managed_orphan_dry_run_then_opt_in_cleanup(self):
        """A managed browser without a lease (disposable): dry-run only records; enforcement kills it."""
        hs, port = hang_server()
        code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from sg import browser; "
                f"browser.screenshot('http://127.0.0.1:{port}/', {str(TMP / 'o.png')!r}, owner='orphan', timeout=120)")
        p = subprocess.Popen([sys.executable, "-c", code], env=os.environ)
        try:
            deadline = time.time() + 40
            while time.time() < deadline and len(wb.managed_processes()) < 3:
                time.sleep(1)
            con = core.db()
            con.execute("UPDATE leases SET status='ended' WHERE owner='orphan'")   # lease gone: browser is now orphaned
            w = wb.sample()
            f = detectors.browsers(w, con, dry_run=True)
            orphans = [x for x in f if x["kind"] == "browser-orphan-managed"]
            self.assertTrue(orphans and "dry-run" in orphans[0]["msg"], f)
            time.sleep(1)
            self.assertGreaterEqual(len(wb.managed_processes()), 3, "dry-run terminated something")
            f = detectors.browsers(wb.sample(), con, dry_run=False)
            self.assertTrue(any(x["kind"] == "browser-orphan-managed" and "killed" in x["msg"] for x in f), f)
            t0 = time.time()
            while time.time() - t0 < 15 and [m for m in wb.managed_processes() if m["name"] != "powershell.exe"]:
                time.sleep(1)
            self.assertEqual([m for m in wb.managed_processes() if m["name"] != "powershell.exe"], [])
        finally:
            p.kill()
            hs.kill()
            p.wait()
            time.sleep(2)
            for d in browsers_dir():
                browser._remove_profile(d)

    def test_10_remote_failure_is_harmless(self):
        t0 = time.time()
        self.assertEqual(detectors.remote()["state"], "offline")
        self.assertLess(time.time() - t0, 10)


class T03Scheduler(unittest.TestCase):
    def setUp(self):
        write_config()
        con = core.db()
        con.execute("DELETE FROM jobs")
        for k, v in (("paused", False), ("mode_override", None), ("latest", None)):
            core.set_setting(con, k, v)

    def _bg(self, *args, cmd=("sleep", "3")):
        return subprocess.Popen(SGUARD + ["run", "--quiet", *args, "--", *cmd], env=os.environ)

    def test_11_gpu_jobs_serialised_with_real_vram_admission(self):
        log = TMP / "gpu.log"
        log.write_text("")
        script = f"echo start $(date +%s.%N) >> {log}; sleep 3; echo end $(date +%s.%N) >> {log}"
        core.set_setting(core.db(), "mode_override", "balanced")
        a = self._bg("--studio", "t", "--type", "transcribe", "--vram-mb", "100", cmd=("bash", "-c", script))
        time.sleep(0.5)
        b = self._bg("--studio", "t", "--type", "transcribe", "--vram-mb", "100", cmd=("bash", "-c", script))
        time.sleep(1.5)
        reason = core.db().execute("SELECT wait_reason FROM jobs WHERE status='queued'").fetchone()
        self.assertEqual(a.wait(60), 0)
        self.assertEqual(b.wait(60), 0)
        ev = [x.split() for x in log.read_text().splitlines()]
        self.assertEqual([e[0] for e in ev], ["start", "end", "start", "end"], ev)
        self.assertIsNotNone(reason)
        self.assertIn("GPU", reason[0])
        RESULTS["gpu_wait_reason"] = reason[0]

    def test_12_low_memory_holds_then_admits(self):
        write_config(wsl_reserve_mb=10**8)
        p = self._bg("--studio", "t", "--type", "render", "--ram-mb", "500", cmd=("true",))
        time.sleep(7)
        con = core.db()
        j = con.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 1").fetchone()
        self.assertEqual(j["status"], "queued")
        self.assertIn("WSL room", j["wait_reason"])
        write_config()
        self.assertEqual(p.wait(30), 0)

    def test_13_orphan_group_cleanup_and_render_protection(self):
        con = core.db()
        plain = subprocess.Popen(SGUARD + ["run", "--quiet", "--studio", "t", "--type", "analysis", "--", "sleep", "300"],
                                 env=os.environ)
        render = subprocess.Popen(SGUARD + ["run", "--quiet", "--studio", "t", "--type", "render", "--", "ffmpeg", "-nostdin",
                                            "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
                                            "-t", "300", "-f", "null", "-"], env=os.environ)
        time.sleep(4)
        jobs = {r["type"]: r for r in con.execute("SELECT * FROM jobs WHERE status='running'")}
        self.assertEqual(set(jobs), {"analysis", "render"})
        plain.send_signal(signal.SIGKILL)
        render.send_signal(signal.SIGKILL)
        plain.wait()
        render.wait()
        ev = scheduler.reconcile(con, dry_run=True)   # dry-run: nothing is touched
        time.sleep(1)
        self.assertTrue(procs.alive(jobs["analysis"]["pgid"]), "dry-run killed an orphan group")
        con.execute("UPDATE jobs SET status='running' WHERE id IN (?,?)", (jobs["analysis"]["id"], jobs["render"]["id"]))
        ev = scheduler.reconcile(con, dry_run=False)
        time.sleep(1)
        self.assertFalse(procs.alive(jobs["analysis"]["pgid"]), "orphaned plain job group still running")
        self.assertTrue(procs.alive(jobs["render"]["pgid"]), "active render was interrupted")
        self.assertTrue(any("protected" in e["msg"] for e in ev), ev)
        os.killpg(jobs["render"]["pgid"], signal.SIGTERM)

    def test_14_gpu_lock_released_after_job_crash(self):
        p = self._bg("--studio", "t", "--type", "transcribe", "--gpu", cmd=("bash", "-c", "kill -SEGV $$"))
        self.assertNotEqual(p.wait(30), 0)
        self.assertFalse(gpulock.status()["locked"])


class T04Daemon(unittest.TestCase):
    def test_15_single_instance_restart_recovery_and_api(self):
        write_config(dry_run=False)
        con = core.db()
        con.execute("INSERT INTO jobs(id,studio,type,priority,ram_mb,vram_mb,status,created,started,wrapper_pid,wrapper_start)"
                    " VALUES('ghost','t','render',5,0,0,'running',?,?,999999,1)", (time.time(), time.time()))
        out = open(TMP / "daemon.out", "w")
        d1 = subprocess.Popen(SGUARD + ["daemon"], env=os.environ, stdout=out, stderr=out)
        time.sleep(2)
        d2 = subprocess.run(SGUARD + ["daemon"], env=os.environ, capture_output=True, text=True, timeout=20)
        self.assertIn("already running", d2.stdout)
        try:
            deadline, st = time.time() + 60, None
            while time.time() < deadline:
                try:
                    st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=5).read())
                    if (st["metrics"].get("win_avail_mb") and st["metrics"].get("wsl_cpu_pct") is not None and
                            con.execute("SELECT status FROM jobs WHERE id='ghost'").fetchone()[0] == "lost"):
                        break
                except OSError:
                    pass
                time.sleep(1)
            m = st["metrics"]
            for k in ("wsl_avail_mb", "wsl_cpu_pct", "win_avail_mb", "win_cpu_pct"):
                self.assertIsNotNone(m.get(k), k)
            RESULTS["monitoring"] = {k: m.get(k) for k in ("wsl_avail_mb", "wsl_cpu_pct", "win_avail_mb", "win_cpu_pct",
                                                           "gpu_util_pct", "vram_used_mb", "vram_total_mb")}
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id='ghost'").fetchone()[0], "lost")
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/pause", data=b"{}", method="POST")
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(req, timeout=5)
            req.add_header("X-SG", "1")
            self.assertTrue(json.loads(urllib.request.urlopen(req, timeout=5).read())["paused"])
            core.set_setting(con, "paused", False)
            d1.send_signal(signal.SIGKILL)
            d1.wait()
            d1 = subprocess.Popen(SGUARD + ["daemon"], env=os.environ, stdout=out, stderr=out)
            time.sleep(4)
            self.assertIsNone(d1.poll(), "daemon did not restart after kill -9")
            st2 = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=10).read())
            self.assertIn("studios", st2)
            RESULTS["guardian_self"] = st2["guardian"]
        finally:
            d1.terminate()
            d1.wait(20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
