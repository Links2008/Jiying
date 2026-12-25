using System.Net;
using System.Net.Http;
using System.IO;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using Jiying.Desktop;

internal static class SubtitleOutputRegression
{
    public static async Task CheckBackgroundPreview(MainWindow window, Action<bool, string> check)
    {
        window.Show();
        await Task.Delay(250);
        using var handler = new Handler();
        using var client = new HttpClient(handler);
        var engine = window.Engine;
        var previousApi = engine.RequestTransport;
        var previousPort = engine.Port;
        engine.RequestTransport = client;
        engine.Port = 12345;
        try
        {
            window.ControlsAreLoading = true;
            window.RecognizeCheck.IsChecked = window.TranslateCheck.IsChecked = window.BilingualCheck.IsChecked = true;
            window.ControlsAreLoading = false;
            window.ShowView("settings", animateDeparture: false);
            window.SubtitleAppearanceGroup.IsExpanded = true;
            window.FontSizeSlider.Value = 23;
            await Task.Delay(220);
            var upper = window.SubtitlePreviewUpper;
            var geometry = upper.Data;
            var plate = window.SubtitlePreviewPlate;
            var backdrop = window.SubtitleFrostBackdrop;
            check(geometry is not null && !geometry.Bounds.IsEmpty && window.SubtitlePreviewLower.Data is not null,
                  "双语预览使用独立文字字形");
            foreach (var opacity in new[] { 0, 1, 57, 100, 31 })
            {
                window.SubtitleBackgroundSlider.Value = opacity;
                check(plate.Background is SolidColorBrush fill && Math.Abs(fill.Color.A - opacity * 2.24) < 1.1 &&
                      backdrop.Visibility == (opacity == 0 ? Visibility.Collapsed : Visibility.Visible) &&
                      ReferenceEquals(upper.Data, geometry), "底板滑条即时更新且保持字形 " + opacity);
            }
            await Task.Delay(350);
            check(UiSettings.Load().SubtitleBackgroundOpacity == 31, "最后一次透明度已保存");
            window.SubtitleBackgroundColorBox.SelectedValue = "white";
            await window.Settings.PendingWrites;
            check(plate.Background is SolidColorBrush { Color.R: 230 } && UiSettings.Load().SubtitleBackgroundColor == "white" &&
                  window.SubtitleBackgroundSlider.Value == 31 && ReferenceEquals(upper.Data, geometry),
                  "白色底板更新预览并保留现有透光度");
            window.FontSizeSlider.Value = 30;
            var enlarged = upper.Data;
            var glyphs = window.SubtitlePreviewGlyphs;
            var beforeY = Canvas.GetTop(glyphs);
            window.VerticalOffsetSlider.Value = -18;
            check(enlarged.Bounds.Height > geometry!.Bounds.Height && Canvas.GetTop(glyphs) < beforeY &&
                  ReferenceEquals(upper.Data, enlarged), "字号即时更新，挪动位置时保持同一字形");
            var move = typeof(MainWindow).GetMethod("MoveSubtitleMarker", BindingFlags.Instance | BindingFlags.NonPublic)!;
            foreach (var point in new[] { new Point(140, 33), new Point(180, 92), new Point(230, 148) })
            {
                move.Invoke(window, [point]);
                check(ReferenceEquals(upper.Data, enlarged) && window.SubtitleFrostBounds.Rect.Contains(
                      new Point(Canvas.GetLeft(glyphs), Canvas.GetTop(glyphs))), "拖动字幕时底板跟随而字形尺寸稳定");
            }
            var beforePause = Canvas.GetTop(glyphs);
            await Task.Delay(600);
            check(ReferenceEquals(upper.Data, enlarged) && Canvas.GetTop(glyphs) == beforePause && handler.PreviewRequests == 0,
                  "停手后字形位置和尺寸稳定，预览无需请求引擎");
            check(upper.Effect is null && backdrop.Children[0] is Image { Effect: System.Windows.Media.Effects.BlurEffect } &&
                  VisualTreeHelper.GetParent(glyphs) != backdrop, "只模糊圆角片区内的底图，文字保持独立清晰");
        }
        finally
        {
            engine.RequestTransport = previousApi;
            engine.Port = previousPort;
            window.SubtitleAppearanceGroup.IsExpanded = false;
            window.ShowView("parse", animateDeparture: false);
        }
    }

