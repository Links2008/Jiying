using System.Threading;
using System.Globalization;
using System.Windows;
using System.IO;
using System.Text.Json;
using Windows.UI.Notifications;

namespace Jiying.Desktop;

public partial class App : Application
{
    private const string MutexName = @"Local\Jiying.NativeShell.Mutex";
    private const string ActivateName = @"Local\Jiying.NativeShell.Activate";
    private const string CompletedActivateName = @"Local\Jiying.NativeShell.Completed";
    private Mutex? _mutex;
    private bool _ownsMutex;
    private EventWaitHandle? _activate;
    private EventWaitHandle? _activateCompleted;
    private CancellationTokenSource? _listenerStop;
    private Task? _listener;

    private int _unhandledUiDialogCount;

    protected override void OnStartup(StartupEventArgs e)
    {
        var headless = e.Args.Any(a =>
            a.Equals("--self-test", StringComparison.OrdinalIgnoreCase)
            || a.Equals("--completion-notify", StringComparison.OrdinalIgnoreCase)
            || a.Equals("--notification-test", StringComparison.OrdinalIgnoreCase));
        DispatcherUnhandledException += (_, args) =>
        {
            DesktopDiagnostics.Write("界面未处理异常", args.Exception);
            // 无头命令或主窗口尚未加载完成时不吞异常、不弹模态框，交由顶层以非零码退出。
            if (headless || MainWindow is null || !MainWindow.IsLoaded) return;
            // 防止渲染帧或布局异常触发无限重入弹窗风暴：仅弹一次，后续继续抛异常退出。
            if (Interlocked.Increment(ref _unhandledUiDialogCount) == 1)
            {
                try
                {
                    MessageBox.Show(
                        $"即影遇到未处理的界面异常：{args.Exception.GetType().Name}（0x{args.Exception.HResult:X8}）\n" +
                        $"诊断日志：{DesktopDiagnostics.LogPath}",
                        "即影 · 异常提示",
                        MessageBoxButton.OK,
                        MessageBoxImage.Warning);
                }
                catch { }
                args.Handled = true;
            }
        };
        AppDomain.CurrentDomain.UnhandledException += (_, args) =>
        {
            if (args.ExceptionObject is Exception error) DesktopDiagnostics.Write("进程未处理异常", error);
        };
        TaskScheduler.UnobservedTaskException += (_, args) =>
        {
            DesktopDiagnostics.Write("后台任务异常", args.Exception.GetBaseException());
            args.SetObserved();
        };
        base.OnStartup(e);
        if (e.Args.Contains("--self-test", StringComparer.OrdinalIgnoreCase))
        {
            try
            {
                CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
                SelfCheck.Run();
                Shutdown(0);
            }
            catch (Exception error)
            {
                DesktopDiagnostics.Write("桌面程序自检", error);
                Shutdown(1);
            }
            return;
        }
        if (e.Args.Length == 3 && e.Args[0] == "--completion-notify")
        {
            if (!UiSettings.NotificationsEnabled()) { Shutdown(0); return; }
            try
            {
                var setting = WindowsNotifications.SendCompleted(e.Args[1], e.Args[2]);
                WindowsNotifications.RecordStatus(setting == NotificationSetting.Enabled
                    ? "软件内提示与 Windows 系统通知" : "Windows 已关闭此应用的系统通知；软件内提醒仍可用");
                Shutdown(0);
            }
            catch (Exception error)
            {
                WindowsNotifications.RecordStatus("系统通知未送达：" + error.Message);
                Shutdown(1);
            }
            return;
        }
        if (e.Args.Length == 2 && e.Args[0] == "--notification-test")
        {
            try
            {
                var setting = WindowsNotifications.SendCompleted("jiying-notification-probe", "即影通知功能测试（测试消息）");
                var recorded = false;
                for (var attempt = 0; attempt < 20 && !recorded && setting == NotificationSetting.Enabled; attempt++)
                {
                    var history = WindowsNotifications.IsPackagedApp()
                        ? ToastNotificationManager.History.GetHistory()
                        : ToastNotificationManager.History.GetHistory(WindowsNotifications.AppId);
                    recorded = history.Any(toast => toast.Group == "completed" && toast.Content.GetXml().Contains("即影通知功能测试"));
                    if (!recorded) Thread.Sleep(200);
                }
                File.WriteAllText(e.Args[1], JsonSerializer.Serialize(new { setting = setting.ToString(), recorded }));
                Shutdown(recorded ? 0 : 1);
            }
            catch (Exception error)
            {
                File.WriteAllText(e.Args[1], JsonSerializer.Serialize(new { error = error.ToString(), hresult = error.HResult, type = error.GetType().FullName }));
                Shutdown(1);
            }
            return;
        }
        var showCompleted = e.Args.Contains("--show-completed", StringComparer.OrdinalIgnoreCase);

        bool firstInstance;
        try
        {
            _mutex = new Mutex(true, MutexName, out firstInstance);
        }
        catch (UnauthorizedAccessException error)
        {
            DesktopDiagnostics.Write("打开单实例互斥量被拒（可能已有管理员权限实例）", error);
            try
            {
                MessageBox.Show("检测到已有即影实例正在运行（可能以管理员权限启动），请从任务栏切换到该窗口。",
                    "即影", MessageBoxButton.OK, MessageBoxImage.Information);
            }
            catch { }
            Shutdown(0);
            return;
        }
        _ownsMutex = firstInstance;
        if (!firstInstance)
        {
            SignalExistingInstance(showCompleted);
            Shutdown();
            return;
        }

        _activate = new EventWaitHandle(false, EventResetMode.AutoReset, ActivateName);
        _activateCompleted = new EventWaitHandle(false, EventResetMode.AutoReset, CompletedActivateName);
        _listenerStop = new CancellationTokenSource();
        var token = _listenerStop.Token;
        _listener = Task.Run(() => ListenForActivation(token));

        var enginePath = Path.Combine(AppContext.BaseDirectory, "engine", "JiyingEngine.exe");
        var startupEngine = new EngineClient(enginePath);
        // 预连接与窗口设置读取及构建并行，窗口接管取消和收尾。
        var windowStop = new CancellationTokenSource();
        var windowToken = windowStop.Token;
        var preconnect = Task.Run(() => startupEngine.EnsureConnectedAsync(true, windowToken), windowToken);
        MainWindow = new MainWindow(startupEngine, preconnect, windowStop);
        MainWindow.Show();
        if (showCompleted) ((MainWindow)MainWindow).ShowCompleted();
    }

