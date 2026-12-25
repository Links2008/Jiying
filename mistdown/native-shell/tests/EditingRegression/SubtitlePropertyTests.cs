using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Text;
using Jiying.Desktop;
using Xunit;

namespace Jiying.Tests;

/// <summary>
/// 桌面核心模型属性测试：覆盖双端 SRT 契约、换行校验防绕过、原文匹配算法等价性与异步连接代际保护。
/// </summary>
public sealed class SubtitlePropertyTests
{
    private static readonly string[] LineTokens =
    [
        "你好世界", "测试字幕", "Hello", "world", "2026", "AI", "双语对照", "A-B", "{brace}", @"path\keep"
    ];

    private static string FormatTimestamp(long totalMs, bool oneDigitHour, char msSep, int msDigits)
    {
        var h = totalMs / 3_600_000;
        var rem = totalMs % 3_600_000;
        var m = rem / 60_000;
        rem %= 60_000;
        var s = rem / 1_000;
        var ms = rem % 1_000;
        var hourText = oneDigitHour && h < 10 ? h.ToString() : h.ToString("D2");
        var msText = msDigits switch
        {
            1 => (ms / 100).ToString("D1"),
            2 => (ms / 10).ToString("D2"),
            _ => ms.ToString("D3"),
        };
        return $"{hourText}:{m:D2}:{s:D2}{msSep}{msText}";
    }

    private static string RandomCueBody(Random rng, int maxLines = 3)
    {
        var lineCount = rng.Next(1, maxLines + 1);
        var lines = new string[lineCount];
        for (var i = 0; i < lineCount; i++)
        {
            var words = rng.Next(1, 5);
            var sb = new StringBuilder();
            for (var w = 0; w < words; w++)
            {
                if (w > 0) sb.Append(' ');
                sb.Append(LineTokens[rng.Next(LineTokens.Length)]);
            }
            lines[i] = sb.ToString();
        }
        return string.Join("\n", lines);
    }

    [Fact]
    public void SrtParseAndSerializeRoundtripHoldsAcrossGeneratedFormats()
    {
        var rng = new Random(20261203);
        for (var trial = 0; trial < 200; trial++)
        {
            var newline = rng.Next(2) == 0 ? "\r\n" : "\n";
            var withBom = rng.Next(2) == 0;
            var msSep = rng.Next(2) == 0 ? ',' : '.';
            var oneDigitHour = rng.Next(2) == 0;
            var msDigits = rng.Next(1, 4);
            var cueCount = rng.Next(1, 8);
            // 覆盖普通时长与超过 100 小时的 3 位小时时间戳。
            long cursor = rng.Next(4) == 0 ? 360_000_000L + rng.Next(0, 5_000_000) : rng.Next(0, 600_000);
            var sb = new StringBuilder();
            if (withBom) sb.Append('\ufeff');
            var expectedBodies = new List<string>(cueCount);
            for (var i = 0; i < cueCount; i++)
            {
                if (i > 0) sb.Append(newline).Append(newline);
                var gap = rng.Next(0, 3_000);
                // 保证在截短毫秒精度后仍满足 end > start。
                var unit = msDigits == 1 ? 100 : (msDigits == 2 ? 10 : 1);
                var start = ((cursor + gap) / unit) * unit;
                var end = start + rng.Next(1, 50) * unit;
                cursor = end;
                var body = RandomCueBody(rng);
                expectedBodies.Add(body.Replace("\n", newline));
                sb.Append(i + 1).Append(newline)
                  .Append(FormatTimestamp(start, oneDigitHour, msSep, msDigits))
                  .Append(" --> ")
                  .Append(FormatTimestamp(end, oneDigitHour, msSep, msDigits))
                  .Append(newline)
                  .Append(body.Replace("\n", newline));
            }
            sb.Append(newline);

            var raw = sb.ToString();
            var doc = SubtitleDocument.Parse(raw);
            Assert.Equal(cueCount, doc.Cues.Count);
            Assert.Equal(raw, doc.Serialize(validate: true));

            // 随机编辑某一条后重新序列化与再解析，结构与文本必须保持严格一致。
            var pick = rng.Next(cueCount);
            var edited = RandomCueBody(rng, maxLines: 2);
            doc.Cues[pick].Text = edited;
            var saved = doc.Serialize(validate: true);
            var reparsed = SubtitleDocument.Parse(saved);
            Assert.Equal(cueCount, reparsed.Cues.Count);
            Assert.Equal(edited.Replace("\n", newline), reparsed.Cues[pick].Text);
        }
    }

