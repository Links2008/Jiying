using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Media;

namespace Jiying.Desktop;

public partial class MainWindow
{
    private static readonly Dictionary<string, (string BaseUrl, string Model)> LlmPresets = new()
    {
        ["deepseek"] = ("https://api.deepseek.com/v1", "deepseek-flash"),
        ["openai"] = ("https://api.openai.com/v1", "gpt-4o-mini"),
        ["siliconflow"] = ("https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V3"),
        ["zhipu"] = ("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash")
    };

    private static readonly Dictionary<string, (string BaseUrl, string Model)> AsrPresets = new()
    {
        ["openai"] = ("https://api.openai.com/v1", "whisper-1"),
        ["siliconflow"] = ("https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall"),
        ["zhipu"] = ("https://open.bigmodel.cn/api/paas/v4", "glm-asr")
    };

    private readonly SemaphoreSlim _configSaveLock = new(1, 1);
    private long _configSaveGeneration;
    private readonly LatestOperationSlot _concurrencySaveSlot = new();
    private EngineConfig _config = new();
    private Task<string>? _ocrLanguageHint;
    private bool _loadingControls = true;
    internal bool ControlsAreLoading { get => _loadingControls; set => _loadingControls = value; }

    private async Task<bool> LoadConfigAsync(CancellationToken token = default)
    {
        if (!token.CanBeCanceled) token = _windowToken;
        var acquired = false;
        try
        {
            // 与保存共用同一串行锁，防止重连拉取旧配置与用户保存交错回滚新设置。
            await _configSaveLock.WaitAsync(token);
            acquired = true;
            var generation = Volatile.Read(ref _configSaveGeneration);
            var config = await _engine.GetConfigAsync(token);
            await Dispatcher.InvokeAsync(() =>
            {
                token.ThrowIfCancellationRequested();
                if (Volatile.Read(ref _configSaveGeneration) != generation) return;
                _config = config;
                WithControlLoading(() =>
                {
                    Select(WhisperSettingsBox, config.Model, "small");
                    Select(TranslationSettingsBox, config.TranslatorProvider, "null");
                    Select(LlmVendorSettingsBox, config.LlmVendor, "deepseek");
                    LlmBaseSettingsBox.Text = config.LlmBaseUrl;
                    LlmModelSettingsBox.Text = config.LlmModel;
                    // 仅更新提示，不覆盖用户已输入但尚未保存的 API Key。
                    LlmKeySettingsBox.ToolTip = string.IsNullOrWhiteSpace(config.LlmApiKeyMasked) ? "API Key" : $"已保存 {config.LlmApiKeyMasked}，留空保持不变";
                    Select(AsrProviderSettingsBox, config.TranscriberProvider, "faster-whisper");
                    Select(AsrVendorSettingsBox, config.AsrVendor, "siliconflow");
                    AsrBaseSettingsBox.Text = config.AsrBaseUrl;
                    AsrModelSettingsBox.Text = config.AsrModel;
                    AsrPromptSettingsBox.Text = config.AsrPrompt;
                    AsrKeySettingsBox.ToolTip = string.IsNullOrWhiteSpace(config.AsrApiKeyMasked) ? "API Key" : $"已保存 {config.AsrApiKeyMasked}，留空保持不变";
                    Select(ProxyModeBox, config.Download.ProxyMode, "system");
                    CustomProxyBox.Text = config.Download.CustomProxy;
                    AriaCheck.IsChecked = config.Download.Aria2cEnabled;
                    FragmentsBox.Text = config.Download.FragmentsConcurrency.ToString();
                    ConcurrencySlider.Value = Math.Clamp(config.MaxConcurrent, 1, 4);
                });
                SyncDependentControls();
                SyncLoginControls();
            });
            token.ThrowIfCancellationRequested();
            StartWhisperStatus(config.Model);
            return true;
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception ex) { ShowError($"读取引擎配置失败：{ex.Message}"); }
        finally { if (acquired) _configSaveLock.Release(); }
        return false;
    }

