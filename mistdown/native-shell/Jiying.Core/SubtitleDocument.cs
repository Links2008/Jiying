using System.ComponentModel;
using System.Text;
using System.Text.RegularExpressions;

namespace Jiying.Desktop;

public sealed class SubtitleCue : INotifyPropertyChanged
{
    public event PropertyChangedEventHandler? PropertyChanged;
    internal int Offset, Length;
    internal long Start, End;
    private string _text = "";
    private bool _isPlaybackCurrent;
    public bool IsPlaybackCurrent
    {
        get => _isPlaybackCurrent;
        internal set
        {
            if (_isPlaybackCurrent == value) return;
            _isPlaybackCurrent = value;
            PropertyChanged?.Invoke(this, new(nameof(IsPlaybackCurrent)));
        }
    }
    public string Number { get; internal set; } = "";
    public string Timing { get; internal set; } = "";
    public string TimingDisplay => Timing.Replace(" --> ", "\n");
    public string ReferenceText { get; internal set; } = "未找到对应原文";
    public string Text
    {
        get => _text;
        set
        {
            if (_text == value) return;
            _text = value;
            PropertyChanged?.Invoke(this, new(nameof(Text)));
        }
    }
}

internal sealed partial class SubtitleDocument
{
    private readonly string _original;
    private readonly string _newline;
    public List<SubtitleCue> Cues { get; } = [];
    private const string Timestamp = @"\d+:[0-5]\d:[0-5]\d[,.]\d{1,3}";

    [GeneratedRegex(@"^\ufeff?(?<number>\d+)[ \t]*\r?\n(?<time>(?<start>" + Timestamp + @")[ \t]+-->[ \t]+(?<end>" + Timestamp + @"))[ \t]*\r?\n(?<body>.*?)(?=\r?\n[ \t]*\r?\n|\z)", RegexOptions.Multiline | RegexOptions.Singleline)]
    private static partial Regex BlocksRegex();

    [GeneratedRegex(@"\r?\n\s*\r?\n")]
    private static partial Regex BlankLineSplitRegex();

    private SubtitleDocument(string text)
    {
        _original = text;
        _newline = text.Contains("\r\n") ? "\r\n" : "\n";
    }

    public static SubtitleDocument Parse(string text)
    {
        var document = new SubtitleDocument(text);
        var cursor = 0;
        foreach (Match match in BlocksRegex().Matches(text))
        {
            if (text[cursor..match.Index].Trim('\ufeff', ' ', '\r', '\n', '\t').Length > 0)
                throw new FormatException("字幕包含无法读取的条目，原稿已保留。");
            var body = match.Groups["body"];
            var content = body.Value.TrimEnd('\r', '\n');
            var start = Milliseconds(match.Groups["start"].Value);
            var end = Milliseconds(match.Groups["end"].Value);
            if (end <= start || string.IsNullOrWhiteSpace(content))
                throw new FormatException("字幕文字为空或时间段无效，原稿已保留。");
            document.Cues.Add(new SubtitleCue { Number = match.Groups["number"].Value,
                Timing = match.Groups["time"].Value, Offset = body.Index, Length = content.Length,
                Start = start, End = end, Text = content });
            cursor = match.Index + match.Length;
        }
        if (document.Cues.Count == 0 || text[cursor..].Trim().Length > 0)
            throw new FormatException("字幕格式无法逐条读取，原稿已保留。");
        return document;
    }