    public static void CheckPreviewDragGeometry(MainWindow window, Action<bool, string> check)
    {
        var surface = (FrameworkElement)window.FindName("SubtitlePreviewSurface");
        var marker = (FrameworkElement)window.FindName("SubtitleDragMarker");
        const BindingFlags member = BindingFlags.Instance | BindingFlags.NonPublic;
        var move = typeof(MainWindow).GetMethod("MoveSubtitleMarker", member)!;
        var release = typeof(MainWindow).GetMethod("SubtitlePreview_MouseUp", member)!;
        var dragging = typeof(MainWindow).GetField("_subtitleDragging", member)!;
        var width = surface.Width;
        var height = surface.Height;
        var visibility = marker.Visibility;
        try
        {
            foreach (var size in new[] { 1d, 0d })
            {
                surface.Width = size;
                surface.Height = size;
                surface.Measure(new Size(size, size));
                surface.Arrange(new Rect(0, 0, size, size));
                var works = true;
                try { move.Invoke(window, [new Point()]); }
                catch (TargetInvocationException) { works = false; }
                check(works && (size == 0
                        ? marker.Visibility != Visibility.Visible
                        : marker.Visibility == Visibility.Visible && Canvas.GetLeft(marker) == 0 && Canvas.GetTop(marker) == 0),
                    $"字幕预览 {size}×{size} 不产生非法拖动标记");
            }
            var ui = window.Settings;
            var offset = (ui.SubtitlePosition, ui.SubtitleHorizontalOffset, ui.SubtitleVerticalOffset);
            dragging.SetValue(window, true);
            var released = new MouseButtonEventArgs(Mouse.PrimaryDevice, 0, MouseButton.Left)
                { RoutedEvent = UIElement.PreviewMouseLeftButtonUpEvent };
            release.Invoke(window, [surface, released]);
            check(offset == (ui.SubtitlePosition, ui.SubtitleHorizontalOffset, ui.SubtitleVerticalOffset)
                && dragging.GetValue(window) is false, "预览在拖动途中失去尺寸时取消拖动且不改已保存位置");
        }
        finally
        {
            dragging.SetValue(window, false);
            surface.Width = width;
            surface.Height = height;
            marker.Visibility = visibility;
        }
    }

