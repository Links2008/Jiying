using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private string _currentView = "parse";
    private int _viewAnimationSequence;
    private NavigationIndicator? _navigationIndicator;
    internal NavigationIndicator NavigationMotion => _navigationIndicator ??= new(NavThumbMove);

    private void Window_PreviewKeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Escape && ModalOverlay.Visibility == Visibility.Visible)
        {
            CloseModal();
            e.Handled = true;
            return;
        }
        if (e.Key != Key.V || Keyboard.Modifiers != ModifierKeys.Control ||
            Keyboard.FocusedElement is TextBoxBase or PasswordBox) return;
        try
        {
            var value = Clipboard.GetText().Trim();
            var url = NormalizeUrl(value);
            if (!Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https")) return;
            UrlBox.Text = url;
            ShowView("parse", animateDeparture: false);
            UrlBox.Focus();
            e.Handled = true;
        }
        catch { }
    }

    private void Nav_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { Tag: string view }) ShowView(view);
    }

    internal void ShowView(string view, bool animateDeparture = true)
    {
        var views = new[] { ParseView, QueueView, DoneView, SettingsView };
        // 过渡中可能同时有两页可见，始终以最后一次点选的页面为准。
        var current = ViewFor(_currentView);
        var next = ViewFor(view);
        var changed = current != next;
        if (changed) StopWheelScroll();
        var animationsEnabled = DesktopRendering.NavigationEnabled;
        var animatePage = IsLoaded && animationsEnabled;
        _currentView = view;
        var navButtons = new[] { ParseNav, QueueNav, DoneNav, SettingsNav };
        var navIcons = new[] { ParseNavIcon, QueueNavIcon, DoneNavIcon, SettingsNavIcon };
        for (var i = 0; i < navButtons.Length; i++)
        {
            var active = (string?)navButtons[i].Tag == view;
            navButtons[i].Background = Brushes.Transparent;
            navButtons[i].Foreground = active ? Resources["TextBrush"] as Brush : Resources["MutedBrush"] as Brush;
            navIcons[i].Stroke = active ? Resources["AccentBrush"] as Brush : Resources["MutedBrush"] as Brush;
        }
        if (changed || !NavThumbMove.HasAnimatedProperties)
            MoveNavThumb(changed && animationsEnabled);
        if (changed || !animatePage || !animateDeparture)
        {
            var sequence = ++_viewAnimationSequence;
            var outgoing = changed && animatePage && animateDeparture && current.IsVisible && current.Opacity > .05;
            var reverse = next.Visibility == Visibility.Visible;
            var startOpacity = reverse ? next.Opacity : 0;
            var startY = reverse ? (next.RenderTransform as TranslateTransform)?.Y ?? 0 : 12;
            var oldOpacity = current.Opacity;
            var oldY = (current.RenderTransform as TranslateTransform)?.Y ?? 0;
            foreach (var page in views)
            {
                ResetView(page);
                page.Visibility = page == next || (page == current && outgoing)
                    ? Visibility.Visible : Visibility.Collapsed;
            }
            if (outgoing)
            {
                // 旧页只参与短暂淡出，输入立即交给新页。不会拦截鼠标，也不使用全窗口截图。
                current.IsHitTestVisible = false;
                AnimateNavigationPage(current, oldOpacity, 0, oldY, -6, 100, 0, sequence, false);
            }
            if (animatePage && changed)
                AnimateNavigationPage(next, startOpacity, 1, startY, 0, 235,
                    outgoing && !reverse ? 45 : 0, sequence, true);
        }
        if (changed && (view is "queue" or "done") && !HasLoadedTasks) QueueRefresh();
        if (changed && view == "settings")
        {
            _ = RunWindowOperationAsync("读取通知状态", RefreshNotificationStatusAsync);
            StartWhisperStatus(Selected(WhisperSettingsBox, "small"));
            StartGpuStatus();
        }
    }

    private void AnimateNavigationPage(FrameworkElement page, double from, double to, double startY,
        double endY, int milliseconds, int delay, int sequence, bool entering)
    {
        var offset = new TranslateTransform(0, startY);
        page.RenderTransform = offset;
        page.Opacity = from;
        var duration = TimeSpan.FromMilliseconds(milliseconds - delay);
        DoubleAnimation Motion(double start, double end) => new(start, end, duration)
        {
            BeginTime = TimeSpan.FromMilliseconds(delay),
            EasingFunction = entering ? NavEase : CssEase,
            FillBehavior = FillBehavior.HoldEnd
        };
        var fade = Motion(from, to);
        fade.Completed += (_, _) =>
        {
            if (sequence != _viewAnimationSequence) return;
            if (!entering) page.Visibility = Visibility.Collapsed;
            ResetView(page);
        };
        offset.BeginAnimation(TranslateTransform.YProperty, Motion(startY, endY));
        page.BeginAnimation(OpacityProperty, fade);
    }

    private async Task RefreshNotificationStatusAsync()
    {
        try
        {
            var text = await Task.Run(() => File.ReadAllText(UiSettings.NotificationStatusPath), _windowToken);
            using var status = JsonDocument.Parse(text);
            if (_currentView == "settings" && status.RootElement.ValueKind == JsonValueKind.Object &&
                status.RootElement.TryGetProperty("message", out var message) && message.ValueKind == JsonValueKind.String)
                NotifyStatusText.Text = message.GetString() ?? "软件内提示与 Windows 系统通知";
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException) { }
    }

    private FrameworkElement ViewFor(string view) => view switch
    {
        "queue" => QueueView,
        "done" => DoneView,
        "settings" => SettingsView,
        _ => ParseView
    };

    private static void ResetView(FrameworkElement view)
    {
        view.BeginAnimation(OpacityProperty, null);
        view.Opacity = 1;
        view.RenderTransform = Transform.Identity;
        view.Effect = null;
        view.CacheMode = null;
        view.IsHitTestVisible = true;
    }

    internal void MoveNavThumb(bool animate)
    {
        var index = _currentView switch { "queue" => 1, "done" => 2, "settings" => 3, _ => 0 };
        var x = _compactLayout && double.IsFinite(NavThumb.Width) ? index * NavThumb.Width : 0;
        var y = _compactLayout ? 0 : index * 48;
        NavigationMotion.Move(new Point(x,y), animate, NavEase);
    }

    private void RestoreNavigationAfterResize() =>
        NavigationMotion.AlignIfTargetChanged(_compactLayout, NavThumb.Width,
            () => MoveNavThumb(false));

    internal void ShowCompleted() => ShowView("done");
}
