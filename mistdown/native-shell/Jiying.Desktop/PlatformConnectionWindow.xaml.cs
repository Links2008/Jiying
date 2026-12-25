using System.IO;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Windows;
using Microsoft.Web.WebView2.Core;

namespace Jiying.Desktop;

public partial class PlatformConnectionWindow : Window
{
    private readonly record struct PlatformLoginProfile(
        string HomeUrl,
        string QrStyleScript,
        string LoginStateScript,
        string RefreshScript,
        string NavFailMessage,
        string CookieDomain,
        string[] AuthCookieNames,
        int RetryAfterSeconds,
        bool CheckLoginReady);

    private static readonly PlatformLoginProfile DouyinProfile = new(
        "https://www.douyin.com/", DouyinQrStyleScript, DouyinLoginStateScript, DouyinRefreshScript,
        "网页未能加载，请检查网络后刷新。", "douyin.com", ["sessionid", "sessionid_ss"], 20, true);

    private static readonly PlatformLoginProfile XiaohongshuProfile = new(
        "https://www.xiaohongshu.com/explore", XiaohongshuQrStyleScript, XiaohongshuLoginStateScript, XiaohongshuRefreshScript,
        "二维码未能加载，请检查网络后刷新。", "xiaohongshu.com", ["web_session"], 10, false);

    private readonly string _platform;
    private readonly PlatformLoginProfile _profile;
    private readonly string _originalUrl;
    private readonly Func<IReadOnlyList<WebsiteCookie>, Task> _save;
    private readonly CancellationTokenSource _lifetime = new();
    private CoreWebView2? _core;
    private CoreWebView2Environment? _environment;
    private bool _closed;
    private bool _selectingVideo;
    private bool _qrLoadRetried;
    private bool _savingSession;
    private bool _sessionSaved;
    private bool _saveFailed;
    internal bool SessionSaveFailed => _saveFailed;
    private DateTime _qrNavigationStarted = DateTime.UtcNow;
    public string VideoUrl { get; private set; } = "";

    public PlatformConnectionWindow(Window owner, string platform, string url,
                                     Func<IReadOnlyList<WebsiteCookie>, Task> save)
    {
        InitializeComponent();
        Owner = owner;
        Resources.MergedDictionaries.Add(owner.Resources);
        _platform = platform;
        _profile = platform == "douyin" ? DouyinProfile : XiaohongshuProfile;
        _originalUrl = url;
        _save = save;
        ConnectionTitle.Text = "连接" + (platform == "douyin" ? "抖音" : "小红书");
        if (platform is "xiaohongshu" or "douyin")
        {
            var area = MainWindow.GetMonitorWorkArea(owner);
            Width = Math.Min(520, Math.Max(380, area.Width - 24));
            Height = Math.Min(560, Math.Max(400, area.Height - 24));
            MinWidth = Math.Min(440, Width); MinHeight = Math.Min(460, Height);
            ResizeMode = Height < 560 || Width < 520 ? ResizeMode.CanResize : ResizeMode.NoResize;
            var name = platform == "douyin" ? "抖音" : "小红书";
            ConnectionTitle.Text = "扫码登录" + name;
            ConnectionInstructions.Text = "使用" + name + " App 扫码，在手机上确认后自动继续。";
            HomeButton.Visibility = UseVideoButton.Visibility = Visibility.Collapsed;
            ReloadButton.Content = "刷新二维码";
            CancelButton.Visibility = Visibility.Visible;
        }
        Title = ConnectionTitle.Text + " · 即影";
        Loaded += OnWindowLoaded;
        Closed += OnWindowClosed;
    }

    private void OnWindowLoaded(object sender, RoutedEventArgs e) =>
        _ = RunConnectionOperationAsync("初始化登录窗口", InitializeWebsiteAsync,
            _platform == "xiaohongshu" ? "扫码窗口无法启动，请安装或修复微软 WebView2 Runtime 后重试。"
                : "官网窗口无法启动；请安装微软 WebView2 Runtime，或使用解析页的浏览器 / Cookie 文件连接。");

