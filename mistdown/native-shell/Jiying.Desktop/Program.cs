namespace Jiying.Desktop;

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        // OCR 命令不构造 Application，也不占用桌面单实例或通知入口。
        if (args is ["--ocr-worker", var pipe])
            return Task.Run(() => FrameOcr.ServeAsync(pipe)).GetAwaiter().GetResult();
        if (args is ["--ocr-probe", var probe])
            return Task.Run(() => FrameOcr.ProbeAsync(probe)).GetAwaiter().GetResult();
        if (args is ["--ocr-frames", var directory, var output])
            return Task.Run(() => FrameOcr.ScanFileBatchAsync(directory, output)).GetAwaiter().GetResult();
        if (args.Length > 0 && args[0] is "--ocr-worker" or "--ocr-probe" or "--ocr-frames") return 2;

        var headless = args.Any(a =>
            a.Equals("--self-test", StringComparison.OrdinalIgnoreCase)
            || a.Equals("--completion-notify", StringComparison.OrdinalIgnoreCase)
            || a.Equals("--notification-test", StringComparison.OrdinalIgnoreCase));
        try
        {
            DesktopRendering.Initialize(args);
            var app = new App();
            app.InitializeComponent();
            return app.Run();
        }
        catch (Exception error)
        {
            DesktopDiagnostics.Write("程序启动失败", error);
            if (!headless)
            {
                try
                {
                    System.Windows.MessageBox.Show(
                        $"即影启动时遇到异常，未能打开主窗口。\n错误类型：{error.GetType().Name}（0x{error.HResult:X8}）\n" +
                        $"诊断日志：{DesktopDiagnostics.LogPath}\n\n如持续出现，请检查系统是否完整安装或是否被安全软件拦截。",
                        "即影 · 启动失败",
                        System.Windows.MessageBoxButton.OK,
                        System.Windows.MessageBoxImage.Error);
                }
                catch { }
            }
            return 1;
        }
    }
}
