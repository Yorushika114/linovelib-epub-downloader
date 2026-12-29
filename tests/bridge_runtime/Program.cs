using System.IO;
using System.Reflection;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using LinovelibDesktop;
using LinovelibDesktop.Models;
using LinovelibDesktop.Services;

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        // FindRoot checks assembly ancestors first. Run a copied harness outside the
        // repository so every bridge call really reaches our network-free worker.
        if (!args.Contains("--isolated"))
        {
            var scratch = Environment.GetEnvironmentVariable("TMPDIR")
                ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                "Linovelib", "bridge-runtime-tests");
            var isolated = Path.Combine(scratch, "bridge-runtime-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(isolated);
            foreach (var source in Directory.GetFiles(AppContext.BaseDirectory))
                File.Copy(source, Path.Combine(isolated, Path.GetFileName(source)));
            var info = new System.Diagnostics.ProcessStartInfo("dotnet") { UseShellExecute = false };
            info.ArgumentList.Add(Path.Combine(isolated, Path.GetFileName(Assembly.GetExecutingAssembly().Location)));
            info.ArgumentList.Add("--isolated");
            using var child = System.Diagnostics.Process.Start(info)!;
            child.WaitForExit();
            return child.ExitCode;
        }
        var fixture = Path.Combine(AppContext.BaseDirectory, "fixture");
        Directory.CreateDirectory(fixture);
        File.WriteAllText(Path.Combine(fixture, "main.py"), "# isolated fixture");
        File.Copy(Path.Combine(AppContext.BaseDirectory, "worker_fixture.py"),
                  Path.Combine(fixture, "wpf_bridge.py"), overwrite: true);
        Environment.CurrentDirectory = fixture;
        Check(ProjectPaths.FindRoot() == fixture, "Harness must use only the isolated worker.");
        Console.WriteLine("FIXTURE_ROOT: " + fixture);
        SynchronizationContext.SetSynchronizationContext(new DispatcherSynchronizationContext());
        var frame = new DispatcherFrame();
        var failure = false;
        Dispatcher.CurrentDispatcher.InvokeAsync(async () =>
        {
            try
            {
                foreach (var test in new Func<Task>[] { SearchCrashIsReported, SearchResponses,
                             DuplicateDownloadIsRejected, CancelAndRestart, StartFailureRecovers,
                             WindowDownloadLifecycle, WindowSearchResponses, WindowStartFailureRecovery, WindowCatalogFailureDropsPreviousVolumes,
                             WindowCatalogAba, WindowCatalogSameId, WindowCatalogLateFailure,
                             WindowCatalogFailureDuringDownload, WindowSearchStaleResponse,
                             WindowCustomOutputPaths, WindowComicIncompleteStatus })
                {
                    try { await test(); Console.WriteLine("PASS: " + test.Method.Name); }
                    catch (Exception ex) { failure = true; Console.Error.WriteLine("FAIL: " + test.Method.Name + "\n" + ex); }
                }
            }
            finally { frame.Continue = false; }
        });
        Dispatcher.PushFrame(frame);
        return failure ? 1 : 0;
    }

    private static void Check(bool ok, string message)
    {
        if (!ok) throw new Exception(message);
    }

    private static async Task SearchResponses()
    {
        foreach (var comic in new[] { false, true })
        {
            var bridge = new DownloaderBridge();
            Task<List<ResolveResultDto>> Search(string query) => comic
                ? bridge.ResolveComicAsync(query) : bridge.ResolveAsync(query);
            foreach (var query in new[] { "explicit", "explicit-zero", "partial-crash" })
            {
                try { await Search(query); throw new Exception("Expected search failure: " + query); }
                catch (InvalidOperationException ex)
                {
                    var code = query == "explicit" ? "3" : query == "explicit-zero" ? "0" : "7";
                    var detail = query == "partial-crash" ? "SEARCH_FATAL_TEST_ERROR" : "EXPLICIT_SEARCH_FAILURE";
                    Check(ex.Message.Contains(code) && ex.Message.Contains(detail), "Missing diagnostic: " + ex.Message);
                }
            }
            Check((await Search("empty")).Count == 0, "Normal empty result must remain empty.");
            var hits = await Search("hits");
            Check(hits.Count == 1 && hits[0].Id == "42" && hits[0].Exact, "Normal search hit was lost.");
            try
            {
                if (comic) await bridge.CatalogComicAsync("42"); else await bridge.CatalogAsync("42");
                throw new Exception("Expected catalog failure.");
            }
            catch (InvalidOperationException ex) { Check(ex.Message.Contains("CATALOG_TEST_FAILURE"), ex.Message); }
        }
    }

    private static Task<int> Start(DownloaderBridge bridge, bool comic, Action<string>? log = null,
                                   Action<DownloadEventDto>? events = null) => comic
        ? bridge.StartComicAsync(new("42", "all", "0", ""), events ?? (_ => { }), log ?? (_ => { }))
        : bridge.StartAsync(new("42", "all", "0", ""), events ?? (_ => { }), log ?? (_ => { }));

    private static async Task DuplicateDownloadIsRejected()
    {
        foreach (var comic in new[] { false, true })
        foreach (var crossMode in new[] { false, true })
        {
            var bridge = new DownloaderBridge();
            var ready = new TaskCompletionSource();
            var task = Start(bridge, comic, line => { if (line.StartsWith("READY")) ready.TrySetResult(); });
            try
            {
                await ready.Task.WaitAsync(TimeSpan.FromSeconds(5));
                var duplicate = Start(bridge, crossMode ? !comic : comic);
                // Rejection must happen before launching or replacing the active worker.
                Check(duplicate.IsCompleted, "Second download was allowed to start.");
                try { await duplicate; throw new Exception("Second download was accepted."); }
                catch (InvalidOperationException) { }
                Check(bridge.IsRunning, "Rejecting duplicate lost the original worker.");
                bridge.RequestCancel();
                Check(await task.WaitAsync(TimeSpan.FromSeconds(5)) == 0, "Cancel did not reach original worker.");
            }
            finally { await bridge.StopAsync(TimeSpan.FromMilliseconds(100)); }
        }
    }

    private static async Task CancelAndRestart()
    {
        var bridge = new DownloaderBridge();
        foreach (var comic in new[] { false, true, false })
        {
            var ready = new TaskCompletionSource();
            var cancelled = false;
            var task = Start(bridge, comic, line => { if (line.StartsWith("READY")) ready.TrySetResult(); },
                             item => cancelled |= item.Kind == "cancelled");
            try
            {
                await ready.Task.WaitAsync(TimeSpan.FromSeconds(5));
                Check(bridge.IsRunning, "Download was not tracked.");
                // Searching concurrently must not change the current cancellation target.
                Check((await bridge.ResolveAsync("empty")).Count == 0, "Fixture search failed.");
                bridge.RequestCancel();
                Check(await task.WaitAsync(TimeSpan.FromSeconds(5)) == 0 && cancelled, "Current worker was not cancelled.");
                Check(!bridge.IsRunning, "Download slot was not released.");
            }
            finally { await bridge.StopAsync(TimeSpan.FromMilliseconds(100)); }
        }
    }

    private static async Task StartFailureRecovers()
    {
        var bridge = new DownloaderBridge();
        var scripts = Path.Combine(Environment.CurrentDirectory, ".venv", "Scripts");
        Directory.CreateDirectory(scripts);
        var fakePython = Path.Combine(scripts, "python.exe");
        File.WriteAllText(fakePython, "not an executable");
        var savedPython = fakePython + ".invalid";
        try
        {
            foreach (var comic in new[] { false, true })
            {
                try { await Start(bridge, comic); throw new Exception("Invalid executable unexpectedly started."); }
                catch (System.ComponentModel.Win32Exception) { }
                Check(!bridge.IsRunning, "Failed start retained an active process.");
                bridge.RequestCancel();
                await bridge.StopAsync(TimeSpan.Zero);
            }
        }
        finally { File.Move(fakePython, savedPython); }
        var ready = new TaskCompletionSource();
        var task = Start(bridge, false, line => { if (line.StartsWith("READY")) ready.TrySetResult(); });
        try
        {
            await ready.Task.WaitAsync(TimeSpan.FromSeconds(5));
            bridge.RequestCancel();
            Check(await task.WaitAsync(TimeSpan.FromSeconds(5)) == 0, "Could not restart after failed launch.");
        }
        finally { await bridge.StopAsync(TimeSpan.FromMilliseconds(100)); }
    }

    private static T Control<T>(MainWindow window, string name) where T : FrameworkElement => (T)window.FindName(name);
    private static void Invoke(MainWindow window, string method) => typeof(MainWindow)
        .GetMethod(method, BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(window, new object[] { window, new RoutedEventArgs() });
    private static async Task Until(Func<bool> predicate)
    {
        var deadline = DateTime.UtcNow.AddSeconds(5);
        while (!predicate())
        {
            if (DateTime.UtcNow > deadline) throw new TimeoutException("WPF condition not reached.");
            await Task.Delay(20);
        }
    }

    private static async Task WindowDownloadLifecycle()
    {
        var window = new MainWindow();
        var bridge = (DownloaderBridge)typeof(MainWindow).GetField("_bridge", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(window)!;
        try
        {
            foreach (var comic in new[] { false, true })
            {
                Invoke(window, comic ? "ComicModeButton_Click" : "NovelModeButton_Click");
                var id = Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox");
                var start = Control<Button>(window, comic ? "ComicStartButton" : "StartButton");
                var search = Control<Button>(window, comic ? "ComicSearchButton" : "SearchButton");
                var log = Control<TextBox>(window, comic ? "ComicLogBox" : "LogBox");
                id.Text = "42";
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                await Until(() => log.Text.Contains("READY"));
                id.Text = "empty";
                Invoke(window, comic ? "ComicSearchButton_Click" : "SearchButton_Click");
                await Until(() => search.IsEnabled);
                Check(!start.IsEnabled, "Search re-enabled Start during an active download.");
                id.Text = "42";
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                Check(log.Text.Contains("READY"), "Duplicate click cleared the active download view.");
                Invoke(window, comic ? "NovelModeButton_Click" : "ComicModeButton_Click");
                Check(Control<FrameworkElement>(window, comic ? "ComicPage" : "NovelPage").Visibility == Visibility.Visible,
                      "Mode switch was allowed during download.");
                Invoke(window, comic ? "ComicCancelButton_Click" : "CancelButton_Click");
                await Until(() => !bridge.IsRunning && start.IsEnabled);
                Check(log.Text.Contains("FIXTURE_CANCELLED"), "WPF cancel did not reach current worker.");
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                await Until(() => log.Text.Contains("READY"));
                Invoke(window, comic ? "ComicCancelButton_Click" : "CancelButton_Click");
                await Until(() => !bridge.IsRunning && start.IsEnabled);
            }
        }
        finally
        {
            await bridge.StopAsync(TimeSpan.FromMilliseconds(100));
            // Close only the isolated test window; do not invoke production cache cleanup.
            typeof(MainWindow).GetField("_shutdownDone", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(window, true);
            window.Close();
        }
    }

    private static void CloseFixtureWindow(MainWindow window)
    {
        typeof(MainWindow).GetField("_shutdownDone", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(window, true);
        window.Close();
    }

    private static async Task WindowSearchResponses()
    {
        var window = new MainWindow();
        try
        {
            foreach (var comic in new[] { false, true })
            foreach (var query in new[] { "test", "explicit", "empty", "hits" })
            {
                Invoke(window, comic ? "ComicModeButton_Click" : "NovelModeButton_Click");
                var id = Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox");
                var search = Control<Button>(window, comic ? "ComicSearchButton" : "SearchButton");
                var status = Control<TextBlock>(window, comic ? "ComicStatusText" : "StatusText");
                id.Text = query;
                Invoke(window, comic ? "ComicSearchButton_Click" : "SearchButton_Click");
                await Until(() => search.IsEnabled);
                if (query == "test")
                    Check(status.Text.Contains("7") && status.Text.Contains("SEARCH_FATAL_TEST_ERROR"), status.Text);
                else if (query == "explicit")
                    Check(status.Text.Contains("3") && status.Text.Contains("EXPLICIT_SEARCH_FAILURE"), status.Text);
                else if (query == "empty") Check(status.Text.Contains("未找到"), status.Text);
                else Check(id.Text == "42", "Successful candidate was not selected.");
                if (query is "test" or "explicit") Check(!status.Text.Contains("未找到"), "Crash was presented as not found.");
            }
        }
        finally { CloseFixtureWindow(window); }
    }

    private static Task WindowStartFailureRecovery()
    {
        var window = new MainWindow();
        var scripts = Path.Combine(Environment.CurrentDirectory, ".venv", "Scripts");
        Directory.CreateDirectory(scripts);
        var fakePython = Path.Combine(scripts, "python.exe");
        File.WriteAllText(fakePython, "invalid executable");
        try
        {
            foreach (var comic in new[] { false, true })
            {
                Invoke(window, comic ? "ComicModeButton_Click" : "NovelModeButton_Click");
                Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox").Text = "42";
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                Check(Control<Button>(window, "StartButton").IsEnabled && Control<Button>(window, "ComicStartButton").IsEnabled,
                      "UI did not recover after failed launch.");
                Check(!Control<Button>(window, comic ? "ComicCancelButton" : "CancelButton").IsEnabled,
                      "Cancel stayed enabled after failed launch.");
            }
        }
        finally { File.Move(fakePython, fakePython + "." + Guid.NewGuid().ToString("N")); CloseFixtureWindow(window); }
        return Task.CompletedTask;
    }

    private static async Task WindowCatalogFailureDropsPreviousVolumes()
    {
        var window = new MainWindow();
        try
        {
            foreach (var comic in new[] { false, true })
            {
                var id = Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox");
                var grid = Control<DataGrid>(window, comic ? "ComicChapterGrid" : "ChapterGrid");
                var loader = typeof(MainWindow).GetMethod(comic ? "LoadComicVolumesAsync" : "LoadNovelVolumesAsync",
                    BindingFlags.Instance | BindingFlags.NonPublic)!;
                id.Text = "41";
                await (Task)loader.Invoke(window, new object[] { "41" })!;
                Check(grid.Items.Count == 1 && grid.Items[0] is VolumeRow,
                      "Fixture should first display the previous book's volumes.");
                id.Text = "42";
                await (Task)loader.Invoke(window, new object[] { "42" })!;
                Check(!grid.Items.Cast<object>().OfType<VolumeRow>().Any(),
                      "Failed catalog retained volumes belonging to the previous book.");
            }
        }
        finally { CloseFixtureWindow(window); }
    }

    private static string Plan(string directory, string mode, string id, int index, string title, bool error = false)
    {
        var prefix = Path.Combine(directory, $"{mode}-{id}-{index}");
        File.WriteAllText(prefix + ".json", System.Text.Json.JsonSerializer.Serialize(new { title, error }));
        return prefix;
    }

    private static Task LoadCatalog(MainWindow window, bool comic, string id) => (Task)typeof(MainWindow)
        .GetMethod(comic ? "LoadComicVolumesAsync" : "LoadNovelVolumesAsync", BindingFlags.Instance | BindingFlags.NonPublic)!
        .Invoke(window, new object[] { id })!;

    private static Task WindowCatalogAba() => CatalogRace("aba");
    private static Task WindowCatalogSameId() => CatalogRace("same-id");
    private static Task WindowCatalogLateFailure() => CatalogRace("late-failure");

    private static async Task CatalogRace(string scenario)
    {
        foreach (var comic in new[] { false, true })
        {
            var directory = Path.Combine(Environment.CurrentDirectory, "plans-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", directory);
            var window = new MainWindow();
            var mode = comic ? "comic-catalog" : "catalog";
            var id = Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox");
            var grid = Control<DataGrid>(window, comic ? "ComicChapterGrid" : "ChapterGrid");
            var status = Control<TextBlock>(window, comic ? "ComicStatusText" : "StatusText");
            try
            {
                var old = Plan(directory, mode, "61", 0, "OLD_RESPONSE", scenario == "late-failure");
                id.Text = "61";
                var oldTask = LoadCatalog(window, comic, "61");
                await Until(() => File.Exists(old + ".started"));
                if (scenario != "same-id")
                {
                    var middle = Plan(directory, mode, "62", 0, "MIDDLE_RESPONSE");
                    id.Text = "62";
                    var middleTask = LoadCatalog(window, comic, "62");
                    await Until(() => File.Exists(middle + ".started"));
                    File.WriteAllText(middle + ".release", "");
                    await middleTask;
                    id.Text = "61";
                }
                var latest = Plan(directory, mode, "61", 1, "LATEST_RESPONSE");
                var latestTask = LoadCatalog(window, comic, "61");
                await Until(() => File.Exists(latest + ".started"));
                File.WriteAllText(latest + ".release", "");
                await latestTask;
                var currentStatus = status.Text;
                File.WriteAllText(old + ".release", "");
                await oldTask;
                Check(grid.Items.Cast<object>().OfType<VolumeRow>().Single().Title == "LATEST_RESPONSE",
                      scenario + ": old catalog replaced latest result.");
                Check(status.Text == currentStatus, scenario + ": old catalog error replaced current status.");
            }
            finally
            {
                foreach (var plan in Directory.GetFiles(directory, "*.json")) File.WriteAllText(Path.ChangeExtension(plan, ".release"), "");
                Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", null);
                CloseFixtureWindow(window);
            }
        }
    }

    private static async Task WindowCatalogFailureDuringDownload()
    {
        foreach (var comic in new[] { false, true })
        {
            var directory = Path.Combine(Environment.CurrentDirectory, "plans-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", directory);
            var window = new MainWindow();
            var bridge = (DownloaderBridge)typeof(MainWindow).GetField("_bridge", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(window)!;
            try
            {
                var old = Plan(directory, comic ? "comic-catalog" : "catalog", "61", 0, "LATE_FAILURE", true);
                Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox").Text = "61";
                var oldTask = LoadCatalog(window, comic, "61");
                await Until(() => File.Exists(old + ".started"));
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                await Until(() => Control<TextBox>(window, comic ? "ComicLogBox" : "LogBox").Text.Contains("READY"));
                var status = Control<TextBlock>(window, comic ? "ComicStatusText" : "StatusText");
                status.Text = "CURRENT_DOWNLOAD_STATUS";
                File.WriteAllText(old + ".release", "");
                await oldTask;
                Check(status.Text == "CURRENT_DOWNLOAD_STATUS", "Delayed catalog failure overwrote download status.");
            }
            finally
            {
                Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", null);
                await bridge.StopAsync(TimeSpan.FromMilliseconds(100));
                CloseFixtureWindow(window);
            }
        }
    }

    private static async Task WindowSearchStaleResponse()
    {
        foreach (var comic in new[] { false, true })
        foreach (var error in new[] { false, true })
        {
            var directory = Path.Combine(Environment.CurrentDirectory, "plans-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", directory);
            var window = new MainWindow();
            try
            {
                var old = Plan(directory, comic ? "resolve-comic" : "resolve", "slow", 0, "STALE_SEARCH", error);
                var id = Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox");
                var status = Control<TextBlock>(window, comic ? "ComicStatusText" : "StatusText");
                id.Text = "slow";
                Invoke(window, comic ? "ComicSearchButton_Click" : "SearchButton_Click");
                await Until(() => File.Exists(old + ".started"));
                id.Text = "other";
                id.Text = "slow"; // A -> B -> A must invalidate the earlier search as well.
                status.Text = "CURRENT_SELECTION_STATUS";
                File.WriteAllText(old + ".release", "");
                await Until(() => Control<Button>(window, comic ? "ComicSearchButton" : "SearchButton").IsEnabled);
                Check(id.Text == "slow" && status.Text == "CURRENT_SELECTION_STATUS", "Stale search changed the selected work or status.");
            }
            finally { Environment.SetEnvironmentVariable("BRIDGE_CATALOG_PLAN", null); CloseFixtureWindow(window); }
        }
    }

    private static async Task WindowCustomOutputPaths()
    {
        var window = new MainWindow();
        var bridge = (DownloaderBridge)typeof(MainWindow).GetField("_bridge", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(window)!;
        try
        {
            foreach (var comic in new[] { false, true })
            {
                var directory = Path.Combine(Environment.CurrentDirectory, "新建输出 " + Guid.NewGuid().ToString("N"));
                var output = comic ? directory : Path.Combine(directory, "样本 epub.epub");
                Check(!Directory.Exists(directory), "Output should begin as a new path.");
                Control<TextBox>(window, comic ? "ComicIdBox" : "NovelIdBox").Text = "42";
                Control<TextBox>(window, comic ? "ComicOutputBox" : "OutputBox").Text = output;
                var log = Control<TextBox>(window, comic ? "ComicLogBox" : "LogBox");
                Invoke(window, comic ? "ComicStartButton_Click" : "StartButton_Click");
                await Until(() => log.Text.Contains("READY"));
                var line = log.Text.Split('\n').Single(item => item.StartsWith("OUTPUT_PATH "));
                var actual = System.Text.Json.JsonSerializer.Deserialize<string>(line["OUTPUT_PATH ".Length..].Trim());
                Check(actual == output, "WPF/bridge changed the Unicode output path with spaces.");
                Invoke(window, comic ? "ComicCancelButton_Click" : "CancelButton_Click");
                await Until(() => !bridge.IsRunning && Control<Button>(window, comic ? "ComicStartButton" : "StartButton").IsEnabled);
            }
        }
        finally { await bridge.StopAsync(TimeSpan.FromMilliseconds(100)); CloseFixtureWindow(window); }
    }

    private static async Task WindowComicIncompleteStatus()
    {
        var window = new MainWindow();
        try
        {
            Control<TextBox>(window, "ComicIdBox").Text = "9001";
            Invoke(window, "ComicStartButton_Click");
            await Until(() => Control<Button>(window, "ComicStartButton").IsEnabled);
            var status = Control<TextBlock>(window, "ComicStatusText").Text;
            Check(status.Contains("缺失 1 章") && status.Contains("1"), "Comic final status discarded the failure/missing-content detail: " + status);
            Check(!status.Contains("全部完成"), "Comic failure was presented as success.");
        }
        finally { CloseFixtureWindow(window); }
    }

    private static async Task SearchCrashIsReported()
    {
        foreach (var comic in new[] { false, true })
        {
            var bridge = new DownloaderBridge();
            try
            {
                if (comic) await bridge.ResolveComicAsync("test");
                else await bridge.ResolveAsync("test");
                throw new Exception("Search crash was silently treated as an empty result.");
            }
            catch (InvalidOperationException ex)
            {
                Check(ex.Message.Contains("7") && ex.Message.Contains("SEARCH_FATAL_TEST_ERROR"),
                      "The error must retain the worker exit code and stderr.");
            }
        }
        Console.WriteLine("PASS: novel/comic search crashes report exit code and stderr");
    }
}
