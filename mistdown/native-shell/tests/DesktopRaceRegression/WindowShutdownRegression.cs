using Jiying.Desktop;

internal static class WindowShutdownRegression
{
    public static async Task Run()
    {
        var window = new MainWindow();
        window.Loaded -= window.Window_Loaded;
        var lifetime = window.WindowLifetime;
        var resume = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = false;
        var work = window.RunWindowOperationAsync("窗口关闭回归", async () =>
        {
            await resume.Task;
            cancelled = lifetime.Token.IsCancellationRequested;
        });

        try
        {
            window.Close();
            if (!lifetime.IsCancellationRequested || work.IsCompleted)
                throw new InvalidOperationException("关窗必须立即取消，同时允许在途操作自行收尾");
            if (!lifetime.Token.IsCancellationRequested)
                throw new InvalidOperationException("在途操作结束前应能读取取消令牌");
        }
        finally
        {
            resume.TrySetResult();
            await work.WaitAsync(TimeSpan.FromSeconds(3));
        }

        if (!cancelled) throw new InvalidOperationException("在途操作收尾时无法读取取消令牌");
        try { _ = lifetime.Token; }
        catch (ObjectDisposedException)
        {
            Console.WriteLine("通过：关窗立即发出取消，等在途操作结束后释放窗口令牌。");
            return;
        }
        throw new InvalidOperationException("在途操作结束后应释放窗口取消源");
    }
}
