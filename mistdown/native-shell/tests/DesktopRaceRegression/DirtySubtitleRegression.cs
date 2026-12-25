// 实际 WPF 编辑器关闭时必须保护未保存内容；仅自动回复测试自身的原生确认框。
using System.Net;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Jiying.Desktop;

internal static class DirtySubtitleRegression
{

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern nint FindWindow(string className, string title);

    [DllImport("user32.dll")]
    private static extern bool PostMessage(nint window, uint message, nint wParam, nint lParam);

    [DllImport("user32.dll")]
    private static extern nint GetWindow(nint window, uint command);

    public static async Task Run(MainWindow window)
    {
        var engine = window.Engine;
        ((HttpClient)engine.RequestTransport).Dispose();
        using var handler = new SubtitleHandler();
        engine.RequestTransport = new HttpClient(handler);
        var artifact = new ArtifactItem { Id = 91, Kind = "subtitle", Path = "draft.srt", Language = "en", TaskId = "dirty-editor" };
        window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
        await WaitUntil(() => Text(window) == "saved-baseline", "隔离编辑器没有加载");
        ((TextBox)window.FindName("SubtitleTextBox")).Text = "unsaved-user-correction";
        using var stop = new CancellationTokenSource();
        var owner = new System.Windows.Interop.WindowInteropHelper(window).Handle;
        var answer = ReplyAsync(owner, "未保存的字幕", 7, stop.Token);
        try
        {
            window.CloseModal();
            await Task.Delay(400);
            if (((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed)
            {
                window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
                await WaitUntil(() => Text(window) == "saved-baseline", "关闭后编辑器没有重新加载");
            }
            Require(Text(window) == "unsaved-user-correction", "关闭再打开字幕，未保存的修改被静默丢失");
            Require(await answer, "未保存修改关闭时没有提供保留选项");
            var keepEditor = ReplyAsync(owner, "未保存的字幕", 7, stop.Token);
            window.OpenModal((FrameworkElement)window.FindName("DeleteDialog"));
            Require(await keepEditor && Text(window) == "unsaved-user-correction" &&
                ((FrameworkElement)window.FindName("SubtitleDialog")).Visibility == Visibility.Visible,
                "切换对话框绕过了未保存字幕保护");
            var keepWindow = ReplyAsync(owner, "未保存的字幕", 7, stop.Token);
            window.Close();
            Require(window.IsVisible && Text(window) == "unsaved-user-correction",
                "主窗口退出时未保存字幕被静默丢失");
            Require(await keepWindow, "主窗口退出绕过了未保存字幕确认");
            // 保存成功后应能正常关闭，不能把编辑器变成不可关闭的对话框。
            handler.Conflict = true;
            Require(!await window.SaveSubtitleAsync() && Text(window) == "unsaved-user-correction"
                && handler.SavedText == "saved-baseline", "版本冲突时丢失本地修改或覆盖了另一份稿件");
            handler.Conflict = false;
            Require(await window.SaveSubtitleAsync(), "保存草稿失败");
            Require(await window.SaveSubtitleAsync(), "重复保存未使用上次返回的字幕版本");
            window.CloseModal();
            await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
                "已保存的编辑器不能关闭");
            window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
            await WaitUntil(() => Text(window) == "unsaved-user-correction" &&
                ((FrameworkElement)window.FindName("SubtitleDialog")).Visibility == Visibility.Visible, "已保存的修改没有重新载入");
            ((TextBox)window.FindName("SubtitleTextBox")).Text = "explicitly-discarded-later-correction";
            var discard = ReplyAsync(owner, "未保存的字幕", 6, stop.Token);
            window.CloseModal();
            Require(await discard, "显式丢弃没有弹出确认框");
            await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
                "显式丢弃后编辑器不能关闭");
            window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
            await WaitUntil(() => Text(window) == "unsaved-user-correction" &&
                ((FrameworkElement)window.FindName("SubtitleDialog")).Visibility == Visibility.Visible, "丢弃操作覆盖了已保存的字幕");
            window.CloseModal();
            await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
                "已保存的编辑器不能关闭");
            Console.WriteLine("通过：实际 WPF 未保存字幕默认保留、保存后可关闭、显式丢弃不覆盖已保存内容。");
            await RunTableEditor(window, handler, artifact, owner, stop.Token);
            await RunAssEditor(window, handler);
        }
        finally { stop.Cancel(); }
    }

    private static async Task RunTableEditor(MainWindow window, SubtitleHandler handler, ArtifactItem artifact,
        nint owner, CancellationToken token)
    {
        var original = "1\r\n00:00:00,000 --> 00:00:01,000\r\n原文\r\n\r\n" + string.Concat(
            Enumerable.Range(2, 1499).Select(number => $"{number}\r\n00:00:01,000 --> 00:00:02,000\r\n逐条字幕 {number}\r\n\r\n"));
        handler.SavedText = original;
        window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
        var rows = (DataGrid)window.FindName("SubtitleRows");
        TextBox? FirstInput() => rows.ItemContainerGenerator.ContainerFromIndex(0) is DataGridRow row
            ? FindCueEditor(row) : null;
        await WaitUntil(() => rows.Items.Count == 1500 && FirstInput() is not null, "长字幕没有加载");
        var input = FirstInput()!;
        input.Focus();
        input.SetCurrentValue(TextBox.TextProperty, "逐条修改");
        Require(((SubtitleCue)rows.Items[0]).Text == input.Text, "当前字幕输入没有写入对应行");
        Require(Text(window) == original, "长字幕每次键入仍同步生成完整保存稿");
        var keep = ReplyAsync(owner, "未保存的字幕", 7, token);
        window.CloseModal();
        Require(await keep && input.Text == "逐条修改", "逐条字幕退出时没有保护未保存的文字");
        input.SetCurrentValue(TextBox.TextProperty, "");
        Require(!await window.SaveSubtitleAsync() && handler.SavedText == original,
            "空字幕被当成有效文档保存");
        input.Focus();
        input.SetCurrentValue(TextBox.TextProperty, "当前行保存稿");
        Require(await window.SaveSubtitleAsync() && handler.SavedText == original.Replace("原文", "当前行保存稿"),
            "保存没有发送当前行的编辑或改动了其余字幕和时间轴");
        input.SetCurrentValue(TextBox.TextProperty, "显式丢弃这行");
        var discard = ReplyAsync(owner, "未保存的字幕", 6, token);
        window.CloseModal();
        Require(await discard, "逐条字幕未提供丢弃确认");
        await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
            "丢弃逐条修改后编辑器不能关闭");
        window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
        await WaitUntil(() => rows.Items.Count == 1500 && FirstInput() is not null, "已保存的逐条字幕没有重新打开");
        input = FirstInput()!;
        Require(input.Text == "当前行保存稿", "显式丢弃覆盖了上次保存的行");
        input.Focus();
        input.SetCurrentValue(TextBox.TextProperty, "重新生成采用最新修改");
        window.RerenderSubtitle_Click(window, new RoutedEventArgs());
        await WaitUntil(() => handler.RerenderedText == original.Replace("原文", "重新生成采用最新修改"),
            "重新生成视频没有使用刚保存的逐条字幕");
        await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
            "重新生成后已保存的编辑器不能关闭");
        Require(rows.ItemsSource is null, "关闭逐条编辑器后仍持有字幕行");
        Console.WriteLine("通过：长字幕仅在保存时提交当前行，关闭保留与丢弃有效，重新生成使用最新保存稿。");
    }

    private static async Task RunAssEditor(MainWindow window, SubtitleHandler handler)
    {
        const string ass = "[Script Info]\nScriptType: v4.00+\n\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,测试人名";
        handler.SavedText = ass;
        var artifact = new ArtifactItem { Id = 92, Kind = "person_notes", Path = "names.ass", TaskId = "dirty-editor" };
        window.Artifact_Click(new Button { Tag = artifact }, new RoutedEventArgs());
        await WaitUntil(() => Text(window) == ass, "ASS 文本没有加载");
        var input = (TextBox)window.FindName("SubtitleTextBox");
        Require(input.Visibility == Visibility.Visible && input.IsUndoEnabled, "ASS 编辑丢失了文本格式或撤销功能");
        input.Text = ass.Replace("测试人名", "修正人名");
        Require(await window.SaveSubtitleAsync() && handler.SavedText == input.Text, "ASS 保存没有使用原文编辑区");
        window.CloseModal();
        await WaitUntil(() => ((FrameworkElement)window.FindName("ModalOverlay")).Visibility == Visibility.Collapsed,
            "保存后的 ASS 编辑器不能关闭");
    }

    private static TextBox? FindCueEditor(DependencyObject root)
    {
        if (root is TextBox editor) return editor;
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(root); i++)
        {
            var child = FindCueEditor(VisualTreeHelper.GetChild(root, i));
            if (child is not null) return child;
        }
        return null;
    }

    private static async Task<bool> ReplyAsync(nint owner, string title, nint command, CancellationToken token)
    {
        return await Task.Run(async () =>
        {
            var deadline = DateTime.UtcNow + TimeSpan.FromSeconds(5);
            while (DateTime.UtcNow < deadline && !token.IsCancellationRequested)
            {
                var dialog = FindWindow("#32770", title);
                if (dialog != 0 && GetWindow(dialog, 4) == owner)
                    return PostMessage(dialog, 0x0111, command, 0); // WM_COMMAND，IDYES 或 IDNO；只处理本测试窗口。
                await Task.Delay(20);
            }
            return false;
        });
    }

    private static string Text(MainWindow window) => ((TextBox)window.FindName("SubtitleTextBox")).Text;
    private static void Require(bool condition, string message) { if (!condition) throw new Exception(message); }

    private static async Task WaitUntil(Func<bool> predicate, string message)
    {
        var end = DateTime.UtcNow + TimeSpan.FromSeconds(5);
        while (!predicate() && DateTime.UtcNow < end) await Task.Delay(20);
        Require(predicate(), message);
    }

    private sealed class SubtitleHandler : HttpMessageHandler
    {
        private string _revision = Guid.NewGuid().ToString("N");
        public bool Conflict { get; set; }
        public string SavedText { get; set; } = "saved-baseline";
        public string? RerenderedText { get; private set; }

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            if (request.Method == HttpMethod.Put)
            {
                using var document = System.Text.Json.JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
                Require(document.RootElement.GetProperty("revision").GetString() == _revision, "保存时字幕版本错误");
                if (Conflict) return new HttpResponseMessage(HttpStatusCode.Conflict)
                {
                    Content = new StringContent("{\"detail\":\"字幕版本已变化\"}", Encoding.UTF8, "application/json")
                };
                _revision = Guid.NewGuid().ToString("N");
                SavedText = document.RootElement.GetProperty("text").GetString()!;
            }
            if (request.RequestUri!.AbsolutePath.EndsWith("/rerender", StringComparison.Ordinal))
                RerenderedText = SavedText;
            var response = request.RequestUri.AbsolutePath == "/api/v1/tasks" ? "[]" :
                System.Text.Json.JsonSerializer.Serialize(new { text = SavedText, revision = _revision, ok = true });
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(response, Encoding.UTF8, "application/json")
            };
        }
    }
}