    [Fact]
    public void SerializeValidateRejectsAllNewlineInjectionCounterexamples()
    {
        const string sample = "1\r\n00:00:00,000 --> 00:00:02,000\r\n原文本\r\n\r\n2\r\n00:00:02,000 --> 00:00:04,000\r\n第二句\r\n";
        string[] malicious =
        [
            "",
            "   \t  ",
            "a\r\rb",
            "a\r \rb",
            "a\r\t\rb",
            "a\n\nb",
            "a\r\n\r\nb",
            "a\n   \nb",
            "\n首行空行",
            "\r首行回车",
            "尾行空行\n",
            "尾行回车\r",
            "尾行CRLF\r\n",
        ];
        foreach (var bad in malicious)
        {
            var doc = SubtitleDocument.Parse(sample);
            doc.Cues[0].Text = bad;
            Assert.Throws<FormatException>(() => doc.Serialize(validate: true));
        }
    }

    [Fact]
    public void SetReferenceMatchesBruteForceOracleAcrossNestedAndOverlappingIntervals()
    {
        var rng = new Random(20261204);
        for (var trial = 0; trial < 200; trial++)
        {
            var refCount = rng.Next(1, 25);
            var cueCount = rng.Next(1, 25);
            var refs = new List<(long Start, long End, string Text)>(refCount);
            var cues = new List<(long Start, long End, string Text)>(cueCount);

            // 刻意注入贯穿全片的长跨度字幕与任意嵌套重叠区间。
            refs.Add((0, 120_000, "全片长字幕"));
            for (var i = 1; i < refCount; i++)
            {
                var s = rng.Next(0, 100_000);
                var e = s + rng.Next(50, 20_000);
                refs.Add((s, e, $"原文-{i}"));
            }
            for (var i = 0; i < cueCount; i++)
            {
                var s = rng.Next(0, 100_000);
                var e = s + rng.Next(50, 15_000);
                cues.Add((s, e, $"译文-{i}"));
            }

            static string BuildSrt(List<(long Start, long End, string Text)> list)
            {
                var sb = new StringBuilder();
                for (var i = 0; i < list.Count; i++)
                {
                    if (i > 0) sb.Append("\n\n");
                    sb.Append(i + 1).Append('\n')
                      .Append(FormatTimestamp(list[i].Start, false, ',', 3))
                      .Append(" --> ")
                      .Append(FormatTimestamp(list[i].End, false, ',', 3))
                      .Append('\n').Append(list[i].Text);
                }
                return sb.ToString() + "\n";
            }

            var refSrt = BuildSrt(refs);
            var cueSrt = BuildSrt(cues);
            var doc = SubtitleDocument.Parse(cueSrt);
            doc.SetReference(refSrt);

            // 用暴力 O(N*M) 参考预言机逐条核对等价性与输出顺序。
            var orderedRefs = SubtitleDocument.Parse(refSrt).Cues.OrderBy(c => c.Start).ToArray();
            foreach (var cue in doc.Cues)
            {
                var expectedMatches = orderedRefs
                    .Where(r => r.Start < cue.End && r.End > cue.Start)
                    .Select(r => r.Text)
                    .ToArray();
                var expected = expectedMatches.Length == 0 ? "未找到对应原文" : string.Join("\n", expectedMatches);
                Assert.Equal(expected, cue.ReferenceText);
            }
        }
    }

