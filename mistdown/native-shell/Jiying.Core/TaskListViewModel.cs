using System.Collections.ObjectModel;

namespace Jiying.Desktop;

internal sealed class TaskListViewModel
{
    private readonly Dictionary<string, TaskItem> _taskCards = new(StringComparer.Ordinal);
    private readonly HashSet<string> _submitted = new(StringComparer.Ordinal);
    public ObservableCollection<TaskItem> QueueTasks { get; } = [];
    public ObservableCollection<TaskItem> DoneTasks { get; } = [];
    public bool HasLoaded { get; private set; }
    public bool Contains(string id) => _taskCards.ContainsKey(id);
    public void MarkSubmitted(string id)
    {
        if (!string.IsNullOrWhiteSpace(id) && (!_taskCards.TryGetValue(id, out var task) || !task.IsTerminal))
            _submitted.Add(id);
    }
    public void Clear()
    {
        HasLoaded = false;
        _taskCards.Clear();
        _submitted.Clear();
        QueueTasks.Clear();
        DoneTasks.Clear();
    }
    public int RunningCount => QueueTasks.Count(task => task.Status == "running");
    public double DownloadSpeed => QueueTasks.Where(task => task.Status == "running" && task.Progress.Stage == "download" &&
            (task.Stages.Count == 0 || task.Stages.Any(stage => stage.Stage == "download" && stage.Status == "running")))
        .Sum(task => task.Progress.SpeedBps);
    public void ApplyProgress(string id, TaskProgress progress)
    {
        if (_taskCards.TryGetValue(id, out var task)) task.ApplyProgress(progress);
    }

    public void Apply(TaskSnapshot snapshot, string[]? ids, IReadOnlySet<string> changed, Action<TaskItem> completed)
    {
        var incoming = new Dictionary<string, TaskItem>(snapshot.Items.Count, StringComparer.Ordinal);
        foreach (var item in snapshot.Items)
            incoming[item.Id] = item;
        if (ids is null)
        {
            var visible = new List<TaskItem>(incoming.Count);
            foreach (var item in incoming.Values)
            {
                if (!changed.Contains(item.Id)) visible.Add(UpdateTaskCard(item, completed));
                else if (_taskCards.TryGetValue(item.Id, out var current)) visible.Add(current);
            }
            foreach (var id in _taskCards.Keys.Where(id => !incoming.ContainsKey(id)).ToArray())
            {
                if (changed.Contains(id)) visible.Add(_taskCards[id]);
                else _taskCards.Remove(id);
            }
            var ordered = visible.OrderByDescending(item => item.CreatedAt, StringComparer.Ordinal)
                .ThenBy(item => item.Id, StringComparer.Ordinal).ToArray();
            SyncTasks(QueueTasks, ordered.Where(item => !item.IsTerminal).ToArray());
            SyncTasks(DoneTasks, ordered.Where(item => item.IsTerminal).ToArray());
            HasLoaded = true;
            return;
        }

        foreach (var id in ids)
        {
            if (changed.Contains(id)) continue;
            _taskCards.TryGetValue(id, out var previous);
            var oldList = previous?.IsTerminal == true ? DoneTasks : QueueTasks;
            if (!incoming.TryGetValue(id, out var item))
            {
                if (previous is not null) oldList.Remove(previous);
                _taskCards.Remove(id);
                continue;
            }
            var task = UpdateTaskCard(item, completed);
            var list = task.IsTerminal ? DoneTasks : QueueTasks;
            if (previous is null || oldList != list)
            {
                if (previous is not null) oldList.Remove(previous);
                InsertTask(list, task);
            }
        }
    }

    private TaskItem UpdateTaskCard(TaskItem item, Action<TaskItem> completed)
    {
        foreach (var artifact in item.Artifacts) artifact.TaskId = item.Id;
        _taskCards.TryGetValue(item.Id, out var task);
        var seen = _submitted.Contains(item.Id) || task is { IsTerminal: false };
        var notify = (HasLoaded || seen) && item.Status == "completed" && task?.Status != "completed";
        if (item.IsTerminal) _submitted.Remove(item.Id);
        if (task is null) _taskCards[item.Id] = task = item;
        else task.RefreshFrom(item);
        if (notify) completed(task);
        return task;
    }

    private static void InsertTask(ObservableCollection<TaskItem> items, TaskItem task)
    {
        var first = 0;
        var last = items.Count;
        while (first < last)
        {
            var middle = (first + last) / 2;
            var comparison = string.CompareOrdinal(task.CreatedAt, items[middle].CreatedAt);
            if (comparison > 0 || comparison == 0 && string.CompareOrdinal(task.Id, items[middle].Id) < 0)
                last = middle;
            else
                first = middle + 1;
        }
        items.Insert(first, task);
    }

    internal static void SyncTasks(ObservableCollection<TaskItem> target, IReadOnlyList<TaskItem> items)
    {
        // 高频轮询快路径：任务数量与顺序完全未变时零集合分配、原地增量刷新。
        if (target.Count == items.Count)
        {
            var sameOrder = true;
            for (var i = 0; i < items.Count; i++)
            {
                if (!string.Equals(target[i].Id, items[i].Id, StringComparison.Ordinal))
                {
                    sameOrder = false;
                    break;
                }
            }
            if (sameOrder)
            {
                for (var i = 0; i < items.Count; i++)
                    if (!ReferenceEquals(target[i], items[i])) target[i].RefreshFrom(items[i]);
                return;
            }
        }

        var ids = new HashSet<string>(items.Count, StringComparer.Ordinal);
        for (var i = 0; i < items.Count; i++) ids.Add(items[i].Id);
        for (var index = target.Count - 1; index >= 0; index--)
            if (!ids.Contains(target[index].Id)) target.RemoveAt(index);

        // 维护 ID -> 当前索引映射，将移动定位从 O(N) IndexOf 降为 O(1) 查表。
        var indexById = new Dictionary<string, int>(target.Count, StringComparer.Ordinal);
        for (var i = 0; i < target.Count; i++)
            indexById[target[i].Id] = i;

        for (var index = 0; index < items.Count; index++)
        {
            var item = items[index];
            if (!indexById.TryGetValue(item.Id, out var currentIndex))
            {
                target.Insert(index, item);
                indexById[item.Id] = index;
                for (var j = index + 1; j < target.Count; j++)
                    indexById[target[j].Id] = j;
            }
            else
            {
                var current = target[currentIndex];
                if (currentIndex != index)
                {
                    target.Move(currentIndex, index);
                    var lo = Math.Min(currentIndex, index);
                    var hi = Math.Max(currentIndex, index);
                    for (var j = lo; j <= hi; j++)
                        indexById[target[j].Id] = j;
                }
                if (!ReferenceEquals(current, item)) current.RefreshFrom(item);
            }
        }
    }
}
