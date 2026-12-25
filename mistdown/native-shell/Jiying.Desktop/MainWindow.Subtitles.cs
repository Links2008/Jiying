using Microsoft.Win32;
using System.Windows.Controls;
using System.IO;
using System.Windows;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private SubtitleDocument? _subtitleDocument;
    private ArtifactContent? _subtitleBaseline;

    internal void LoadSubtitleEditor(ArtifactContent content)
    {
        _subtitleDocument = null;
        SetSubtitleTimeline(null);
        _subtitleBaseline = content;
        ResetSubtitleReview();
        SubtitleTextBox.IsUndoEnabled = false;
        SubtitleTextBox.Text = content.Text;
        SubtitleRows.ItemsSource = null;
        SubtitleRows.Visibility = Visibility.Collapsed;
        SubtitleTextBox.Visibility = Visibility.Visible;
        if (_editingArtifact?.Kind == "person_notes")
        {
            SubtitleTextBox.IsUndoEnabled = true;
            SubtitleEditorDescription.Text = "编辑 ASS 可调整人名、中英文及时间轴。保存后可重新生成视频。";
            return;
        }
        SubtitleEditorDescription.Text = "此文件格式需要修复，原稿已完整保留；请修正序号和时间轴后保存。";
        try
        {
            var document = SubtitleDocument.Parse(content.Text);
            try { document.SetReference(content.SourceText); }
            catch (FormatException) { }
            _subtitleDocument = document;
            SubtitleReferenceColumn.Visibility = content.IsSource || string.IsNullOrWhiteSpace(content.SourceText)
                ? Visibility.Collapsed : Visibility.Visible;
            SubtitleEditColumn.Header = content.IsSource ? "原文 · 点击修改" : "当前字幕 · 点击修改";
            SubtitleRows.ItemsSource = document.Cues;
            SubtitleRows.Visibility = Visibility.Visible;
            SubtitleTextBox.Visibility = Visibility.Collapsed;
            SetSubtitleTimeline(document);
            LoadSubtitleReview(content, document);
            SubtitleEditorDescription.Text = $"共 {document.Cues.Count} 条。点击时间轴上的片段，查看对应画面并修改文字。";
        }
        catch (FormatException)
        {
            SubtitleTextBox.IsUndoEnabled = true;
        }
    }

    private ArtifactItem? _editingArtifact;
    private bool _subtitleBusy;
    private bool _savingArtifactFile;
    internal bool SubtitleBusy => _subtitleBusy;
    internal ArtifactItem? EditingSubtitle { get => _editingArtifact; set => _editingArtifact = value; }
    private int _subtitleOperationSequence;
    private CancellationTokenSource? _subtitleLoadStop;
    private int _subtitleLoadSequence;

    internal void Artifact_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("打开下载产物", () => OpenArtifactAsync(sender));

    private async Task OpenArtifactAsync(object sender)
    {
        if (sender is not Button { Tag: ArtifactItem artifact }) return;
        if (_subtitleBusy) return;
        if (!ConfirmDiscardSubtitleChanges()) return;
        CancelSubtitleLoad();
        if (artifact.IsSubtitle)
        {
            var sequence = _subtitleLoadSequence;
            using var loadStop = CancellationTokenSource.CreateLinkedTokenSource(_windowToken);
            _subtitleLoadStop = loadStop;
            try
            {
                var content = await _engine.GetArtifactContentAsync(artifact.Id, loadStop.Token);
                // 连续选择字幕时，已取消或较早的响应不能替换当前编辑对象与文本。
                if (sequence != _subtitleLoadSequence || loadStop.IsCancellationRequested || _subtitleBusy) return;
                _editingArtifact = artifact;
                SubtitleDialogTitle.Text = $"修改字幕 · {artifact.DisplayText}";
                LoadSubtitleEditor(content);
                SetSubtitleBusy(false, "修改后选择“保存并重新生成视频”，进度会显示在传输队列中。");
                OpenModal(SubtitleDialog);
                if (_subtitleDocument is null) SubtitleTextBox.Focus();
                else SubtitleRows.Focus();
            }
            catch (OperationCanceledException) when (loadStop.IsCancellationRequested) { }
            catch (Exception ex) { if (sequence == _subtitleLoadSequence) ShowError(ex.Message); }
            finally { if (ReferenceEquals(_subtitleLoadStop, loadStop)) _subtitleLoadStop = null; }
            return;
        }

        await ExportArtifactAsync(artifact);
    }

    private void ExportSubtitle_Click(object sender, RoutedEventArgs e)
    {
        if (_editingArtifact is { } artifact && !_subtitleBusy)
            _ = RunWindowOperationAsync("导出字幕", () => ExportArtifactAsync(artifact));
    }

    private async Task ExportArtifactAsync(ArtifactItem artifact)
    {
        if (_savingArtifactFile) return;
        var dialog = new SaveFileDialog
        {
            FileName = string.IsNullOrWhiteSpace(artifact.FileName) ? $"artifact-{artifact.Id}" : artifact.FileName,
            Filter = artifact.IsSubtitle && artifact.Kind != "person_notes" ? "SRT 字幕|*.srt|所有文件|*.*" : "所有文件|*.*"
        };
        if (dialog.ShowDialog(this) != true) return;
        _savingArtifactFile = true;
        try
        {
            await _engine.SaveArtifactAsync(artifact.Id, dialog.FileName, _windowToken);
            ShowToast("文件已保存", dialog.FileName);
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception ex) { ShowError(ex.Message); }
        finally { _savingArtifactFile = false; }
    }

    private void SaveSubtitle_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("保存字幕", SaveSubtitleFromEditorAsync);

    private async Task SaveSubtitleFromEditorAsync()
    {
        if (_subtitleBusy || _editingArtifact is null) return;
        var operation = ++_subtitleOperationSequence;
        SetSubtitleBusy(true, "正在保存字幕…");
        try
        {
            if (await SaveSubtitleAsync()) ShowToast("字幕已保存", "可继续修改，或重新生成带字幕视频");
        }
        finally { if (operation == _subtitleOperationSequence) SetSubtitleBusy(false); }
    }

    internal void SetSubtitleBusy(bool busy, string? message = null)
    {
        _subtitleBusy = busy;
        if (busy) PauseSubtitlePlayback();
        RefreshSubtitlePlaybackButton();
        SubtitleTextBox.IsReadOnly = busy;
        SubtitleRows.IsEnabled = !busy;
        SubtitleTimelineTrack.IsEnabled = !busy;
        SubtitleTimelineScroll.IsEnabled = !busy;
        SubtitleSaveButton.IsEnabled = SubtitleRenderButton.IsEnabled = SubtitleCloseButton.IsEnabled = !busy;
        SubtitleExportButton.IsEnabled = SubtitleReviewBox.IsEnabled = SubtitleTermsButton.IsEnabled = !busy;
        if (message is not null) SubtitleHint.Text = message;
    }

    internal async Task<bool> SaveSubtitleAsync()
    {
        var artifact = _editingArtifact;
        if (artifact is null) return false;
        var baseline = _subtitleBaseline;
        try
        {
            var text = SubtitleEditorText(validate: true);
            if (baseline is null) throw new InvalidOperationException("请重新打开字幕后再保存。");
            var revision = await _engine.SaveArtifactContentAsync(artifact.Id, text, baseline.Revision, _windowToken);
            baseline.Revision = revision;
            baseline.Text = text;
            MarkTaskChanged(artifact.TaskId);
            SubtitleHint.Text = "字幕已保存；可继续修改，或重新生成视频。";
            return true;
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { return false; }
        catch (Exception ex)
        {
            SubtitleHint.Text = $"保存失败：{ex.Message}";
            ShowError(ex.Message);
            return false;
        }
    }

    internal void RerenderSubtitle_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("重新生成视频", RerenderSubtitleAsync);

    private async Task RerenderSubtitleAsync()
    {
        if (_editingArtifact is null || _subtitleBusy) return;
        var operation = ++_subtitleOperationSequence;
        var artifact = _editingArtifact;
        var submitted = false;
        SetSubtitleBusy(true, "正在保存字幕…");
        try
        {
            if (!await SaveSubtitleAsync()) return;
            SubtitleHint.Text = "字幕已保存，正在提交视频重生成…";
            await _engine.RerenderAsync(artifact.TaskId, artifact.Id, artifact.Language, _windowToken);
            submitted = true;
            MarkTaskChanged(artifact.TaskId);
            SetSubtitleBusy(false);
            CloseModal();
            ShowToast("已提交视频生成", "缺少的字幕会先补译，进度会在传输队列中更新");
            ShowView("queue");
            await FlushTaskChangesAsync();
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception ex)
        {
            if (operation == _subtitleOperationSequence && _editingArtifact?.Id == artifact.Id &&
                _editingArtifact.TaskId == artifact.TaskId)
                SubtitleHint.Text = submitted ? "视频已提交，进度刷新失败。" : $"字幕已保存，视频重生成未启动：{ex.Message}";
            ShowError(ex.Message);
        }
        finally { if (operation == _subtitleOperationSequence) SetSubtitleBusy(false); }
    }

    private string SubtitleEditorText(bool validate = false) =>
        _subtitleDocument?.Serialize(validate) ?? SubtitleTextBox.Text;

    private sealed record ReviewLocation(long Time, string Label);

    private void ResetSubtitleReview()
    {
        SubtitleReviewBox.ItemsSource = null;
        SubtitleReviewBox.Visibility = Visibility.Collapsed;
        SubtitleTermsButton.Visibility = Visibility.Collapsed;
        SubtitleTermsPanel.Visibility = Visibility.Collapsed;
        SubtitleTermsStatus.Text = "";
    }

    private void LoadSubtitleReview(ArtifactContent content, SubtitleDocument document)
    {
        if (!string.IsNullOrEmpty(content.TermsLanguage)) SubtitleTermsButton.Visibility = Visibility.Visible;
        var issues = new SortedDictionary<long, string>();
        foreach (var item in content.ReviewIssues)
            if (item.Time >= 0 && !string.IsNullOrWhiteSpace(item.Reason)) issues.TryAdd(item.Time, item.Reason);
        var engineIssues = issues.Keys.ToHashSet();
        var language = (_editingArtifact?.Language ?? content.SourceLanguage).Split('-')[0].ToLowerInvariant();
        var limits = language switch { "zh" => (16, 9), "en" => (42, 20), _ => (0, 0) };
        if (limits.Item1 > 0)
        {
            foreach (var cue in document.Cues)
            {
                var lines = cue.Text.Replace("\r", "").Split('\n');
                var reason = lines.Length > 2 ? "字幕超过两行"
                    : lines.Any(line => line.Length > limits.Item1) ? "行太长"
                    : cue.End > cue.Start && cue.Text.Length * 1000d > (cue.End - cue.Start) * limits.Item2 ? "读速偏快" : "";
                if (reason.Length > 0) issues.TryAdd(cue.Start, reason);
            }
        }
        if (issues.Count == 0) return;
        var items = new List<ReviewLocation>(issues.Count + 1) { new(-1, $"待校 {issues.Count} 处") };
        items.AddRange(issues.OrderBy(item => !engineIssues.Contains(item.Key))
            .Select(item => new ReviewLocation(item.Key, $"{TimelineTime(item.Key, true)}  {item.Value}")));
        SubtitleReviewBox.ItemsSource = items;
        SubtitleReviewBox.SelectedIndex = 0;
        SubtitleReviewBox.Visibility = Visibility.Visible;
    }

    private void SubtitleReview_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (SubtitleReviewBox.SelectedItem is ReviewLocation { Time: >= 0 } issue)
            SeekSubtitleTimeline(issue.Time, FindTimelineCue(issue.Time), focusText: true);
    }

    private void OpenSubtitleTerms_Click(object sender, RoutedEventArgs e)
    {
        if (_subtitleBusy || _subtitleBaseline is not { TermsLanguage.Length: > 0 } content) return;
        var language = content.TermsLanguage switch { "zh" => "中文", "en" => "英语", _ => content.TermsLanguage };
        SubtitleTermsTitle.Text = $"本集术语 · {language}";
        SubtitleTermsText.Text = content.TermsText;
        SubtitleTermsStatus.Text = "";
        SubtitleTermsPanel.Visibility = Visibility.Visible;
        SubtitleTermsText.Focus();
    }

    private void CloseSubtitleTerms_Click(object sender, RoutedEventArgs e)
    {
        if (_subtitleBusy) return;
        SubtitleTermsPanel.Visibility = Visibility.Collapsed;
        SubtitleTermsButton.Focus();
    }

    private void SaveSubtitleTerms_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("保存本集术语", SaveSubtitleTermsAsync);

    private async Task SaveSubtitleTermsAsync()
    {
        if (_subtitleBusy || _editingArtifact is not { } artifact || _subtitleBaseline is not { } baseline) return;
        var text = SubtitleTermsText.Text;
        SetSubtitleBusy(true);
        SubtitleTermsText.IsReadOnly = true;
        SubtitleTermsSaveButton.IsEnabled = SubtitleTermsCloseButton.IsEnabled = false;
        try
        {
            await _engine.SaveSubtitleTermsAsync(artifact.Id, baseline.TermsLanguage, text, _windowToken);
            baseline.TermsText = text;
            SubtitleTermsPanel.Visibility = Visibility.Collapsed;
            SubtitleHint.Text = "术语已保存，新的识别和补译会使用本集术语。";
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception error) { SubtitleTermsStatus.Text = error.Message; }
        finally
        {
            SubtitleTermsText.IsReadOnly = false;
            SubtitleTermsSaveButton.IsEnabled = SubtitleTermsCloseButton.IsEnabled = true;
            SetSubtitleBusy(false);
        }
    }

    private bool ConfirmDiscardSubtitleChanges()
    {
        if (SubtitleDialog.Visibility != Visibility.Visible || _editingArtifact is null ||
            _subtitleBaseline is not { } baseline || SubtitleEditorText() == baseline.Text) return true;
        var choice = MessageBox.Show(this, "字幕还有未保存的修改。要丢弃修改并关闭吗？", "未保存的字幕",
            MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No);
        if (choice != MessageBoxResult.Yes) return false;
        LoadSubtitleEditor(baseline);
        return true;
    }

    private void ClearSubtitleEditor()
    {
        _editingArtifact = null;
        _subtitleBaseline = null;
        _subtitleDocument = null;
        ResetSubtitleReview();
        SetSubtitleTimeline(null);
        SubtitleRows.ItemsSource = null;
        SubtitleTextBox.IsUndoEnabled = false;
        SubtitleTextBox.Clear();
    }

    private void CancelSubtitleLoad()
    {
        _subtitleLoadSequence++;
        _subtitleLoadStop?.Cancel();
        CancelSubtitlePlayback();
        CancelSubtitleFrame();
    }
}