    private void OnWindowClosed(object? sender, EventArgs e)
    {
        _closed = true;
        Loaded -= OnWindowLoaded;
        Closed -= OnWindowClosed;
        _lifetime.Cancel();
        if (_core is { } core)
        {
            core.NavigationStarting -= Core_NavigationStarting;
            core.NewWindowRequested -= Core_NewWindowRequested;
            core.DownloadStarting -= Core_DownloadStarting;
            core.WebResourceRequested -= Core_WebResourceRequested;
            core.NavigationCompleted -= Core_NavigationCompleted;
            core.ProcessFailed -= Core_ProcessFailed;
            _core = null;
        }
        _environment = null;
        // 解除对主窗口 Resources 字典的强引用链，防止反复弹窗泄漏整棵窗口对象。
        Resources.MergedDictionaries.Clear();
        try { Website.Dispose(); }
        catch (ObjectDisposedException) { }
        _lifetime.Dispose();
    }

    public static string? PlatformForUrl(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme is not ("https" or "http")) return null;
        var host = uri.Host.ToLowerInvariant();
        if (host is "douyin.com" or "www.douyin.com" or "m.douyin.com" or "v.douyin.com"
            or "iesdouyin.com" or "www.iesdouyin.com" or "jingxuan.douyin.com" or "open.douyin.com") return "douyin";
        if (host is "xiaohongshu.com" or "www.xiaohongshu.com" or "m.xiaohongshu.com"
            or "xhslink.com" or "www.xhslink.com") return "xiaohongshu";
        return null;
    }

    private bool AllowsNavigation(string url) => Uri.TryCreate(url, UriKind.Absolute, out var uri)
        && uri.Scheme is "https" or "http" && (_platform == "douyin"
            ? uri.Host is "douyin.com" or "iesdouyin.com" || uri.Host.EndsWith(".douyin.com", StringComparison.OrdinalIgnoreCase)
              || uri.Host.EndsWith(".iesdouyin.com", StringComparison.OrdinalIgnoreCase)
            : uri.Host is "xiaohongshu.com" or "xhslink.com" || uri.Host.EndsWith(".xiaohongshu.com", StringComparison.OrdinalIgnoreCase)
              || uri.Host.EndsWith(".xhslink.com", StringComparison.OrdinalIgnoreCase));

    private async Task RunConnectionOperationAsync(string operation, Func<Task> action, string errorMessage)
    {
        if (_closed) return;
        try { await action(); }
        catch (OperationCanceledException) when (_closed || _browserProcessExited) { }
        catch (Exception error)
        {
            if (_closed) return;
            DesktopDiagnostics.Write(operation, error);
            ConnectionStatus.Text = error switch
            {
                WebView2RuntimeNotFoundException => errorMessage,
                IOException or UnauthorizedAccessException => "无法写入网页登录数据目录，请检查磁盘空间与目录权限后重试。",
                _ => errorMessage
            };
        }
    }

    private volatile bool _browserProcessExited;

    private void Core_ProcessFailed(object? sender, CoreWebView2ProcessFailedEventArgs e)
    {
        if (_closed) return;
        DesktopDiagnostics.Write("WebView2 渲染进程异常", new InvalidOperationException(e.ProcessFailedKind.ToString()));
        if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited)
        {
            // 主浏览器进程退出后当前 CoreWebView2 实例已不可复用，提示关闭重开窗口，不覆写状态文案。
            _browserProcessExited = true;
            ConnectionStatus.Text = "内置网页组件已意外退出，请关闭此窗口后重新打开。";
            _lifetime.Cancel();
            return;
        }
        // 仅渲染进程中断时保持扫码轮询存活，用户点击“刷新”后仍可自动识别登录完成。
        ConnectionStatus.Text = "网页渲染意外中断，请点击“刷新”重试。";
    }

    private void Core_NavigationStarting(object? sender, CoreWebView2NavigationStartingEventArgs e)
    {
        if (!AllowsNavigation(e.Uri)) e.Cancel = true;
        else _qrNavigationStarted = DateTime.UtcNow;
    }

    private void Core_NewWindowRequested(object? sender, CoreWebView2NewWindowRequestedEventArgs e)
    {
        e.Handled = true;
        if (_core is { } core && AllowsNavigation(e.Uri)) core.Navigate(e.Uri);
    }

    private static void Core_DownloadStarting(object? sender, CoreWebView2DownloadStartingEventArgs e) =>
        e.Cancel = true;

    private void Core_WebResourceRequested(object? sender, CoreWebView2WebResourceRequestedEventArgs e)
    {
        if (_environment is { } env && DeferScanResource(e.Request.Uri, e.ResourceContext, _selectingVideo))
            e.Response = env.CreateWebResourceResponse(null, 204, "No Content", "");
    }

    private void Core_NavigationCompleted(object? sender, CoreWebView2NavigationCompletedEventArgs e)
    {
        if (_closed) return;
        ReloadButton.IsEnabled = true;
        if (_platform == "douyin") UseVideoButton.IsEnabled = _selectingVideo && e.IsSuccess;
        if (!e.IsSuccess) ConnectionStatus.Text = _profile.NavFailMessage;
    }

    private async Task InitializeWebsiteAsync()
    {
        var envProfile = Environment.GetEnvironmentVariable("JIYING_PLATFORM_PROFILE");
        var profileRoot = !string.IsNullOrWhiteSpace(envProfile)
            ? envProfile
            : Path.Combine(EngineSession.LocalAppDataPath() ?? AppContext.BaseDirectory, "Jiying", "website-profile");
        var userData = Path.Combine(profileRoot, _platform);
        Directory.CreateDirectory(userData);
        var options = DesktopRendering.CpuOnly
            ? new CoreWebView2EnvironmentOptions { AdditionalBrowserArguments = "--disable-gpu" }
            : null;
        var environment = await CoreWebView2Environment.CreateAsync(userDataFolder: userData, options: options);
        if (_closed) return;
        await Website.EnsureCoreWebView2Async(environment);
        if (_closed) return;
        if (IsActive) Website.Focus();
        var core = Website.CoreWebView2;
        _environment = environment;
        _core = core;
        core.Settings.IsWebMessageEnabled = false;
        core.Settings.IsPasswordAutosaveEnabled = false;
        core.Settings.IsGeneralAutofillEnabled = false;
        core.NavigationStarting += Core_NavigationStarting;
        core.NewWindowRequested += Core_NewWindowRequested;
        core.DownloadStarting += Core_DownloadStarting;
        core.ProcessFailed += Core_ProcessFailed;
        ReloadButton.IsEnabled = true;
        foreach (var context in new[] { CoreWebView2WebResourceContext.Media, CoreWebView2WebResourceContext.Image })
            core.AddWebResourceRequestedFilter("*", context, CoreWebView2WebResourceRequestSourceKinds.Document);
        core.WebResourceRequested += Core_WebResourceRequested;
        core.NavigationCompleted += Core_NavigationCompleted;
        await InitializePlatformQrAsync(core);
    }

    private async Task InitializePlatformQrAsync(CoreWebView2 core)
    {
        var styleId = await core.AddScriptToExecuteOnDocumentCreatedAsync(_profile.QrStyleScript);
        if (_platform == "douyin") _douyinStyleId = styleId;
        if (_closed) return;
        ConnectionStatus.Text = "正在加载二维码…";
        core.Navigate(_profile.HomeUrl);
        var token = _lifetime.Token;
        while (!_closed && !_selectingVideo)
        {
            try
            {
                if (!_saveFailed && _core is { } activeCore)
                {
                    // 每次轮询先幂等确保扫码样式未被 SPA 重绘移除，再读取登录状态。
                    var pollScript = _profile.QrStyleScript + "\n" + _profile.LoginStateScript;
                    using var json = JsonDocument.Parse(await activeCore.ExecuteScriptAsync(pollScript));
                    if (_closed) return;
                    var state = json.RootElement;
                    if (state.ValueKind == JsonValueKind.Object)
                    {
                        RecoverQrLoad(activeCore, state);
                        if (state.GetProperty("authenticated").GetBoolean())
                        {
                            if (await TrySavePlatformLoginAsync(true, await ReadSessionCookiesAsync()))
                            { if (!_closed) DialogResult = true; return; }
                        }
                        else if (state.GetProperty("verification").GetBoolean())
                            ConnectionStatus.Text = "请先完成官网安全验证，完成后将自动显示二维码。";
                        else if (state.GetProperty("qrReady").GetBoolean())
                        {
                            var status = state.GetProperty("qrStatus").GetString();
                            ConnectionStatus.Text = string.IsNullOrWhiteSpace(status)
                                ? "等待扫码，手机确认后会自动继续。" : status;
                        }
                    }
                }
            }
            catch (Exception) { if (_closed) return; }
            await Task.Delay(200, token);
        }
    }

    private void RecoverQrLoad(CoreWebView2 core, JsonElement state)
    {
        if (state.GetProperty("qrReady").GetBoolean() || state.GetProperty("authenticated").GetBoolean())
        { _qrLoadRetried = true; return; }
        if (_qrLoadRetried || _closed || _saveFailed || _selectingVideo
            || DateTime.UtcNow - _qrNavigationStarted < TimeSpan.FromSeconds(_profile.RetryAfterSeconds)
            || (_profile.CheckLoginReady && state.GetProperty("loginReady").GetBoolean())
            || state.GetProperty("verification").GetBoolean()) return;
        _qrLoadRetried = true;
        ConnectionStatus.Text = "官网加载较慢，正在重试二维码…";
        core.Navigate(_profile.HomeUrl);
    }

    private async Task<bool> TrySavePlatformLoginAsync(bool authenticated, IReadOnlyList<WebsiteCookie> cookies)
    {
        var now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
        var domain = _profile.CookieDomain;
        var names = _profile.AuthCookieNames;
        if (_closed || _savingSession || _sessionSaved || !authenticated || !cookies.Any(cookie =>
            names.Contains(cookie.Name) && !string.IsNullOrWhiteSpace(cookie.Value)
            && (cookie.Domain.TrimStart('.').Equals(domain, StringComparison.OrdinalIgnoreCase)
                || cookie.Domain.EndsWith("." + domain, StringComparison.OrdinalIgnoreCase))
            && (cookie.Expires == 0 || cookie.Expires > now))) return false;
        _savingSession = true;
        ConnectionStatus.Text = "登录成功，正在连接…";
        try
        {
            await _save(cookies);
            if (_closed) return false;
            _sessionSaved = true;
            if (_platform == "douyin")
            {
                var shortVideo = Uri.TryCreate(_originalUrl, UriKind.Absolute, out var uri)
                    && uri.Host.Equals("v.douyin.com", StringComparison.OrdinalIgnoreCase) && uri.AbsolutePath.Length > 1;
                if (shortVideo || SelectedVideoUrl("douyin", _originalUrl, "").Length > 0)
                { VideoUrl = _originalUrl; return true; }
                ShowDouyinVideoPicker();
                return false;
            }
            VideoUrl = _originalUrl;
            ConnectionStatus.Text = "已连接，继续解析…";
            return true;
        }
        catch (Exception)
        {
            if (!_closed)
            {
                _saveFailed = true;
                ReloadButton.Content = "重试连接";
                ConnectionStatus.Text = "扫码已完成，但连接保存失败，请重试连接。";
            }
            return false;
        }
        finally { _savingSession = false; }
    }

    public static string SelectedVideoUrl(string platform, string currentUrl, string originalUrl)
    {
        bool HasVideo(string url)
        {
            if (PlatformForUrl(url) != platform || !Uri.TryCreate(url, UriKind.Absolute, out var uri)) return false;
            if (platform == "xiaohongshu") return Regex.IsMatch(uri.AbsolutePath, @"^/(explore|search_result|discovery/item|user/profile/[a-f0-9]{24})/[a-f0-9]{24}(/|$)", RegexOptions.IgnoreCase);
            if (Regex.IsMatch(uri.AbsolutePath, @"^/(share/|m/)?video/\d+(/|$)")) return true;
            return uri.Query.TrimStart('?').Split('&').Select(part => part.Split('=', 2)).Any(pair =>
                pair.Length == 2 && pair[0] is "modal_id" or "aweme_id" or "vid" or "item_id"
                && Regex.IsMatch(Uri.UnescapeDataString(pair[1]), @"^\d+$"));
        }
        return HasVideo(currentUrl) ? currentUrl : HasVideo(originalUrl) ? originalUrl : "";
    }

    public async Task<IReadOnlyList<WebsiteCookie>> ReadSessionCookiesAsync()
    {
        if (Website.CoreWebView2 is not { } core) return [];
        var cookies = new Dictionary<(string, string, string), WebsiteCookie>();
        var hosts = _platform == "douyin" ? new[] { "www.douyin.com", "www.iesdouyin.com" } : new[] { "www.xiaohongshu.com" };
        foreach (var host in hosts)
        foreach (var item in await core.CookieManager.GetCookiesAsync("https://" + host + "/"))
        {
            if (string.IsNullOrWhiteSpace(item.Name)) continue;
            var cookie = item.ToSystemNetCookie();
            // 防止 Unspecified DateTime.MinValue 在正时区调用 ToUniversalTime() 下溢抛出 ArgumentOutOfRangeException。
            long expires = 0;
            if (!item.IsSession && cookie.Expires > DateTime.UnixEpoch)
            {
                var utc = cookie.Expires.Kind == DateTimeKind.Utc
                    ? cookie.Expires
                    : cookie.Expires.Kind == DateTimeKind.Local
                        ? cookie.Expires.ToUniversalTime()
                        : DateTime.SpecifyKind(cookie.Expires, DateTimeKind.Utc);
                expires = new DateTimeOffset(utc).ToUnixTimeSeconds();
            }
            if (expires > 0 && expires <= DateTimeOffset.UtcNow.ToUnixTimeSeconds()) continue;
            cookies[(cookie.Domain, cookie.Name, cookie.Path)] = new(cookie.Domain, cookie.Name, cookie.Value,
                cookie.Path, cookie.Secure, cookie.HttpOnly, expires);
        }
        return cookies.Values.ToArray();
    }

    private void Home_Click(object sender, RoutedEventArgs e)
    {
        if (Website.CoreWebView2 is { } core) core.Navigate(_profile.HomeUrl);
    }

    private void Reload_Click(object sender, RoutedEventArgs e) =>
        _ = RunConnectionOperationAsync("刷新登录窗口", ReloadWebsiteAsync, "刷新未完成，请重试。");

    private async Task ReloadWebsiteAsync()
    {
        if (_saveFailed)
        { _saveFailed = false; ConnectionStatus.Text = "正在重试连接…"; return; }
        if (Website.CoreWebView2 is not { } core) return;
        ConnectionStatus.Text = _selectingVideo ? "正在刷新网页…" : "正在刷新二维码…";
        _qrLoadRetried = false;
        _qrNavigationStarted = DateTime.UtcNow;
        if (IsActive) Website.Focus();
        if (!_selectingVideo && await core.ExecuteScriptAsync(_profile.RefreshScript) == "true") return;
        if (!_closed) Website.Reload();
    }

    private void Cancel_Click(object sender, RoutedEventArgs e) => Close();

    private void UseVideo_Click(object sender, RoutedEventArgs e) =>
        _ = RunConnectionOperationAsync("保存平台登录状态", UseVideoAsync, "连接未能保存，请检查本地引擎连接后重试。");

    private async Task UseVideoAsync()
    {
        var url = SelectedVideoUrl(_platform, Website.Source?.AbsoluteUri ?? "", _originalUrl);
        if (url.Length == 0) { ConnectionStatus.Text = "请先打开要下载的视频，再点击“使用此视频”。"; return; }
        UseVideoButton.IsEnabled = false;
        try
        {
            var cookies = await ReadSessionCookiesAsync();
            if (_closed) return;
            if (cookies.Count == 0 || _platform == "xiaohongshu" && !cookies.Any(c => c.Name == "web_session"))
            { ConnectionStatus.Text = "官网会话尚未就绪，请完成登录或刷新网页后重试。"; return; }
            await _save(cookies);
            if (_closed) return;
            VideoUrl = url;
            DialogResult = true;
        }
        finally { if (!_closed) UseVideoButton.IsEnabled = true; }
    }
}
