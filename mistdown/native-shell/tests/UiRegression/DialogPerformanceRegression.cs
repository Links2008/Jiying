// 使用模拟引擎和隔离窗口验证清理弹窗、切页和在线听写，不发起外部请求。
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using Jiying.Desktop;

internal static class DialogPerformanceRegression
{
    private sealed class Handler : HttpMessageHandler
    {
        internal int Tests;
        internal int Pages;
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            var url = request.RequestUri!;
            var body = """{"ok":true,"asr_key_saved":true}""";
            if (url.AbsolutePath == "/api/v1/tasks")
            {
                Pages++;
                var next = url.Query.Contains("after=first");
                var response = new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(next ? """[{"id":"last","status":"completed","created_at":"1"}]"""
                        : """[{"id":"first","status":"completed","created_at":"2"},{"id":"live","status":"running"}]""")
                };
                response.Headers.Add("X-Jiying-History-Total", "2");
                response.Headers.Add("X-Jiying-Event-Sequence", "1");
                if (!next) response.Headers.Add("X-Jiying-History-Next", "first");
                return response;
            }
            if (url.AbsolutePath == "/api/v1/config/test-asr") Tests++;
            if (request.Content != null) await request.Content.ReadAsStringAsync(token);
            return new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(body) };
        }
    }

    internal static async Task Run(MainWindow w, Action<bool, string> check, string directory)
    {
        Directory.CreateDirectory(directory);
        var unc = MainWindow.ToSafeFileUri(@"\\nas\share\字幕 #1%20.mp4");
        check(unc.IsUnc && unc.Host == "nas" && unc.LocalPath == @"\\nas\share\字幕 #1%20.mp4", "网络路径保留主机与特殊字符");
        var handler = new Handler();
        ((HttpClient)w.Engine.RequestTransport).Dispose();
        w.Engine.RequestTransport = new HttpClient(handler);
        w.Engine.Port = 12345;
        check(await w.RefreshTasksAsync() && w.DoneTasks.Count == 1 && w.QueueTasks.Count == 1 &&
            w.LoadHistoryButton.Visibility == Visibility.Visible, "第一页含运行任务，允许继续翻页");
        await Task.WhenAll(w.LoadNextHistoryPageAsync(), w.LoadNextHistoryPageAsync());
        check(handler.Pages == 2 && w.DoneTasks.Count == 2 && w.QueueTasks.Count == 1 &&
            w.LoadHistoryButton.Visibility == Visibility.Collapsed, "分页追加保留现有任务并去重");
        w.ShowView("done");
        check(w.DoneView.Visibility == Visibility.Visible && w.DoneView.IsHitTestVisible, "目标页立即可操作");
        await Task.Delay(260);
        w.ShowDeleteDialog(Enumerable.Range(0,13).Select(i => new TaskItem { Id = $"demo{i}" }).ToArray(), true);
        await Task.Delay(330);
        foreach (var theme in new[] { "dark", "light" })
        {
            w.Settings.Theme = theme;
            var t = Stopwatch.StartNew();
            w.ApplyThemeWithTransition();
            Console.WriteLine($"主题 {theme} 同步耗时 {t.Elapsed.TotalMilliseconds:F2} ms");
            await Task.Delay(270);
            w.UpdateLayout();
            foreach (var radio in new[] { w.DeleteSubtitleChoice, w.DeleteVideoChoice, w.DeleteAllChoice })
            {
                var title = (TextBlock)((StackPanel)radio.Content).Children[0];
                check(((SolidColorBrush)title.Foreground).Color == ((SolidColorBrush)w.Resources["TextBrush"]).Color,
                      $"{theme} 标题随主题更新 {title.Text}");
            }
            var group = (StackPanel)w.ConfirmDeleteButton.Parent;
            var gap = group.TranslatePoint(new Point(),w.DeleteDialog).X -
                w.DeleteHint.TranslatePoint(new Point(w.DeleteHint.ActualWidth,0),w.DeleteDialog).X;
            check(gap >= 22 && group.ActualWidth > 0, $"说明和按钮间距 {gap:F1}");
            var view = w.DeleteDialog;
            var bitmap = new RenderTargetBitmap((int)Math.Ceiling(view.ActualWidth*1.5),
                (int)Math.Ceiling(view.ActualHeight*1.5),144,144,PixelFormats.Pbgra32);
            var drawing = new DrawingVisual();
            using (var context = drawing.RenderOpen())
                context.DrawRectangle(new VisualBrush(view), null, new Rect(view.RenderSize));
            bitmap.Render(drawing);
            var encoder = new PngBitmapEncoder();
            encoder.Frames.Add(BitmapFrame.Create(bitmap));
            using var file = File.Create(Path.Combine(directory, theme + ".png"));
            encoder.Save(file);
        }
        w.CloseModal();
        w.ShowView("settings");
        w.SpeechSettings.IsExpanded = true;
        w.AsrDetails.IsExpanded = true;
        w.ControlsAreLoading = true;
        w.AsrProviderSettingsBox.SelectedValue = "cloud";
        w.AsrVendorSettingsBox.SelectedValue = "openai";
        w.AsrModelSettingsBox.Text = "whisper-1";
        w.ControlsAreLoading = false;
        w.SyncDependentControls();
        w.AsrBaseSettingsBox.Text = "https://api.openai.com/v1";
        await Task.Delay(360);
        w.AsrCloudSettings.BringIntoView();
        await Task.Delay(200);
        var panel = w.AsrCloudSettings;
        var visual = new DrawingVisual();
        using (var context = visual.RenderOpen())
        {
            context.DrawRectangle((Brush)w.Resources["DialogBrush"], null, new Rect(panel.RenderSize));
            context.DrawRectangle(new VisualBrush(panel), null, new Rect(panel.RenderSize));
        }
        var screen = new RenderTargetBitmap((int)Math.Ceiling(panel.ActualWidth * 1.5), (int)Math.Ceiling(panel.ActualHeight * 1.5), 144,144,PixelFormats.Pbgra32);
        screen.Render(visual);
        var png = new PngBitmapEncoder();
        png.Frames.Add(BitmapFrame.Create(screen));
        using (var output = File.Create(Path.Combine(directory, "api.png"))) png.Save(output);
        w.AsrKeySettingsBox.Password = "isolated";
        w.AsrTestButton.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        check(await UiTiming.Until(() => handler.Tests == 1 && w.AsrTestButton.IsEnabled &&
              w.AsrTestStatus.Text.Contains("已接受")), "设置保存后调用听写检测并呈现结果");
        w.AsrModelSettingsBox.Text = "other";
        check(w.AsrTestStatus.Visibility == Visibility.Collapsed, "修改模型后旧测试结果失效");
    }
}