    public static async Task Run(MainWindow window, Action<bool, string> check, Action<string> capture)
    {
        var output = window.FindName("SubtitleOutputBox") as ComboBox;
        check(output is not null, "界面提供明确的字幕输出选择框");
        if (output is null) return;
        var ui = window.Settings;
        var mode = window.SubtitleModeBox;
        check(output.Items.OfType<ComboBoxItem>().Select(item => item.Tag?.ToString())
            .SequenceEqual(new[] { "softmux", "burn" }), "软字幕与硬字幕模式均可选择");
        check(output.SelectedValue?.ToString() == "softmux", "新设置默认选中内嵌软字幕");
        mode.SelectedValue = "source";
        await Task.Delay(300);
        window.SyncDependentControls(false);
        check(window.BurnCard.Visibility == Visibility.Visible && output.IsEnabled,
            "生成字幕时显示可操作的输出选项");
        check(window.SubtitleOutputHint.Text.Contains("SRT") &&
            window.SubmitHint.Text.Contains("软字幕"), "软字幕说明与任务摘要明确保留 SRT");
        check(window.SubtitleStyleShortcut.Visibility == Visibility.Visible && !window.FontSizeSlider.IsVisible,
            "解析页提供样式入口，字号位于设置");
        foreach (var selected in new[] { "burn", "softmux" })
        {
            output.SelectedValue = selected;
            await Task.Delay(300);
            window.SyncDependentControls(false);
            var expected = selected == "burn";
            check((bool)ui.Burn == expected, "输出选项同步原有持久化字段：" + selected);
            check(window.SubtitleStyleShortcut.Visibility == Visibility.Visible && !window.FontSizeSlider.IsVisible,
                "软硬字幕均通过设置入口调整样式：" + selected);
            check(window.SubtitleOutputHint.Text.Contains(expected ? "重新编码" : "不重新编码"),
                "输出说明跟随选择：" + selected);
            var settingsPath = UiSettings.SettingsPath;
            using var saved = JsonDocument.Parse(System.IO.File.ReadAllText(settingsPath));
            check(saved.RootElement.GetProperty("burn").GetBoolean() == expected, "输出选择已保存：" + selected);
        }
        ui.Burn = true;
        window.ApplyUiSettings();
        check(output.SelectedValue?.ToString() == "burn", "历史硬字幕设置仍可正确恢复");
        output.SelectedValue = "softmux";
        mode.SelectedValue = "none";
        await Task.Delay(300);
        check(!output.IsEnabled && window.BurnCard.Visibility == Visibility.Collapsed,
            "仅下载模式隐藏字幕输出并清除硬烧录选择");
        mode.SelectedValue = "source";
        await Task.Delay(300);
        check(output.SelectedValue?.ToString() == "softmux", "重新启用字幕时使用软字幕");

        mode.SelectedValue = "translate";
        var bilingual = (CheckBox)window.FindName("BilingualCheck");
        var order = (ComboBox)window.FindName("BilingualOrderBox");
        var topSize = (Slider)window.FindName("FontSizeSlider");
        var bottomSize = (Slider)window.FindName("BilingualBottomSizeSlider");
        var background = (Slider)window.FindName("SubtitleBackgroundSlider");
        bilingual.IsChecked = true;
        bilingual.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        order.SelectedValue = "zh_last";
        ui.FontSize = 56;
        ui.BilingualBottomSize = 48;
        window.ApplyUiSettings();
        check(topSize.Maximum == 35 && bottomSize.Maximum == 35 && topSize.Value == 35 && bottomSize.Value == 35,
              "上行与下行字号封顶 35，旧设置超出时按上限显示");
        check(topSize.IsSnapToTickEnabled && topSize.TickFrequency == 1 &&
              bottomSize.IsSnapToTickEnabled && bottomSize.Ticks.Contains(17) && bottomSize.Ticks.Contains(18),
              "上下行滑条以 1 号为一级");
        bottomSize.Value = 0;
        check(((TextBlock)window.FindName("BilingualBottomSizeValue")).Text == "自动", "下行最左侧显示自动比例");
        topSize.Value = 23;
        bottomSize.Value = 17;
        background.Value = 57;
        window.SubtitleBackgroundColorBox.SelectedValue = "white";
        var upperColor = (ComboBox)window.FindName("SubtitleColorBox");
        var lowerColor = (ComboBox)window.FindName("BilingualBottomColorBox");
        var customLower = (TextBox)window.FindName("BilingualBottomCustomColorBox");
        upperColor.SelectedValue = "#FFD54F";
        lowerColor.SelectedValue = "custom";
        customLower.Text = "#34C6EF";
        customLower.RaiseEvent(new RoutedEventArgs(FrameworkElement.LostFocusEvent));
        await Task.Delay(300);
        check(window.BurnCard.Visibility == Visibility.Visible &&
              window.SubtitleOutputHint.Text.Contains("MKV"), "双语排版在软字幕模式下也可调整");
        await window.Settings.PendingWrites;
        var savedStyle = UiSettings.Load();
        check(savedStyle.FontSize == 23 && savedStyle.BilingualBottomSize == 17 &&
              savedStyle.SubtitleBackgroundOpacity == 57 && savedStyle.SubtitleBackgroundColor == "white",
              "字号与底板透明度保存为滑条的准确数值");
        window.ApplyUiSettings();
        check(order.SelectedValue?.ToString() == "zh_last" && topSize.Value == 23 && bottomSize.Value == 17 &&
              background.Value == 57 && bilingual.IsChecked == true, "重新加载时恢复行序、字号与底板");
        check(upperColor.SelectedValue?.ToString() == "#FFD54F" && lowerColor.SelectedValue?.ToString() == "custom" &&
              customLower.Text == "#34C6EF", "分别保存上行预设色和下行自定义色");
        bilingual.IsChecked = false;
        bilingual.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        mode.SelectedValue = "source";
        await Task.Delay(300);

        window.ProbeResult = new ProbeResult { Engine = "ytdlp", Title = "长播客字幕输出示例" };
        window.ProbeFormats.Add(new FormatInfo { FormatId = "source", Label = "1080p 原画质", Height = 1080 });
        window.FormatList.SelectedIndex = 0;
        window.ProbePanel.Visibility = Visibility.Visible;
        window.ProbeTitle.Text = "长播客字幕输出示例";
        window.ProbeMeta.Text = "隔离界面验证 · 无真实下载";
        window.SetProbeBusy(true);
        window.SetProbeBusy(false);
        window.Width = 1160;
        window.Height = 900;
        await Task.Delay(450);
        window.UpdateLayout();
        window.BurnCard.BringIntoView();
        await Task.Delay(150);
        capture("JIYING_SOFTMUX_SCREENSHOT");
        foreach (var (width, height, theme) in new[] { (1160, 800, "light"), (860, 600, "dark") })
        {
            ui.Theme = theme;
            window.ApplyAppearance();
            window.Width = width;
            window.Height = height;
            window.UpdateLayout();
            window.BurnCard.BringIntoView();
            await Task.Delay(350);
            var scroller = window.ParseScroller;
            var position = output.TranslatePoint(new Point(), scroller);
            check(output.IsVisible && position.Y >= 0 && position.Y + output.ActualHeight <= scroller.ActualHeight,
                "输出选项在视口中完整显示：" + theme);
            check(window.SubtitleOutputHint.ActualHeight > 0,
                "软字幕说明正常布局：" + theme);
            capture("JIYING_SOFTMUX_" + theme.ToUpperInvariant() + "_SCREENSHOT");
        }
        await CheckRequests(window, output, check);
        await CheckHardStyles(window, output, check, capture);
    }

