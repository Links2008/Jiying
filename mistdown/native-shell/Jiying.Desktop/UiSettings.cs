using System.IO;
using System.Text.Json;

namespace Jiying.Desktop;

internal sealed class UiSettings
{
    private static readonly Lazy<bool> HasDDrive = new(IsFixedWritableDDrive);
    internal static bool IsFixedWritableDDrive()
    {
        try
        {
            var drive = new DriveInfo(@"D:\");
            // 排除光驱、可移动盘、未就绪盘与小容量品牌机只读恢复分区（<=2GB）。
            return drive.IsReady && drive.DriveType == DriveType.Fixed && drive.TotalSize > 2L * 1024 * 1024 * 1024;
        }
        catch { return false; }
    }
    private static string VideosOutputDirectory => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.MyVideos) is { Length: > 0 } videos
            ? videos : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "Videos"), "即影");
    internal static string DefaultOutputDirectory => ResolveDefaultOutputDirectory(HasDDrive.Value);

    internal static string ResolveDefaultOutputDirectory(bool dDriveAvailable) =>
        dDriveAvailable ? @"D:\即影\Downloads" : VideosOutputDirectory;

    internal static string NormalizeOutputDirectory(string? path, bool dDriveAvailable)
    {
        if (string.IsNullOrWhiteSpace(path) ||
            dDriveAvailable && path.Equals(VideosOutputDirectory, StringComparison.OrdinalIgnoreCase) ||
            !dDriveAvailable && path.Equals(@"D:\即影\Downloads", StringComparison.OrdinalIgnoreCase))
            return ResolveDefaultOutputDirectory(dDriveAvailable);
        return path;
    }

    public string Accent { get; set; } = "icon";
    public string Theme { get; set; } = "auto";
    public int BackgroundOpacity { get; set; } = 100;
    public bool Notify { get; set; } = true;
    public bool AutoParse { get; set; } = true;
    public string OutputDirectory { get; set; } = DefaultOutputDirectory;
    public string SourceLanguage { get; set; } = "";
    public bool Burn { get; set; }
    public bool Recognize { get; set; }
    public bool Translate { get; set; }
    public bool Bilingual { get; set; }
    public string BilingualOrder { get; set; } = "zh_first";
    public int BilingualBottomSize { get; set; }
    public string BilingualBottomColor { get; set; } = "";
    public bool VisualNamesOnly { get; set; }
    public bool TranslateVisualNames { get; set; }
    public string FontName { get; set; } = "Noto Sans CJK SC";
    public int FontSize { get; set; } = 18;
    public int SubtitleBackgroundOpacity { get; set; }
    public string SubtitleBackgroundColor { get; set; } = "black";
    public string SubtitlePosition { get; set; } = "bottom";
    public int Outline { get; set; } = 1;
    public string SubtitleColor { get; set; } = "#FFFFFF";
    public int SubtitleVerticalOffset { get; set; }
    public int SubtitleHorizontalOffset { get; set; }

    internal static string SettingsPath => Path.GetFullPath(
        Environment.GetEnvironmentVariable("JIYING_UI_SETTINGS_PATH") is { Length: > 0 } path
            ? path : Path.Combine(EngineSession.LocalAppDataPath() ?? AppContext.BaseDirectory, "Jiying", "native-ui.json"));

    internal static string NotificationStatusPath => Path.Combine(Path.GetDirectoryName(SettingsPath) ?? AppContext.BaseDirectory, "native-notification-status.json");

    internal static bool NotificationsEnabled()
    {
        try { return !File.Exists(SettingsPath) || JsonSerializer.Deserialize<UiSettings>(File.ReadAllText(SettingsPath), EngineClient.JsonOptions)?.Notify != false; }
        catch (Exception) { return true; }
    }

    public static UiSettings Load()
    {
        try
        {
            if (!File.Exists(SettingsPath)) return new();
            var settings = JsonSerializer.Deserialize<UiSettings>(File.ReadAllText(SettingsPath), EngineClient.JsonOptions) ?? new();
            var normalized = NormalizeOutputDirectory(settings.OutputDirectory, HasDDrive.Value);
            if (!string.Equals(settings.OutputDirectory, normalized, StringComparison.Ordinal))
            {
                settings.OutputDirectory = normalized;
                WriteSnapshot(SettingsPath, JsonSerializer.Serialize(settings, EngineClient.JsonOptions));
            }
            return settings;
        }
        catch (Exception) { return new(); }
    }

    // 在界面线程捕获不可变快照，实际写盘与重试在后台串行进行，只保留最新待写内容。
    private readonly object _writeGate = new();
    private (string Path, string Json)? _pendingSave;
    private Task _writer = Task.CompletedTask;
    private bool _writing;

    public void Save()
    {
        var snapshot = (SettingsPath, JsonSerializer.Serialize(this, EngineClient.JsonOptions));
        lock (_writeGate)
        {
            _pendingSave = snapshot;
            if (_writing) return;
            _writing = true;
            _writer = Task.Run(() =>
            {
                while (true)
                {
                    (string Path, string Json) next;
                    lock (_writeGate)
                    {
                        if (_pendingSave is not { } pending) { _writing = false; return; }
                        next = pending;
                        _pendingSave = null;
                    }
                    WriteSnapshot(next.Path, next.Json);
                }
            });
        }
    }

    internal Task PendingWrites { get { lock (_writeGate) return _writer; } }

    private static void WriteSnapshot(string path, string json)
    {
        string? temporary = null;
        try
        {
            var dir = Path.GetDirectoryName(path)!;
            Directory.CreateDirectory(dir);
            var tempPath = Path.Combine(dir, $".native-ui-{Guid.NewGuid():N}.tmp");
            temporary = tempPath;
            File.WriteAllText(tempPath, json);
            for (var attempt = 0; attempt < 3; attempt++)
            {
                try
                {
                    File.Move(tempPath, path, overwrite: true);
                    temporary = null;
                    return;
                }
                catch (IOException) when (attempt < 2) { Thread.Sleep(50 * (attempt + 1)); }
                catch (UnauthorizedAccessException) when (attempt < 2) { Thread.Sleep(50 * (attempt + 1)); }
            }
        }
        catch (Exception)
        {
            if (temporary is not null)
            {
                try { if (File.Exists(temporary)) File.Delete(temporary); }
                catch (Exception) { }
            }
        }
    }
}