    private static void SignalExistingInstance(bool showCompleted)
    {
        for (var i = 0; i < 10; i++)
        {
            try
            {
                using var signal = EventWaitHandle.OpenExisting(showCompleted ? CompletedActivateName : ActivateName);
                signal.Set();
                return;
            }
            catch (WaitHandleCannotBeOpenedException) { Thread.Sleep(100); }
            catch (UnauthorizedAccessException error)
            {
                DesktopDiagnostics.Write("唤醒已有高权限实例", error);
                try
                {
                    MessageBox.Show("检测到已有即影实例正在运行（可能以管理员权限启动），请从任务栏切换到该窗口。",
                        "即影", MessageBoxButton.OK, MessageBoxImage.Information);
                }
                catch { }
                return;
            }
        }
    }

    private void ListenForActivation(CancellationToken token)
    {
        try
        {
            WaitHandle[] signals = [token.WaitHandle, _activate!, _activateCompleted!];
            while (!token.IsCancellationRequested)
            {
                var signal = WaitHandle.WaitAny(signals);
                if (signal == 0) return;
                Dispatcher.InvokeAsync(() => ActivateWindow(signal == 2),
                    System.Windows.Threading.DispatcherPriority.Normal, token);
            }
        }
        catch (Exception error) { DesktopDiagnostics.Write("窗口激活监听", error); }
    }

    private void ActivateWindow(bool showCompleted)
    {
        if (MainWindow is not MainWindow window) return;
        if (window.WindowState == WindowState.Minimized) SystemCommands.RestoreWindow(window);
        window.Show();
        if (showCompleted) window.ShowCompleted();
        window.Activate();
        window.Topmost = true;
        window.Topmost = false;
    }

    protected override void OnExit(ExitEventArgs e)
    {
        _listenerStop?.Cancel();
        if (_listener is not null)
            _ = _listener.ContinueWith(_ =>
            {
                _activate?.Dispose();
                _activateCompleted?.Dispose();
                _listenerStop?.Dispose();
            }, CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        if (_ownsMutex)
        {
            try { _mutex?.ReleaseMutex(); }
            catch (ApplicationException) { }
            _ownsMutex = false;
        }
        _mutex?.Dispose();
        base.OnExit(e);
    }
}
