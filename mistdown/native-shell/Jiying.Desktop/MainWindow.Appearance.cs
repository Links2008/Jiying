using System.Collections.Concurrent;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Media.Effects;
using System.Windows.Media.Imaging;
using Microsoft.Win32;

namespace Jiying.Desktop;

public partial class MainWindow
{
    [StructLayout(LayoutKind.Sequential)]
    private struct AccentPolicy
    {
        public int State;
        public int Flags;
        public int GradientColor;
        public int AnimationId;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct CompositionAttributeData
    {
        public int Attribute;
        public nint Data;
        public int SizeOfData;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Margins
    {
        public int Left;
        public int Right;
        public int Top;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    private static extern int SetWindowCompositionAttribute(nint hwnd, ref CompositionAttributeData data);

    [DllImport("dwmapi.dll")]
    private static extern int DwmExtendFrameIntoClientArea(nint hwnd, ref Margins margins);

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(nint hwnd, int attribute, ref int value, int size);

    private bool _windowClosing;
    private bool _compactLayout;
    private bool _lightAppearance;
    private BitmapSource? _darkArtwork;
    private BitmapSource? _lightArtwork;
    internal BitmapSource? DarkArtwork => _darkArtwork;
    internal BitmapSource? LightArtwork => _lightArtwork;

    private static readonly Uri EtchArtworkUri = new("pack://application:,,,/Jiying.Native;component/Assets/etch-bg.jpg");
    private static readonly ConcurrentDictionary<string, SolidColorBrush> FrozenBrushCache = new(StringComparer.OrdinalIgnoreCase);

    private readonly HashSet<bool> _loadingArtwork = [];

    private void ApplyScreenBlendArtwork(bool light)
    {
        if (!DesktopRendering.Effects)
        {
            BackgroundImage.Source = null;
            return;
        }
        BackgroundImage.Source = light ? _lightArtwork : _darkArtwork;
        if (BackgroundImage.Source != null || !_loadingArtwork.Add(light)) return;
        // 在后台解码并冻结图片，首屏先显示主题底色。旧请求完成时只填充缓存。
        _ = RunWindowOperationAsync("准备背景纹理", async () =>
        {
            try
            {
                var artwork = await Task.Run(() => LoadBlendArtwork(light), _windowToken).ConfigureAwait(false);
                await Dispatcher.InvokeAsync(() =>
                {
                    if (light) _lightArtwork = artwork;
                    else _darkArtwork = artwork;
                    if (!_windowClosed && _lightAppearance == light && DesktopRendering.Effects) BackgroundImage.Source = artwork;
                    _loadingArtwork.Remove(light);
                }, System.Windows.Threading.DispatcherPriority.Background, _windowToken);
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                DesktopDiagnostics.Write("读取主题背景", ex);
                await Dispatcher.InvokeAsync(() => _loadingArtwork.Remove(light));
            }
        });
    }

    private static BitmapSource LoadBlendArtwork(bool light)
    {
        // 解码时直接降采样至 1280px 宽，避免 8.79 MB 原图全分辨率解压与逐像素扫描拖慢启动。
        var decoded = new BitmapImage();
        decoded.BeginInit();
        decoded.UriSource = EtchArtworkUri;
        decoded.DecodePixelWidth = 1280;
        decoded.CacheOption = BitmapCacheOption.OnLoad;
        decoded.CreateOptions = BitmapCreateOptions.IgnoreColorProfile;
        decoded.EndInit();
        decoded.Freeze();
        return CreateBlendArtwork(decoded, light ? 1.18 : 1.12, light ? 1.06 : 1.04, light);
    }

    private static BitmapSource CreateBlendArtwork(BitmapSource source, double contrast, double brightness, bool darkInk)
    {
        var bitmap = source.Format == PixelFormats.Bgra32
            ? source
            : new FormatConvertedBitmap(source, PixelFormats.Bgra32, null, 0);
        var width = bitmap.PixelWidth;
        var height = bitmap.PixelHeight;
        var stride = width * 4;
        var pixels = new byte[stride * height];
        bitmap.CopyPixels(pixels, stride, 0);
        // 预计算 256 项亮度查找表，消除热循环中百万次浮点运算。
        Span<byte> alphaLut = stackalloc byte[256];
        for (var lum = 0; lum < 256; lum++)
            alphaLut[lum] = (byte)Math.Clamp((int)(((lum - 128) * contrast + 128) * brightness), 0, 255);
        for (var i = 0; i < pixels.Length; i += 4)
        {
            var luminance = (77 * pixels[i + 2] + 150 * pixels[i + 1] + 29 * pixels[i]) >> 8;
            var alpha = alphaLut[luminance];
            pixels[i] = pixels[i + 1] = pixels[i + 2] = darkInk ? (byte)0 : alpha;
            pixels[i + 3] = alpha;
        }
        var artwork = BitmapSource.Create(width, height, bitmap.DpiX, bitmap.DpiY,
            PixelFormats.Pbgra32, null, pixels, stride);
        artwork.Freeze();
        return artwork;
    }

    private bool _backdropUnavailable;
    private bool _backdropEnabled;

    private void Window_SourceInitialized(object? sender, EventArgs e)
    {
        // Windows 10 直接使用应用内背景，避免扩展玻璃边框后出现黑边。
        if (DesktopRendering.NativeBackdrop)
        {
            var hwnd = new WindowInteropHelper(this).Handle;
            try
            {
                var margins = new Margins { Left = -1, Right = -1, Top = -1, Bottom = -1 };
                _backdropUnavailable = DwmExtendFrameIntoClientArea(hwnd, ref margins) < 0;
                var rounded = 2;
                _ = DwmSetWindowAttribute(hwnd, 33, ref rounded, sizeof(int));
            }
            catch (Exception ex) when (ex is DllNotFoundException or EntryPointNotFoundException or COMException)
            {
                _backdropUnavailable = true;
            }
        }
        else _backdropUnavailable = true;
        ApplyBackgroundOpacity(IsLightTheme());
    }

    private void LayoutBackground()
    {
        var width = Math.Max(1, RootGrid.ActualWidth);
        var height = Math.Max(1, RootGrid.ActualHeight);
        BackgroundImage.Height = height * 1.70;
        BackgroundImage.Width = Math.Max(width, height * 1.70 * 1.60);
    }

    private bool ApplyNativeBackdrop(bool light, double opacity)
    {
        var hwnd = new WindowInteropHelper(this).Handle;
        var enable = !_backdropUnavailable && DesktopRendering.NativeBackdrop;
        if (hwnd == nint.Zero) return enable;
        if (!enable && !_backdropEnabled) return false;
        try
        {
            if (!enable)
            {
                _backdropEnabled = false;
                var fallback = new AccentPolicy { State = 0 };
                var fbPtr = Marshal.AllocHGlobal(Marshal.SizeOf<AccentPolicy>());
                try
                {
                    Marshal.StructureToPtr(fallback, fbPtr, false);
                    var fbData = new CompositionAttributeData { Attribute = 19, Data = fbPtr, SizeOfData = Marshal.SizeOf<AccentPolicy>() };
                    _ = SetWindowCompositionAttribute(hwnd, ref fbData);
                }
                finally { Marshal.FreeHGlobal(fbPtr); }
                return false;
            }
            var dark = light ? 0 : 1;
            _ = DwmSetWindowAttribute(hwnd, 20, ref dark, sizeof(int));
            var alpha = (byte)Math.Round((light ? 70 : 75) + (light ? 76 : 85) * opacity);
            var tint = ((uint)alpha << 24) | (light ? 0x00F8F6F4u : 0x0013100Du);
            var accent = new AccentPolicy { State = 4, Flags = 2, GradientColor = unchecked((int)tint) };
            var pointer = Marshal.AllocHGlobal(Marshal.SizeOf<AccentPolicy>());
            try
            {
                Marshal.StructureToPtr(accent, pointer, false);
                var data = new CompositionAttributeData { Attribute = 19, Data = pointer, SizeOfData = Marshal.SizeOf<AccentPolicy>() };
                _backdropEnabled = SetWindowCompositionAttribute(hwnd, ref data) != 0;
                _backdropUnavailable = !_backdropEnabled;
                return _backdropEnabled;
            }
            finally { Marshal.FreeHGlobal(pointer); }
        }
        catch (Exception ex) when (ex is DllNotFoundException or EntryPointNotFoundException or COMException or InvalidOperationException)
        {
            _backdropUnavailable = true;
            return false;
        }
    }

    private void Accent_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { Tag: string accent }) return;
        _ui.Accent = accent;
        _ui.Save();
        ApplyAppearance();
    }

