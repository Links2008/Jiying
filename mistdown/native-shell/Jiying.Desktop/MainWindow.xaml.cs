using System.Collections.ObjectModel;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Win32;

namespace Jiying.Desktop;

public partial class MainWindow : Window
{
    private readonly CancellationTokenSource _stop;
    private readonly CancellationToken _windowToken;
    private EngineClient _engine;
    private Task<bool>? _preconnectTask;
    private readonly UiSettings _ui = UiSettings.Load();
    private bool _windowInitialized;
    private volatile bool _windowClosed;
    private int _windowOperations;
    private int _resourcesDisposed;
    private DispatcherTimer? _styleSaveTimer;
    internal EngineClient Engine => _engine;
    internal UiSettings Settings => _ui;
    internal CancellationTokenSource WindowLifetime => _stop;

    internal void AttachEngine(EngineClient engine)
    {
        _preconnectTask = null;
        _engine.Dispose();
        _engine = engine;
    }

    public MainWindow() : this(null, null, new CancellationTokenSource()) { }

    internal MainWindow(EngineClient? startupEngine, Task<bool>? preconnectTask, CancellationTokenSource stop)
    {
        _stop = stop;
        _windowToken = stop.Token;
        _engine = startupEngine ?? new EngineClient(Path.Combine(AppContext.BaseDirectory, "engine", "JiyingEngine.exe"));
        _preconnectTask = preconnectTask;
        InitializeComponent();
        var smallestFont = (int)FontSizeSlider.Minimum;
        BilingualBottomSizeSlider.Ticks = new DoubleCollection(Enumerable.Range(smallestFont,
            (int)FontSizeSlider.Maximum - smallestFont + 1).Select(size => (double)size).Prepend(0));
        Closing += Window_Closing;
        // 安全读取系统文本缩放并限制合理上限，防止异常注册表值崩溃或小屏/225% 缩放下按钮溢出屏幕。
        var textScale = ReadTextScaleFactor();
        RootGrid.LayoutTransform = new ScaleTransform(textScale, textScale);
        ClampWindowToWorkArea();
        DataContext = this;
        DoneTaskItems.Collection = DoneTasks;
        BuildLanguageChoices();
        EnsureSavedFontChoice();
        ApplyUiSettings();
        ShowView("parse");
        _loadingControls = false;
    }

    private static double ReadTextScaleFactor()
    {
        try
        {
            var raw = Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Accessibility", "TextScaleFactor", 100);
            var parsed = raw switch
            {
                int i => i,
                long l => l,
                double d => d,
                string s when double.TryParse(s, System.Globalization.NumberStyles.Float,
                    System.Globalization.CultureInfo.InvariantCulture, out var v) => v,
                _ => 100d
            };
            if (!double.IsFinite(parsed) || parsed <= 0) return 1.0;
            return Math.Clamp(parsed / 100d, 1.0, 1.6);
        }
        catch { return 1.0; }
    }

    private void ClampWindowToWorkArea()
    {
        var area = SystemParameters.WorkArea;
        if (area.Width <= 0 || area.Height <= 0) return;
        MinWidth = Math.Min(MinWidth, Math.Max(640, area.Width - 24));
        MinHeight = Math.Min(MinHeight, Math.Max(420, area.Height - 24));
        if (Width > area.Width - 16) Width = Math.Max(MinWidth, area.Width - 16);
        if (Height > area.Height - 16) Height = Math.Max(MinHeight, area.Height - 16);
    }

