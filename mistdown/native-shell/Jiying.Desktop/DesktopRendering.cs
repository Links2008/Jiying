using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;

namespace Jiying.Desktop;

internal static class DesktopRendering
{
    // 此开关仅影响本次运行和本次拉起的引擎，不写入用户配置。
    internal static bool CpuOnly => Environment.GetEnvironmentVariable("JIYING_CPU_ONLY") == "1";

    internal static void Initialize(string[] args)
    {
        if (args.Contains("--cpu-only", StringComparer.OrdinalIgnoreCase))
            Environment.SetEnvironmentVariable("JIYING_CPU_ONLY", "1");
        if (CpuOnly) RenderOptions.ProcessRenderMode = RenderMode.SoftwareOnly;
    }

    internal static bool AllowEffects(int tier, bool software, bool remote, bool highContrast) =>
        tier > 0 && !software && !remote && !highContrast;

    internal static bool Effects => AllowEffects(RenderCapability.Tier >> 16,
        RenderOptions.ProcessRenderMode == RenderMode.SoftwareOnly,
        SystemParameters.IsRemoteSession, SystemParameters.HighContrast);

    internal static bool Animations => Effects && SystemParameters.ClientAreaAnimation;

    // 侧栏只做轻量位移，普通核显或远程桌面无需依赖系统亚克力能力。
    internal static bool NavigationEnabled => !CpuOnly && !SystemParameters.HighContrast && SystemParameters.ClientAreaAnimation;

    internal static bool AllowBackdrop(bool modernWindows, int tier, bool effects) =>
        modernWindows && tier >= 2 && effects;

    internal static bool NativeBackdrop => AllowBackdrop(OperatingSystem.IsWindowsVersionAtLeast(10, 0, 22000),
        RenderCapability.Tier >> 16, Effects);
}
