using System.Net;
using System.Net.Http;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using Jiying.Desktop;

internal static class SimpleParseRegression
{
    internal static async Task Run(MainWindow window, Action<bool, string> check)
    {
        var engine = window.Engine;
        var previousApi = engine.RequestTransport;
        var previousPort = engine.Port;
        var input = window.UrlBox;
        var previousUrl = input.Text;
        var previousOpen = window.OpenYouTubeVerificationPage;
        var opened = new List<Uri>();
        window.OpenYouTubeVerificationPage = opened.Add;
        using var handler = new Handler();
        using var client = new HttpClient(handler);
        engine.RequestTransport = client;
        engine.Port = 12345;
        Task Probe() => window.ProbeAsync(false);
        try
        {
            foreach (var url in new[] { "https://www.bilibili.com/video/BVsample", "https://v.douyin.com/sample/", "https://xhslink.com/o/sample" })
            {
                input.Text = url;
                check(window.BilibiliLoginBar.Visibility == Visibility.Collapsed,
                    "粘贴平台链接时不提前显示账号配置：" + new Uri(url).Host);
            }
            check(handler.Probes == 0 && handler.Submissions == 0, "填写链接不解析，也不提交下载");
            await Probe();
            check(handler.Probes == 1 && window.ProbePanel.Visibility == Visibility.Visible,
                "显式解析后显示视频与画质");
            check(window.FormatList.SelectedItem is FormatInfo && handler.Submissions == 0,
                "解析完成预选画质，仍等待用户点击下载");
            handler.MoreQuality = true;
            await Probe();
            check(window.AccountQualityButton.Visibility == Visibility.Visible,
                "小红书公开档位较低时提供更多画质入口");
            handler.MoreQuality = false;
            handler.AuthRequired = true;
            await Probe();
            check(window.BilibiliLoginBar.Visibility == Visibility.Visible &&
                window.ParseFailure.Visibility == Visibility.Collapsed,
                "需要登录时只显示一个可继续的账号入口");
            handler.AuthRequired = false;
            await Probe();
            check(window.BilibiliLoginBar.Visibility == Visibility.Collapsed,
                "登录后解析成功收起账号区域");
            foreach (var url in new[] { "https://youtu.be/test", "https://www.youtube.com/watch?v=test" })
            {
                input.Text = url;
                handler.AuthRequired = false;
                await Probe();
                check(window.ProbePanel.Visibility == Visibility.Visible && window.BilibiliLoginBar.Visibility == Visibility.Collapsed,
                    "公开 YouTube 视频可直接解析");
                handler.AuthRequired = true;
                await Probe();
                check(window.BilibiliLoginBar.Visibility == Visibility.Visible && window.BilibiliLoginAdvanced.IsExpanded &&
                    window.AuthPlatformTitle.Text.Contains("YouTube") && window.ConnectPlatformButton.Visibility == Visibility.Visible &&
                    Equals(window.ConnectPlatformButton.Content, "在浏览器验证"),
                    "YouTube 要求验证时提供在浏览器打开原视频的入口");
                var beforeOpen = opened.Count;
                var beforeProbe = handler.Probes;
                window.ConnectPlatformButton.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
                check(opened.Count == beforeOpen + 1 && opened.LastOrDefault()?.AbsoluteUri == url &&
                    handler.Probes == beforeProbe && handler.SavedBrowser is null && handler.Submissions == 0,
                    "验证入口打开当前原视频，登录来源由用户主动保存");
            }
            var retryUrl = input.Text;
            window.ParseAuthSourceBox.SelectedValue = "firefox";
            window.ReadLoginButton.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
            for (var i = 0; i < 50 && window.ProbePanel.Visibility != Visibility.Visible; ++i) await Task.Delay(20);
            check(handler.SavedBrowser == "firefox" && handler.RefreshedUrl == retryUrl &&
                window.ProbePanel.Visibility == Visibility.Visible && handler.Submissions == 0,
                "用户主动选择后保存来源、刷新原链接并显示画质，不自动下载");
            handler.AuthRequired = true;
            input.Text = "https://youtube.com.example.org/test";
            await Probe();
            check(window.BilibiliLoginBar.Visibility == Visibility.Collapsed, "相似域名不触发 YouTube 连接入口");
            var openedBeforeSimilarUrl = opened.Count;
            window.ConnectPlatformButton.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
            check(opened.Count == openedBeforeSimilarUrl, "相似域名不能通过验证入口打开");
            handler.AuthRequired = false;
            handler.Gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
            var before = handler.Probes;
            var first = Probe();
            var second = Probe();
            check(handler.Probes == before + 1, "连续触发解析只发送一次请求");
            input.Text = "https://www.bilibili.com/video/BVnext";
            handler.Gate.TrySetResult();
            await Task.WhenAll(first, second);
            check(window.ProbePanel.Visibility == Visibility.Collapsed,
                "换链接后旧响应不能显示为新链接结果");
        }
        finally
        {
            input.Text = previousUrl;
            window.OpenYouTubeVerificationPage = previousOpen;
            engine.RequestTransport = previousApi;
            engine.Port = previousPort;
        }
    }

    private sealed class Handler : HttpMessageHandler
    {
        internal int Probes, Submissions;
        internal bool AuthRequired;
        internal bool MoreQuality;
        internal string? SavedBrowser, RefreshedUrl;
        internal TaskCompletionSource? Gate;
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (path == "/api/v1/config" && request.Method == HttpMethod.Post)
            {
                using var config = System.Text.Json.JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
                if (config.RootElement.TryGetProperty("youtube_cookies_from_browser", out var browser) &&
                    !config.RootElement.TryGetProperty("cookies_from_browser", out _))
                    SavedBrowser = browser.GetString();
                AuthRequired = false;
            }
            if (path == "/api/v1/tasks" && request.Method == HttpMethod.Post) Submissions++;
            if (path != "/api/v1/probe")
                return new(HttpStatusCode.OK) { Content = new StringContent("{}", Encoding.UTF8, "application/json") };
            Probes++;
            using var probe = System.Text.Json.JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
            if (probe.RootElement.GetProperty("force_refresh").GetBoolean())
                RefreshedUrl = probe.RootElement.GetProperty("url").GetString();
            if (Gate is not null) await Gate.Task; // 模拟已发出的响应晚于用户切换链接。
            var body = AuthRequired
                ? """{"detail":{"code":"E-AUTH-301","message":"请登录","suggestion":"连接后继续"}}"""
                : """{"title":"隔离平台测试","duration":15,"quality_notice":"NOTICE","formats":[{"format_id":"best","height":1080,"label":"1080p","ext":"mp4"}]}""".Replace("NOTICE", MoreQuality ? "当前最高 1080p。可连接小红书尝试更多画质。" : "");
            return new(AuthRequired ? HttpStatusCode.Forbidden : HttpStatusCode.OK)
                { Content = new StringContent(body, Encoding.UTF8, "application/json") };
        }
    }
}
