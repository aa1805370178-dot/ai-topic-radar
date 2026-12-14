using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Threading;
using System.Windows.Forms;

class RadarSetup {
    static void Shortcut(string desktop, string name, string target, string args, string cwd) {
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic link = shell.CreateShortcut(Path.Combine(desktop, name + ".lnk"));
        link.TargetPath = target;
        link.Arguments = args;
        link.WorkingDirectory = cwd;
        link.Save();
    }

    [STAThread]
    static int Main(string[] args) {
        bool test = args.Length == 2 && args[0] == "--test-install";
        string root = test ? Path.GetFullPath(args[1]) :
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "TopicRadar");
        using (var mutex = new Mutex(false, "Local\\TopicRadarWindowsSetup")) {
            if (!mutex.WaitOne(0)) return 1;
            try {
                if (!Environment.Is64BitOperatingSystem) throw new Exception("需要 64 位 Windows。");
                Console.WriteLine("正在安装热点雷达，请稍候…");
                string folder = Path.Combine(root, "app-BUILD_ID");
                string ready = Path.Combine(folder, ".installed");
                var asm = Assembly.GetExecutingAssembly();
                if (!File.Exists(ready)) {
                    Directory.CreateDirectory(folder);
                    using (var stream = asm.GetManifestResourceStream("payload"))
                    using (var archive = new ZipArchive(stream, ZipArchiveMode.Read)) {
                        foreach (var entry in archive.Entries) {
                            string path = Path.GetFullPath(Path.Combine(folder, entry.FullName));
                            if (!path.StartsWith(folder + "\\", StringComparison.OrdinalIgnoreCase))
                                throw new IOException("安装包路径无效。");
                            Directory.CreateDirectory(Path.GetDirectoryName(path));
                            entry.ExtractToFile(path, true);
                        }
                    }
                }
                Console.WriteLine("正在检查数据库并生成 Agent 配置…");
                string launcher = Path.Combine(folder, "desktop.py");
                string command = "\"" + launcher + "\"";
                var prepare = new ProcessStartInfo(Path.Combine(folder, "runtime", "python.exe"), command + " --prepare");
                prepare.WorkingDirectory = folder;
                prepare.UseShellExecute = false;
                prepare.CreateNoWindow = true;
                using (var task = Process.Start(prepare)) {
                    task.WaitForExit();
                    if (task.ExitCode != 0) throw new Exception("初始化失败，请检查 " + Path.Combine(root, "startup.log"));
                }
                File.WriteAllText(ready, "OK");
                string desktop = test ? root : Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
                string python = Path.Combine(folder, "runtime", "pythonw.exe");
                Shortcut(desktop, "热点雷达", python, command, folder);
                Shortcut(desktop, "热点雷达插件", Path.Combine(folder, "agent-plugin"), "", folder);
                if (!test) Process.Start(python, command);
                Console.WriteLine("安装完成。");
                return 0;
            } catch (Exception error) {
                if (test) Console.Error.WriteLine(error);
                else MessageBox.Show(error.Message, "热点雷达安装失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            } finally { mutex.ReleaseMutex(); }
        }
    }
}
