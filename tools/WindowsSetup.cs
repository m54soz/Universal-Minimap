using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

internal static class WindowsSetup
{
    private const long MaxArchive = 128L * 1024 * 1024;
    private const long MaxExpanded = 320L * 1024 * 1024;
    private static readonly Color Background = Color.FromArgb(11, 17, 25);
    private static readonly Color Foreground = Color.FromArgb(242, 247, 252);
    private static readonly Color Accent = Color.FromArgb(104, 226, 211);

    [STAThread]
    private static int Main(string[] args)
    {
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
        string home = Environment.GetEnvironmentVariable("USERPROFILE");
        if (String.IsNullOrEmpty(home))
            home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        string documents = Path.Combine(Path.GetFullPath(home), "Documents");
        if (args.Length == 1 && args[0] == "--quiet")
        {
            try { Install(documents, delegate { }); return 0; }
            catch (Exception error)
            {
                Console.Error.WriteLine(error.Message);
                return 1;
            }
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        return ShowInstaller(documents);
    }

    private static int ShowInstaller(string documents)
    {
        string destination = Path.Combine(documents, "universal-minimap");
        int exitCode = 1;
        string runtime = null;
        using (var form = new Form
        {
            Text = "Universal Minimap Setup",
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath),
            StartPosition = FormStartPosition.CenterScreen, ClientSize = new Size(450, 205),
            FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false, BackColor = Background,
            ForeColor = Foreground, Font = new Font("Segoe UI", 10)
        })
        using (var worker = new BackgroundWorker { WorkerReportsProgress = true })
        {
            var heading = new Label
            {
                Text = "Universal Minimap", Font = new Font(form.Font.FontFamily, 18, FontStyle.Bold),
                Location = new Point(22, 18), Size = new Size(406, 38)
            };
            var status = new Label { Location = new Point(25, 67), Size = new Size(400, 70) };
            var button = new Button
            {
                Text = "Close", Enabled = false, Location = new Point(197, 151), Size = new Size(228, 34),
                BackColor = Accent, ForeColor = Background, FlatStyle = FlatStyle.Flat
            };
            button.FlatAppearance.BorderSize = 0;
            form.Controls.AddRange(new Control[] { heading, status, button });
            form.AcceptButton = button;
            worker.DoWork += delegate(object sender, DoWorkEventArgs e)
            {
                e.Result = Install(documents, message => worker.ReportProgress(0, message));
            };
            worker.ProgressChanged += delegate(object sender, ProgressChangedEventArgs e) { status.Text = (string)e.UserState; };
            worker.RunWorkerCompleted += delegate(object sender, RunWorkerCompletedEventArgs e)
            {
                bool success = e.Error == null;
                exitCode = success ? 0 : 1;
                runtime = success ? (string)e.Result : null;
                status.Text = success ? "Installed in Documents\\universal-minimap." : "Setup could not finish. " + e.Error.Message;
                button.Text = success ? "Launch Universal Minimap" : "Close";
                button.Enabled = true;
            };
            button.Click += delegate
            {
                if (exitCode == 0)
                {
                    try
                    {
                        string script = Path.Combine(destination, "live_reload.py");
                        using (Process launched = Process.Start(new ProcessStartInfo(Path.Combine(runtime, "pythonw.exe"),
                            "-E -s -B \"" + script + "\" --replace-overlay --show-relay-setup")
                        {
                            WorkingDirectory = destination, UseShellExecute = false, CreateNoWindow = true
                        })) { }
                    }
                    catch (Win32Exception error) { status.Text = error.Message; return; }
                }
                form.Close();
            };
            form.FormClosing += delegate(object sender, FormClosingEventArgs e) { e.Cancel = worker.IsBusy; };
            form.Shown += delegate { worker.RunWorkerAsync(); };
            Application.Run(form);
        }
        return exitCode;
    }

