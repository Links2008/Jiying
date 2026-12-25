using System.IO;
using System.Text.Json;

namespace Jiying.Desktop;

internal static class SelfCheck
{
    public static void Run()
    {
        if (DesktopRendering.CpuOnly && (DesktopRendering.NativeBackdrop || DesktopRendering.Animations ||
            System.Windows.Media.RenderOptions.ProcessRenderMode != System.Windows.Interop.RenderMode.SoftwareOnly))
            throw new InvalidDataException("软件渲染模式未生效");
        var probe = JsonSerializer.Deserialize<ProbeResult>(
            """{"engine":"yt-dlp","title":"demo","duration":10,"formats":[{"format_id":"18","label":"360p","fps":30,"filesize":1048576}]}""",
            EngineClient.JsonOptions);
        if (probe?.Formats.Count != 1 || probe.Formats[0].FormatId != "18")
            throw new InvalidDataException("ProbeResult JSON mapping failed");

        var task = JsonSerializer.Deserialize<TaskItem>(
            """{"id":"abc","status":"running","progress":{"stage":"download","fraction":0.5,"speed_bps":1048576}}""",
            EngineClient.JsonOptions);
        if (task is null || task.IsTerminal || task.ProgressValue != 50 || task.SpeedText != "1.0 MB/s")
            throw new InvalidDataException("TaskItem JSON mapping failed");

        task.Status = "future-status";
        if (task.IsTerminal || task.StatusText != "future-status")
            throw new InvalidDataException("Unknown task statuses must remain visible");

        var staged = JsonSerializer.Deserialize<TaskItem>(
            """{"id":"weighted","status":"running","progress":{"stage":"transcribe","fraction":0.5},"stages":[{"stage":"download","status":"done"},{"stage":"extract","status":"done"},{"stage":"transcribe","status":"running"}]}""",
            EngineClient.JsonOptions);
        if (staged is null || Math.Abs(staged.ProgressValue - 62.5) > .01 || staged.StageViews.Count != 5)
            throw new InvalidDataException("Weighted task progress mapping failed");

        var request = new SubmitTaskRequest
        {
            Url = "https://example.test/video.mp4", Resolution = "1080p", Langs = ["zh", "en"],
            Burn = true, Bilingual = true, OutputDirectory = @"D:\Downloads", FontSize = 24,
            Position = "bottom", SourceLanguage = "en", Outline = 2
        };
        var json = JsonSerializer.Serialize(request, EngineClient.JsonOptions);
        if (!json.Contains("\"output_dir\"") || !json.Contains("\"source_lang\"") || !json.Contains("\"bilingual\": true"))
            throw new InvalidDataException("Full submit request JSON mapping failed");
        var settings = JsonSerializer.Serialize(new EngineConfigUpdate(), EngineClient.JsonOptions);
        if (settings.Contains("\"cookies\"") || settings.Contains("\"cookies_from_browser\""))
            throw new InvalidDataException("普通设置保存不得重写扫码登录状态");
        var probeReq = System.Net.Http.Json.JsonContent.Create(
            new { url = "https://example.test/video.mp4", force_refresh = false },
            options: EngineClient.JsonOptions);
        var probeBody = probeReq.ReadAsStringAsync().GetAwaiter().GetResult();
        if (!probeBody.Contains("\"url\"") || !probeBody.Contains("\"force_refresh\""))
            throw new InvalidDataException("Probe HTTP JSON serialization failed");
        var payload = System.Xml.Linq.XDocument.Parse(WindowsNotifications.Payload("下载<&>", "标题含有 & 和 < 字符"));
        if (payload.Descendants("text").First().Value != "下载<&>")
            throw new InvalidDataException("Windows 通知必须正确转义视频标题");
    }
}