    private void Theme_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_loadingControls) return;
        _ui.Theme = Selected(ThemeBox, "auto");
        _ui.Save();
        ApplyThemeWithTransition();
    }

    private void ThemeButton_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { Tag: string theme }) return;
        _ui.Theme = theme;
        _ui.Save();
        WithControlLoading(() => Select(ThemeBox, theme, "auto"));
        ApplyThemeWithTransition();
    }

    internal void ApplyThemeWithTransition()
    {
        // 仅淡入背景纹理，避免同步截取、上传整窗位图。
        BackgroundImage.BeginAnimation(OpacityProperty, null);
        ApplyAppearance();
        if (!IsLoaded || !DesktopRendering.Animations) return;
        BackgroundImage.BeginAnimation(OpacityProperty, new DoubleAnimation(0, BackgroundImage.Opacity,
            TimeSpan.FromMilliseconds(150)) { EasingFunction = EaseOut, FillBehavior = FillBehavior.Stop });
    }

    private void BackgroundOpacity_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (BackgroundOpacityText is null) return;
        BackgroundOpacityText.Text = $"{(int)e.NewValue}%";
        if (_loadingControls) return;
        var opacity = (int)e.NewValue;
        if (_ui.BackgroundOpacity == opacity) return;
        _ui.BackgroundOpacity = opacity;
        var light = IsLightTheme();
        if (light != _lightAppearance) ApplyAppearance();
        else ApplyBackgroundOpacity(light);
        SaveStyleSoon();
    }

    internal void ApplyUiSettings()
    {
        WithControlLoading(() =>
        {
            NotifyCheck.IsChecked = _ui.Notify;
            AutoParseCheck.IsChecked = _ui.AutoParse;
            Select(SourceLanguageBox, _ui.SourceLanguage);
            RecognizeCheck.IsChecked = _ui.Recognize;
            TranslateCheck.IsChecked = _ui.VisualNamesOnly ? _ui.TranslateVisualNames : _ui.Recognize && _ui.Translate;
            Select(SubtitleOutputBox, _ui.Burn ? "burn" : "softmux");
            BilingualCheck.IsChecked = _ui.Bilingual;
            Select(BilingualOrderBox, _ui.BilingualOrder, "zh_first");
            BilingualBottomSizeSlider.Value = _ui.BilingualBottomSize <= 0 ? 0 :
                Math.Clamp(_ui.BilingualBottomSize, FontSizeSlider.Minimum, BilingualBottomSizeSlider.Maximum);
            Select(FontNameBox, _ui.FontName);
            FontSizeSlider.Value = Math.Clamp(_ui.FontSize > 0 ? _ui.FontSize : 18,
                FontSizeSlider.Minimum, FontSizeSlider.Maximum);
            SubtitleBackgroundSlider.Value = Math.Clamp(_ui.SubtitleBackgroundOpacity, 0, 100);
            Select(SubtitleBackgroundColorBox, _ui.SubtitleBackgroundColor, "black");
            Select(SubtitlePositionBox, _ui.SubtitlePosition, "bottom");
            Select(SubtitleColorBox, _ui.SubtitleColor, "custom");
            SubtitleCustomColorBox.Text = _ui.SubtitleColor;
            var lowerColor = _ui.BilingualBottomColor ?? "";
            Select(BilingualBottomColorBox, lowerColor, "custom");
            BilingualBottomCustomColorBox.Text = lowerColor.Length == 0 ? "#FFFFFF" : lowerColor;
            VerticalOffsetSlider.Value = Math.Clamp(_ui.SubtitleVerticalOffset, -120, 120);
            OutlineSlider.Value = Math.Clamp(_ui.Outline, 0, 8);
            Select(ThemeBox, _ui.Theme, "auto");
            BackgroundOpacitySlider.Value = Math.Clamp(_ui.BackgroundOpacity, 40, 100);
            Select(WhisperSettingsBox, "small");
            Select(TranslationSettingsBox, "null");
            Select(LlmVendorSettingsBox, "deepseek");
            Select(AsrProviderSettingsBox, "faster-whisper");
            Select(AsrVendorSettingsBox, "siliconflow");
            Select(ProxyModeBox, "system");
            ConcurrencySlider.Value = 2;
        });
        ApplyVendorPreset(isLlm: true, "deepseek");
        ApplyVendorPreset(isLlm: false, "siliconflow");
        UpdateOutputPathUi();
        SyncDependentControls();
        ApplyAppearance();
        UpdateSubmitHint();
    }

    internal void ApplyAppearance()
    {
        var accent = _ui.Accent switch
        {
            "jade" => ("#68D5B5", "#2468D5B5"),
            "amber" => ("#E4A451", "#24E4A451"),
            "iris" => ("#8CA8DC", "#248CA8DC"),
            _ => ("#3050F0", "#243050F0")
        };
        SetBrush("AccentBrush", accent.Item1);
        SetBrush("AccentSoftBrush", accent.Item2);
        SetBrush("PrimaryInkBrush", _ui.Accent is "jade" or "amber" or "iris" ? "#142152" : "#FFFFFF");
        var accentColor = ((SolidColorBrush)Resources["AccentBrush"]).Color;
        Resources["SwitchOnBrush"] = AlphaBrush(.32, accentColor.R, accentColor.G, accentColor.B);
        var primaryGradient = new LinearGradientBrush(
            Color.FromRgb((byte)(accentColor.R * .88 + 255 * .12), (byte)(accentColor.G * .88 + 255 * .12), (byte)(accentColor.B * .88 + 255 * .12)),
            accentColor, 90);
        primaryGradient.Freeze();
        Resources["PrimaryGradient"] = primaryGradient;
        var primaryHover = new SolidColorBrush(Color.FromRgb(
            (byte)(accentColor.R * .90 + 255 * .10), (byte)(accentColor.G * .90 + 255 * .10),
            (byte)(accentColor.B * .90 + 255 * .10)));
        primaryHover.Freeze();
        Resources["PrimaryHoverBrush"] = primaryHover;

        var light = _lightAppearance = IsLightTheme();
        Opacity = 1;
        Background = Brushes.Transparent;
        if (light)
        {
            SetBrush("ButtonHoverBrush", "#121A202A");
            SetBrush("RailBrush", "#091A202A");
            SetBrush("PanelBrush", "#0C1A202A");
            SetBrush("CardBrush", "#0C1A202A");
            SetBrush("InputBrush", "#18FFFFFF");
            SetBrush("DialogBrush", "#FFF7F8FA");
            Resources["SubtitleEditorSurfaceBrush"] = VerticalGradient("#F8FAFC", "#F2F5F7", "#EEF1F4");
            SetBrush("TextBrush", "#303844");
            SetBrush("MutedBrush", "#687383");
            SetBrush("SecondaryTextBrush", "#586473");
            SetBrush("BorderBrush", "#171A202A");
            SetBrush("BorderStrongBrush", "#2B1A202A");
            SetBrush("ToastBrush", "#E0FAFBFD");
            BackgroundVeil.Fill = VerticalGradient("#F6F7F9", "#EEF0F3", "#E8EAEE");
            ApplyScreenBlendArtwork(true);
            VignetteLayer.Opacity = 0;
        }
        else
        {
            SetBrush("ButtonHoverBrush", "#14FFFFFF");
            SetBrush("RailBrush", "#09FFFFFF");
            SetBrush("PanelBrush", "#0CFFFFFF");
            SetBrush("CardBrush", "#0CFFFFFF");
            SetBrush("InputBrush", "#73090C12");
            SetBrush("DialogBrush", "#FF20252E");
            Resources["SubtitleEditorSurfaceBrush"] = VerticalGradient("#272E38", "#232A34", "#1E252E");
            SetBrush("TextBrush", "#EAEFF4");
            SetBrush("MutedBrush", "#818A94");
            SetBrush("SecondaryTextBrush", "#ABB2BA");
            SetBrush("BorderBrush", "#17FFFFFF");
            SetBrush("BorderStrongBrush", "#2BFFFFFF");
            SetBrush("ToastBrush", "#C711161E");
            BackgroundVeil.Fill = VerticalGradient("#2C3033", "#292D30", "#25292C");
            ApplyScreenBlendArtwork(false);
            VignetteLayer.Opacity = 1;
        }
        if (SystemParameters.HighContrast)
        {
            Resources["WindowBrush"] = SystemColors.WindowBrush;
            Resources["DialogBrush"] = SystemColors.WindowBrush;
            Resources["SubtitleEditorSurfaceBrush"] = SystemColors.WindowBrush;
            Resources["PanelBrush"] = SystemColors.ControlBrush;
            Resources["CardBrush"] = SystemColors.ControlBrush;
            Resources["RailBrush"] = SystemColors.WindowBrush;
            Resources["InputBrush"] = SystemColors.WindowBrush;
            Resources["TextBrush"] = SystemColors.WindowTextBrush;
            Resources["MutedBrush"] = SystemColors.GrayTextBrush;
            Resources["SecondaryTextBrush"] = SystemColors.WindowTextBrush;
            Resources["BorderBrush"] = SystemColors.ActiveBorderBrush;
            Resources["BorderStrongBrush"] = SystemColors.HighlightBrush;
            Resources["ToastBrush"] = SystemColors.WindowBrush;
            VignetteLayer.Opacity = 0;
        }
        ModalOverlay.Resources["CardBrush"] = Resources["DialogBrush"];
        GrainLayer.Opacity = DesktopRendering.Effects ? .045 : 0;
        ApplyBackgroundOpacity(light);

        foreach (var button in new[] { ThemeDarkButton, ThemeLightButton, ThemeAutoButton })
        {
            var selected = Equals(button.Tag, _ui.Theme);
            button.Background = selected ? (Brush)Resources["AccentSoftBrush"] : Brushes.Transparent;
            button.Foreground = selected ? (Brush)Resources["TextBrush"] : (Brush)Resources["MutedBrush"];
        }
        foreach (var button in new[] { AccentIconButton, AccentJadeButton, AccentAmberButton, AccentIrisButton })
        {
            button.BorderThickness = new Thickness(2);
            button.BorderBrush = Equals(button.Tag, _ui.Accent)
                ? (Brush)Resources["TextBrush"]
                : Brushes.Transparent;
        }
        ShowView(_currentView);
    }

    private bool IsLightTheme() => _ui.Theme == "light" || _ui.Theme == "auto" && SystemUsesLightTheme();
    private double BackgroundOpacityFraction => (Math.Clamp(_ui.BackgroundOpacity, 40, 100) - 40d) / 60d;

    private void ApplyBackgroundOpacity(bool light)
    {
        var opacity = BackgroundOpacityFraction;
        var acrylicActive = ApplyNativeBackdrop(light, opacity);
        // 不透明底色独立于纹理浓度。系统特效不可用时，文字和控件保持完全不透明。
        var baseBrush = SystemParameters.HighContrast ? SystemColors.WindowBrush
            : (light ? Brush("#FFFCFDFE") : Brush("#FF0D1118"));
        var hwnd = new WindowInteropHelper(this).Handle;
        if (hwnd != nint.Zero && HwndSource.FromHwnd(hwnd)?.CompositionTarget is { } target)
            target.BackgroundColor = acrylicActive ? Colors.Transparent : baseBrush.Color;
        Background = acrylicActive ? Brushes.Transparent : baseBrush;
        if (!DesktopRendering.Effects)
        {
            Resources["WindowBrush"] = baseBrush;
            MistLayer.Opacity = 0;
            BackgroundImage.Opacity = 0;
            return;
        }
        var strength = Math.Pow(opacity, 1.7);
        MistLayer.Opacity = light ? .12 + .74 * strength : .15 + .85 * strength;
        BackgroundVeil.Opacity = light ? .14 + .36 * strength : .18 + .46 * strength;
        BackgroundImage.Opacity = (light ? .16 : .30) * (.25 + .75 * strength);
        Resources["WindowBrush"] = !acrylicActive ? baseBrush : light
            ? AlphaBrush(.09 * (.3 + .7 * strength), 252, 253, 254)
            : AlphaBrush(.10 * (.3 + .7 * strength), 13, 17, 24);
    }

    private static SolidColorBrush AlphaBrush(double opacity, byte red, byte green, byte blue)
    {
        var brush = new SolidColorBrush(Color.FromArgb((byte)Math.Round(255 * opacity), red, green, blue));
        brush.Freeze();
        return brush;
    }

    private static LinearGradientBrush VerticalGradient(string top, string middle, string bottom)
    {
        var brush = new LinearGradientBrush(
            new GradientStopCollection { new(Brush(top).Color, 0), new(Brush(middle).Color, .52), new(Brush(bottom).Color, 1) },
            new Point(0, 0), new Point(0, 1));
        brush.Freeze();
        return brush;
    }

    private void SetBrush(string key, string color) => Resources[key] = Brush(color);
    private static SolidColorBrush Brush(string value) => FrozenBrushCache.GetOrAdd(value, static hex =>
    {
        var brush = new SolidColorBrush((Color)ColorConverter.ConvertFromString(hex));
        brush.Freeze();
        return brush;
    });
    private static bool SystemUsesLightTheme()
    {
        try
        {
            var raw = Registry.GetValue(
                @"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme", 0);
            return raw switch
            {
                int i => i != 0,
                long l => l != 0,
                string s when int.TryParse(s, out var v) => v != 0,
                _ => false
            };
        }
        catch { return false; }
    }

    private void WindowControls_MouseEnter(object sender, MouseEventArgs e) => SetWindowGlyphs(.84);
    private void WindowControls_MouseLeave(object sender, MouseEventArgs e) => SetWindowGlyphs(0);

    private void SetWindowGlyphs(double opacity)
    {
        if (!DesktopRendering.Animations)
        {
            foreach (var glyph in new[] { WMinGlyph, WMaxGlyph, WCloseGlyph })
            {
                glyph.BeginAnimation(OpacityProperty, null);
                glyph.Opacity = opacity;
            }
            return;
        }
        var duration = TimeSpan.FromMilliseconds(120);
        foreach (var glyph in new[] { WMinGlyph, WMaxGlyph, WCloseGlyph })
            glyph.BeginAnimation(OpacityProperty, new DoubleAnimation(opacity, duration));
    }

    private void WindowMin_Click(object sender, RoutedEventArgs e) => SystemCommands.MinimizeWindow(this);

    private void WindowMax_Click(object sender, RoutedEventArgs e)
    {
        if (WindowState == WindowState.Maximized) SystemCommands.RestoreWindow(this);
        else SystemCommands.MaximizeWindow(this);
    }

    private void WindowClose_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("关闭窗口", CloseWindowAsync);

    private async Task CloseWindowAsync()
    {
        if (_windowClosing) return;
        if (!ConfirmDiscardSubtitleChanges()) return;
        _windowClosing = true;
        if (!DesktopRendering.Animations) { Close(); return; }
        RootGrid.RenderTransformOrigin = new Point(.5, .5);
        RootGrid.RenderTransform = new ScaleTransform(1, 1);
        var duration = TimeSpan.FromMilliseconds(280);
        RootGrid.BeginAnimation(OpacityProperty, new DoubleAnimation(0, duration) { EasingFunction = CssEase });
        ((ScaleTransform)RootGrid.RenderTransform).BeginAnimation(ScaleTransform.ScaleXProperty, new DoubleAnimation(.985, duration) { EasingFunction = CssEase });
        ((ScaleTransform)RootGrid.RenderTransform).BeginAnimation(ScaleTransform.ScaleYProperty, new DoubleAnimation(.985, duration) { EasingFunction = CssEase });
        await Task.Delay(duration);
        if (!_windowToken.IsCancellationRequested) Close();
    }

    private void Window_StateChanged(object? sender, EventArgs e)
    {
        if (WMaxGlyph is not null)
            WMaxGlyph.Text = WindowState == WindowState.Maximized ? "↙" : "↗";
        UpdateWindowClip();
    }

    private void Window_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (!IsLoaded) return;
        UpdateWindowClip();
        UpdateResponsiveLayout();
        LayoutBackground();
    }

    internal void UpdateWindowClip()
    {
        UpdatePageRightEdge();
        if (RootGrid is null || RootGrid.ActualWidth <= 0 || RootGrid.ActualHeight <= 0) return;
        RootGrid.Clip = WindowState == WindowState.Maximized
            ? null
            : new RectangleGeometry(new Rect(0, 0, RootGrid.ActualWidth, RootGrid.ActualHeight), 12, 12);
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MonitorRect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct MonitorInfo
    {
        public int Size;
        public MonitorRect Bounds, WorkArea;
        public uint Flags;
    }

    [DllImport("user32.dll")]
    private static extern nint MonitorFromWindow(nint window, uint flags);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern bool GetMonitorInfoW(nint monitor, ref MonitorInfo info);

    internal static Rect GetMonitorWorkArea(Window? window)
    {
        try
        {
            if (window is not null && PresentationSource.FromVisual(window) is HwndSource source
                && source.CompositionTarget is { } composition)
            {
                var info = new MonitorInfo { Size = Marshal.SizeOf<MonitorInfo>() };
                if (GetMonitorInfoW(MonitorFromWindow(source.Handle, 2), ref info))
                {
                    // 使用 TransformFromDevice 正确转换多显示器异构 DPI 下的物理坐标原点与尺寸。
                    var transform = composition.TransformFromDevice;
                    var topLeft = transform.Transform(new Point(info.WorkArea.Left, info.WorkArea.Top));
                    var bottomRight = transform.Transform(new Point(info.WorkArea.Right, info.WorkArea.Bottom));
                    var w = bottomRight.X - topLeft.X;
                    var h = bottomRight.Y - topLeft.Y;
                    if (w > 0 && h > 0) return new Rect(topLeft, bottomRight);
                }
            }
        }
        catch { }
        return SystemParameters.WorkArea;
    }

    protected override void OnDpiChanged(DpiScale oldDpi, DpiScale newDpi)
    {
        base.OnDpiChanged(oldDpi, newDpi);
        if (!IsLoaded) return;
        UpdateWindowClip();
        UpdatePageRightEdge();
        UpdateResponsiveLayout();
        LayoutBackground();
    }

    protected override void OnLocationChanged(EventArgs e)
    {
        base.OnLocationChanged(e);
        if (IsLoaded && WindowState == WindowState.Maximized) UpdatePageRightEdge();
    }

    private void UpdatePageRightEdge()
    {
        if (PageHost is null) return;
        double inset = 0;
        if (WindowState == WindowState.Maximized && PresentationSource.FromVisual(RootGrid) is HwndSource source)
        {
            // 自绘窗口最大化时，系统的缩放边框可能越过当前显示器工作区。
            var info = new MonitorInfo { Size = Marshal.SizeOf<MonitorInfo>() };
            if (GetMonitorInfoW(MonitorFromWindow(source.Handle, 2), ref info))
            {
                var edge = RootGrid.PointFromScreen(new Point(info.WorkArea.Right, info.WorkArea.Top));
                inset = Math.Clamp(RootGrid.ActualWidth - edge.X, 0, RootGrid.ActualWidth);
            }
        }
        PageHost.Margin = new Thickness(0, 0, inset, 0);
    }

    private bool? _lastResponsiveCompact;
    private Button[]? _responsiveNavButtons;

    private void UpdateResponsiveLayout()
    {
        var width = RootGrid.ActualWidth;
        var height = RootGrid.ActualHeight;
        if (height > 0)
        {
            // 小屏与开启系统文本缩放时同步约束弹窗最大高度，避免底部操作按钮被裁切。
            var maxDialogHeight = Math.Max(300, height - 32);
            SubtitleDialog.MaxHeight = Math.Min(610, maxDialogHeight);
            DeleteDialog.MaxHeight = Math.Min(560, maxDialogHeight);
        }
        var compact = width <= 900;
        var targetHeadingSize = ProbePanel.Visibility == Visibility.Visible || ParseLoading.Visibility == Visibility.Visible
            ? 24 : Math.Clamp(width * .034, 28, 40);
        if (Math.Abs(ParseHeading.FontSize - targetHeadingSize) >= 0.05)
        {
            ParseHeading.FontSize = targetHeadingSize;
            ParseHeading.LineHeight = targetHeadingSize * 1.15;
        }

        _compactLayout = compact;
        _responsiveNavButtons ??= [ParseNav, QueueNav, DoneNav, SettingsNav];
        var buttons = _responsiveNavButtons;
        var compactWidth = Math.Max(1, (width - 24) / buttons.Length);
        var modeChanged = _lastResponsiveCompact != compact;

        // 仅在跨越 900px 响应式断点时重写静态网格/导航/对齐结构，避免拖动窗口缩放时每帧全量触发布局失效。
        if (modeChanged)
        {
            _lastResponsiveCompact = compact;
            RailColumn.Width = new GridLength(compact ? 0 : 224);
            CompactNavRow.Height = new GridLength(compact ? 70 : 0);
            Grid.SetRow(Rail, compact ? 1 : 0);
            Grid.SetColumn(Rail, 0);
            Grid.SetColumnSpan(Rail, compact ? 2 : 1);
            Rail.BorderThickness = compact ? new Thickness(0, 1, 0, 0) : new Thickness(0);
            Rail.SetResourceReference(Border.BorderBrushProperty, "BorderBrush");
            RailLayout.Margin = compact ? new Thickness(12, 8, 12, 8) : new Thickness(14, 20, 14, 16);
            RailLayout.RowDefinitions[0].Height = compact ? new GridLength(0) : GridLength.Auto;
            RailLayout.RowDefinitions[1].Height = compact ? new GridLength(1, GridUnitType.Star) : GridLength.Auto;
            RailLayout.RowDefinitions[2].Height = compact ? new GridLength(0) : new GridLength(1, GridUnitType.Star);
            RailLayout.RowDefinitions[3].Height = compact ? new GridLength(0) : GridLength.Auto;
            LogoPanel.Visibility = DiskPanel.Visibility = compact ? Visibility.Collapsed : Visibility.Visible;
            NavPanel.Orientation = compact ? Orientation.Horizontal : Orientation.Vertical;
            foreach (var button in buttons)
            {
                button.Height = compact ? 52 : 42;
                button.Margin = compact ? new Thickness(0) : new Thickness(0, 0, 0, 6);
                button.HorizontalContentAlignment = button.Content is Grid
                    ? HorizontalAlignment.Stretch : compact ? HorizontalAlignment.Center : HorizontalAlignment.Left;
                button.FontSize = compact ? 11 : 14;
                if (button.Content is DockPanel content && content.Children[0] is Viewbox icon)
                {
                    content.LastChildFill = false;
                    DockPanel.SetDock(icon, compact ? Dock.Top : Dock.Left);
                    icon.Margin = compact ? new Thickness(0, 0, 0, 3) : new Thickness(0, 0, 11, 0);
                    icon.HorizontalAlignment = HorizontalAlignment.Center;
                    foreach (var label in content.Children.OfType<TextBlock>())
                        label.HorizontalAlignment = compact ? HorizontalAlignment.Center : HorizontalAlignment.Left;
                }
            }
            NavThumb.HorizontalAlignment = compact ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
            NavThumb.Height = compact ? 52 : 42;
            var padding = compact ? new Thickness(18, 54, 18, 30) : new Thickness(40, 60, 40, 56);
            QueueView.Margin = new Thickness(0, padding.Top, 0, padding.Bottom);
            QueueHeader.Margin = new Thickness(padding.Left, 0, padding.Right, 15);
            QueueList.Padding = DoneList.Padding = new Thickness(padding.Left, 0, padding.Right, 0);
            DoneHeader.Margin = new Thickness(0, padding.Top, 0, 15);
            DoneFooter.Height = padding.Bottom;
            ParseLayout.Margin = SettingsContent.Margin = padding;
            SkeletonThumbColumn.Width = compact ? new GridLength(1, GridUnitType.Star) : new GridLength(264);
            SkeletonGapColumn.Width = compact ? new GridLength(0) : new GridLength(20);
            SkeletonLayout.ColumnDefinitions[2].Width = compact ? new GridLength(0) : new GridLength(1, GridUnitType.Star);
            Grid.SetColumn(SkeletonLines, compact ? 0 : 2);
            Grid.SetRow(SkeletonLines, compact ? 1 : 0);
            SkeletonLines.Margin = compact ? new Thickness(0, 20, 0, 0) : new Thickness(0, 8, 0, 0);

            ProbeThumbColumn.Width = new GridLength(compact ? 140 : 286);
            ProbePreviewLayout.ColumnDefinitions[1].Width = new GridLength(1, GridUnitType.Star);
            Grid.SetColumn(ProbePreviewBody, 1);
            Grid.SetRow(ProbePreviewBody, 0);
            ProbePreviewBody.Margin = new Thickness(0);
            ProbePreviewThumb.Width = compact ? 120 : 264;
            ProbePreviewThumb.Height = compact ? 67.5 : 148;
            ProbePreviewThumb.HorizontalAlignment = HorizontalAlignment.Left;
            ToastHost.Margin = compact ? new Thickness(0, 0, 14, 76) : new Thickness(0, 0, 22, 22);
        }

        if (compact)
        {
            foreach (var button in buttons)
                button.Width = compactWidth;
            NavThumb.Width = compactWidth;
        }
        else if (modeChanged)
        {
            foreach (var button in buttons)
                button.Width = double.NaN;
            NavThumb.Width = double.NaN;
        }

        var padTop = compact ? 54d : 60d;
        var padBottom = compact ? 30d : 56d;
        var viewportHeight = RootGrid.ActualHeight - CompactNavRow.Height.Value;
        var targetMinHeight = Math.Max(0, viewportHeight - padTop - padBottom);
        if (Math.Abs(ParseLayout.MinHeight - targetMinHeight) >= 0.5)
            ParseLayout.MinHeight = targetMinHeight;
        var contentWidth = ParseLayout.ActualWidth > 1 ? ParseLayout.ActualWidth : Math.Max(1, width - (compact ? 36 : 80));
        var previewWidth = Math.Max(1, contentWidth - 36);
        var targetSkeletonHeight = compact ? previewWidth * 9 / 16 : 148;
        if (Math.Abs(SkeletonThumb.Height - targetSkeletonHeight) >= 0.5)
            SkeletonThumb.Height = targetSkeletonHeight;

        var targetSubtitleWidth = Math.Min(880, width * .94);
        if (Math.Abs(SubtitleDialog.Width - targetSubtitleWidth) >= 0.5)
            SubtitleDialog.Width = targetSubtitleWidth;
        var targetDeleteWidth = Math.Min(520, width * .92);
        if (Math.Abs(DeleteDialog.Width - targetDeleteWidth) >= 0.5)
            DeleteDialog.Width = targetDeleteWidth;
        RestoreNavigationAfterResize();
    }
}