    private static string Install(string documents, Action<string> report)
    {
        Directory.CreateDirectory(documents);
        string stage = Path.Combine(documents, ".umm-" + Guid.NewGuid().ToString("N").Substring(0, 12));
        Directory.CreateDirectory(stage);
        try
        {
            Assembly binary = Assembly.GetExecutingAssembly();
            string[] config;
            using (var reader = new StreamReader(binary.GetManifestResourceStream("setup.config"), Encoding.UTF8))
                config = reader.ReadToEnd().Split('\n');
            string runtimeName = config[2].Trim();
            if (!Regex.IsMatch(runtimeName, @"^win-x64-[0-9]{8}$"))
                throw new InvalidDataException("The installer specifies an invalid runtime.");
            string runtimeRoot = Path.Combine(documents, "universal-minimap", "runtimes");
            int revision;
            string existing = NewestRuntime(runtimeRoot, runtimeName, out revision);
            bool useExisting = existing != null && RuntimeWorks(existing);
            using (Stream payload = OpenPayload(binary, config[1].Trim(), stage, report))
            {
                report("Verifying the installer files...");
                using (SHA256 sha = SHA256.Create())
                {
                    string actual = BitConverter.ToString(sha.ComputeHash(payload)).Replace("-", "").ToLowerInvariant();
                    if (!String.Equals(actual, config[0].Trim(), StringComparison.Ordinal))
                        throw new InvalidDataException("The installer files failed verification.");
                }
                payload.Position = 0;
                report("Preparing Universal Minimap and its Windows runtime...");
                Extract(payload, stage, useExisting);
            }
            string runtime = existing;
            if (!useExisting)
            {
                Directory.CreateDirectory(runtimeRoot);
                string target = existing == null ? runtimeName : runtimeName + "-" + (revision + 1).ToString("D6");
                runtime = Path.Combine(runtimeRoot, target);
                PromoteRuntime(Path.Combine(stage, "runtimes", runtimeName), runtime);
                if (!RuntimeWorks(runtime))
                    throw new InvalidOperationException("The bundled Windows runtime could not start.");
            }
            string installer = Path.Combine(stage, "install_overlay.py");
            report("Installing into Documents...");
            using (var child = new Process())
            {
                child.StartInfo = new ProcessStartInfo(Path.Combine(runtime, "python.exe"),
                    "-E -s -B \"" + installer + "\"")
                {
                    UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = stage,
                    RedirectStandardOutput = true, RedirectStandardError = true
                };
                child.Start();
                child.BeginOutputReadLine();
                string error = child.StandardError.ReadToEnd();
                child.WaitForExit();
                if (child.ExitCode != 0)
                    throw new InvalidOperationException(error.Trim().Length == 0 ? "The minimap installer returned an error." : error.Trim());
            }
            return runtime;
        }
        finally
        {
            try { Directory.Delete(stage, true); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }

    private static void PromoteRuntime(string source, string destination)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                Directory.Move(source, destination);
                return;
            }
            catch (Exception error)
            {
                int windowsError = error.HResult & 0xFFFF;
                bool temporarilyInUse = error is UnauthorizedAccessException ||
                    (error is IOException && (windowsError == 5 || windowsError == 32 || windowsError == 33));
                if (!temporarilyInUse || attempt >= 4)
                    throw;
            }
            Thread.Sleep(80 << attempt);
        }
    }

    private static string NewestRuntime(string root, string name, out int highest)
    {
        highest = 0;
        if (!Directory.Exists(root))
            return null;
        string prefix = name + "-";
        string active = null;
        foreach (string path in Directory.GetDirectories(root, name + "*"))
        {
            string label = Path.GetFileName(path);
            if (label == name)
            {
                if (active == null) active = path;
            }
            else if (label.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
            {
                int version;
                if (Int32.TryParse(label.Substring(prefix.Length), out version) && version > highest)
                {
                    highest = version;
                    active = path;
                }
            }
        }
        return active;
    }

    private static bool RuntimeWorks(string directory)
    {
        foreach (string executable in new[] { "python.exe", "pythonw.exe" })
        {
            string path = Path.Combine(directory, executable);
            if (!File.Exists(path))
                return false;
            try
            {
                using (Process probe = Process.Start(new ProcessStartInfo(path,
                    "-E -s -B -c \"import ssl, tkinter; from PIL import ImageTk\"")
                    { UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = directory }))
                {
                    if (!probe.WaitForExit(20000))
                    {
                        probe.Kill();
                        probe.WaitForExit();
                        return false;
                    }
                    if (probe.ExitCode != 0)
                        return false;
                }
            }
            catch (Win32Exception) { return false; }
        }
        return true;
    }

    private static Stream OpenPayload(Assembly binary, string url, string stage, Action<string> report)
    {
        if (url.Length == 0)
            return binary.GetManifestResourceStream("setup.payload");
        var uri = new Uri(url, UriKind.Absolute);
        if (uri.Scheme != Uri.UriSchemeHttps)
            throw new InvalidDataException("Setup requires an HTTPS download.");
        report("Downloading Universal Minimap...");
        ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
        var request = (HttpWebRequest)WebRequest.Create(uri);
        request.Timeout = 25000;
        request.ReadWriteTimeout = 25000;
        string package = Path.Combine(stage, "release.zip");
        using (var response = (HttpWebResponse)request.GetResponse())
        using (Stream input = response.GetResponseStream())
        using (Stream output = File.Create(package))
        {
            if (response.ResponseUri.Scheme != Uri.UriSchemeHttps || response.ContentLength > MaxArchive)
                throw new InvalidDataException("The installer download is not valid.");
            var buffer = new byte[128 * 1024];
            for (int count; (count = input.Read(buffer, 0, buffer.Length)) > 0;)
            {
                if (output.Position + count > MaxArchive)
                    throw new InvalidDataException("The installer download is too large.");
                output.Write(buffer, 0, count);
            }
        }
        return File.OpenRead(package);
    }

    private static void Extract(Stream payload, string stage, bool skipRuntime)
    {
        string root = Path.GetFullPath(stage) + Path.DirectorySeparatorChar;
        long expanded = 0;
        using (var archive = new ZipArchive(payload, ZipArchiveMode.Read, true))
        {
            if (archive.Entries.Count > 7000)
                throw new InvalidDataException("The installer archive has too many files.");
            foreach (ZipArchiveEntry entry in archive.Entries)
            {
                if (skipRuntime && entry.FullName.StartsWith("runtimes/", StringComparison.Ordinal))
                    continue;
                string name = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                string path = Path.GetFullPath(Path.Combine(root, name));
                if (name.IndexOf(':') >= 0 || !path.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("The installer archive contains an invalid path.");
                expanded += entry.Length;
                if (expanded > MaxExpanded)
                    throw new InvalidDataException("The unpacked installer is too large.");
                if (entry.Name.Length == 0)
                {
                    Directory.CreateDirectory(path);
                    continue;
                }
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                using (Stream input = entry.Open())
                using (var output = new FileStream(path, FileMode.CreateNew, FileAccess.Write))
                    input.CopyTo(output);
            }
        }
    }
}