    private static async Task CheckHardStyles(MainWindow window, ComboBox output, Action<bool, string> check,
                                              Action<string> capture)
    {
        window.ShowView("parse", animateDeparture: false);
        window.SubtitleModeBox.SelectedValue = "translate";
        window.BilingualCheck.IsChecked = true;
        window.BilingualCheck.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        output.SelectedValue = "burn";
        var details = window.FindName("SubtitleAppearanceDetails") as Expander;
        check(window.SubtitleStyleShortcut.IsVisible && !window.FontSizeSlider.IsVisible && !window.SubtitlePreviewSurface.IsVisible,
              "解析页隐藏样式控件和预览");
        window.SubtitleStyleShortcut.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
        await Task.Delay(360);
        window.ToastHost.Children.Clear();
        check(window.SettingsView.IsVisible && window.SubtitleAppearanceGroup.IsExpanded &&
              details?.IsExpanded == false && !window.FontNameBox.IsVisible && !window.OutlineSlider.IsVisible,
              "快捷入口定位到设置中的字幕样式和预览，进阶项默认折叠");
        var maxWidth = window.SettingsContent.MaxWidth;
        var sampleFormat = (FormatInfo)window.FormatList.SelectedItem;
        sampleFormat.Width = 1080;
        sampleFormat.Height = 1920;
        window.SubtitleAspectBox.SelectedValue = "wide";
        window.SubtitleAspectBox.SelectedValue = "auto";
        window.UpdateLayout();
        check(Math.Abs(window.SubtitlePreviewSurface.Width / window.SubtitlePreviewSurface.Height - 9d / 16) < .01,
              "跟随视频使用真实竖屏比例");
        capture("JIYING_SUBTITLE_PORTRAIT_SCREENSHOT");
        window.SubtitleAspectBox.SelectedValue = "square";
        check(Math.Abs(window.SubtitlePreviewSurface.Width - window.SubtitlePreviewSurface.Height) < 1,
              "可切换方形字幕预览");
        sampleFormat.Width = 1920;
        sampleFormat.Height = 1080;
        window.SubtitleAspectBox.SelectedValue = "auto";
        foreach (var (width, theme) in new[] { (1160, "light"), (860, "dark") })
        {
            window.Settings.Theme = theme;
            window.ApplyAppearance();
            window.Width = width;
            window.Height = 900;
            window.SettingsContent.MaxWidth = width > 900 ? maxWidth : 520;
            await Task.Delay(350);
            window.SubtitleAppearanceGroup.BringIntoView();
            window.UpdateLayout();
            var preview = window.SubtitlePreviewSurface;
            var editor = window.SubtitleStyleEditor;
            var at = preview.TranslatePoint(new Point(), editor);
            var size = window.FontSizeSlider.TranslatePoint(new Point(), editor);
            check(preview.IsVisible && window.SubtitleBackgroundSlider.IsVisible &&
                  at.X + preview.ActualWidth <= editor.ActualWidth + 1,
                  "预览及底板滑条可见，画面在可用宽度内：" + theme);
            check(width > 900 ? at.X > size.X + window.FontSizeSlider.ActualWidth - 1 : at.Y > size.Y,
                  "宽窗口并排、窄窗口换行预览：" + theme);
            capture("JIYING_HARD_" + theme.ToUpperInvariant() + "_SCREENSHOT");
        }
        window.SettingsContent.MaxWidth = maxWidth;
        window.SubtitlePositionSlider.Value = 0;
        await Task.Yield();
        window.VerticalOffsetSlider.Value = 1;
        check(window.SubtitlePositionBox.SelectedValue?.ToString() == "top" &&
              window.Settings.SubtitlePosition == "top" && window.Settings.SubtitleVerticalOffset == 1 &&
              window.VerticalOffsetSlider.SmallChange == 1,
              "档位滑条保存顶部位置，垂直位置支持一格微调");
        if (details is null) return;
        details.IsExpanded = true;
        await Task.Delay(300);
        check(window.FontNameBox.IsVisible && window.OutlineSlider.IsVisible && window.BilingualOrderBox.IsVisible,
              "展开更多字幕样式可调整字体、描边和双语顺序");
    }

