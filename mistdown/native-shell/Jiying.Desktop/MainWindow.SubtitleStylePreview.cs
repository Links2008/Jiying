using System.Globalization;
using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private const double SubtitlePreviewWidth = 640;
    private const double SubtitlePreviewHeight = 360;
    private const double AssDialogueScale = 360d / 288;
    private (string Font, int Upper, int Lower, string Order, double Dpi, double Width)? _previewTypography;
    private Size _previewTextSize;

    private (string Anchor, int Horizontal, int Vertical) PreviewPlacement(Point point)
    {
        var x = Math.Clamp((int)Math.Round(point.X / SubtitlePreviewSurface.ActualWidth * SubtitlePreviewWidth), 50, 590);
        var y = Math.Clamp((int)Math.Round(point.Y / SubtitlePreviewSurface.ActualHeight * SubtitlePreviewHeight), 18, 342);
        var anchor = y < 108 ? "top" : y < 252 ? "middle" : "bottom";
        return (anchor, x - 320, y - PreviewAnchorY(anchor));
    }

    private static int PreviewAnchorY(string anchor) => anchor switch { "top" => 45, "middle" => 180, _ => 315 };

    private void SubtitleAspect_Changed(object sender, SelectionChangedEventArgs e) => RenderSubtitleStylePreview();

    private double PreviewCanvasWidth()
    {
        var aspect = Selected(SubtitleAspectBox, "auto") switch
        {
            "tall" => 9d / 16,
            "square" => 1d,
            "auto" when FormatList.SelectedItem is FormatInfo { Width: > 0, Height: > 0 } format =>
                (double)format.Width / format.Height,
            _ => 16d / 9,
        };
        return Math.Clamp(Math.Round(SubtitlePreviewHeight * aspect), 120, 1800);
    }

    private void RenderSubtitleStylePreview(Point? pointer = null)
    {
        if (SubtitleStyleEditor?.IsVisible != true || SubtitlePreviewUpper is null) return;
        var order = SubtitlePreviewBilingualCheck.IsChecked == true ? BilingualOrder : "";
        var lowerChinese = order == "zh_last";
        var upperSize = SubtitleFontSize;
        var lowerSize = order.Length == 0 ? 0 : BilingualBottomSize > 0 ? BilingualBottomSize :
            Math.Max(8, (int)Math.Round(upperSize * (lowerChinese ? .85 : .75)));
        var canvasWidth = PreviewCanvasWidth();
        var previewScale = Math.Min(320 / canvasWidth, 240 / SubtitlePreviewHeight);
        SubtitlePreviewCanvas.Width = SubtitlePreviewGlyphs.Width = canvasWidth;
        SubtitlePreviewSurface.Width = canvasWidth * previewScale;
        SubtitlePreviewSurface.Height = SubtitlePreviewHeight * previewScale;
        SubtitlePreviewClip.Rect = new Rect(0, 0, SubtitlePreviewSurface.Width, SubtitlePreviewSurface.Height);
        if (lowerSize > 0)
        {
            var factor = Math.Clamp(.32 + .68 * canvasWidth / SubtitlePreviewWidth, .5, 1);
            int Fit(int size) => Math.Min(size, Math.Max(8, (int)Math.Round(size * factor)));
            upperSize = Fit(upperSize);
            lowerSize = Fit(lowerSize);
        }
        var fontName = Selected(FontNameBox, "Segoe UI");
        var dpi = VisualTreeHelper.GetDpi(SubtitlePreviewSurface).PixelsPerDip;
        var typography = (fontName, upperSize, lowerSize, order, dpi, canvasWidth);
        if (_previewTypography != typography)
        {
            FontFamily font;
            if (fontName.Equals("Noto Sans CJK SC", StringComparison.OrdinalIgnoreCase))
            {
                var bundledFontDir = Path.Combine(AppContext.BaseDirectory, "engine", "_internal", "fonts");
                font = File.Exists(Path.Combine(bundledFontDir, "NotoSansCJKsc-Regular.otf"))
                    ? new FontFamily(ToSafeFileUri(Path.GetFullPath(bundledFontDir), trailingSlash: true), "./#Noto Sans CJK SC")
                    : new FontFamily(fontName);
            }
            else
            {
                font = new FontFamily(fontName);
            }
            var face = new Typeface(font, FontStyles.Normal, FontWeights.Normal, FontStretches.Normal);
            var lineSpacing = font.LineSpacing > 0 && double.IsFinite(font.LineSpacing) ? font.LineSpacing : 1.0;
            var top = Line(order == "" ? "字幕预览 Subtitle Preview 123" :
                lowerChinese ? "English subtitle sample" : "中文字幕示例", upperSize);
            var bottom = lowerSize > 0 ? Line(lowerChinese ? "中文字幕示例" : "English subtitle sample", lowerSize) : null;
            var width = Math.Max(top.Width, bottom?.Width ?? 0);
            _previewTextSize = new Size(width, top.Height + (bottom?.Height ?? 0));
            var lineOrigin = (width - top.MaxTextWidth) / 2;
            SubtitlePreviewUpper.Data = top.BuildGeometry(new Point(lineOrigin, 0));
            SubtitlePreviewLower.Data = bottom?.BuildGeometry(new Point(lineOrigin, top.Height));
            var outlines = new GeometryGroup { FillRule = FillRule.Nonzero };
            outlines.Children.Add(SubtitlePreviewUpper.Data);
            if (SubtitlePreviewLower.Data is { } lower) outlines.Children.Add(lower);
            SubtitlePreviewOutline.Data = outlines;
            _previewTypography = typography;

            // ASS 的字号按行高标定。预览使用同一 360 点高画布，字形使用实际字体度量。
            FormattedText Line(string text, int size) => new(text, CultureInfo.CurrentUICulture,
                FlowDirection.LeftToRight, face, Math.Max(1, size * AssDialogueScale / lineSpacing),
                Brushes.White, dpi) { MaxTextWidth = canvasWidth - 26, TextAlignment = TextAlignment.Center };
        }

        var color = SubtitleColorValue();
        var lowerColor = BilingualBottomColorValue();
        SubtitlePreviewUpper.Fill = Brush(ValidSubtitleColor(color) ? color : "#FFFFFF");
        SubtitlePreviewLower.Fill = ValidSubtitleColor(lowerColor) ? Brush(lowerColor) : SubtitlePreviewUpper.Fill;
        var outline = OutlineSlider.Value * AssDialogueScale;
        SubtitlePreviewOutline.StrokeThickness = outline * 2;
        SubtitlePreviewOutline.Visibility = outline > 0 ? Visibility.Visible : Visibility.Collapsed;

        var placement = pointer is { } point ? PreviewPlacement(point) :
            (Selected(SubtitlePositionBox, "bottom"), _ui.SubtitleHorizontalOffset, (int)VerticalOffsetSlider.Value);
        var (anchor, offsetX, offsetY) = placement;
        var y = PreviewAnchorY(anchor) + offsetY;
        var maxSize = Math.Max(upperSize, lowerSize) * AssDialogueScale;
        var padX = Math.Max(6, Math.Round(maxSize * .38)) + outline;
        var padY = Math.Max(3, Math.Round(maxSize * .10)) + outline;
        var left = Math.Clamp(canvasWidth * (320 + offsetX) / SubtitlePreviewWidth - _previewTextSize.Width / 2,
            padX + 2, Math.Max(padX + 2, canvasWidth - _previewTextSize.Width - padX - 2));
        var topEdge = Math.Clamp(y - (anchor == "top" ? 0 : _previewTextSize.Height / (anchor == "middle" ? 2 : 1)),
            padY + 2, Math.Max(padY + 2, SubtitlePreviewHeight - _previewTextSize.Height - padY - 2));
        Canvas.SetLeft(SubtitlePreviewGlyphs, left);
        Canvas.SetTop(SubtitlePreviewGlyphs, topEdge);

        var plate = new Rect(left - padX, topEdge - padY, _previewTextSize.Width + 2 * padX, _previewTextSize.Height + 2 * padY);
        var radius = Math.Clamp(Math.Round(maxSize * .28), 4, 11);
        SubtitleFrostBounds.Rect = plate;
        SubtitleFrostBounds.RadiusX = SubtitleFrostBounds.RadiusY = radius;
        Canvas.SetLeft(SubtitlePreviewPlate, plate.Left);
        Canvas.SetTop(SubtitlePreviewPlate, plate.Top);
        SubtitlePreviewPlate.Width = plate.Width;
        SubtitlePreviewPlate.Height = plate.Height;
        SubtitlePreviewPlate.CornerRadius = new CornerRadius(radius);
        UpdateSubtitlePreviewMaterial();
    }

    private void UpdateSubtitlePreviewMaterial()
    {
        if (SubtitlePreviewPlate is null) return;
        var opacity = SubtitleBackgroundOpacity / 100d;
        var white = SubtitleBackgroundColor == "white";
        SubtitlePreviewPlate.Visibility = SubtitleFrostBackdrop.Visibility = opacity > 0 ? Visibility.Visible : Visibility.Collapsed;
        SubtitleFrostBackdrop.Opacity = Math.Min(1, opacity * 1.25);
        SubtitlePreviewPlate.Background = white ? AlphaBrush(opacity * 224 / 255, 230, 234, 238)
                                               : AlphaBrush(opacity * 224 / 255, 21, 27, 33);
        SubtitlePreviewPlate.BorderBrush = white ? AlphaBrush(opacity * .14, 255, 255, 255)
                                                : AlphaBrush(opacity * .14, 94, 109, 118);
    }
}
