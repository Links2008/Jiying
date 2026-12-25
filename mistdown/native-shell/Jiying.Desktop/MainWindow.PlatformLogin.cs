using System.Diagnostics;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media.Imaging;
using Microsoft.Win32;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private const string YouTubeEdgeLoginHint =
        "在即影打开的 Edge 窗口登录并播放原视频。退出该窗口后，点“读取并刷新”。";
    private bool _authRequired;
    private bool _youtubeLoginControls;
    private CancellationTokenSource? _bilibiliLoginStop;
    internal CancellationTokenSource? BilibiliCancellation => _bilibiliLoginStop;
    internal Action<Uri> OpenYouTubeVerificationPage { get; set; } = static uri =>
    {
        try { Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true }); }
        catch (System.ComponentModel.Win32Exception ex)
        {
            throw new InvalidOperationException("无法自动打开默认浏览器，请手动复制链接打开或导入 Cookie 文件。", ex);
        }
    };
    internal Action<Uri> OpenYouTubeEdgeVerificationPage { get; set; } = OpenYouTubeEdgeProfile;

    private static string? FindEdgeExecutable()
    {
        var programFolders = new[]
        {
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
        };
        var standard = programFolders.Where(Path.IsPathFullyQualified)
            .Select(path => Path.Combine(path, "Microsoft", "Edge", "Application", "msedge.exe"))
            .FirstOrDefault(File.Exists);
        if (standard is not null) return standard;
        foreach (var root in new[] { @"HKEY_CURRENT_USER", @"HKEY_LOCAL_MACHINE" })
        {
            try
            {
                if (Registry.GetValue(root + @"\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe", "", null) is string candidate
                    && !string.IsNullOrWhiteSpace(candidate) && File.Exists(candidate))
                    return candidate;
            }
            catch { }
        }
        return null;
    }

    private static void OpenYouTubeEdgeProfile(Uri uri)
    {
        var edge = FindEdgeExecutable()
            ?? throw new InvalidOperationException("找不到已安装的 Microsoft Edge，可改用系统默认浏览器登录或导入 Cookie 文件。");
        var engineDir = Path.Combine(AppContext.BaseDirectory, "engine");
        var dataRoot = File.Exists(Path.Combine(engineDir, "portable.flag"))
            ? Path.Combine(engineDir, "data")
            : Path.Combine(EngineSession.LocalAppDataPath()
                ?? throw new InvalidOperationException("找不到本机应用数据目录。"), "VideoSubtitler");
        var profile = Path.Combine(dataRoot, "youtube-edge-profile");
        Directory.CreateDirectory(profile);
        var start = new ProcessStartInfo(edge) { UseShellExecute = false };
        start.ArgumentList.Add("--user-data-dir=" + profile);
        start.ArgumentList.Add("--profile-directory=Default");
        start.ArgumentList.Add("--no-first-run");
        start.ArgumentList.Add("--no-default-browser-check");
        start.ArgumentList.Add(uri.AbsoluteUri);
        try { using var process = Process.Start(start); }
        catch (System.ComponentModel.Win32Exception ex)
        {
            throw new InvalidOperationException("无法启动 Microsoft Edge，可改用系统默认浏览器登录或导入 Cookie 文件。", ex);
        }
    }

    private static bool IsBilibiliUrl(string url) => Uri.TryCreate(NormalizeUrl(url), UriKind.Absolute, out var uri)
        && (uri.Host.Equals("b23.tv", StringComparison.OrdinalIgnoreCase)
            || uri.Host.Equals("bilibili.com", StringComparison.OrdinalIgnoreCase)
            || uri.Host.EndsWith(".bilibili.com", StringComparison.OrdinalIgnoreCase));

    private static Uri? YouTubePage(string url) =>
        Uri.TryCreate(url, UriKind.Absolute, out var uri) && uri.Scheme is "http" or "https"
        && uri.UserInfo.Length == 0 && uri.IsDefaultPort
        && (uri.Host is "youtu.be" or "youtube.com" || uri.Host.EndsWith(".youtube.com", StringComparison.OrdinalIgnoreCase))
            ? uri : null;

    private void SyncLoginControls()
    {
        WithControlLoading(() =>
        {
            var file = (_youtubeLoginControls ? _config.Download.YoutubeCookies : _config.Download.Cookies).Trim();
            var browser = _youtubeLoginControls ? _config.Download.YoutubeBrowser : _config.Download.CookiesFromBrowser;
            Select(ParseAuthSourceBox, file.Length > 0 ? "file" : browser);
            ParseCookiesFileBox.Text = file;
        });
        var fromFile = Selected(ParseAuthSourceBox) == "file";
        BrowseCookiesButton.Visibility = ParseCookiesFileBox.Visibility = fromFile ? Visibility.Visible : Visibility.Collapsed;
    }

    private void SyncPlatformLoginControls()
    {
        if (BilibiliLoginBar is null || ConnectPlatformButton is null || AuthPlatformTitle is null) return;
        var url = NormalizeUrl(UrlBox.Text);
        var bilibili = IsBilibiliUrl(url);
        var youtube = YouTubePage(url) is not null;
        if (_youtubeLoginControls != youtube)
        {
            _youtubeLoginControls = youtube;
            SyncLoginControls();
        }
        var platform = PlatformConnectionWindow.PlatformForUrl(url);
        BilibiliLoginBar.Visibility = _authRequired && (bilibili || youtube || platform is not null)
            ? Visibility.Visible : Visibility.Collapsed;
        ConnectBilibiliButton.Visibility = bilibili ? Visibility.Visible : Visibility.Collapsed;
        ConnectPlatformButton.Visibility = youtube || platform is not null ? Visibility.Visible : Visibility.Collapsed;
        var name = bilibili ? "B 站" : platform == "douyin" ? "抖音" : "小红书";
        ConnectPlatformButton.Content = youtube ? "在浏览器验证" : "扫码登录" + name;
        BilibiliLoginAdvanced.Visibility = platform == "xiaohongshu" ? Visibility.Collapsed : Visibility.Visible;
        if (youtube && _authRequired) BilibiliLoginAdvanced.IsExpanded = true;
        else if (Equals(BilibiliLoginAdvanced.Header, "登录来源")) BilibiliLoginAdvanced.IsExpanded = false;
        BilibiliLoginAdvanced.Header = youtube ? "登录来源" : "其他连接方式";
        AuthPlatformTitle.Text = youtube ? "连接 YouTube" : "连接" + name;
        ParseAuthHint.Text = youtube
            ? "在浏览器打开原视频，按 YouTube 提示完成验证。返回即影后选同一浏览器，点“读取并刷新”。"
            : "扫码登录后自动继续解析。";
    }

    private void AccountQuality_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("连接画质账号", ConnectQualityAccountAsync);

    private Task ConnectQualityAccountAsync()
    {
        _authRequired = true;
        SyncPlatformLoginControls();
        if (_youtubeLoginControls) return Task.CompletedTask;
        return IsBilibiliUrl(NormalizeUrl(UrlBox.Text)) ? ConnectBilibiliAsync() : ConnectPlatformAsync();
    }

    private void ConnectPlatform_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("网页登录", ConnectPlatformAsync);

    private async Task ConnectPlatformAsync()
    {
        var originalUrl = NormalizeUrl(UrlBox.Text);
        if (YouTubePage(originalUrl) is { } youtube)
        {
            if (!_authRequired) return;
            if (Selected(ParseAuthSourceBox) == "edge")
            {
                OpenYouTubeEdgeVerificationPage(youtube);
                ParseAuthHint.Text = YouTubeEdgeLoginHint;
            }
            else OpenYouTubeVerificationPage(youtube);
            return;
        }
        var platform = PlatformConnectionWindow.PlatformForUrl(originalUrl);
        if (platform is null) return;
        using var login = CancellationTokenSource.CreateLinkedTokenSource(_windowToken);
        var loginToken = login.Token;
        PlatformConnectionWindow? connection = null;
        connection = new PlatformConnectionWindow(this, platform, originalUrl, async cookies =>
        {
            if (!_engine.IsConnected && !await _engine.EnsureConnectedAsync(true, loginToken))
                throw new InvalidOperationException("本地视频引擎未就绪，请重试连接。");
            if (connection?.IsVisible != true) throw new OperationCanceledException();
            await _engine.SavePlatformSessionAsync(platform, cookies, loginToken);
        });
        connection.Closed += (_, _) => login.Cancel();
        if (connection.ShowDialog() != true || _stop.IsCancellationRequested) return;
        UrlBox.Text = connection.VideoUrl;
        await ProbeAsync(true);
    }

    private void ParseAuthSource_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loadingControls) return;
        var source = Selected(ParseAuthSourceBox);
        WithControlLoading(() =>
        {
            if (source != "file") ParseCookiesFileBox.Text = "";
        });
        BrowseCookiesButton.Visibility = ParseCookiesFileBox.Visibility = source == "file" ? Visibility.Visible : Visibility.Collapsed;
        ParseAuthHint.Text = _youtubeLoginControls
            ? (source == "edge" ? "点“在浏览器验证”打开即影的 Edge 登录窗口。" : "点“读取并刷新”保存登录来源并重试。")
            : "请选择已登录当前网站的常规浏览器，点击“读取并刷新”可应用这个通用来源并重试。也可选择 Cookie 文件。";
        _probe = null;
        ProbePanel.Visibility = Visibility.Collapsed;
    }

    private void BrowseCookies_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("导入登录凭据", BrowseCookiesAsync);

    private async Task BrowseCookiesAsync()
    {
        var dialog = new OpenFileDialog { Title = "选择网站 Cookie 文件", DefaultExt = ".txt",
            Filter = "Cookie 文件 (*.txt)|*.txt|所有文件 (*.*)|*.*" };
        if (dialog.ShowDialog(this) != true) return;
        WithControlLoading(() =>
        {
            ParseCookiesFileBox.Text = dialog.FileName;
            Select(ParseAuthSourceBox, "file");
        });
        if (await SaveLoginAsync()) await ProbeAsync(true);
    }

    private void ReadLogin_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("读取登录状态", ReadLoginAsync);

    private async Task ReadLoginAsync()
    {
        if (Selected(ParseAuthSourceBox) == "file" && !File.Exists(ParseCookiesFileBox.Text.Trim()))
        { ShowError("请先选择现有的 Cookie 文件。"); return; }
        if (!_engine.IsConnected) { ShowError("本地视频引擎尚未连接。"); return; }
        if (await SaveLoginAsync()) await ProbeAsync(true);
    }

    private async Task<bool> SaveLoginAsync()
    {
        var sequence = _probeSequence;
        var source = Selected(ParseAuthSourceBox);
        var file = source == "file" ? ParseCookiesFileBox.Text.Trim() : "";
        var browser = source == "file" ? "" : source;
        try
        {
            if (_youtubeLoginControls)
            {
                await _engine.UpdateYoutubeLoginAsync(file, browser, _windowToken);
                _config.Download.YoutubeCookies = file;
                _config.Download.YoutubeBrowser = browser;
            }
            else
            {
                await _engine.UpdateLoginAsync(file, browser, _windowToken);
                _config.Download.Cookies = file;
                _config.Download.CookiesFromBrowser = browser;
            }
            return sequence == _probeSequence;
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { return false; }
        catch (Exception ex) { ShowError(ex.Message); return false; }
    }

    internal void ConnectBilibili_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("B站扫码", ConnectBilibiliAsync);

    private async Task ConnectBilibiliAsync()
    {
        if (_bilibiliLoginStop is not null)
        { _bilibiliLoginStop.Cancel(); BilibiliQrPanel.Visibility = Visibility.Collapsed; return; }
        if (!_engine.IsConnected) { ShowError("本地视频引擎尚未连接。"); return; }
        using var loginStop = CancellationTokenSource.CreateLinkedTokenSource(_windowToken);
        loginStop.CancelAfter(TimeSpan.FromSeconds(200));
        _bilibiliLoginStop = loginStop;
        ConnectBilibiliButton.Content = "取消连接";
        BilibiliQrPanel.Visibility = Visibility.Visible;
        BilibiliQrImage.Source = null;
        BilibiliQrStatus.Text = "正在连接 B 站…";
        ClearError();
        try
        {
            var login = await _engine.StartBilibiliLoginAsync(loginStop.Token);
            BilibiliQrImage.Source = BitmapFromBytes(Convert.FromBase64String(login.ImageBase64));
            BilibiliQrStatus.Text = login.Message;
            while (!loginStop.IsCancellationRequested)
            {
                await Task.Delay(2000, loginStop.Token);
                var status = await _engine.PollBilibiliLoginAsync(login.SessionId, loginStop.Token);
                BilibiliQrStatus.Text = status.Message;
                if (status.Status == "expired") return;
                if (status.Status != "connected") continue;
                BilibiliQrPanel.Visibility = Visibility.Collapsed;
                BilibiliQrImage.Source = null;
                if (!await LoadConfigAsync(loginStop.Token)) return;
                if (ReferenceEquals(_bilibiliLoginStop, loginStop))
                {
                    _bilibiliLoginStop = null;
                    ConnectBilibiliButton.IsEnabled = true;
                    ConnectBilibiliButton.Content = "连接 B 站";
                }
                ParseAuthHint.Text = "B 站已连接，正在刷新画质…";
                ShowToast("B 站已连接");
                await ProbeAsync(true);
                return;
            }
        }
        catch (OperationCanceledException) when (loginStop.IsCancellationRequested)
        {
            if (ReferenceEquals(_bilibiliLoginStop, loginStop))
                BilibiliQrStatus.Text = "扫码已结束，点击连接可重新生成二维码。";
        }
        catch (Exception ex)
        {
            if (ReferenceEquals(_bilibiliLoginStop, loginStop))
                BilibiliQrStatus.Text = "连接失败，请重试。";
            ShowError(ex.Message);
        }
        finally
        {
            if (ReferenceEquals(_bilibiliLoginStop, loginStop))
            {
                _bilibiliLoginStop = null;
                BilibiliQrImage.Source = null;
                ConnectBilibiliButton.IsEnabled = true;
                ConnectBilibiliButton.Content = "连接 B 站";
            }
        }
    }

    private void RefreshQuality_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("刷新画质", RefreshQualityAsync);

    private async Task RefreshQualityAsync()
    {
        if (await SaveEngineConfigAsync(false)) await ProbeAsync(true);
    }
}