    private static async Task CheckRequests(MainWindow window, ComboBox output, Action<bool, string> check)
    {
        var engine = window.Engine;
        var previousApi = engine.RequestTransport;
        var previousPort = engine.Port;
        using var handler = new Handler();
        using var client = new HttpClient(handler);
        engine.RequestTransport = client;
        engine.Port = 12345;
        try
        {
            foreach (var selected in new[] { "softmux", "burn" })
            {
                output.SelectedValue = selected;
                handler.RequestBurn = null;
                window.Submit_Click(window.SubmitButton, new RoutedEventArgs());
                for (var i = 0; i < 100 && (bool)window.Submitting; i++)
                    await Task.Delay(20);
                check(handler.RequestBurn == (selected == "burn"), "实际创建任务请求匹配输出选项：" + selected);
            }
            window.UrlBox.Text = "https://www.bilibili.com/video/BV1xx411c7mD/";
            await window.ProbeAsync();
            check(window.FindName("BilibiliWatermarkCheck") is null,
                "解析页移除 B 站来源水印控制");
            window.SubtitleModeBox.SelectedValue = "translate";
            var bilingual = (CheckBox)window.FindName("BilingualCheck");
            bilingual.IsChecked = true;
            bilingual.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));
            output.SelectedValue = "softmux";
            window.Submit_Click(window.SubmitButton, new RoutedEventArgs());
            for (var i = 0; i < 100 && window.Submitting; i++) await Task.Delay(20);
            check(handler.RequestBurn == false && !handler.RequestWatermark &&
                  handler.RequestOrder == "zh_last" && handler.RequestTopSize == 23 && handler.RequestBottomSize == 17 &&
                  handler.RequestBackgroundOpacity == 57 && handler.RequestBackgroundColor == "white" &&
                  handler.RequestColors == ("#FFD54F", "#34C6EF"),
                  "软字幕任务提交字体和底板选项，B 站水印关闭");
        }
        finally
        {
            engine.RequestTransport = previousApi;
            engine.Port = previousPort;
            output.SelectedValue = "softmux";
        }
    }

    private sealed class Handler : HttpMessageHandler
    {
        public bool? RequestBurn;
        public bool RequestWatermark;
        public string? RequestOrder;
        public int RequestTopSize;
        public int RequestBottomSize;
        public int RequestBackgroundOpacity;
        public string? RequestBackgroundColor;
        public (string?, string?) RequestColors;
        public int PreviewRequests;
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            var path = request.RequestUri!.AbsolutePath;
            var body = "{}";
            if (path == "/api/v1/preview/subtitle")
                Interlocked.Increment(ref PreviewRequests);
            if (path == "/api/v1/tasks" && request.Method == HttpMethod.Post)
            {
                using var json = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
                RequestBurn = json.RootElement.GetProperty("burn").GetBoolean();
                RequestWatermark = json.RootElement.GetProperty("bilibili_watermark").GetBoolean();
                RequestOrder = json.RootElement.GetProperty("bilingual_order").GetString();
                RequestTopSize = json.RootElement.GetProperty("font_size").GetInt32();
                RequestBottomSize = json.RootElement.GetProperty("bilingual_bottom_size").GetInt32();
                RequestBackgroundOpacity = json.RootElement.GetProperty("subtitle_background_opacity").GetInt32();
                RequestBackgroundColor = json.RootElement.GetProperty("subtitle_background_color").GetString();
                RequestColors = (json.RootElement.GetProperty("color").GetString(),
                                 json.RootElement.GetProperty("bilingual_bottom_color").GetString());
                body = """{"id":"subtitle-output-test","status":"pending","title":"隔离输出测试"}""";
            }
            else if (path == "/api/v1/probe")
                body = """{"engine":"ytdlp","title":"B 站测试","auth_status":"loaded","formats":[{"format_id":"source","label":"源画质"}]}""";
            else if (path == "/api/v1/tasks") body = "[]";
            else if (path == "/api/v1/whisper/status") body = """{"downloaded":true,"status":"ready"}""";
            return new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(body, Encoding.UTF8, "application/json") };
        }
    }
}
