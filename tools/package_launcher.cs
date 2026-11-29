using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;

internal static class PackageLauncher
{
    private const uint SaferScopeMachine = 1;
    private const uint SaferLevelNormalUser = 0x20000;
    private const uint SaferLevelOpen = 1;
    private const uint TokenDuplicate = 0x0002;
    private const uint TokenQuery = 0x0008;
    private const uint CreateNewConsole = 0x0010;
    private const uint Infinite = 0xffffffff;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct StartupInfo
    {
        public int Size;
        public string Reserved, Desktop, Title;
        public int X, Y, Width, Height, Columns, Rows, Fill, Flags;
        public short ShowWindow, ReservedSize;
        public IntPtr ReservedBytes, StandardInput, StandardOutput, StandardError;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        public IntPtr Process, Thread;
        public uint ProcessId, ThreadId;
    }

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern uint WaitForSingleObject(IntPtr handle, uint timeout);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetExitCodeProcess(IntPtr process, out int exitCode);

    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);

    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern bool SaferCreateLevel(uint scope, uint level, uint flags,
        out IntPtr handle, IntPtr reserved);

    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern bool SaferComputeTokenFromLevel(IntPtr level, IntPtr token,
        out IntPtr result, uint flags, IntPtr reserved);

    [DllImport("advapi32.dll")]
    private static extern bool SaferCloseLevel(IntPtr level);

    [DllImport("advapi32.dll", EntryPoint = "CreateProcessAsUserW",
        CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CreateProcessAsUser(IntPtr token, string executable,
        StringBuilder commandLine, IntPtr processAttributes, IntPtr threadAttributes,
        bool inheritHandles, uint flags, IntPtr environment, string directory,
        ref StartupInfo startup, out ProcessInfo process);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int MessageBox(IntPtr window, string text, string title, uint type);

    private static int Main()
    {
        try
        {
            bool firstInstance;
            using (var instance = new Mutex(false, @"LocalMC.PackageLauncher", out firstInstance))
            {
                if (!firstInstance)
                    throw new InvalidOperationException("另一个 MC 打包窗口正在运行。");

                string directory = AppDomain.CurrentDomain.BaseDirectory;
                string script = Path.Combine(directory, "package_mc.ps1");
                if (!File.Exists(script))
                    throw new FileNotFoundException("请把 package.exe 放在 MC 源码根目录。", script);

                string powershell = Path.Combine(Environment.SystemDirectory,
                    @"WindowsPowerShell\v1.0\powershell.exe");
                string arguments = "-NoProfile -ExecutionPolicy Bypass -File \"" + script
                    + "\" -DistPath \"D:\\code\\cx\" -ShowErrorDialog";
                using (var identity = WindowsIdentity.GetCurrent())
                {
                    if (new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator))
                        return RunAsNormalUser(powershell, arguments, directory);
                }

                using (var process = Process.Start(new ProcessStartInfo(powershell, arguments)
                {
                    UseShellExecute = false,
                    WorkingDirectory = directory
                }))
                {
                    process.WaitForExit();
                    return process.ExitCode;
                }
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            MessageBox(IntPtr.Zero, error.Message, "MC 打包", 0x10);
            return 1;
        }
    }

    private static int RunAsNormalUser(string executable, string arguments, string directory)
    {
        IntPtr token = IntPtr.Zero, level = IntPtr.Zero, limited = IntPtr.Zero;
        var process = new ProcessInfo();
        try
        {
            Check(OpenProcessToken(GetCurrentProcess(), TokenDuplicate | TokenQuery, out token));
            Check(SaferCreateLevel(SaferScopeMachine, SaferLevelNormalUser, SaferLevelOpen,
                out level, IntPtr.Zero));
            Check(SaferComputeTokenFromLevel(level, token, out limited, 0, IntPtr.Zero));

            var startup = new StartupInfo
            {
                Size = Marshal.SizeOf(typeof(StartupInfo)),
                Desktop = @"winsta0\default"
            };
            var commandLine = new StringBuilder("\"" + executable + "\" " + arguments);
            Check(CreateProcessAsUser(limited, executable, commandLine, IntPtr.Zero, IntPtr.Zero,
                false, CreateNewConsole, IntPtr.Zero, directory, ref startup, out process));

            Check(WaitForSingleObject(process.Process, Infinite) == 0);
            int exitCode;
            Check(GetExitCodeProcess(process.Process, out exitCode));
            return exitCode;
        }
        finally
        {
            if (process.Thread != IntPtr.Zero) CloseHandle(process.Thread);
            if (process.Process != IntPtr.Zero) CloseHandle(process.Process);
            if (limited != IntPtr.Zero) CloseHandle(limited);
            if (level != IntPtr.Zero) SaferCloseLevel(level);
            if (token != IntPtr.Zero) CloseHandle(token);
        }
    }

    private static void Check(bool succeeded)
    {
        if (!succeeded)
            throw new Win32Exception(Marshal.GetLastWin32Error());
    }
}
