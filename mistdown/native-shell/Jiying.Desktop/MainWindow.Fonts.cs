using System.Windows.Controls;
using System.Windows.Markup;
using System.Windows.Media;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private bool _fontChoicesLoaded;
    private Task? _fontChoicesLoad;
    internal bool FontChoicesLoaded => _fontChoicesLoaded;

    private void EnsureSavedFontChoice()
    {
        if (!string.IsNullOrWhiteSpace(_ui.FontName) && !FontNameBox.Items.OfType<ComboBoxItem>().Any(item => item.Tag?.ToString() == _ui.FontName))
            FontNameBox.Items.Add(new ComboBoxItem { Tag = _ui.FontName, Content = _ui.FontName });
    }

    internal void FontNameBox_DropDownOpened(object? sender, EventArgs e)
    {
        if (_fontChoicesLoaded || _fontChoicesLoad is { IsCompleted: false }) return;
        _fontChoicesLoad = RunWindowOperationAsync("读取系统字体", LoadFontChoicesAsync, _windowToken);
    }

    private async Task LoadFontChoicesAsync()
    {
        var choices = await Task.Run(ReadSystemFonts, _windowToken);
        _windowToken.ThrowIfCancellationRequested();
        WithControlLoading(() =>
        {
            FontNameBox.Items.Filter = null;
            var seen = FontNameBox.Items.OfType<ComboBoxItem>().Select(item => item.Tag?.ToString())
                .ToHashSet(StringComparer.OrdinalIgnoreCase);
            foreach (var (name, label) in choices)
                if (seen.Add(name)) FontNameBox.Items.Add(new ComboBoxItem { Tag = name, Content = label });
            EnsureSavedFontChoice();
            ApplyFontFilter();
        });
        _fontChoicesLoaded = true;
    }

    private static List<(string Name, string Label)> ReadSystemFonts()
    {
        var english = XmlLanguage.GetLanguage("en-us");
        var chinese = XmlLanguage.GetLanguage("zh-cn");
        var families = Fonts.SystemFontFamilies.ToArray();
        var bag = new System.Collections.Concurrent.ConcurrentBag<(string Source, string Name, string Label)>();
        Parallel.ForEach(families, family =>
        {
            try
            {
                // 复合回退族不是可供 libass 直接选择的实体字体；跳过个别损坏字体防崩溃。
                if (!family.GetTypefaces().Any(face => face.TryGetGlyphTypeface(out _))) return;
                var name = family.FamilyNames.TryGetValue(english, out var canonical) ? canonical : family.Source;
                var label = family.FamilyNames.TryGetValue(chinese, out var local) ? local : name;
                bag.Add((family.Source, name, label == name ? name : $"{label} · {name}"));
            }
            catch { }
        });
        return bag.OrderBy(item => item.Source, StringComparer.CurrentCultureIgnoreCase)
            .Select(item => (item.Name, item.Label)).ToList();
    }

    private void FontSearch_TextChanged(object sender, TextChangedEventArgs e)
    {
        if (_loadingControls || FontNameBox is null) return;
        FontNameBox_DropDownOpened(sender, e);
        ApplyFontFilter();
    }

    private void ApplyFontFilter()
    {
        var query = FontSearchBox.Text.Trim();
        var selected = FontNameBox.SelectedItem;
        FontNameBox.Items.Filter = query.Length == 0 ? null : item => ReferenceEquals(item, selected) || item is ComboBoxItem font &&
            (font.Tag?.ToString()?.Contains(query, StringComparison.OrdinalIgnoreCase) == true ||
             font.Content?.ToString()?.Contains(query, StringComparison.CurrentCultureIgnoreCase) == true);
        FontSearchPlaceholder.Visibility = query.Length == 0 ? System.Windows.Visibility.Visible : System.Windows.Visibility.Collapsed;
    }
}
