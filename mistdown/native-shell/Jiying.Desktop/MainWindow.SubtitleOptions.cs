using System.Text.RegularExpressions;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private readonly HashSet<string> _selectedLanguages = ["zh"];
    private bool _subtitleDragging;
    private bool BilingualSubtitlesEnabled => RecognizeCheck.IsChecked == true &&
        TranslateCheck.IsChecked == true && BilingualCheck.IsChecked == true;
    private string BilingualOrder => Selected(BilingualOrderBox, "zh_first");
    private int SubtitleFontSize => (int)FontSizeSlider.Value;
    private int BilingualBottomSize => (int)BilingualBottomSizeSlider.Value;
    private int SubtitleBackgroundOpacity => (int)SubtitleBackgroundSlider.Value;
    private string SubtitleBackgroundColor => Selected(SubtitleBackgroundColorBox, "black");

    private void BuildLanguageChoices()
    {
        foreach (var item in new[]
        {
            ("zh", "中文"), ("en", "英语"), ("ja", "日语"), ("ko", "韩语"),
            ("es", "西语"), ("fr", "法语"), ("de", "德语"), ("ru", "俄语"),
            ("pt", "葡语"), ("th", "泰语"), ("vi", "越南语")
        })
        {
            var check = new CheckBox { Content = item.Item2, Tag = item.Item1, Style = (Style)Resources["LanguageChip"], IsChecked = item.Item1 == "zh" };
            check.Click += Language_Click;
            LanguagePanel.Children.Add(check);
        }
    }

    private void Language_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not CheckBox { Tag: string language } check) return;
        if (check.IsChecked == true) _selectedLanguages.Add(language);
        else _selectedLanguages.Remove(language);
        if (_selectedLanguages.Count == 0)
        {
            check.IsChecked = true;
            _selectedLanguages.Add(language);
        }
        UpdateSubmitHint();
    }

    private void SetSubtitleSection(FrameworkElement section, bool show, bool animate)
    {
        var width = (section.Parent as FrameworkElement)?.ActualWidth ?? ParseLayout.ActualWidth;
        ExpansionFor(section).Set(show, animate && IsLoaded && DesktopRendering.Animations, width,
            EaseOut, show ? 220 : 170);
    }

    private void SubtitleChoice_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loadingControls) return;
        var mode = Selected(SubtitleModeBox, "none");
        _ui.VisualNamesOnly = mode == "visual";
        WithControlLoading(() =>
        {
            RecognizeCheck.IsChecked = mode is "source" or "translate";
            TranslateCheck.IsChecked = mode == "translate" || _ui.VisualNamesOnly && _ui.TranslateVisualNames;
        });
        SubtitleMode_Changed(mode == "translate" ? TranslateCheck : RecognizeCheck, new RoutedEventArgs());
    }

    internal void SubtitleMode_Changed(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("更换字幕模式", () => ChangeSubtitleModeAsync(sender));

    private async Task ChangeSubtitleModeAsync(object sender)
    {
        if (_loadingControls) return;
        var enableTranslation = ReferenceEquals(sender, TranslateCheck) && TranslateCheck.IsChecked == true;
        if (enableTranslation && !_ui.VisualNamesOnly)
        {
            RecognizeCheck.IsChecked = true;
            WithControlLoading(() => Select(TranslationSettingsBox, "llm"));
        }
        if (ReferenceEquals(sender, RecognizeCheck) && RecognizeCheck.IsChecked != true && !_ui.VisualNamesOnly)
        {
            WithControlLoading(() =>
            {
                TranslateCheck.IsChecked = false;
                Select(SubtitleOutputBox, "softmux");
            });
        }
        _ui.Recognize = RecognizeCheck.IsChecked == true;
        if (_ui.VisualNamesOnly) _ui.TranslateVisualNames = TranslateCheck.IsChecked == true;
        else _ui.Translate = TranslateCheck.IsChecked == true;
        _ui.Burn = Selected(SubtitleOutputBox, "softmux") == "burn";
        _ui.Save();
        SyncDependentControls(true);
        UpdateSubmitHint();
        RenderSubtitleStylePreview();
        if (enableTranslation) await SaveEngineConfigAsync(false);
    }

    private void BurnOption_Changed(object sender, RoutedEventArgs e)
    {
        if (_loadingControls) return;
        _ui.Burn = Selected(SubtitleOutputBox, "softmux") == "burn";
        _ui.Bilingual = BilingualCheck.IsChecked == true;
        _ui.Save();
        SyncDependentControls(true);
        UpdateSubmitHint();
        RenderSubtitleStylePreview();
    }

    private void BurnStyle_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loadingControls) return;
        if (ReferenceEquals(sender, SubtitlePositionBox))
        {
            _ui.SubtitleHorizontalOffset = 0;
            WithControlLoading(() => VerticalOffsetSlider.Value = 0);
        }
        if (ReferenceEquals(sender, SubtitleColorBox) || ReferenceEquals(sender, BilingualBottomColorBox))
            UpdateSubtitleColorControls();
        SaveSubtitleStyle();
        RenderSubtitleStylePreview();
    }

    private void BurnColor_LostFocus(object sender, RoutedEventArgs e)
    {
        if (_loadingControls) return;
        SaveSubtitleStyle();
        RenderSubtitleStylePreview();
    }

    private void ResetSubtitlePosition_Click(object sender, RoutedEventArgs e)
    {
        WithControlLoading(() =>
        {
            Select(SubtitlePositionBox, "bottom");
            VerticalOffsetSlider.Value = 0;
        });
        _ui.SubtitleHorizontalOffset = 0;
        SubtitleDragMarker.Visibility = Visibility.Collapsed;
        SaveSubtitleStyle();
        RenderSubtitleStylePreview();
    }

    private Point? _pendingPreviewDragPoint;
    private bool _previewDragFrameScheduled;

    private bool HasSubtitlePreviewArea => SubtitlePreviewSurface.ActualWidth > 0 && SubtitlePreviewSurface.ActualHeight > 0;

    private void SubtitlePreview_MouseDown(object sender, MouseButtonEventArgs e)
    {
        if (!HasSubtitlePreviewArea || !SubtitlePreviewSurface.CaptureMouse()) return;
        _subtitleDragging = true;
        MoveSubtitleMarker(e.GetPosition(SubtitlePreviewSurface));
        e.Handled = true;
    }

    private void SubtitlePreview_MouseMove(object sender, MouseEventArgs e)
    {
        if (_subtitleDragging) MoveSubtitleMarkerThrottled(e.GetPosition(SubtitlePreviewSurface));
    }

    private void SubtitlePreview_MouseUp(object sender, MouseButtonEventArgs e)
    {
        if (!_subtitleDragging) return;
        var hasArea = HasSubtitlePreviewArea;
        var point = hasArea ? e.GetPosition(SubtitlePreviewSurface) : default;
        _subtitleDragging = false;
        _pendingPreviewDragPoint = null;
        SubtitlePreviewSurface.ReleaseMouseCapture();
        e.Handled = true;
        if (!hasArea) return;
        var (position, horizontal, vertical) = PreviewPlacement(point);
        WithControlLoading(() =>
        {
            Select(SubtitlePositionBox, position);
            VerticalOffsetSlider.Value = vertical;
        });
        _ui.SubtitleHorizontalOffset = horizontal;
        SaveSubtitleStyle();
        RenderSubtitleStylePreview();
    }

    private void SubtitlePreview_LostCapture(object sender, MouseEventArgs e)
    {
        var canceled = _subtitleDragging;
        _subtitleDragging = false;
        _pendingPreviewDragPoint = null;
        SubtitleDragMarker.Visibility = Visibility.Collapsed;
        if (canceled) RenderSubtitleStylePreview();
    }

    private void MoveSubtitleMarker(Point point)
    {
        if (!UpdateSubtitleDragMarker(point)) return;
        _pendingPreviewDragPoint = null;
        RenderSubtitleStylePreview(point);
    }

    private void MoveSubtitleMarkerThrottled(Point point)
    {
        if (!UpdateSubtitleDragMarker(point)) return;
        // 高回报率鼠标拖动合并到每渲染帧最多重绘一次，兼顾零延迟准星反馈与低 CPU 占用。
        _pendingPreviewDragPoint = point;
        if (_previewDragFrameScheduled) return;
        _previewDragFrameScheduled = true;
        Dispatcher.BeginInvoke(new Action(() =>
        {
            _previewDragFrameScheduled = false;
            if (!_subtitleDragging || _pendingPreviewDragPoint is not { } latest) return;
            _pendingPreviewDragPoint = null;
            RenderSubtitleStylePreview(latest);
        }), System.Windows.Threading.DispatcherPriority.Render);
    }

    private bool UpdateSubtitleDragMarker(Point point)
    {
        if (!HasSubtitlePreviewArea)
        {
            SubtitleDragMarker.Visibility = Visibility.Collapsed;
            return false;
        }
        Canvas.SetLeft(SubtitleDragMarker, Math.Clamp(point.X - 7, 0, Math.Max(0, SubtitlePreviewSurface.ActualWidth - 14)));
        Canvas.SetTop(SubtitleDragMarker, Math.Clamp(point.Y - 7, 0, Math.Max(0, SubtitlePreviewSurface.ActualHeight - 14)));
        SubtitleDragMarker.Visibility = Visibility.Visible;
        return true;
    }

    private void VerticalOffsetSlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (VerticalOffsetValue is null) return;
        VerticalOffsetValue.Text = ((int)e.NewValue).ToString();
        if (_loadingControls) return;
        SaveSubtitleStyle(deferSave: true);
        RenderSubtitleStylePreview();
    }

    private void OutlineSlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (OutlineValue is null) return;
        OutlineValue.Text = ((int)e.NewValue).ToString();
        if (_loadingControls) return;
        SaveSubtitleStyle(deferSave: true);
        RenderSubtitleStylePreview();
    }

    private void SubtitleAppearanceSlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (SubtitleSizeValue is null || BilingualBottomSizeValue is null) return;
        SubtitleSizeValue.Text = $"{SubtitleFontSize} 号";
        BilingualBottomSizeValue.Text = BilingualBottomSize == 0 ? "自动" : $"{BilingualBottomSize} 号";
        if (_loadingControls) return;
        SaveSubtitleStyle(deferSave: true);
        RenderSubtitleStylePreview();
    }

    private void SubtitleBackgroundSlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (SubtitleBackgroundValue is null) return;
        var opacity = SubtitleBackgroundOpacity;
        SubtitleBackgroundValue.Text = $"{opacity}%";
        UpdateSubtitlePreviewMaterial();
        if (_loadingControls) return;
        _ui.SubtitleBackgroundOpacity = opacity;
        SaveStyleSoon();
    }

    private void SaveSubtitleStyle(bool deferSave = false)
    {
        _ui.FontName = Selected(FontNameBox);
        _ui.FontSize = SubtitleFontSize;
        _ui.BilingualOrder = BilingualOrder;
        _ui.BilingualBottomSize = BilingualBottomSize;
        _ui.SubtitleBackgroundOpacity = SubtitleBackgroundOpacity;
        _ui.SubtitleBackgroundColor = SubtitleBackgroundColor;
        _ui.SubtitlePosition = Selected(SubtitlePositionBox, "bottom");
        _ui.Outline = (int)OutlineSlider.Value;
        var color = SubtitleColorValue();
        if (ValidSubtitleColor(color)) _ui.SubtitleColor = color.ToUpperInvariant();
        var bottomColor = BilingualBottomColorValue();
        if (!InvalidBottomColor(bottomColor)) _ui.BilingualBottomColor = bottomColor.ToUpperInvariant();
        _ui.SubtitleVerticalOffset = (int)VerticalOffsetSlider.Value;
        if (deferSave) SaveStyleSoon();
        else FlushStyleSave();
    }

    private string SubtitleColorValue() => Selected(SubtitleColorBox, "#FFFFFF") == "custom"
        ? SubtitleCustomColorBox.Text.Trim() : Selected(SubtitleColorBox, "#FFFFFF");

    private string BilingualBottomColorValue() => Selected(BilingualBottomColorBox) == "custom"
        ? BilingualBottomCustomColorBox.Text.Trim() : Selected(BilingualBottomColorBox);

    private static bool ValidSubtitleColor(string value) => Regex.IsMatch(value, "^#[0-9A-Fa-f]{6}$");

    private bool InvalidBottomColor(string value) => Selected(BilingualBottomColorBox) == "custom" && !ValidSubtitleColor(value);

    private void UpdateSubtitleColorControls()
    {
        SubtitleCustomColorBox.Visibility = Selected(SubtitleColorBox) == "custom" ? Visibility.Visible : Visibility.Collapsed;
        BilingualBottomCustomColorBox.Visibility = Selected(BilingualBottomColorBox) == "custom"
            ? Visibility.Visible : Visibility.Collapsed;
    }

    private void SubtitleStyleShortcut_Click(object sender, RoutedEventArgs e) => ShowSubtitleStyleSettings();

    private void ShowSubtitleStyleSettings(Control? focus = null)
    {
        ShowView("settings", animateDeparture: false);
        SubtitleAppearanceGroup.IsExpanded = true;
        if (focus is not null) SubtitleAppearanceDetails.IsExpanded = true;
        Dispatcher.BeginInvoke(new Action(() =>
        {
            if (focus is null)
                SubtitleAppearanceGroup.BringIntoView();
            else
            {
                focus.BringIntoView();
                focus.Focus();
            }
        }), System.Windows.Threading.DispatcherPriority.Loaded);
    }

    private void SubtitleStyleEditor_IsVisibleChanged(object sender, DependencyPropertyChangedEventArgs e) =>
        RenderSubtitleStylePreview();

    private void SubtitlePreviewBilingual_Click(object sender, RoutedEventArgs e) => RenderSubtitleStylePreview();
}
