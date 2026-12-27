using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

internal static class MaaUra
{
    [DllImport("kernel32.dll")]
    static extern bool AttachConsole(int processId);

    static string FindPython(string root, bool check)
    {
        string configured = Environment.GetEnvironmentVariable("MAAURA_PYTHON");
        if (!String.IsNullOrWhiteSpace(configured) && File.Exists(configured))
            return Path.GetFullPath(configured);
        string[] names = check ? new[] { "python.exe", "pythonw.exe" }
                               : new[] { "pythonw.exe", "python.exe" };
        foreach (string dir in new[] { "python", @".venv\Scripts" })
            foreach (string name in names)
            {
                if (!check && name == "python.exe") continue;
                string path = Path.Combine(root, dir, name);
                if (File.Exists(path)) return path;
            }
        foreach (string name in names)
            foreach (string part in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'))
            {
                string dir = part.Trim().Trim('"');
                if (!Path.IsPathRooted(dir)) continue;
                string path = Path.Combine(dir, name);
                if (File.Exists(path)) return path;
            }
        return null;
    }

    static string Quote(string value)
    {
        // Windows 参数中只有引号前和末尾的反斜杠需要加倍。
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char ch in value)
        {
            if (ch == '\\') { slashes++; continue; }
            result.Append('\\', ch == '"' ? 2 * slashes + 1 : slashes).Append(ch);
            slashes = 0;
        }
        return result.Append('\\', slashes * 2).Append('"').ToString();
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool check = Array.IndexOf(args, "--check") >= 0;
        if (check) AttachConsole(-1);
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string python = FindPython(root, check);
        if (python == null)
        {
            MessageBox.Show("未找到 Python，请安装 Python 或将 MAAURA_PYTHON 设为解释器路径。", "MaaUra");
            return 1;
        }
        var start = new ProcessStartInfo(python, "-m maaura.desktop " + String.Join(" ", Array.ConvertAll(args, Quote))) {
            WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardOutput = check, RedirectStandardError = check,
        };
        var env = start.EnvironmentVariables;
        env["COMPlus_LoadFromRemoteSources"] = "1";
        string libs = Path.Combine(root, "py_libs");
        string path = Path.Combine(root, "src");
        if (Directory.Exists(libs)) path += ";" + libs;
        if (!String.IsNullOrEmpty(env["PYTHONPATH"])) path += ";" + env["PYTHONPATH"];
        env["PYTHONPATH"] = path;
        using (var child = Process.Start(start))
        {
            if (!check) return 0;
            child.OutputDataReceived += (s, e) => { if (e.Data != null) Console.WriteLine(e.Data); };
            child.ErrorDataReceived += (s, e) => { if (e.Data != null) Console.Error.WriteLine(e.Data); };
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            if (child.WaitForExit(15000)) return child.ExitCode;
            child.Kill();
            return 124;
        }
    }
}
