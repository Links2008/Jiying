namespace Jiying.Desktop;

/// <summary>
/// 单槽位最新操作取消管理器：新操作原子取代并取消旧操作，使用引用计数隔离锁外 Cancel 与 Dispose，
/// 彻底杜绝并发 ObjectDisposedException 与回调锁序死锁。
/// </summary>
internal sealed class LatestOperationSlot
{
    private readonly object _gate = new();
    private Entry? _current;

    internal sealed class Entry(CancellationTokenSource source)
    {
        public readonly CancellationTokenSource Source = source;
        public int Refs = 1;
        public bool Released;
    }

    public bool IsActive
    {
        get
        {
            lock (_gate) return _current is { Released: false } entry && !entry.Source.IsCancellationRequested;
        }
    }

    public Scope Begin(CancellationToken parentToken)
    {
        var next = new Entry(CancellationTokenSource.CreateLinkedTokenSource(parentToken));
        Entry? previous = null;
        lock (_gate)
        {
            if (_current is { Released: false } existing)
            {
                existing.Refs++;
                previous = existing;
            }
            _current = next;
        }
        CancelAndDropRef(previous);
        return new Scope(this, next);
    }

    public void Cancel()
    {
        Entry? previous = null;
        lock (_gate)
        {
            if (_current is { Released: false } existing)
            {
                existing.Refs++;
                previous = existing;
            }
            _current = null;
        }
        CancelAndDropRef(previous);
    }

    private void CancelAndDropRef(Entry? entry)
    {
        if (entry is null) return;
        try { entry.Source.Cancel(); }
        finally { DropRef(entry); }
    }

    private void DropRef(Entry entry)
    {
        var shouldDispose = false;
        lock (_gate)
        {
            if (--entry.Refs == 0) shouldDispose = true;
        }
        if (shouldDispose) entry.Source.Dispose();
    }

    private bool IsCurrent(Entry entry)
    {
        lock (_gate) return ReferenceEquals(_current, entry);
    }

    private void Release(Entry entry)
    {
        var shouldDispose = false;
        lock (_gate)
        {
            if (entry.Released) return;
            entry.Released = true;
            if (ReferenceEquals(_current, entry)) _current = null;
            if (--entry.Refs == 0) shouldDispose = true;
        }
        if (shouldDispose) entry.Source.Dispose();
    }

    internal readonly struct Scope(LatestOperationSlot owner, Entry entry) : IDisposable
    {
        public CancellationToken Token => entry.Source.Token;
        public bool IsCurrent => owner.IsCurrent(entry);
        public void Dispose() => owner.Release(entry);
    }
}