    internal void Window_Loaded(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("窗口初始化", InitializeWindowAsync);

    private async Task InitializeWindowAsync()
    {
        if (_windowInitialized) return;
        _windowInitialized = true;
        UpdateWindowClip();
        UpdateResponsiveLayout();
        LayoutBackground();
        SetConnection(false, "正在连接引擎");
        try
        {
            var preconnect = _preconnectTask;
            _preconnectTask = null;
            var connected = preconnect is not null
                ? await preconnect
                : await _engine.EnsureConnectedAsync(true, _windowToken);
            _windowToken.ThrowIfCancellationRequested();
            if (connected)
            {
                SetConnection(true, $"引擎已连接 · {_engine.Port}");
                await RefreshTasksAsync();
            }
            else
            {
                SetConnection(false, "引擎未连接");
                ShowError(string.IsNullOrWhiteSpace(_engine.ConnectionHint)
                    ? "本地视频引擎在 60 秒内没有就绪，界面会继续尝试重连。"
                    : _engine.ConnectionHint);
            }
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { return; }
        catch (Exception ex)
        {
            DesktopDiagnostics.Write("引擎初始化", ex);
            SetConnection(false, "引擎连接失败");
            ShowError(ex.Message);
        }

        if (_stop.IsCancellationRequested) return;
        _ = RunWindowOperationAsync("引擎连接检查", () => PollLoopAsync(_windowToken), _windowToken);
        _ = RunWindowOperationAsync("下载事件监听", () => EventLoopAsync(_windowToken), _windowToken);
        if (_engine.IsConnected) await RefreshYtDlpStatusAsync();
    }

    private async Task PollLoopAsync(CancellationToken token)
    {
        var configConnection = -1L;
        var checkConnection = !_engine.IsConnected;
        while (!token.IsCancellationRequested)
        {
            try
            {
                if (checkConnection ? await _engine.EnsureConnectedAsync(true, token) : _engine.IsConnected)
                {
                    var version = _engine.ConnectionVersion;
                    SetConnection(true, $"引擎已连接 · {_engine.Port}");
                    var streamNeedsRecovery = checkConnection && (_streamConnection != version || !_streamSequenced);
                    if (_snapshotConnection != version || streamNeedsRecovery ||
                        _fullTaskRefresh || _changedTasks.Count > 0 || _progressUpdates.Count > 0)
                    {
                        if (_snapshotConnection != version || streamNeedsRecovery)
                            _fullTaskRefresh = true;
                        if (Environment.TickCount64 >= _taskRetryAfter)
                            await FlushTaskChangesAsync();
                    }
                    if (configConnection != version && await LoadConfigAsync(token))
                        configConnection = version;
                }
                else
                {
                    configConnection = -1;
                    SetConnection(false, string.IsNullOrWhiteSpace(_engine.ConnectionHint) ? "等待本地引擎" : "引擎未连接");
                }
            }
            catch (OperationCanceledException) when (token.IsCancellationRequested) { return; }
            catch (Exception error)
            {
                DesktopDiagnostics.Write("检查引擎连接", error);
                configConnection = -1;
                if (!_engine.IsConnected) SetConnection(false, "引擎已断开，正在重连");
            }

            checkConnection = true;
            try { await Task.Delay(TimeSpan.FromSeconds(5), token); }
            catch (OperationCanceledException) { return; }
        }
    }

    private static void Replace<T>(ObservableCollection<T> target, IEnumerable<T> items)
    {
        target.Clear();
        foreach (var item in items) target.Add(item);
    }

    internal void SetConnection(bool connected, string text)
    {
        if (_stop.IsCancellationRequested) return;
        if (!Dispatcher.CheckAccess())
        {
            Dispatcher.BeginInvoke(() => SetConnection(connected, text));
            return;
        }
        ConnectionText.Text = text;
        ConnectionText.ToolTip = connected || string.IsNullOrWhiteSpace(_engine.ConnectionHint) ? null : _engine.ConnectionHint;
    }

    private void WithControlLoading(Action action)
    {
        var previous = _loadingControls;
        _loadingControls = true;
        try { action(); }
        finally { _loadingControls = previous; }
    }

    private static string Selected(ComboBox box, string fallback = "") => box.SelectedValue?.ToString() ?? fallback;
    private static void Select(ComboBox box, string value, string fallback = "")
    {
        box.SelectedValue = value;
        if (box.SelectedIndex < 0 && !string.IsNullOrWhiteSpace(fallback)) box.SelectedValue = fallback;
        if (box.SelectedIndex < 0 && box.Items.Count > 0) box.SelectedIndex = 0;
    }
    private static int IntValue(string value, int fallback) => int.TryParse(value, out var parsed) ? parsed : fallback;
    private static BitmapImage BitmapFromBytes(byte[] bytes, int decodeWidth = 0)
    {
        using var stream = new MemoryStream(bytes);
        var bitmap = new BitmapImage();
        bitmap.BeginInit();
        bitmap.CacheOption = BitmapCacheOption.OnLoad;
        if (decodeWidth > 0) bitmap.DecodePixelWidth = decodeWidth;
        bitmap.StreamSource = stream;
        bitmap.EndInit();
        bitmap.Freeze();
        return bitmap;
    }

    private void Window_Closing(object? sender, System.ComponentModel.CancelEventArgs e)
    {
        // Alt+F4、系统关闭与自绘关闭按钮均要保留用户尚未保存的字幕修改。
        if (ConfirmDiscardSubtitleChanges()) return;
        e.Cancel = true;
        _windowClosing = false;
        RootGrid.BeginAnimation(OpacityProperty, null);
        RootGrid.Opacity = 1;
        RootGrid.RenderTransform = null;
    }

    private async void Window_Closed(object? sender, EventArgs e)
    {
        CancelSubtitlePlayback();
        DisposeSubtitlePlaybackClock();
        StopWheelScroll();
        if (_styleSaveTimer is not null)
        {
            if (_styleSaveTimer.IsEnabled) FlushStyleSave();
            _styleSaveTimer.Tick -= StyleSaveTimer_Tick;
            _styleSaveTimer = null;
        }
        // 退出时等待最后一次原子替换，避免窗口关闭后进程先于后台写入结束。
        _ui.PendingWrites.GetAwaiter().GetResult();
        _stop.Cancel();
        if (_taskUpdateTimer is not null)
        {
            _taskUpdateTimer.Stop();
            _taskUpdateTimer.Tick -= TaskUpdateTick;
        }
        var preconnect = _preconnectTask;
        _preconnectTask = null;
        if (preconnect is not null)
        {
            try { await preconnect; }
            catch (OperationCanceledException) when (_windowToken.IsCancellationRequested) { }
            catch (Exception error) { DesktopDiagnostics.Write("窗口关闭时的引擎预连接", error); }
        }
        _windowClosed = true;
        DisposeWindowResourcesIfIdle();
    }

    private void DisposeWindowResourcesIfIdle()
    {
        // Close 已发出取消，由仍在处理请求的操作先完成清理；原子交换保证幂等释放。
        if (!_windowClosed || Volatile.Read(ref _windowOperations) != 0) return;
        if (Interlocked.Exchange(ref _resourcesDisposed, 1) != 0) return;
        _engine.Dispose();
        _configSaveLock.Dispose();
        _refreshLock.Dispose();
        _stop.Dispose();
    }

    private void StyleSaveTimer_Tick(object? sender, EventArgs e) => FlushStyleSave();

    private void SaveStyleSoon()
    {
        if (_styleSaveTimer is null)
        {
            _styleSaveTimer = new DispatcherTimer(DispatcherPriority.Background, Dispatcher)
            {
                Interval = TimeSpan.FromMilliseconds(250)
            };
            _styleSaveTimer.Tick += StyleSaveTimer_Tick;
        }
        _styleSaveTimer.Stop();
        _styleSaveTimer.Start();
    }

    private void FlushStyleSave()
    {
        _styleSaveTimer?.Stop();
        _ui.Save();
    }

    internal async Task RunWindowOperationAsync(string operation, Func<Task> action, CancellationToken expectedCancellation = default)
    {
        if (_stop.IsCancellationRequested) return;
        Interlocked.Increment(ref _windowOperations);
        try { await action(); }
        catch (OperationCanceledException error) when (_windowToken.IsCancellationRequested ||
            expectedCancellation.IsCancellationRequested && error.InnerException is not TimeoutException) { }
        catch (Exception error)
        {
            DesktopDiagnostics.Write(operation, error);
            if (!_stop.IsCancellationRequested) ShowError(error.Message);
        }
        finally
        {
            Interlocked.Decrement(ref _windowOperations);
            DisposeWindowResourcesIfIdle();
        }
    }
}