    internal async Task<bool> SaveEngineConfigAsync(bool showToast = true)
    {
        if (_loadingControls) return false;
        if (!_engine.IsConnected)
        {
            SettingsSaveStatus.Text = "引擎未连接，配置尚未保存";
            return false;
        }
        var acquired = false;
        try
        {
            await _configSaveLock.WaitAsync(_windowToken);
            acquired = true;
            await Dispatcher.InvokeAsync(() => SettingsSaveStatus.Text = "正在保存…");
            var update = await Dispatcher.InvokeAsync(BuildConfigUpdate);
            var saved = await _engine.UpdateConfigAsync(update, _windowToken);
            Interlocked.Increment(ref _configSaveGeneration);
            _config.Model = update.Model;
            _config.TranslatorProvider = update.TranslatorProvider;
            _config.LlmVendor = update.LlmVendor;
            _config.LlmBaseUrl = update.LlmBaseUrl;
            _config.LlmModel = update.LlmModel;
            _config.TranscriberProvider = update.TranscriberProvider;
            _config.AsrVendor = update.AsrVendor;
            _config.AsrBaseUrl = update.AsrBaseUrl;
            _config.AsrModel = update.AsrModel;
            _config.AsrPrompt = update.AsrPrompt;
            if (saved.ValueKind == System.Text.Json.JsonValueKind.Object && saved.TryGetProperty("asr_key_saved", out var keySaved))
                _config.AsrApiKeyMasked = keySaved.ValueKind == System.Text.Json.JsonValueKind.True ? "***" : "";
            else if (!string.IsNullOrWhiteSpace(update.AsrApiKey)) _config.AsrApiKeyMasked = "***";
            await Dispatcher.InvokeAsync(() =>
            {
                // 保存请求期间仍可编辑，成功回调只能清除本次已提交的凭据。
                // 新输入或其他新修改必须保留，并明确显示尚未保存。
                var pendingChanges = System.Text.Json.JsonSerializer.Serialize(BuildConfigUpdate(), EngineClient.JsonOptions) !=
                    System.Text.Json.JsonSerializer.Serialize(update, EngineClient.JsonOptions);
                SettingsSaveStatus.Text = pendingChanges ? "已保存上一份设置；当前修改尚未保存" : "已保存并生效";
                if (showToast) ShowToast(pendingChanges ? "上一份设置已保存" : "引擎配置已保存并生效",
                    pendingChanges ? "当前修改尚未保存，请点击保存设置。" : "");
                if (!string.IsNullOrWhiteSpace(update.LlmApiKey))
                {
                    if (LlmKeySettingsBox.Password == update.LlmApiKey) LlmKeySettingsBox.Password = "";
                    LlmKeySettingsBox.ToolTip = "已保存凭证，留空保持不变";
                }
                if (!string.IsNullOrWhiteSpace(update.AsrApiKey))
                {
                    if (AsrKeySettingsBox.Password == update.AsrApiKey) AsrKeySettingsBox.Password = "";
                }
                RefreshAsrHints();
            });
            return true;
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception ex)
        {
            await Dispatcher.InvokeAsync(() => SettingsSaveStatus.Text = "保存失败，修改已保留；点击保存设置重试");
            ShowError($"配置保存失败：{ex.Message}");
        }
        finally { if (acquired) _configSaveLock.Release(); }
        return false;
    }

    private void SaveSettings_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("保存设置", () => SaveEngineConfigAsync(false));

    private EngineConfigUpdate BuildConfigUpdate() => new()
    {
        ProxyMode = Selected(ProxyModeBox, "system"),
        CustomProxy = CustomProxyBox.Text.Trim(),
        Aria2cEnabled = AriaCheck.IsChecked == true,
        FragmentsConcurrency = Math.Clamp(IntValue(FragmentsBox.Text, 16), 1, 64),
        MaxConcurrent = (int)ConcurrencySlider.Value,
        Model = Selected(WhisperSettingsBox, "small"),
        TranslatorProvider = Selected(TranslationSettingsBox, "null"),
        LlmApiKey = LlmKeySettingsBox.Password,
        LlmModel = LlmModelSettingsBox.Text.Trim(),
        LlmVendor = Selected(LlmVendorSettingsBox, "deepseek"),
        LlmBaseUrl = LlmBaseSettingsBox.Text.Trim(),
        TranscriberProvider = Selected(AsrProviderSettingsBox, "faster-whisper"),
        AsrVendor = Selected(AsrVendorSettingsBox, "siliconflow"),
        AsrBaseUrl = AsrBaseSettingsBox.Text.Trim(),
        AsrApiKey = AsrKeySettingsBox.Password,
        AsrPrompt = AsrPromptSettingsBox.Text.Trim(),
        AsrModel = AsrModelSettingsBox.Text.Trim()
    };

