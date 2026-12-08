// SgJob - run a Windows program inside a Job Object (Studio Resource Guardian).
// Compiled in memory by PowerShell Add-Type (no executable is written, so no unsigned .exe has to be allowed to run).
// Every descendant inherits the job. The job has KILL_ON_JOB_CLOSE, so when sgjob exits for any reason
// (normal exit, timeout, crash, taskkill), Windows kills the whole tree. Nothing survives the launcher.
//
// usage: [SgJob]::Run(@('--timeout', SEC, '--watch-stdin', '--mem-mb', N, '--', program, args...))
//   --timeout SEC   kill the whole tree after SEC seconds (exit code 124)
//   --watch-stdin   kill the tree when stdin reaches EOF (the WSL caller died or closed the pipe)
//   --mem-mb N      job-wide committed-memory cap (the job's processes fail allocations beyond it)
// stdout line 1: "SGJOB self=<pid> child=<pid>"; last line "SGJOB peak_mb=<n> limit_mb=<n>".
// exit code = child's exit code, 124 timeout, 125 parent gone, 2 usage, 3 job setup failed, 127 start failed.
using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class SgJob {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr a, string name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job, int cls, IntPtr info, uint len);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr proc);
    [DllImport("kernel32.dll")] static extern bool TerminateJobObject(IntPtr job, uint code);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")] static extern bool QueryInformationJobObject(IntPtr job, int cls, IntPtr info, uint len, IntPtr ret);

    [StructLayout(LayoutKind.Sequential)] struct BASIC {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit; public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize; public uint ActiveProcessLimit;
        public UIntPtr Affinity; public uint PriorityClass, SchedulingClass; }
    [StructLayout(LayoutKind.Sequential)] struct IOC { public ulong r1, r2, r3, r4, r5, r6; }
    [StructLayout(LayoutKind.Sequential)] struct EXT {
        public BASIC Basic; public IOC Io; public UIntPtr ProcessMemoryLimit, JobMemoryLimit,
        PeakProcessMemoryUsed, PeakJobMemoryUsed; }

    const uint KILL_ON_JOB_CLOSE = 0x2000, JOB_MEMORY = 0x200, DIE_ON_UNHANDLED = 0x400;
    static IntPtr job;
    static long limitMb;

    static void Peak() {
        int len = Marshal.SizeOf(typeof(EXT)); IntPtr p = Marshal.AllocHGlobal(len);
        try {
            if (QueryInformationJobObject(job, 9, p, (uint)len, IntPtr.Zero)) {
                var e = (EXT)Marshal.PtrToStructure(p, typeof(EXT));
                Console.Out.WriteLine("SGJOB peak_mb=" + ((ulong)e.PeakJobMemoryUsed / 1048576UL) + " limit_mb=" + limitMb);
                Console.Out.Flush();
            }
        } finally { Marshal.FreeHGlobal(p); }
    }

    static string Quote(string a) {
        if (a.Length > 0 && a.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return a;
        var sb = new StringBuilder("\""); int bs = 0;
        foreach (char c in a) {
            if (c == '\\') { bs++; continue; }
            if (c == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; continue; }
            sb.Append('\\', bs); bs = 0; sb.Append(c);
        }
        sb.Append('\\', bs * 2); sb.Append('"'); return sb.ToString();
    }

    static void Kill(uint code, string why) {
        Console.Out.WriteLine("SGJOB " + why); Console.Out.Flush();
        Peak();
        TerminateJobObject(job, code);   // also terminates this process
        Environment.Exit((int)code);
    }

    public static int Run(string[] args) {
        int timeout = 0; bool watch = false; long memMb = 0; int i = 0;
        for (; i < args.Length; i++) {
            if (args[i] == "--") { i++; break; }
            if (args[i] == "--timeout" && i + 1 < args.Length) timeout = int.Parse(args[++i]);
            else if (args[i] == "--watch-stdin") watch = true;
            else if (args[i] == "--mem-mb" && i + 1 < args.Length) memMb = long.Parse(args[++i]);
            else { Console.Error.WriteLine("sgjob: unknown option " + args[i]); return 2; }
        }
        if (i >= args.Length) { Console.Error.WriteLine("usage: sgjob.ps1 [--timeout S] [--watch-stdin] [--mem-mb N] -- prog args"); return 2; }

        job = CreateJobObject(IntPtr.Zero, null);
        var ext = new EXT();
        ext.Basic.LimitFlags = KILL_ON_JOB_CLOSE | DIE_ON_UNHANDLED;
        limitMb = memMb;
        if (memMb > 0) { ext.Basic.LimitFlags |= JOB_MEMORY; ext.JobMemoryLimit = new UIntPtr((ulong)memMb * 1024 * 1024); }
        int len = Marshal.SizeOf(typeof(EXT)); IntPtr p = Marshal.AllocHGlobal(len);
        Marshal.StructureToPtr(ext, p, false);
        if (!SetInformationJobObject(job, 9, p, (uint)len)) { Console.Error.WriteLine("sgjob: SetInformationJobObject failed " + Marshal.GetLastWin32Error()); return 3; }
        // Put ourselves in the job first: every process we start (and its descendants) inherits it, with no race.
        if (!AssignProcessToJobObject(job, GetCurrentProcess())) { Console.Error.WriteLine("sgjob: AssignProcessToJobObject failed " + Marshal.GetLastWin32Error()); return 3; }

        var sb = new StringBuilder();
        for (int k = i + 1; k < args.Length; k++) { if (sb.Length > 0) sb.Append(' '); sb.Append(Quote(args[k])); }
        var psi = new ProcessStartInfo(args[i], sb.ToString());
        psi.UseShellExecute = false; psi.RedirectStandardInput = true;   // the child never inherits our stdin pipe
        Process child;
        try { child = Process.Start(psi); } catch (Exception e) { Console.Error.WriteLine("sgjob: start failed: " + e.Message); return 127; }
        Console.Out.WriteLine("SGJOB self=" + Process.GetCurrentProcess().Id + " child=" + child.Id); Console.Out.Flush();

        if (watch) {
            var t = new Thread(() => {
                try { var s = Console.OpenStandardInput(); var buf = new byte[256]; while (s.Read(buf, 0, buf.Length) > 0) { } } catch { }
                Kill(125, "parent-gone");
            });
            t.IsBackground = true; t.Start();
        }
        bool done = timeout > 0 ? child.WaitForExit(timeout * 1000) : child.WaitForExit(int.MaxValue);
        if (!done) Kill(124, "timeout");
        int code = child.ExitCode;
        Peak();
        TerminateJobObject(job, (uint)code);   // reap descendants that outlived the main child (crashpad, renderers)
        return code;
    }
}
