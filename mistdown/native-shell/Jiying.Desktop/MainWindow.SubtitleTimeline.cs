using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;
using System.Windows.Data;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private const long DefaultTimelineWindowMs = 24_000;
    private const long LastFrameMs = 604_800_000;
    private SubtitleCue[] _timelineCues = [];
    private long[] _timelinePrefixMaxEnd = [];
    private long _timelineWindowMs = DefaultTimelineWindowMs;
    private SubtitleCue? _timelineSelection;
    private long _timelineTime;
    private bool _syncingSubtitleTimeline;
    private bool _suppressTimelineScrollDraw;
    private readonly LatestOperationSlot _subtitleFrameSlot = new();
    private Rectangle? _timelinePlayhead;
    private Polygon? _timelinePointer;
    private readonly List<Rectangle> _timelineTickPool = [];
    private readonly List<TextBlock> _timelineLabelPool = [];
    private readonly List<TimelineClipSlot> _timelineClipPool = [];
    private Style? _timelineClipStyle;

    private sealed class TimelineClipSlot(Button button, TextBlock label, TextBlock details)
    {
        public Button Button { get; } = button;
        public TextBlock Label { get; } = label;
        public TextBlock Details { get; } = details;
        public SubtitleCue? Cue { get; set; }
        public bool Selected { get; set; }
    }

    private void ReleaseTimelinePoolBindings()
    {
        foreach (var slot in _timelineClipPool)
        {
            if (slot.Cue is not null)
            {
                BindingOperations.ClearAllBindings(slot.Label);
                BindingOperations.ClearAllBindings(slot.Details);
                slot.Cue = null;
                slot.Button.Tag = null;
            }
            if (slot.Button.Visibility != Visibility.Collapsed)
                slot.Button.Visibility = Visibility.Collapsed;
        }
        foreach (var tick in _timelineTickPool)
            if (tick.Visibility != Visibility.Collapsed) tick.Visibility = Visibility.Collapsed;
        foreach (var label in _timelineLabelPool)
            if (label.Visibility != Visibility.Collapsed) label.Visibility = Visibility.Collapsed;
        if (_timelinePlayhead is not null) _timelinePlayhead.Visibility = Visibility.Collapsed;
        if (_timelinePointer is not null) _timelinePointer.Visibility = Visibility.Collapsed;
    }

    private void SetSubtitleTimeline(SubtitleDocument? document)
    {
        CancelSubtitlePlayback();
        CancelSubtitleFrame();
        SetSubtitlePictureSize(16, 9);
        _timelineCues = document?.Cues.OrderBy(cue => cue.Start).ToArray() ?? [];
        _timelinePrefixMaxEnd = SubtitleDocument.BuildPrefixMaxEnd(_timelineCues);
        _timelineSelection = null;
        _timelineTime = _timelineCues.Length == 0 ? 0 : _timelineCues[0].Start;
        SubtitleStructuredEditor.Visibility = document is null ? Visibility.Collapsed : Visibility.Visible;
        SubtitleFrameImage.Source = null;
        SubtitleFrameTime.Text = TimelineTime(_timelineTime, detailed: true);
        SubtitleFrameHint.Text = "选择字幕片段查看画面";
        SubtitleFrameHint.Visibility = Visibility.Visible;
        var duration = _timelineCues.Length == 0 ? 0 : Math.Min(LastFrameMs, _timelinePrefixMaxEnd[^1]);
        _timelineWindowMs = Math.Clamp((duration + 1999) / 2000 * 2000, 8_000, DefaultTimelineWindowMs);
        _suppressTimelineScrollDraw = true;
        try
        {
            SubtitleTimelineScroll.ViewportSize = SubtitleTimelineScroll.LargeChange = _timelineWindowMs;
            SubtitleTimelineScroll.Maximum = Math.Max(0, duration - _timelineWindowMs);
            SubtitleTimelineScroll.Visibility = SubtitleTimelineScroll.Maximum > 0 ? Visibility.Visible : Visibility.Collapsed;
            SubtitleTimelineScroll.Value = _timelineTime;
        }
        finally { _suppressTimelineScrollDraw = false; }
        if (document is null) ReleaseTimelinePoolBindings();
        DrawSubtitleTimeline();
        RefreshSubtitlePlaybackButton();
    }

    private static string TimelineTime(long milliseconds, bool detailed = false)
    {
        var hours = milliseconds / 3_600_000;
        var minutes = milliseconds / 60_000 % 60;
        var seconds = milliseconds / 1000 % 60;
        return detailed ? $"{hours:D2}:{minutes:D2}:{seconds:D2}.{milliseconds % 1000:D3}"
            : hours > 0 ? $"{hours}:{minutes:D2}:{seconds:D2}" : $"{minutes:D2}:{seconds:D2}";
    }

    private void SubtitleTimelineChanged(object sender, RoutedEventArgs e)
    {
        if (!_suppressTimelineScrollDraw) DrawSubtitleTimeline();
    }

    private void SubtitleTimelineResized(object sender, SizeChangedEventArgs e) => DrawSubtitleTimeline();

    private void EnsureTimelinePlayhead(Canvas track)
    {
        if (_timelinePlayhead is not null && _timelinePointer is not null) return;
        _timelinePlayhead = new Rectangle { Width = 2, Height = 45, IsHitTestVisible = false };
        _timelinePlayhead.SetResourceReference(Shape.FillProperty, "AccentBrush");
        Canvas.SetTop(_timelinePlayhead, 19);
        Panel.SetZIndex(_timelinePlayhead, 10);
        track.Children.Add(_timelinePlayhead);

        _timelinePointer = new Polygon
        {
            Points = new PointCollection([new Point(0, 0), new Point(10, 0), new Point(5, 6)]),
            IsHitTestVisible = false
        };
        _timelinePointer.SetResourceReference(Shape.FillProperty, "AccentBrush");
        Canvas.SetTop(_timelinePointer, 15);
        Panel.SetZIndex(_timelinePointer, 10);
        track.Children.Add(_timelinePointer);
    }

    private Rectangle RentTimelineTick(Canvas track, int index)
    {
        if (index < _timelineTickPool.Count) return _timelineTickPool[index];
        var tick = new Rectangle { Width = 1, Height = 48, IsHitTestVisible = false };
        tick.SetResourceReference(Shape.FillProperty, "BorderBrush");
        Canvas.SetTop(tick, 17);
        Panel.SetZIndex(tick, 0);
        _timelineTickPool.Add(tick);
        track.Children.Add(tick);
        return tick;
    }

    private TextBlock RentTimelineLabel(Canvas track, int index)
    {
        if (index < _timelineLabelPool.Count) return _timelineLabelPool[index];
        var label = new TextBlock { FontSize = 11, IsHitTestVisible = false };
        label.SetResourceReference(TextBlock.ForegroundProperty, "SecondaryTextBrush");
        label.SetResourceReference(TextBlock.FontFamilyProperty, "MonoFont");
        Panel.SetZIndex(label, 1);
        _timelineLabelPool.Add(label);
        track.Children.Add(label);
        return label;
    }

    private TimelineClipSlot RentTimelineClip(Canvas track, int index)
    {
        if (index < _timelineClipPool.Count) return _timelineClipPool[index];
        _timelineClipStyle ??= (Style)FindResource("GhostButton");
        var text = new TextBlock
        {
            TextTrimming = TextTrimming.CharacterEllipsis,
            TextWrapping = TextWrapping.NoWrap,
            MaxHeight = 16
        };
        var details = new TextBlock { TextWrapping = TextWrapping.Wrap, MaxWidth = 280 };
        var clip = new Button
        {
            Style = _timelineClipStyle,
            Content = text,
            Height = 32,
            MinWidth = 0,
            MinHeight = 0,
            Padding = new Thickness(7, 0, 7, 0),
            FontSize = 11.5,
            ClipToBounds = true,
            HorizontalContentAlignment = HorizontalAlignment.Left,
            ToolTip = details
        };
        clip.SetResourceReference(Control.BackgroundProperty, "DialogBrush");
        clip.SetResourceReference(Control.BorderBrushProperty, "BorderStrongBrush");
        clip.Click += SubtitleTimelineClip_Click;
        Canvas.SetTop(clip, 25);
        Panel.SetZIndex(clip, 2);
        var slot = new TimelineClipSlot(clip, text, details);
        _timelineClipPool.Add(slot);
        track.Children.Add(clip);
        return slot;
    }

    private void DrawSubtitleTimeline()
    {
        if (SubtitleTimelineTrack is null || SubtitleTimelineScroll is null) return;
        var track = SubtitleTimelineTrack;
        var width = track.ActualWidth;
        if (width < 2 || _timelineCues.Length == 0)
        {
            ReleaseTimelinePoolBindings();
            return;
        }
        EnsureTimelinePlayhead(track);
        var start = (long)SubtitleTimelineScroll.Value;
        var end = start + _timelineWindowMs;
        double Pixel(long time) => (time - start) * width / _timelineWindowMs;

        var step = _timelineWindowMs <= 12_000 ? 2_000 : 4_000;
        var tickCount = 0;
        var labelCount = 0;
        for (var mark = (start + step - 1) / step * step; mark < end; mark += step)
        {
            var x = Pixel(mark);
            var tick = RentTimelineTick(track, tickCount++);
            Canvas.SetLeft(tick, x);
            if (tick.Visibility != Visibility.Visible) tick.Visibility = Visibility.Visible;
            if (x + 50 > width) continue;
            var label = RentTimelineLabel(track, labelCount++);
            var text = TimelineTime(mark);
            if (!string.Equals(label.Text, text, StringComparison.Ordinal)) label.Text = text;
            Canvas.SetLeft(label, x + 2);
            if (label.Visibility != Visibility.Visible) label.Visibility = Visibility.Visible;
        }
        for (var i = tickCount; i < _timelineTickPool.Count; i++)
            if (_timelineTickPool[i].Visibility != Visibility.Collapsed)
                _timelineTickPool[i].Visibility = Visibility.Collapsed;
        for (var i = labelCount; i < _timelineLabelPool.Count; i++)
            if (_timelineLabelPool[i].Visibility != Visibility.Collapsed)
                _timelineLabelPool[i].Visibility = Visibility.Collapsed;

        // 复用视觉按钮池：同一字幕片段在视口内滚动期间零 Button/Binding 重建，只增量更新位置与宽度。
        var shownIntervals = new HashSet<(long Start, long End)>();
        var firstVisible = SubtitleDocument.FirstOverlappingIndex(_timelinePrefixMaxEnd, start);
        var clipCount = 0;
        for (var i = firstVisible; i < _timelineCues.Length; i++)
        {
            var cue = _timelineCues[i];
            if (cue.Start >= end) break;
            if (cue.End <= start) continue;
            var selected = ReferenceEquals(cue, _timelineSelection);
            if (!shownIntervals.Add((cue.Start, cue.End)) && !selected) continue;
            var left = Math.Max(0, Pixel(cue.Start));
            var right = Math.Min(width, Pixel(cue.End));
            var slot = RentTimelineClip(track, clipCount++);
            if (!ReferenceEquals(slot.Cue, cue))
            {
                slot.Cue = cue;
                slot.Button.Tag = cue;
                slot.Label.SetBinding(TextBlock.TextProperty, new Binding(nameof(SubtitleCue.Text)) { Source = cue });
                slot.Details.SetBinding(TextBlock.TextProperty, new Binding(nameof(SubtitleCue.Text))
                {
                    Source = cue,
                    StringFormat = $"{TimelineTime(cue.Start, true)} 至 {TimelineTime(cue.End, true)}\n{{0}}"
                });
                AutomationProperties.SetName(slot.Button, $"第 {cue.Number} 条字幕，{TimelineTime(cue.Start, true)}");
            }
            if (slot.Selected != selected)
            {
                slot.Selected = selected;
                slot.Button.SetResourceReference(Control.BackgroundProperty, selected ? "AccentSoftBrush" : "DialogBrush");
                slot.Button.SetResourceReference(Control.BorderBrushProperty, selected ? "AccentBrush" : "BorderStrongBrush");
            }
            slot.Button.Width = Math.Max(6, right - left - 2);
            Canvas.SetLeft(slot.Button, left);
            if (slot.Button.Visibility != Visibility.Visible) slot.Button.Visibility = Visibility.Visible;
        }
        for (var i = clipCount; i < _timelineClipPool.Count; i++)
        {
            var slot = _timelineClipPool[i];
            if (slot.Cue is not null)
            {
                BindingOperations.ClearAllBindings(slot.Label);
                BindingOperations.ClearAllBindings(slot.Details);
                slot.Cue = null;
                slot.Button.Tag = null;
            }
            if (slot.Button.Visibility != Visibility.Collapsed)
                slot.Button.Visibility = Visibility.Collapsed;
        }
        UpdateTimelinePlayhead();
    }

    private void UpdateTimelinePlayhead()
    {
        if (_timelinePlayhead is null || _timelinePointer is null) return;
        var start = SubtitleTimelineScroll.Value;
        var width = SubtitleTimelineTrack.ActualWidth;
        var visible = width >= 2 && _timelineTime >= start && _timelineTime < start + _timelineWindowMs;
        _timelinePlayhead.Visibility = _timelinePointer.Visibility = visible ? Visibility.Visible : Visibility.Collapsed;
        if (!visible) return;
        var x = Math.Clamp((_timelineTime - start) * width / _timelineWindowMs, 1, width - 1);
        Canvas.SetLeft(_timelinePlayhead, x - 1);
        Canvas.SetLeft(_timelinePointer, x - 5);
    }

    private SubtitleCue? FindTimelineCue(long time) =>
        SubtitleDocument.FindCueAt(_timelineCues, _timelinePrefixMaxEnd, time);

    private void SubtitleTimelineClip_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { Tag: SubtitleCue cue }) SeekSubtitleTimeline(cue.Start, cue, focusText: true);
    }

    private void SubtitleTimelineTrack_MouseDown(object sender, MouseButtonEventArgs e)
    {
        if (_timelineCues.Length == 0 || SubtitleTimelineTrack.ActualWidth <= 0) return;
        var point = e.GetPosition(SubtitleTimelineTrack);
        var time = (long)SubtitleTimelineScroll.Value + (long)(Math.Clamp(point.X / SubtitleTimelineTrack.ActualWidth, 0, 1) * _timelineWindowMs);
        SeekSubtitleTimeline(time, FindTimelineCue(time), focusText: false);
    }

    private void SubtitleRows_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!_syncingSubtitleTimeline && _timelineCues.Length > 0 && SubtitleRows.SelectedItem is SubtitleCue cue)
            SeekSubtitleTimeline(cue.Start, cue, focusText: false);
    }

    private void SeekSubtitleTimeline(long time, SubtitleCue? cue, bool focusText)
    {
        if (_subtitleBusy || _windowToken.IsCancellationRequested) return;
        PauseSubtitlePlayback();
        _timelineSelection = cue;
        _timelineTime = time;
        SelectTimelineRow(cue, focusText, scroll: focusText);
        FollowTimelineViewport(redraw: true);
        if (!PositionSubtitlePlayer(time)) RequestSubtitleFrame(time);
    }

    private void SelectTimelineRow(SubtitleCue? cue, bool focusText, bool scroll)
    {
        _syncingSubtitleTimeline = true;
        try
        {
            SubtitleRows.SelectedItem = cue;
            if (scroll && cue is not null) SubtitleRows.ScrollIntoView(cue, SubtitleEditColumn);
            if (cue is not null && focusText)
            {
                SubtitleRows.CurrentCell = new DataGridCellInfo(cue, SubtitleEditColumn);
                Dispatcher.BeginInvoke(new Action(() =>
                {
                    if (!SubtitleDialog.IsVisible || !ReferenceEquals(SubtitleRows.SelectedItem, cue)) return;
                    if (SubtitleRows.ItemContainerGenerator.ContainerFromItem(cue) is DataGridRow row &&
                        SubtitleEditColumn.GetCellContent(row) is FrameworkElement cell &&
                        cell.MoveFocus(new TraversalRequest(FocusNavigationDirection.First))) return;
                    SubtitleRows.Focus();
                }), System.Windows.Threading.DispatcherPriority.Loaded);
            }
        }
        finally { _syncingSubtitleTimeline = false; }
    }

    private void FollowTimelineViewport(bool redraw)
    {
        var start = SubtitleTimelineScroll.Value;
        var moved = false;
        if (_timelineTime < start || _timelineTime >= start + _timelineWindowMs)
        {
            var nextStart = Math.Clamp(_timelineTime - _timelineWindowMs / 6, 0, SubtitleTimelineScroll.Maximum);
            if (Math.Abs(nextStart - start) >= 0.5)
            {
                _suppressTimelineScrollDraw = true;
                try { SubtitleTimelineScroll.Value = nextStart; }
                finally { _suppressTimelineScrollDraw = false; }
                moved = true;
            }
        }
        // 统一单次重绘，避免滚动条 ValueChanged 回调后再重复清空重建整条轨道。
        if (redraw || moved) DrawSubtitleTimeline();
        else UpdateTimelinePlayhead();
    }

    private void CancelSubtitleFrame() => _subtitleFrameSlot.Cancel();

    private void RequestSubtitleFrame(long time, bool keepLastFrame = false)
    {
        CancelSubtitleFrame();
        SubtitleFrameTime.Text = TimelineTime(time, detailed: true);
        if (!keepLastFrame) SubtitleFrameImage.Source = null;
        SubtitleFrameHint.Visibility = SubtitleFrameImage.Source is null ? Visibility.Visible : Visibility.Collapsed;
        if (_editingArtifact is not { } artifact || !_engine.IsConnected || time > LastFrameMs)
        {
            SubtitleFrameHint.Text = "当前没有可预览的视频画面";
            return;
        }
        SubtitleFrameHint.Text = "正在读取画面…";
        var decodeWidth = Math.Max(384, (int)Math.Ceiling(384 * VisualTreeHelper.GetDpi(this).DpiScaleX));
        var scope = _subtitleFrameSlot.Begin(_windowToken);
        _ = RunWindowOperationAsync("字幕时间轴预览", async () =>
        {
            using (scope)
            {
                try
                {
                    await Task.Delay(110, scope.Token);
                    var data = await _engine.GetSubtitleVideoFrameAsync(artifact.Id, time, scope.Token);
                    var image = await Task.Run(() => BitmapFromBytes(data, decodeWidth), scope.Token);
                    if (!scope.IsCurrent || scope.Token.IsCancellationRequested) return;
                    SetSubtitlePictureSize(image.PixelWidth, image.PixelHeight);
                    SubtitleFrameImage.Source = image;
                    SubtitleFrameHint.Visibility = Visibility.Collapsed;
                }
                catch (OperationCanceledException) when (scope.Token.IsCancellationRequested) { }
                catch (Exception error)
                {
                    if (!scope.IsCurrent || scope.Token.IsCancellationRequested) return;
                    SubtitleFrameHint.Text = "当前没有可预览的视频画面";
                    DesktopDiagnostics.Write("读取字幕时间轴画面", error);
                }
            }
        }, scope.Token);
    }
}