    private void SettingsConfig_Changed(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("更新引擎配置", () => UpdateSettingsSelectAsync(refreshWhisper: false));

    private void WhisperModel_Changed(object sender, SelectionChangedEventArgs e) =>
        _ = RunWindowOperationAsync("更换语音模型", () => UpdateSettingsSelectAsync(refreshWhisper: true));

    private async Task UpdateSettingsSelectAsync(bool refreshWhisper)
    {
        if (_loadingControls) return;
        SyncDependentControls();
        UpdateSubmitHint();
        await SaveEngineConfigAsync();
        if (refreshWhisper) StartWhisperStatus(Selected(WhisperSettingsBox, "small"));
    }

    private void SettingsLlmVendor_Changed(object sender, SelectionChangedEventArgs e) =>
        _ = RunWindowOperationAsync("更换翻译服务", () => ChangeVendorAsync(isLlm: true));

    private void SettingsAsrVendor_Changed(object sender, SelectionChangedEventArgs e) =>
        _ = RunWindowOperationAsync("更换语音服务", () => ChangeVendorAsync(isLlm: false));

    private async Task ChangeVendorAsync(bool isLlm)
    {
        if (_loadingControls) return;
        var vendor = isLlm ? Selected(LlmVendorSettingsBox, "deepseek") : Selected(AsrVendorSettingsBox, "siliconflow");
        if (!isLlm)
        {
            AsrKeySettingsBox.Clear();
            if (vendor == "custom")
            {
                AsrBaseSettingsBox.Clear();
                AsrModelSettingsBox.Clear();
                AsrDetails.IsExpanded = true;
            }
        }
        ApplyVendorPreset(isLlm, vendor);
        if (!isLlm) { SyncDependentControls(); UpdateSubmitHint(); }
        await SaveEngineConfigAsync();
    }

    private int _asrInputVersion;
    private void AsrInput_Changed(object sender, RoutedEventArgs e)
    {
        if (_loadingControls || AsrTestStatus is null) return;
        ++_asrInputVersion;
        AsrTestStatus.Visibility = Visibility.Collapsed;
        RefreshAsrHints();
    }

    private void RefreshAsrHints()
    {
        var vendor = Selected(AsrVendorSettingsBox, "siliconflow");
        var model = AsrModelSettingsBox.Text.Trim();
        var custom = vendor == "custom";
        var sameHost = vendor == _config.AsrVendor && AsrBaseSettingsBox.Text.Trim() == _config.AsrBaseUrl;
        var saved = sameHost && !string.IsNullOrWhiteSpace(_config.AsrApiKeyMasked);
        AsrKeyHint.Text = AsrKeySettingsBox.Password.Length > 0 ? "已输入，保存后生效" :
            saved ? "当前服务已保存，留空沿用" : custom ? "无鉴权的自建服务可留空" : "请填写当前服务的 API Key";
        AsrKeySettingsBox.ToolTip = AsrKeyHint.Text;
        AsrPromptRow.Visibility = vendor == "openai" && model != "gpt-4o-transcribe-diarize"
            ? Visibility.Visible : Visibility.Collapsed;
        AsrModeHint.Text = vendor == "openai" && (model == "" || model == "whisper-1")
            ? "听写时会上传音频，优先使用模型返回的逐词时间戳。"
            : "听写时会上传音频。优先保留原始时间戳，只有文本时按音频分段显示。";
    }

    private void TestAsr_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("测试在线听写", TestAsrAsync);

    private async Task TestAsrAsync()
    {
        if (!AsrTestButton.IsEnabled) return;
        AsrTestButton.IsEnabled = false;
        try
        {
            if (!await SaveEngineConfigAsync(false))
            {
                AsrTestStatus.Text = "请先连接本地引擎并保存设置。";
                AsrTestStatus.Visibility = Visibility.Visible;
                return;
            }
            var version = _asrInputVersion;
            var connection = _engine.ConnectionVersion;
            AsrTestStatus.Text = "正在用静音样本测试…";
            AsrTestStatus.Visibility = Visibility.Visible;
            try
            {
                await _engine.TestAsrAsync(_windowToken);
                if (version == _asrInputVersion && connection == _engine.ConnectionVersion)
                    AsrTestStatus.Text = "接口已接受静音样本，实际字幕效果取决于音频和模型。";
            }
            catch (Exception error) when (!_windowToken.IsCancellationRequested)
            {
                if (version == _asrInputVersion && connection == _engine.ConnectionVersion)
                    AsrTestStatus.Text = $"测试失败，{error.Message}";
            }
        }
        finally { AsrTestButton.IsEnabled = true; }
    }

    private void SettingsTextConfig_Changed(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("更新服务参数", () => SaveEngineConfigAsync());

    private void ApplyVendorPreset(bool isLlm, string vendor)
    {
        var table = isLlm ? LlmPresets : AsrPresets;
        if (!table.TryGetValue(vendor, out var preset)) return;
        WithControlLoading(() =>
        {
            if (isLlm)
            {
                LlmBaseSettingsBox.Text = preset.BaseUrl;
                LlmModelSettingsBox.Text = preset.Model;
            }
            else
            {
                AsrBaseSettingsBox.Text = preset.BaseUrl;
                AsrModelSettingsBox.Text = preset.Model;
            }
        });
    }

    internal void SyncDependentControls(bool animateSubtitles = false)
    {
        var translate = Selected(TranslationSettingsBox, "null") == "llm";
        LlmCloudSettings.IsEnabled = translate;
        LlmCloudSettings.Visibility = translate ? Visibility.Visible : Visibility.Collapsed;
        LlmCloudSettings.Opacity = translate ? 1 : .45;

        var cloudAsr = Selected(AsrProviderSettingsBox, "faster-whisper") == "cloud";
        AsrCloudSettings.IsEnabled = cloudAsr;
        AsrCloudSettings.Visibility = cloudAsr ? Visibility.Visible : Visibility.Collapsed;
        AsrCloudSettings.Opacity = cloudAsr ? 1 : .45;
        WhisperSettingsRow.IsEnabled = !cloudAsr;
        WhisperSettingsRow.Visibility = cloudAsr ? Visibility.Collapsed : Visibility.Visible;
        GpuSettingsRow.Visibility = cloudAsr ? Visibility.Collapsed : Visibility.Visible;
        GpuAdvancedSettings.Visibility = cloudAsr ? Visibility.Collapsed : Visibility.Visible;
        RefreshAsrHints();
        SpeechSettingsSummary.Text = (cloudAsr ? $"在线听写 · {(AsrVendorSettingsBox.SelectedItem as ComboBoxItem)?.Content}" :
            $"本地离线 · {Selected(WhisperSettingsBox, "small")}") + (translate ? " · 翻译开启" : " · 翻译关闭");
        WhisperSettingsRow.Opacity = cloudAsr ? .45 : 1;
        var customProxy = Selected(ProxyModeBox, "system") == "custom";
        CustomProxyBox.IsEnabled = customProxy;
        CustomProxyBox.Visibility = customProxy ? Visibility.Visible : Visibility.Collapsed;
        var recognize = RecognizeCheck.IsChecked == true;
        var visualOnly = _ui.VisualNamesOnly;
        var translateSubtitles = TranslateCheck.IsChecked == true;
        var personNotes = visualOnly;
        WithControlLoading(() => Select(SubtitleModeBox, visualOnly ? "visual" : !recognize ? "none" : translateSubtitles ? "translate" : "source"));
        SubtitleModeSummary.Text = visualOnly ? "读取视频名牌与署名，无需语音模型。" : !recognize ? "无需识别，直接下载。" :
            translateSubtitles ? "AI 自动理解语境、人名与术语，再翻译成选中的目标语言。" : "从视频语音生成原语言字幕。";
        TranslateCheck.Visibility = visualOnly ? Visibility.Visible : Visibility.Collapsed;
        SetSubtitleSection(TranslationLanguageRow, translateSubtitles || personNotes, animateSubtitles);
        SetSubtitleSection(RecognitionOptions, recognize || visualOnly, animateSubtitles);
        var burn = Selected(SubtitleOutputBox, "softmux") == "burn";
        SubtitleOutputBox.IsEnabled = recognize || visualOnly;
        BilingualCheck.Visibility = recognize && translateSubtitles ? Visibility.Visible : Visibility.Collapsed;
        var bilingual = BilingualSubtitlesEnabled;
        SubtitleOutputHint.Text = burn
            ? "字幕固定在画面中，需重新编码视频，导出较慢；同时保留 SRT 文件。"
            : bilingual ? "MKV 内嵌 ASS 双语样式轨和单语轨，保留 SRT 文件。底板需要播放器支持 ASS 样式。"
            : personNotes ? "检测到人名后输出 MKV，内嵌可编辑的 ASS 样式轨。普通 SRT 字幕样式由播放器控制。"
                          : "字幕内嵌到视频，可关闭或切换；不重新编码画面，同时保留 SRT 文件。";
        if (personNotes) UpdateOcrLanguageHint();
        SetSubtitleSection(BurnCard, recognize || visualOnly, animateSubtitles);
        UpdateSubtitleColorControls();
        ConcurrencyLabel.Text = $"最多 {(int)ConcurrencySlider.Value} 个任务并行";
        SyncWhisperPrompt();
    }

    private void UpdateOcrLanguageHint()
    {
        void AppendHint(string hint)
        {
            if (hint.Length > 0 && !SubtitleOutputHint.Text.EndsWith(hint, StringComparison.Ordinal))
                SubtitleOutputHint.Text += " " + hint;
        }

        if (_ocrLanguageHint is null)
        {
            var probe = _ocrLanguageHint = Task.Run(FrameOcr.LanguageHint);
            _ = RunWindowOperationAsync("检查画面文字识别语言", async () =>
            {
                var hint = await probe;
                if (!_windowToken.IsCancellationRequested
                    && _ui.VisualNamesOnly)
                    AppendHint(hint);
            }, _windowToken);
        }
        else if (_ocrLanguageHint.IsCompletedSuccessfully)
        {
            AppendHint(_ocrLanguageHint.Result);
        }
    }

    private void UiOption_Changed(object sender, RoutedEventArgs e)
    {
        if (_loadingControls) return;
        _ui.Notify = NotifyCheck.IsChecked == true;
        _ui.AutoParse = AutoParseCheck.IsChecked == true;
        _ui.SourceLanguage = Selected(SourceLanguageBox);
        _ui.Save();
    }

    private void ConcurrencySlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (ConcurrencyLabel is null) return;
        ConcurrencyLabel.Text = $"最多 {(int)e.NewValue} 个任务并行";
        if (_loadingControls) return;
        var scope = _concurrencySaveSlot.Begin(_windowToken);
        _ = RunWindowOperationAsync("更新并发数", async () =>
        {
            using (scope)
            {
                await Task.Delay(250, scope.Token);
                await SaveEngineConfigAsync(false);
            }
        }, scope.Token);
    }

    private void YtDlpCheck_Click(object sender, RoutedEventArgs e) =>
        _ = RunWindowOperationAsync("检查解析引擎更新", CheckYtDlpAsync);

    private async Task CheckYtDlpAsync()
    {
        YtDlpCheckButton.IsEnabled = false;
        YtDlpCheckLabel.Text = "检查中…";
        try
        {
            if (!await _engine.EnsureConnectedAsync(true, _windowToken))
                throw new InvalidOperationException("本地视频引擎尚未连接");
            var result = await _engine.CheckYtDlpAsync(_windowToken);
            if (!result.Ok) ShowToast("检查未完成", result.Error);
            else if (!string.IsNullOrWhiteSpace(result.Pending)) ShowToast($"新版 {result.Pending} 已准备好", "当前解析和下载全部结束后自动生效");
            else if (!string.IsNullOrWhiteSpace(result.Installed)) ShowToast($"解析引擎 {result.Installed} 已就绪", "跟随 yt-dlp 官方 GitHub 发布，已校验完整性");
            else ShowToast($"解析引擎已是最新 {result.LatestSeen}");
            await RefreshYtDlpStatusAsync();
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception ex) { ShowToast("检查失败", FriendlyError(ex.Message)); }
        finally
        {
            YtDlpCheckButton.IsEnabled = true;
            YtDlpCheckLabel.Text = "检查更新";
        }
    }

    private async Task RefreshYtDlpStatusAsync()
    {
        try
        {
            var status = await _engine.GetYtDlpStatusAsync(_windowToken);
            var active = string.IsNullOrWhiteSpace(status.Active) ? "版本未知" : $"当前 {status.Active}";
            var latest = string.IsNullOrWhiteSpace(status.LatestSeen) || status.LatestSeen == status.Active
                ? "" : $" · 上游 {status.LatestSeen}";
            var pending = string.IsNullOrWhiteSpace(status.Pending) ? "" : $" · {status.Pending} 等待下载结束后生效";
            YtDlpStatusText.Text = $"GitHub 官方发布 · {active}{latest}{pending}";
        }
        catch (OperationCanceledException) when (_stop.IsCancellationRequested) { }
        catch (Exception)
        {
            YtDlpStatusText.Text = "自动更新已开启 · 暂未取得版本";
        }
    }
}