    [Fact]
    public void SetReferenceDoesNotDegradeToQuadraticWithFullSpanReference()
    {
        const int n = 4000;
        var refSb = new StringBuilder();
        var cueSb = new StringBuilder();
        refSb.Append("1\n00:00:00,000 --> 05:00:00,000\n贯穿全片水印\n\n");
        for (var i = 0; i < n; i++)
        {
            long s = i * 2_000L;
            long e = s + 1_500L;
            refSb.Append(i + 2).Append('\n')
                 .Append(FormatTimestamp(s, false, ',', 3)).Append(" --> ")
                 .Append(FormatTimestamp(e, false, ',', 3)).Append("\n原文").Append(i).Append("\n\n");
            cueSb.Append(i + 1).Append('\n')
                 .Append(FormatTimestamp(s + 100, false, ',', 3)).Append(" --> ")
                 .Append(FormatTimestamp(e - 100, false, ',', 3)).Append("\n译文").Append(i).Append("\n\n");
        }
        var doc = SubtitleDocument.Parse(cueSb.ToString());
        var sw = Stopwatch.StartNew();
        doc.SetReference(refSb.ToString());
        sw.Stop();

        Assert.True(sw.ElapsedMilliseconds < 1500, $"SetReference 在全片字幕下耗时过长：{sw.ElapsedMilliseconds} ms");
        Assert.Equal("贯穿全片水印\n原文0", doc.Cues[0].ReferenceText);
        Assert.Equal($"贯穿全片水印\n原文{n - 1}", doc.Cues[n - 1].ReferenceText);
    }

    [Fact]
    public void EngineClientConnectionVersionPreventsStaleDisconnectAcrossRandomInterleavings()
    {
        var rng = new Random(20261205);
        using var client = new EngineClient("nonexistent-engine.exe");
        var seenVersions = new List<long>();
        long expectedVersion = 0;
        int? expectedPort = null;

        for (var step = 0; step < 300; step++)
        {
            var op = rng.Next(4);
            if (op <= 1)
            {
                // 模拟重连（含同端口重连）：版本号必须严格递增。
                var nextPort = 18000 + rng.Next(0, 5);
                client.Port = nextPort;
                expectedPort = nextPort;
                expectedVersion++;
                seenVersions.Add(expectedVersion);
                Assert.Equal(expectedVersion, client.ConnectionVersion);
                Assert.Equal(expectedPort, client.Port);
            }
            else if (op == 2 && seenVersions.Count > 1)
            {
                // 模拟晚到的旧代际失败回调：绝不能断开当前新连接。
                var staleVersion = seenVersions[rng.Next(0, seenVersions.Count - 1)];
                if (staleVersion != expectedVersion)
                {
                    Assert.False(client.Disconnect(staleVersion));
                    Assert.Equal(expectedPort, client.Port);
                    Assert.Equal(expectedVersion, client.ConnectionVersion);
                }
            }
            else
            {
                // 当前代际主动断开：必须成功清空端口并递增代际。
                Assert.True(client.Disconnect(expectedVersion));
                expectedPort = null;
                expectedVersion++;
                seenVersions.Add(expectedVersion);
                Assert.Null(client.Port);
                Assert.Equal(expectedVersion, client.ConnectionVersion);
            }
        }
    }

    [Fact]
    public void FindCueAtAndFirstOverlappingIndexMatchLinearOracleAcrossRandomTimelines()
    {
        var rng = new Random(20261206);
        for (var trial = 0; trial < 300; trial++)
        {
            var count = rng.Next(0, 60);
            var sb = new StringBuilder();
            if (count > 0)
            {
                // 刻意混合全片长跨度字幕、重叠嵌套字幕与紧密相邻字幕。
                var raw = new List<(long Start, long End)>(count);
                if (rng.Next(2) == 0) raw.Add((0, 90_000));
                while (raw.Count < count)
                {
                    var s = rng.Next(0, 80_000);
                    var e = s + rng.Next(1, 15_000);
                    raw.Add((s, e));
                }
                for (var i = 0; i < raw.Count; i++)
                {
                    if (i > 0) sb.Append("\n\n");
                    sb.Append(i + 1).Append('\n')
                      .Append(FormatTimestamp(raw[i].Start, false, ',', 3))
                      .Append(" --> ")
                      .Append(FormatTimestamp(raw[i].End, false, ',', 3))
                      .Append("\n字幕 ").Append(i);
                }
                sb.Append('\n');
            }
            var sorted = count == 0
                ? Array.Empty<SubtitleCue>()
                : SubtitleDocument.Parse(sb.ToString()).Cues.OrderBy(c => c.Start).ToArray();
            var prefixMaxEnd = SubtitleDocument.BuildPrefixMaxEnd(sorted);

            for (var q = 0; q < 50; q++)
            {
                var t = rng.Next(-1000, 95_000);
                var expected = sorted.LastOrDefault(c => c.Start <= t && t < c.End);
                var actual = SubtitleDocument.FindCueAt(sorted, prefixMaxEnd, t);
                Assert.Same(expected, actual);

                // FirstOverlappingIndex 跳过的所有前缀项必须严格满足 End <= t，永不漏画可见片段。
                var firstIdx = SubtitleDocument.FirstOverlappingIndex(prefixMaxEnd, t);
                for (var skipped = 0; skipped < firstIdx; skipped++)
                    Assert.True(sorted[skipped].End <= t);
                if (firstIdx < sorted.Length)
                    Assert.True(prefixMaxEnd[firstIdx] > t);
            }
        }
    }

