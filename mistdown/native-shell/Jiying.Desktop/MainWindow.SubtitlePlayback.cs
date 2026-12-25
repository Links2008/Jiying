using System.IO;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private MediaElement? _subtitlePlayer;
    private readonly LatestOperationSlot _subtitlePlaybackLoadSlot = new();
    private readonly LatestOperationSlot _subtitleOpenTimeoutSlot = new();
    private DispatcherTimer? _subtitlePlaybackClock;
    private SubtitleCue? _playingCue;
    private bool _subtitlePlayerOpened;
    private bool _subtitlePlayerEnded;
    private bool _subtitlePlaying;
    private bool _subtitleAudioOnly;
    private long _lastAudioFrameAt;

    private void SubtitlePlayback_Click(object sender, RoutedEventArgs e)
    {
        if (_subtitleBusy || _subtitleDocument is null) return;
        if (_subtitlePlaying)
        {
            PauseSubtitlePlayback(editCurrent: true);
            return;
        }
        if (_subtitlePlaybackLoadSlot.IsActive || _subtitlePlayer is not null && !_subtitlePlayerOpened)
        {
            CancelSubtitlePlayback();
            RequestSubtitleFrame(_timelineTime);
            return;
        }
        if (_subtitlePlayer is { } player)
        {
            if (_subtitlePlayerEnded) player.Position = TimeSpan.Zero;
            _subtitlePlayerEnded = false;
            BeginSubtitlePlayback(player);
        }
        else OpenSubtitlePlayback(audioOnly: false);
    }

    private void OpenSubtitlePlayback(bool audioOnly)
    {
        if (_editingArtifact is not { } artifact || _windowToken.IsCancellationRequested) return;
        CancelSubtitlePlayback();
        var scope = _subtitlePlaybackLoadSlot.Begin(_windowToken);
        SubtitleFrameHint.Text = audioOnly ? "正在准备兼容声音…" : "正在打开视频…";
        SubtitleFrameHint.Visibility = Visibility.Visible;
        RefreshSubtitlePlaybackButton();
        _ = RunWindowOperationAsync("打开字幕预览播放", async () =>
        {
            try
            {
                using (scope)
                {
                    try
                    {
                        var source = await _engine.GetSubtitlePlaybackSourceAsync(artifact.Id, audioOnly, scope.Token);
                        if (!scope.IsCurrent || scope.Token.IsCancellationRequested) return;
                        if (!Path.IsPathFullyQualified(source.Path))
                            throw new InvalidOperationException("播放素材的本机路径无效。");
                        // 按路径段逐段转义（兼容含 %20/#/? 的本地文件名），生成标准 file:/// URI。
                        var file = ToSafeFileUri(Path.GetFullPath(source.Path));
                        if (!file.IsFile)
                            throw new InvalidOperationException("播放素材的本机路径无效。");
                        _subtitleAudioOnly = source.AudioOnly;
                        var player = new MediaElement
                        {
                            LoadedBehavior = MediaState.Manual,
                            UnloadedBehavior = MediaState.Close,
                            Stretch = Stretch.Uniform,
                            IsMuted = true,
                            IsHitTestVisible = false,
                            Visibility = _subtitleAudioOnly ? Visibility.Hidden : Visibility.Visible
                        };
                        _subtitlePlayer = player;
                        player.MediaOpened += SubtitlePlayerOpened;
                        player.MediaEnded += SubtitlePlayerEnded;
                        player.MediaFailed += SubtitlePlayerFailed;
                        SubtitlePlayerHost.Children.Add(player);
                        player.Source = file;
                        player.Play();
                        // 绑定到单次播放的打开超时槽位，打开成功或取消播放时立即释放计时器。
                        var timeoutScope = _subtitleOpenTimeoutSlot.Begin(_windowToken);
                        _ = RunWindowOperationAsync("等待视频打开", async () =>
                        {
                            using (timeoutScope)
                            {
                                await Task.Delay(6500, timeoutScope.Token);
                                if (ReferenceEquals(_subtitlePlayer, player) && !_subtitlePlayerOpened)
                                    FallbackSubtitlePlayback();
                            }
                        }, timeoutScope.Token);
                    }
                    catch (OperationCanceledException) when (scope.Token.IsCancellationRequested) { }
                    catch (Exception error)
                    {
                        if (!scope.IsCurrent) return;
                        SubtitleFrameHint.Text = "当前视频无法播放";
                        DesktopDiagnostics.Write("打开字幕预览播放", error);
                    }
                }
            }
            finally { RefreshSubtitlePlaybackButton(); }
        }, scope.Token);
    }

    internal static Uri ToSafeFileUri(string fullPath, bool trailingSlash = false)
    {
        var normalized = fullPath.Replace('\\', '/');
        var segments = normalized.Split('/', StringSplitOptions.None);
        for (var i = 0; i < segments.Length; i++)
        {
            if (i == 0 && segments[i].Length == 2 && segments[i][1] == ':') continue;
            segments[i] = Uri.EscapeDataString(segments[i]);
        }
        var joined = string.Join('/', segments);
        if (trailingSlash && !joined.EndsWith('/')) joined += "/";
        // 共享路径需要保留双斜杠后的主机名，本地盘符继续使用三斜杠。
        return new Uri(normalized.StartsWith("//", StringComparison.Ordinal)
            ? "file:" + joined : "file:///" + joined.TrimStart('/'), UriKind.Absolute);
    }

    private void SubtitlePlayerOpened(object sender, RoutedEventArgs e)
    {
        if (sender is not MediaElement player || !ReferenceEquals(_subtitlePlayer, player)) return;
        _subtitleOpenTimeoutSlot.Cancel();
        _subtitlePlayerOpened = true;
        _subtitlePlayerEnded = false;
        CancelSubtitleFrame();
        if (!_subtitleAudioOnly) SetSubtitlePictureSize(player.NaturalVideoWidth, player.NaturalVideoHeight);
        PositionSubtitlePlayer(_timelineTime);
        player.IsMuted = false;
        SubtitleFrameHint.Visibility = Visibility.Collapsed;
        _lastAudioFrameAt = long.MinValue;
        BeginSubtitlePlayback(player);
    }

    private void SubtitlePlayerEnded(object sender, RoutedEventArgs e)
    {
        if (!ReferenceEquals(sender, _subtitlePlayer)) return;
        _subtitlePlayerEnded = true;
        _subtitlePlaying = false;
        _subtitlePlaybackClock?.Stop();
        RefreshSubtitlePlaybackButton();
    }

    private void SubtitlePlayerFailed(object? sender, ExceptionRoutedEventArgs e)
    {
        if (!ReferenceEquals(sender, _subtitlePlayer)) return;
        if (e.ErrorException is { } ex) DesktopDiagnostics.Write("字幕预览播放器解码失败", ex);
        FallbackSubtitlePlayback();
    }

    private void FallbackSubtitlePlayback()
    {
        if (!_subtitleAudioOnly)
        {
            OpenSubtitlePlayback(audioOnly: true);
            return;
        }
        CancelSubtitlePlayback();
        SubtitleFrameHint.Text = "此素材无法兼容播放，可点选片段查看画面";
        SubtitleFrameHint.Visibility = Visibility.Visible;
    }

    private void BeginSubtitlePlayback(MediaElement player)
    {
        player.Play();
        _subtitlePlaying = true;
        if (_subtitlePlaybackClock is null)
        {
            _subtitlePlaybackClock = new DispatcherTimer(DispatcherPriority.Background, Dispatcher)
            {
                Interval = TimeSpan.FromMilliseconds(75)
            };
            _subtitlePlaybackClock.Tick += SubtitlePlaybackTick;
        }
        _subtitlePlaybackClock.Start();
        RefreshSubtitlePlaybackButton();
    }

    private void SubtitlePlaybackTick(object? sender, EventArgs e)
    {
        if (!_subtitlePlaying || _subtitlePlayer is not { } player) return;
        FollowSubtitleTime((long)player.Position.TotalMilliseconds, editCurrent: false);
    }

    private void FollowSubtitleTime(long time, bool editCurrent)
    {
        var current = FindTimelineCue(time);
        var cueChanged = !ReferenceEquals(current, _playingCue);
        if (cueChanged)
        {
            if (_playingCue is not null) _playingCue.IsPlaybackCurrent = false;
            _playingCue = current;
            if (current is not null) current.IsPlaybackCurrent = true;
        }
        _timelineTime = time;
        _timelineSelection = current;
        var typing = SubtitleRows.IsKeyboardFocusWithin && Keyboard.FocusedElement is TextBox;
        if (editCurrent || cueChanged && !typing)
            SelectTimelineRow(current, focusText: editCurrent, scroll: true);
        FollowTimelineViewport(cueChanged);
        SubtitleFrameTime.Text = TimelineTime(time, detailed: true);
        if (_subtitleAudioOnly && !_subtitleFrameSlot.IsActive &&
            (cueChanged || _lastAudioFrameAt == long.MinValue || Math.Abs(time - _lastAudioFrameAt) >= 850))
        {
            _lastAudioFrameAt = time;
            RequestSubtitleFrame(time, keepLastFrame: true);
        }
    }

    private void PauseSubtitlePlayback(bool editCurrent = false)
    {
        var wasPlaying = _subtitlePlaying;
        _subtitlePlaying = false;
        _subtitlePlaybackClock?.Stop();
        if (wasPlaying && _subtitlePlayer is { } player)
        {
            player.Pause();
            if (editCurrent) FollowSubtitleTime((long)player.Position.TotalMilliseconds, editCurrent: true);
        }
        if (_playingCue is not null) _playingCue.IsPlaybackCurrent = false;
        _playingCue = null;
        RefreshSubtitlePlaybackButton();
    }

    private bool PositionSubtitlePlayer(long milliseconds)
    {
        if (!_subtitlePlayerOpened || _subtitlePlayer is not { } player) return false;
        var requested = TimeSpan.FromMilliseconds(Math.Clamp(milliseconds, 0, LastFrameMs));
        player.Position = player.NaturalDuration.HasTimeSpan && requested > player.NaturalDuration.TimeSpan
            ? player.NaturalDuration.TimeSpan : requested;
        _subtitlePlayerEnded = false;
        SubtitleFrameTime.Text = TimelineTime(milliseconds, detailed: true);
        return !_subtitleAudioOnly;
    }

    private void CancelSubtitlePlayback()
    {
        _subtitleOpenTimeoutSlot.Cancel();
        _subtitlePlaybackLoadSlot.Cancel();
        PauseSubtitlePlayback();
        if (_subtitlePlayer is { } player)
        {
            _subtitlePlayer = null;
            player.MediaOpened -= SubtitlePlayerOpened;
            player.MediaEnded -= SubtitlePlayerEnded;
            player.MediaFailed -= SubtitlePlayerFailed;
            try { player.Close(); }
            catch (Exception ex) { DesktopDiagnostics.Write("关闭字幕预览播放器", ex); }
            SubtitlePlayerHost.Children.Clear();
        }
        _subtitlePlayerOpened = false;
        _subtitlePlayerEnded = false;
        _subtitleAudioOnly = false;
        RefreshSubtitlePlaybackButton();
    }

    private void DisposeSubtitlePlaybackClock()
    {
        if (_subtitlePlaybackClock is null) return;
        _subtitlePlaybackClock.Stop();
        _subtitlePlaybackClock.Tick -= SubtitlePlaybackTick;
        _subtitlePlaybackClock = null;
    }

    private void RefreshSubtitlePlaybackButton()
    {
        if (SubtitlePlaybackButton is null) return;
        var active = _subtitlePlaying || _subtitlePlaybackLoadSlot.IsActive ||
                     _subtitlePlayer is not null && !_subtitlePlayerOpened;
        SubtitlePlaybackButton.Content = active ? "暂停" : "播放";
        AutomationProperties.SetName(SubtitlePlaybackButton, active ? "暂停视频" : "播放视频");
        SubtitlePlaybackButton.IsEnabled = !_subtitleBusy && _subtitleDocument is not null;
    }

    private void SetSubtitlePictureSize(int width, int height)
    {
        if (width <= 0 || height <= 0) return;
        var ratio = Math.Clamp((double)width / height, .45, 3.5);
        var heightDip = Math.Round(384 / ratio);
        if (Math.Abs(SubtitleEditorPicture.Height - heightDip) < .1) return;
        SubtitleEditorPicture.Height = heightDip;
        SubtitleEditorPicture.Clip = new RectangleGeometry(new Rect(0, 0, 384, heightDip), 10, 10);
    }
}