    private static long Milliseconds(string timestamp)
    {
        var parts = timestamp.Split(':', ',', '.');
        try
        {
            var ms = int.Parse(parts[3].PadRight(3, '0'), System.Globalization.CultureInfo.InvariantCulture);
            return checked(((long.Parse(parts[0], System.Globalization.CultureInfo.InvariantCulture) * 60
                + int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture)) * 60
                + int.Parse(parts[2], System.Globalization.CultureInfo.InvariantCulture)) * 1000 + ms);
        }
        catch (Exception error) when (error is OverflowException or FormatException)
        { throw new FormatException("字幕时间轴超出范围。", error); }
    }

    public string Serialize(bool validate = false)
    {
        var result = new StringBuilder(_original.Length);
        var cursor = 0;
        foreach (var cue in Cues)
        {
            // 先归一化所有换行再执行空行校验，防止 \r\r 或首尾空行绕过正则破坏 SRT 块结构。
            var normalized = cue.Text.Replace("\r\n", "\n").Replace('\r', '\n');
            if (validate && (string.IsNullOrWhiteSpace(normalized)
                || BlankLineSplitRegex().IsMatch(normalized)
                || normalized.StartsWith('\n') || normalized.EndsWith('\n')))
                throw new FormatException($"第 {cue.Number} 条字幕不能为空或包含空白分段。");
            result.Append(_original, cursor, cue.Offset - cursor);
            result.Append(cue.Text.AsSpan().SequenceEqual(_original.AsSpan(cue.Offset, cue.Length)) ? cue.Text :
                normalized.Replace("\n", _newline));
            cursor = cue.Offset + cue.Length;
        }
        result.Append(_original, cursor, _original.Length - cursor);
        return result.ToString();
    }

    public void SetReference(string source)
    {
        if (string.IsNullOrWhiteSpace(source)) return;
        var references = Parse(source).Cues.OrderBy(c => c.Start).ToArray();
        // 使用按结束时间排序的最小堆维护活跃原文，避免贯穿全片的长跨度字幕导致 O(N*M) 退化。
        var active = new PriorityQueue<(int Index, SubtitleCue Cue), long>();
        var next = 0;
        foreach (var cue in Cues.OrderBy(c => c.Start))
        {
            while (next < references.Length && references[next].Start < cue.End)
            {
                if (references[next].End > cue.Start)
                    active.Enqueue((next, references[next]), references[next].End);
                next++;
            }
            while (active.Count > 0 && active.Peek().Cue.End <= cue.Start)
                active.Dequeue();
            var matching = new List<(int Index, string Text)>();
            foreach (var (entry, _) in active.UnorderedItems)
            {
                if (entry.Cue.Start < cue.End && entry.Cue.End > cue.Start)
                    matching.Add((entry.Index, entry.Cue.Text));
            }
            if (matching.Count == 0)
            {
                cue.ReferenceText = "未找到对应原文";
            }
            else
            {
                matching.Sort(static (a, b) => a.Index.CompareTo(b.Index));
                cue.ReferenceText = string.Join("\n", matching.Select(static m => m.Text));
            }
        }
    }

    /// <summary>
    /// 为按 Start 升序排列的字幕数组预计算前缀最大结束时间，支撑 O(log N) 时间轴定位与可见窗口剪枝。
    /// </summary>
    public static long[] BuildPrefixMaxEnd(IReadOnlyList<SubtitleCue> sortedCues)
    {
        var prefix = new long[sortedCues.Count];
        long maxEnd = long.MinValue;
        for (var i = 0; i < sortedCues.Count; i++)
        {
            if (sortedCues[i].End > maxEnd) maxEnd = sortedCues[i].End;
            prefix[i] = maxEnd;
        }
        return prefix;
    }

    /// <summary>
    /// 在按 Start 升序排列的字幕中定位包含 timeMs 的最后一条字幕，与线性 LastOrDefault(Start &lt;= t &lt; End) 严格等价。
    /// </summary>
    public static SubtitleCue? FindCueAt(IReadOnlyList<SubtitleCue> sortedCues, long[] prefixMaxEnd, long timeMs)
    {
        var count = sortedCues.Count;
        if (count == 0 || prefixMaxEnd.Length != count) return null;
        var lo = 0;
        var hi = count - 1;
        var lastStarted = -1;
        while (lo <= hi)
        {
            var mid = lo + ((hi - lo) >> 1);
            if (sortedCues[mid].Start <= timeMs)
            {
                lastStarted = mid;
                lo = mid + 1;
            }
            else
            {
                hi = mid - 1;
            }
        }
        if (lastStarted < 0 || prefixMaxEnd[lastStarted] <= timeMs) return null;
        for (var i = lastStarted; i >= 0; i--)
        {
            if (prefixMaxEnd[i] <= timeMs) break;
            if (timeMs < sortedCues[i].End) return sortedCues[i];
        }
        return null;
    }

    /// <summary>
    /// 利用单调不减的前缀最大结束时间二分定位第一条可能与 [windowStartMs, +inf) 相交的字幕下标。
    /// </summary>
    public static int FirstOverlappingIndex(long[] prefixMaxEnd, long windowStartMs)
    {
        var lo = 0;
        var hi = prefixMaxEnd.Length;
        while (lo < hi)
        {
            var mid = lo + ((hi - lo) >> 1);
            if (prefixMaxEnd[mid] <= windowStartMs) lo = mid + 1;
            else hi = mid;
        }
        return lo;
    }
}