    private sealed class StubHttpHandler(Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> responder) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
            responder(request, cancellationToken);
    }

    [Fact]
    public async Task EngineClientUsesKeepAliveAndDisconnectsImmediatelyOnSseFailure()
    {
        var seenConnectionClose = new List<bool?>();
        using var apiHandler = new StubHttpHandler((req, _) =>
        {
            seenConnectionClose.Add(req.Headers.ConnectionClose);
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("[]", Encoding.UTF8, "application/json")
            });
        });
        var sseMode = 0;
        using var eventHandler = new StubHttpHandler((req, _) =>
        {
            seenConnectionClose.Add(req.Headers.ConnectionClose);
            if (sseMode == 0)
                throw new HttpRequestException("模拟网络中断");
            // 立即 EOF 的空事件流，验证 EOF 时立刻断开连接并递增代际。
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StreamContent(new MemoryStream())
            });
        });

        using var client = new EngineClient("nonexistent-engine.exe")
        {
            RequestTransport = new HttpClient(apiHandler),
            EventTransport = new HttpClient(eventHandler),
            Port = 18765
        };

        for (var i = 0; i < 10; i++)
            await client.GetTasksAsync(CancellationToken.None);

        // 业务请求必须启用 Keep-Alive 连接复用，不再强制 Connection: close。
        Assert.All(seenConnectionClose, flag => Assert.NotEqual(true, flag));

        // 场景 1：SSE 遇到 HttpRequestException 必须立即断开并递增 ConnectionVersion。
        var v1 = client.ConnectionVersion;
        sseMode = 0;
        await Assert.ThrowsAsync<HttpRequestException>(() =>
            client.ListenTaskEventsAsync(_ => Task.CompletedTask, _ => Task.CompletedTask, CancellationToken.None));
        Assert.Null(client.Port);
        Assert.True(client.ConnectionVersion > v1);

        // 场景 2：SSE 遇到对端关闭 EOF（IOException）必须立即断开并递增 ConnectionVersion。
        client.Port = 18765;
        var v2 = client.ConnectionVersion;
        sseMode = 1;
        await Assert.ThrowsAsync<IOException>(() =>
            client.ListenTaskEventsAsync(_ => Task.CompletedTask, _ => Task.CompletedTask, CancellationToken.None));
        Assert.Null(client.Port);
        Assert.True(client.ConnectionVersion > v2);
    }

    [Fact]
    public async Task LatestOperationSlotCancelsSupersededScopesWithoutDisposedRaces()
    {
        var slot = new LatestOperationSlot();
        using var root = new CancellationTokenSource();

        // 串行抢占不变量：每次新 Begin 必须立即取消前一个活跃 Scope。
        var s1 = slot.Begin(root.Token);
        Assert.True(s1.IsCurrent && !s1.Token.IsCancellationRequested && slot.IsActive);
        var s2 = slot.Begin(root.Token);
        Assert.True(s1.Token.IsCancellationRequested && !s1.IsCurrent);
        Assert.True(s2.IsCurrent && !s2.Token.IsCancellationRequested && slot.IsActive);
        s1.Dispose();
        Assert.True(s2.IsCurrent && slot.IsActive);
        s2.Dispose();
        Assert.False(slot.IsActive);

        // 高并发随机交错 Begin / Cancel / Dispose：零 ObjectDisposedException，最终归零。
        var tasks = Enumerable.Range(0, 12).Select(worker => Task.Run(async () =>
        {
            var rng = new Random(20261207 + worker);
            for (var i = 0; i < 60; i++)
            {
                using var scope = slot.Begin(root.Token);
                if (rng.Next(4) == 0) slot.Cancel();
                await Task.Yield();
                _ = scope.IsCurrent;
                _ = scope.Token.IsCancellationRequested;
            }
        })).ToArray();
        await Task.WhenAll(tasks);
        Assert.False(slot.IsActive);
    }
}
