using System.IO;
using System.Windows;
using Microsoft.Win32;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private void BrowseOutput_Click(object sender, RoutedEventArgs e) =>
        PickOutputDirectory(OutputPathBox.Text);

    private void BrowseSettingsOutput_Click(object sender, RoutedEventArgs e) =>
        PickOutputDirectory(_ui.OutputDirectory);

    private void PickOutputDirectory(string start)
    {
        try
        {
            var dialog = new OpenFolderDialog
            {
                Title = "选择输出目录",
                InitialDirectory = OutputPickerStart(start),
                AddToRecent = false
            };
            if (dialog.ShowDialog(this) == true) SetOutputDirectory(dialog.FolderName);
        }
        catch (Exception ex)
        {
            DesktopDiagnostics.Write("选择输出目录", ex);
            ShowError(ex.Message);
        }
    }

    internal static string OutputPickerStart(string start)
    {
        var trimmed = start.Trim();
        var candidate = !trimmed.StartsWith(@"\\", StringComparison.Ordinal) && Path.IsPathFullyQualified(trimmed)
            ? trimmed : null;
        try
        {
            if (candidate is not null)
            {
                var root = Path.GetPathRoot(candidate);
                if (!string.IsNullOrWhiteSpace(root) && !new DriveInfo(root).IsReady)
                    candidate = null;
            }
            while (candidate is not null)
            {
                if (Directory.Exists(candidate)) return candidate;
                candidate = Path.GetDirectoryName(candidate);
            }
        }
        catch (Exception) { }
        return Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments);
    }

    private void SetOutputDirectory(string path)
    {
        _ui.OutputDirectory = path;
        _ui.Save();
        UpdateOutputPathUi();
    }

    private void OutputPathBox_LostFocus(object sender, RoutedEventArgs e)
    {
        var path = OutputPathBox.Text.Trim();
        if (string.IsNullOrWhiteSpace(path)) path = UiSettings.DefaultOutputDirectory;
        SetOutputDirectory(path);
    }

    private int _diskFreeQuerySeq;

    private void UpdateOutputPathUi()
    {
        var path = _ui.OutputDirectory;
        OutputPathBox.Text = path;
        SettingsPathText.Text = path;
        OutputPathSideText.Text = path;
        DiskFreeText.Text = "保存到本地磁盘";
        var seq = Interlocked.Increment(ref _diskFreeQuerySeq);
        // 磁盘空间查询可能触发休眠机械盘或网络映射盘唤醒，改在后台线程执行防止阻塞 UI 线程。
        _ = RunWindowOperationAsync("读取磁盘剩余空间", async () =>
        {
            var label = await Task.Run(() =>
            {
                try
                {
                    var root = Path.GetPathRoot(path);
                    var drive = string.IsNullOrWhiteSpace(root) ? null : new DriveInfo(root);
                    return drive is { IsReady: true } ? $"剩余 {drive.AvailableFreeSpace / 1073741824d:0.#} GB" : "保存到本地磁盘";
                }
                catch { return "保存到本地磁盘"; }
            });
            if (_windowToken.IsCancellationRequested || seq != Volatile.Read(ref _diskFreeQuerySeq)) return;
            DiskFreeText.Text = label;
        }, _windowToken);
    }
}
