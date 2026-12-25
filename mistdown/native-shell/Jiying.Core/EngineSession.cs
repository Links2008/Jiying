using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Jiying.Desktop;

internal sealed class EngineSession(int processId, int port, string token)
{
    internal int ProcessId { get; } = processId;
    internal int Port { get; } = port;
    internal string Token { get; } = token;

    internal static string? LocalAppDataPath()
    {
        var folder = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (!string.IsNullOrWhiteSpace(folder)) return folder;
        var env = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (!string.IsNullOrWhiteSpace(env)) return env;
        var profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        return string.IsNullOrWhiteSpace(profile) ? null : Path.Combine(profile, "AppData", "Local");
    }

    internal static string? TryGetProcessImagePath(Process process)
    {
        if (OperatingSystem.IsWindows())
        {
            const uint ProcessQueryLimitedInformation = 0x1000;
            var handle = OpenProcess(ProcessQueryLimitedInformation, false, process.Id);
            if (handle != 0)
            {
                try
                {
                    var buffer = new char[4096];
                    var size = buffer.Length;
                    if (QueryFullProcessImageNameW(handle, 0, buffer, ref size) && size > 0)
                        return new string(buffer, 0, size);
                }
                finally { _ = CloseHandle(handle); }
            }
        }
        return process.MainModule?.FileName;
    }

    internal static string NormalizeComparablePath(string path)
    {
        var full = Path.GetFullPath(path);
        if (!OperatingSystem.IsWindows()) return full;
        try
        {
            var resolved = File.ResolveLinkTarget(full, returnFinalTarget: true);
            if (resolved is not null) full = resolved.FullName;
        }
        catch { }
        try
        {
            var buffer = new char[4096];
            var len = GetLongPathNameW(full, buffer, buffer.Length);
            if (len > 0 && len < buffer.Length) full = new string(buffer, 0, len);
        }
        catch { }
        return full;
    }

    internal static bool PathsReferToSameFile(string? left, string? right)
    {
        if (string.IsNullOrWhiteSpace(left) || string.IsNullOrWhiteSpace(right)) return false;
        if (string.Equals(Path.GetFullPath(left), Path.GetFullPath(right), StringComparison.OrdinalIgnoreCase))
            return true;
        return string.Equals(NormalizeComparablePath(left), NormalizeComparablePath(right), StringComparison.OrdinalIgnoreCase);
    }

    internal static EngineSession? Read(string executable)
    {
        if (!OperatingSystem.IsWindows()) return null;
        var root = Path.GetDirectoryName(Path.GetFullPath(executable))!;
        var profile = LocalAppDataPath();
        if (string.IsNullOrWhiteSpace(profile)) return null;
        var hash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(root.ToLowerInvariant())));
        var descriptor = Path.Combine(profile, "VideoSubtitler", "runtime", hash + ".json");
        try
        {
            using var file = new FileStream(descriptor, FileMode.Open, FileAccess.Read,
                                            FileShare.ReadWrite | FileShare.Delete);
            if (file.Length is < 1 or > 8192) return null;
            using var doc = JsonDocument.Parse(file);
            var json = doc.RootElement;
            if (json.ValueKind != JsonValueKind.Object || !json.TryGetProperty("pid", out var pid) ||
                pid.ValueKind != JsonValueKind.Number ||
                !pid.TryGetInt32(out var id) || id <= 0 ||
                !json.TryGetProperty("port", out var port) || port.ValueKind != JsonValueKind.Number ||
                !port.TryGetInt32(out var value) || value is < 1 or > 65535 ||
                !json.TryGetProperty("token_dpapi", out var token) || token.ValueKind != JsonValueKind.String)
                return null;
            using var process = Process.GetProcessById(id);
            var launched = TryGetProcessImagePath(process);
            if (!PathsReferToSameFile(launched, executable))
                return null;
            var clear = Unprotect(Convert.FromBase64String(token.GetString()!));
            try
            {
                if (clear.Length != 64 || clear.Any(b => !(b is >= (byte)'0' and <= (byte)'9' or >= (byte)'a' and <= (byte)'f')))
                    return null;
                return new EngineSession(id, value, Encoding.ASCII.GetString(clear));
            }
            finally { CryptographicOperations.ZeroMemory(clear); }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or FormatException
                                       or InvalidOperationException or JsonException or CryptographicException or System.ComponentModel.Win32Exception)
        {
            return null;
        }
    }

    private static byte[] Unprotect(byte[] data)
    {
        var pinned = GCHandle.Alloc(data, GCHandleType.Pinned);
        DataBlob output = default;
        try
        {
            var input = new DataBlob { Size = data.Length, Data = pinned.AddrOfPinnedObject() };
            if (!CryptUnprotectData(ref input, 0, 0, 0, 0, 1, out output))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            if (output.Size != 64 || output.Data == 0) throw new CryptographicException("引擎凭据格式无效");
            var clear = new byte[output.Size];
            Marshal.Copy(output.Data, clear, 0, clear.Length);
            Marshal.Copy(new byte[output.Size], 0, output.Data, output.Size);
            return clear;
        }
        finally
        {
            pinned.Free();
            if (output.Data != 0) _ = LocalFree(output.Data);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DataBlob
    {
        public int Size;
        public nint Data;
    }

    [DllImport("crypt32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CryptUnprotectData(ref DataBlob data, nint description, nint entropy,
        nint reserved, nint prompt, uint flags, out DataBlob output);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern nint OpenProcess(uint desiredAccess, [MarshalAs(UnmanagedType.Bool)] bool inheritHandle, int processId);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool QueryFullProcessImageNameW(nint process, uint flags, [Out] char[] exeName, ref int size);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CloseHandle(nint handle);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern int GetLongPathNameW(string shortPath, [Out] char[] longPath, int bufferLength);

    [DllImport("kernel32.dll")]
    private static extern nint LocalFree(nint pointer);
}
