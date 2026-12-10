using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using static DroboDashboardReborn.JsonHelpers;

namespace DroboDashboardReborn;

/// <summary>
/// Drobo Dashboard REBORN — native Windows client.
///
/// This app knows nothing about the Drobo protocol. It talks only to the local
/// agent's JSON API (the same API the web dashboard uses), so all the Drobo
/// logic stays in one place.
///
/// The front page is a device picker (LandingRoot): it asks the agent what
/// Drobos it can see on the network (/api/discover) and lets you click the
/// one you want, instead of asking you to know an agent URL and paste in a
/// token. Once connected, DashboardRoot (the tabs and the device header)
/// takes over, and polls /api/status on a timer exactly as before.
///
/// DriveRow/AlertRow/ShareRow/DiscoveredDeviceRow (the row view-models) and
/// the small JSON helpers (GetStringOr/GetInt64OrZero/GetDoubleOrZero/IsTrue
/// and the FormatBytes formatter) live in their own files -- see DriveRow.cs,
/// AlertRow.cs, ShareRow.cs, DiscoveredDeviceRow.cs and JsonHelpers.cs -- so
/// this file doesn't become the one place every future tab has to fight
/// over.
/// </summary>
public partial class MainWindow : Window
{
    /// <summary>How long one request to the local agent may take before it is
    /// reported as unreachable. A status tick makes up to four requests in a
    /// row (status, alerts twice, shares), so one tick can take up to four
    /// times this. Writes wait longer: see
    /// WriteOutcomes.AgentWriteTimeoutSeconds.</summary>
    private const int AgentRequestTimeoutSeconds = 8;

    /// <summary>How long the picker's search (/api/discover) may take. When
    /// mDNS does not find the Drobo the agent also searches this PC's own
    /// networks, so the answer can take up to about 40 seconds at worst --
    /// about 5 for mDNS, up to 8 to read what it names and up to 23 for that
    /// search add up to 36, and the picker's caption rounds up --
    /// which a read's 8 seconds would cut off as "is the agent running?"
    /// (since 2026-12-02).</summary>
    private const int AgentSearchTimeoutSeconds = 45;

    /// <summary>How often the Status tab re-reads /api/status. The footer's
    /// "polling every 10s" and several comments say 10s too.</summary>
    private const int StatusPollIntervalSeconds = 10;

    private readonly HttpClient _agentHttpClient = new() { Timeout = TimeSpan.FromSeconds(AgentRequestTimeoutSeconds) };

    /// <summary>The client for writes -- configuration, share create and
    /// delete, DroboApps Start/Stop -- whose answer can take the agent far
    /// longer than a read's 8 seconds; see PostWriteJson.</summary>
    private readonly HttpClient _agentWriteHttpClient = new() { Timeout = TimeSpan.FromSeconds(WriteOutcomes.AgentWriteTimeoutSeconds) };

    /// <summary>The client for the picker's search alone; see
    /// AgentSearchTimeoutSeconds. A typed address's check
    /// (/api/discover?host=) runs no search, so it keeps the read client.</summary>
    private readonly HttpClient _agentSearchHttpClient = new() { Timeout = TimeSpan.FromSeconds(AgentSearchTimeoutSeconds) };
    private readonly DispatcherTimer _statusPollTimer = new() { Interval = TimeSpan.FromSeconds(StatusPollIntervalSeconds) };
    private readonly ObservableCollection<DriveRow> _bays = new();
    private readonly ObservableCollection<VolumeRow> _volumes = new();
    private readonly ObservableCollection<AlertRow> _alerts = new();
    private readonly ObservableCollection<AlertRow> _resolvedAlerts = new();
    private readonly ObservableCollection<ShareRow> _shares = new();
    private readonly ObservableCollection<DiscoveredDeviceRow> _devices = new();
    private readonly ObservableCollection<DroboSettings.ManualDevice> _manualDevices = new();
    private readonly ObservableCollection<DroboAppRow> _droboApps = new();
    private readonly ObservableCollection<EventLogRow> _eventLog = new();
    private readonly ObservableCollection<StatusTokenText.TokenListing> _statusTokens = new();

    // The guest-logon explanation from the last /api/shares response, kept
    // around so a Connect-as dialog opened later (or an ERROR_ACCESS_DENIED
    // from Windows) can reuse the same wording instead of inventing new text.
    private string? _lastGuestAdviceDetail;

    // The Drobo remembered from a previous launch (see DroboSettings), and
    // whether we've already acted on it this run. One-shot on purpose: only
    // the *first* search after startup should auto-connect. A manual "Change
    // Drobo" later in the same session must land on the picker and stay
    // there until the user clicks something -- it would be exactly the
    // "steals focus / does things on its own" behaviour the maintainer is
    // already unhappy about if it kept redirecting itself back.
    private DroboSettings.RememberedDevice? _rememberedDevice;

    /// <summary>Decides which alerts earn a desktop notification. Long-lived,
    /// because its whole job depends on remembering what it has already seen.</summary>
    private readonly AlertNotifier _alertNotifier = new();

    /// <summary>
    /// Bumped every time we leave a Drobo or start a fresh device search.
    ///
    /// An `await` is a place where the user can act. Both bugs this fixes are
    /// the same shape: work started before the user changed their mind lands
    /// afterwards and stamps a stale result over the new state. WPF gives no
    /// automatic protection here -- the continuation just runs.
    ///
    /// So async work captures this counter before its first await and checks
    /// it after: if it moved, the world changed underneath and the result is
    /// thrown away rather than rendered. Cheaper and far easier to reason
    /// about than cancellation tokens threaded through every call.
    /// </summary>
    private int _generation;

    /// <summary>
    /// True while a status tick's requests are out. A DispatcherTimer fires
    /// on time whether or not the last handler finished, and one tick can
    /// take up to four times AgentRequestTimeoutSeconds (32 s) against an
    /// agent that does not answer, so without this, ticks piled up on each
    /// other every 10 s. See PollStatusOnce.
    /// </summary>
    private bool _statusPollInFlight;

    /// <summary>
    /// The config.json the token in the box was read from, and the token as
    /// it was read, so a refusal can name the file (see
    /// AgentTokenMessage.Rejected). Both null until a file supplies a token.
    /// The token is kept beside the path because the box can be typed over:
    /// once it no longer matches, the file is not where the token came from.
    /// </summary>
    private string? _agentTokenSourcePath;
    private string? _agentTokenReadFromFile;

    /// <summary>The notification switches shown on the Settings panel,
    /// generated from AlertNotifier.Categories.</summary>
    private readonly ObservableCollection<NotificationCategoryRow> _notificationRows = new();
    private bool _autoConnectAttempted;
    // True while a row's Connect waits for the agent's answer to
    // POST /api/drobo/select, which can take several seconds; see
    // ShowPickerBusy.
    private bool _selectInProgress;

    // Whether /api/discover gets called at all. Persisted (see DroboSettings),
    // default ON. When off, SearchForDevices skips the network call entirely
    // and only ever shows _manualDevices.
    private bool _autoDiscoveryEnabled = true;

    // Guards against AutoDiscoveryCheck_Changed re-saving/re-searching while
    // the constructor is still setting AutoDiscoveryCheck.IsChecked from the
    // settings file -- that assignment fires Checked/Unchecked same as a
    // click would, and startup already searches on its own via
    // StartupSearchOrPrompt.
    private bool _settingsLoaded;

    // The tray icon (see TrayIconManager) -- owns its own NotifyIcon and
    // disposes it when the window actually closes. Nullable only because
    // it's assigned in the constructor after InitializeComponent, not
    // because it's ever expected to be missing afterwards.
    private TrayIconManager? _trayIcon;

    // Device name + overall health as of the last successful RenderStatus(), kept
    // around so RefreshStatus() can hand the tray icon a tooltip/badge update
    // without re-fetching anything -- it already has this from the same
    // /api/status response.
    private string _lastDeviceName = "Drobo";
    private string _lastOverallState = "unknown";

    /// <summary>Which driver the agent is running ("drobo5n", "mock"), from the
    /// latest status reading. Decides whether a share login goes to Windows or
    /// to the simulator.</summary>
    private string _lastDriverName = "";

    /// <summary>
    /// The serial of the Drobo this window shows, from the latest status
    /// reading that named one. Sent as "esa_id" with the changes that are not
    /// made from a share list (Identify, brightness, spin-down, DroboApps), so
    /// the agent refuses one made here after it has switched to another Drobo
    /// (409, nothing sent) instead of applying it there. See
    /// NoticeWhichDrobo.
    /// </summary>
    private string _shownEsaId = "";

    /// <summary>The serial the Shares tab's list was read from, from its
    /// /api/shares answer. Share create and delete are made against that
    /// list, so they carry it.</summary>
    private string _sharesEsaId = "";

    /// <summary>The serial the share-access card's boxes were filled from
    /// (see LoadAccessChoices), which a share-access change carries.</summary>
    private string _accessChoicesEsaId = "";

    private bool IsSimulator =>
        string.Equals(_lastDriverName, "mock", StringComparison.OrdinalIgnoreCase);

    /// <summary>
    /// Shares "connected" on the simulated Drobo, by UNC path, with the drive
    /// letter chosen (null for none).
    ///
    /// Windows cannot hold these: the simulator's shares point at an address
    /// with no file server behind it. So the simulator checks the login
    /// (POST /api/mock/sign-in, account admin / admin) and this app remembers
    /// the result, which lets the Shares tab show connected and disconnected
    /// states without hardware. Nothing here is ever given to Windows: no
    /// drive is mapped, and no login is saved to Credential Manager, where a
    /// pretend login for a pretend address could shadow a real one.
    /// </summary>
    private readonly Dictionary<string, string?> _simulatedConnections = new(StringComparer.OrdinalIgnoreCase);

    // Severity sort order, worst first. A Dictionary lookup (not a default-0
    // fallback on a missing key) so an unrecognized severity sorts last
    // instead of accidentally tying with "critical". This bit the app once
    // before (rank[x] || 3 in the old web dashboard, where rank 0 -- the most
    // critical -- was falsy and sorted last) -- don't reintroduce that here.
    private static readonly Dictionary<string, int> SeverityRank = new()
    {
        ["critical"] = 0,
        ["warning"] = 1,
        ["info"] = 2,
    };

    // brushes reused across refreshes
    private static readonly Brush OkBrush       = BrushFromHex("#46C07A");
    private static readonly Brush WarningBrush  = BrushFromHex("#E9A83C");
    private static readonly Brush FailedBrush   = BrushFromHex("#E2564B");
    private static readonly Brush UnknownBrush  = BrushFromHex("#8B93A1");
    private static readonly Brush AccentBrush   = BrushFromHex("#2C7BC4");
    private static readonly Brush MutedBrush    = BrushFromHex("#6B7683");

    /// <summary>
    /// Builds the window in an order that matters. Sizing runs before the
    /// window is first shown, so it opens at its computed size rather than
    /// jumping. The saved settings are loaded with <c>_settingsLoaded</c>
    /// still false, because setting a checkbox from the file fires the same
    /// Changed handler a click does, and those handlers must not re-save the
    /// value or start a second search on top of StartupSearchOrPrompt. The
    /// splash closes on ContentRendered, the first moment there is something
    /// painted behind it.
    /// </summary>
    public MainWindow()
    {
        InitializeComponent();
        ApplyStartupSizing();
        RefuseToBePinnedOnTop();

        _trayIcon = new TrayIconManager(this);
        Closed += (_, _) => _trayIcon?.Dispose();

        Bays.ItemsSource = _bays;
        Volumes.ItemsSource = _volumes;
        ActiveAlertsList.ItemsSource = _alerts;
        ResolvedAlertsList.ItemsSource = _resolvedAlerts;
        Shares.ItemsSource = _shares;
        DiscoveredDevices.ItemsSource = _devices;
        ManualDevicesList.ItemsSource = _manualDevices;
        DroboAppsList.ItemsSource = _droboApps;
        EventLogList.ItemsSource = _eventLog;
        StatusTokensList.ItemsSource = _statusTokens;
        KeepStatusTokenCopiesPrivate();
        PutStatusTokenAwayWhenHidden();

        _statusPollTimer.Tick += async (_, _) => await PollStatusOnce();

        // Hooked before the token is filled in below, so app.log and the
        // error dialog can remove it from anything they write (AppErrorLog).
        Token.PasswordChanged += (_, _) => AppErrorLog.RememberAgentToken(Token.Password);
        TryAutoFillFromAgentConfig();

        var settings = DroboSettings.LoadAll();
        _rememberedDevice = settings.Remembered;
        foreach (var manualDevice in settings.ManualDevices) _manualDevices.Add(manualDevice);
        _autoDiscoveryEnabled = settings.AutoDiscoveryEnabled;
        AutoDiscoveryCheck.IsChecked = _autoDiscoveryEnabled;
        PrefCloseToTray.IsChecked = settings.CloseToTrayEnabled;
        LoadNotificationSettings(settings);
        _settingsLoaded = true;

        UpdateForgetLinkVisibility();
        UpdateManualDevicesEmptyState();
        // The splash goes when this window has actually PAINTED, not when the
        // constructor returns. ContentRendered is the first moment there is
        // something real behind it -- closing any earlier swaps the splash for
        // a blank rectangle, which looks worse than no splash at all.
        ContentRendered += (_, _) =>
        {
            App.Splash?.Dismiss();
            App.Splash = null;
        };

        App.Splash?.ReportStatus("Looking for your Drobo on the network...");
        _ = StartupSearchOrPrompt();

        // Tools tab: the app's own version doesn't depend on being connected
        // to anything, so it's shown immediately -- this is otherwise the
        // only place the app displays it at all, which makes a support
        // question ("what version are you on?") unanswerable without this.
        InitToolsTab();
    }

    // ---------------------------------------------------------------
    // Never sit on top of other windows
    // ---------------------------------------------------------------

    // Dark title bar. The attribute number moved between Windows 10 builds:
    // 19 in the 1809 era, 20 from 20H1 on. Both are declared and both are
    // tried -- see UseDarkTitleBar.
    private const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
    private const int DWMWA_USE_IMMERSIVE_DARK_MODE_PRE_20H1 = 19;

    [System.Runtime.InteropServices.DllImport("dwmapi.dll", PreserveSig = true)]
    private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after,
                                            int x, int y, int cx, int cy, uint flags);

    private static readonly IntPtr HWND_NOTOPMOST = new(-2);
    private const uint SWP_NOSIZE = 0x0001, SWP_NOMOVE = 0x0002, SWP_NOACTIVATE = 0x0010;

    private const int WM_WINDOWPOSCHANGING = 0x0046;
    private static readonly IntPtr HWND_TOPMOST = new(-1);

    [StructLayout(LayoutKind.Sequential)]
    private struct WINDOWPOS
    {
        public IntPtr hwnd, hwndInsertAfter;
        public int x, y, cx, cy;
        public uint flags;
    }

    /// <summary>
    /// Actively push this window out of the always-on-top band, and keep
    /// pushing whenever it is shown or activated.
    /// </summary>
    /// <remarks>
    /// <para>
    /// Topmost="False" in XAML is not enough on its own. It sets the style
    /// when the window is created, but any other program on the machine can
    /// call SetWindowPos(HWND_TOPMOST) on our handle afterwards and pin us
    /// there -- screen-capture tools, recorders and automation harnesses do
    /// this routinely to get a clean shot, and they do not always put it back.
    /// From the user's side that is indistinguishable from an application
    /// that rudely forces itself in front of everything else.
    /// </para>
    /// <para>
    /// So we do not merely decline to be topmost; we assert it. SWP_NOACTIVATE
    /// matters here: it re-orders the window without stealing focus, which
    /// would be its own version of the same rudeness.
    /// </para>
    /// </remarks>
    private void RefuseToBePinnedOnTop()
    {
        Topmost = false;

        SourceInitialized += (_, _) =>
        {
            UnpinFromTopmost();
            UseDarkTitleBar();

            // Catch the pin at the moment it is attempted. When any process
            // calls SetWindowPos(us, HWND_TOPMOST), Windows sends us this
            // message first with hwndInsertAfter set to HWND_TOPMOST -- so we
            // rewrite it back to HWND_NOTOPMOST before it takes effect. This
            // is what actually stops it; the event handlers below only fire
            // after the fact, and a capture tool can pin us without ever
            // activating or resizing the window.
            var hwndSource = System.Windows.Interop.HwndSource.FromHwnd(
                new System.Windows.Interop.WindowInteropHelper(this).Handle);
            hwndSource?.AddHook(RewriteTopmostInsertAfter);
        };

        Activated += (_, _) => UnpinFromTopmost();
        StateChanged += (_, _) => UnpinFromTopmost();

        StartTopmostWatchdog();
    }

    /// <summary>Drops the window out of the topmost band without activating it
    /// -- SWP_NOACTIVATE, so putting it back never steals focus. Does nothing
    /// before the window has a handle.</summary>
    private void UnpinFromTopmost()
    {
        Topmost = false;
        var windowHandle = new System.Windows.Interop.WindowInteropHelper(this).Handle;
        if (windowHandle != IntPtr.Zero)
            SetWindowPos(windowHandle, HWND_NOTOPMOST, 0, 0, 0, 0,
                         SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE);
    }

    /// <summary>
    /// The window-procedure hook behind RefuseToBePinnedOnTop: a
    /// WM_WINDOWPOSCHANGING that would put this window into the topmost band
    /// has its hwndInsertAfter rewritten to HWND_NOTOPMOST before Windows acts
    /// on it. Every other message passes through untouched, and none is
    /// marked handled.
    /// </summary>
    private static IntPtr RewriteTopmostInsertAfter(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (msg != WM_WINDOWPOSCHANGING) return IntPtr.Zero;

        var pos = Marshal.PtrToStructure<WINDOWPOS>(lParam);
        if (pos.hwndInsertAfter != HWND_TOPMOST) return IntPtr.Zero;

        pos.hwndInsertAfter = HWND_NOTOPMOST;
        Marshal.StructureToPtr(pos, lParam, false);
        return IntPtr.Zero;
    }

    /// <summary>
    /// Ask Windows to draw this window's title bar dark, so the one strip
    /// of chrome WPF does not paint stops being a bright white band above
    /// an otherwise dark application.
    ///
    /// WPF has no property for this: the title bar belongs to the desktop
    /// window manager, not to WPF, so it has to be asked directly through
    /// DwmSetWindowAttribute.
    ///
    /// The attribute NUMBER changed during Windows 10's life -- it was 19
    /// in the 1809-era builds and became 20 from 20H1 onwards. Rather than
    /// detect the build, both are attempted: passing an attribute a given
    /// build does not recognise simply returns a failure code and changes
    /// nothing, so trying the wrong one is harmless.
    ///
    /// Entirely cosmetic and entirely optional. Any failure is swallowed:
    /// on a Windows version that does not support it the title bar stays
    /// light, which is exactly how the app looked before, and is not worth
    /// a crash or even a log line.
    /// </summary>
    private void UseDarkTitleBar()
    {
        try
        {
            var handle = new System.Windows.Interop.WindowInteropHelper(this).Handle;
            if (handle == IntPtr.Zero) return;
            SetDarkModeAttribute(handle);
        }
        catch (DllNotFoundException)
        {
            // No dwmapi.dll. Not a Windows this app can theme, and not a
            // reason to fail to start.
        }
        catch (EntryPointNotFoundException)
        {
        }
    }

    /// <summary>Tries the current attribute number, then the pre-20H1 one,
    /// stopping at the first that takes. A DLL or entry point that is missing
    /// throws to UseDarkTitleBar, which swallows it.</summary>
    private static void SetDarkModeAttribute(IntPtr handle)
    {
        int darkModeEnabled = 1;
        foreach (int attribute in new[] { DWMWA_USE_IMMERSIVE_DARK_MODE,
                                          DWMWA_USE_IMMERSIVE_DARK_MODE_PRE_20H1 })
        {
            if (DwmSetWindowAttribute(handle, attribute, ref darkModeEnabled, sizeof(int)) == 0)
                return;   // took effect; no need to try the older number
        }
    }

    /// <summary>
    /// Backstop. The hook above catches the ordinary route, but this has
    /// now bitten the maintainer twice, so it gets belt and braces: a cheap
    /// check that puts us back where we belong if anything slips through.
    /// </summary>
    private void StartTopmostWatchdog()
    {
        var watchdog = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(TopmostWatchdogIntervalMilliseconds) };
        watchdog.Tick += (_, _) =>
        {
            var windowHandle = new System.Windows.Interop.WindowInteropHelper(this).Handle;
            if (windowHandle != IntPtr.Zero && (GetWindowLong(windowHandle, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0)
                UnpinFromTopmost();
        };
        watchdog.Start();
    }

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern int GetWindowLong(IntPtr hWnd, int nIndex);

    private const int GWL_EXSTYLE = -20;
    private const int WS_EX_TOPMOST = 0x0008;

    /// <summary>How often the backstop checks whether something has pinned the
    /// window on top anyway. Half a second is short enough that a pin never
    /// lingers visibly, and the check is one cheap style read.</summary>
    private const int TopmostWatchdogIntervalMilliseconds = 500;

    // ---------------------------------------------------------------
    // Window sizing -- computed from the current monitor, not a fixed pixel size
    // ---------------------------------------------------------------

    /// <summary>
    /// A hardcoded 900x720 window can dwarf a laptop screen (or look tiny on
    /// a 4K one). Instead, size relative to SystemParameters.WorkArea -- the
    /// screen minus the taskbar, so the window can never land partly behind
    /// it -- and cap Maximize at 75% of that area (the maintainer's revised ask;
    /// the first pass used 50%, which read as too cramped once the drive-bay
    /// rows got their extra columns).
    ///
    /// Must run before the window is shown (it does -- the constructor runs
    /// before Application.Run displays it), and after InitializeComponent so
    /// MinWidth/MinHeight from XAML are already in place to clamp against.
    /// </summary>
    private void ApplyStartupSizing()
    {
        var work = SystemParameters.WorkArea;

        // Guard against a pathologically small work area (a tiny remote
        // desktop session, say): the max must never end up below the
        // minimum, or the window couldn't render at a self-consistent size.
        MaxWidth = Math.Max(work.Width * 0.75, MinWidth);
        MaxHeight = Math.Max(work.Height * 0.75, MinHeight);

        // Start smaller than the max -- about 65% of the work area -- so
        // there's real headroom to drag the window bigger, rather than
        // opening already at the cap. Clamped between the minimum and the
        // max above so it's never contradictory on an unusual screen.
        Width = Math.Clamp(work.Width * 0.65, MinWidth, MaxWidth);
        Height = Math.Clamp(work.Height * 0.65, MinHeight, MaxHeight);
    }

    // ---------------------------------------------------------------
    // Agent token auto-fill
    // ---------------------------------------------------------------

    /// <summary>
    /// Fill in the agent's token from its config.json so the app can go
    /// straight to searching instead of asking the user to copy a token in --
    /// but only when the agent URL is loopback, since a config.json found on
    /// THIS machine has nothing to do with an agent running somewhere else.
    ///
    /// Fails silently -- if it isn't found the field simply stays blank and
    /// StartupSearchOrPrompt falls back to showing the token box.
    /// </summary>
    private void TryAutoFillFromAgentConfig()
    {
        if (!IsLoopback(AgentUrl.Text)) return;

        foreach (var path in CandidateConfigPaths())
        {
            if (TryApplyAgentConfigFile(path)) return;
        }
    }

    /// <summary>
    /// Fills the agent URL (if blank) and token from one candidate config.json.
    /// Returns true once a file with an "agent" block has been used, so the
    /// search stops at the first real config; false for a missing, unreadable
    /// or malformed file, so the next candidate gets its turn.
    /// </summary>
    private bool TryApplyAgentConfigFile(string path)
    {
        try
        {
            if (!File.Exists(path)) return false;

            using var doc = JsonDocument.Parse(File.ReadAllText(path));
            if (!doc.RootElement.TryGetProperty("agent", out var agent)) return false;

            // A number or text, as the agent itself accepts -- see GetPortOr.
            var port = GetPortOr(agent, "port", 7420);

            if (string.IsNullOrWhiteSpace(AgentUrl.Text))
                AgentUrl.Text = $"http://127.0.0.1:{port}";

            var token = ReadAgentToken(agent);
            if (!string.IsNullOrEmpty(token))
            {
                Token.Password = token;
                _agentTokenSourcePath = path;
                _agentTokenReadFromFile = token;
            }
            return true;
        }
        catch
        {
            // Unreadable or malformed config is not worth interrupting
            // startup for -- fall through and let the next candidate try.
            return false;
        }
    }

    /// <summary>The "token" string in a config.json's "agent" block, or null
    /// when it is missing or not a string.</summary>
    private static string? ReadAgentToken(JsonElement agent) =>
        agent.TryGetProperty("token", out var tokenElement) && tokenElement.ValueKind == JsonValueKind.String
            ? tokenElement.GetString() : null;

    /// <summary>
    /// After the agent refused the token: reads it again from the same
    /// config files, by the same rules as at start-up (the launcher's
    /// --agent-config still wins outright and is still the only file
    /// looked at), and says whether the token changed.
    ///
    /// Why: until 2026-11-25 "START DROBO DASHBOARD.bat" started this app
    /// before the agent. On a fresh checkout there was no agent\config.json
    /// yet when the app looked for it; the agent wrote one, with a new
    /// token, a moment later, and every request was then refused until the
    /// app was restarted (found on the maintainer's PC that day). The
    /// launcher now starts the agent first and waits for it, but the
    /// re-read is still worth having: an agent can still write its first
    /// config.json after this app has started -- one the launcher gave up
    /// waiting for, or one started by hand a moment later.
    /// </summary>
    private bool TryRereadAgentToken()
    {
        var tokenBefore = Token.Password;
        TryAutoFillFromAgentConfig();
        return !string.Equals(Token.Password, tokenBefore, StringComparison.Ordinal);
    }

    /// <summary>
    /// A GET to the agent, sent once more if it was refused and re-reading
    /// the config file found a different token. Once, and only on a change:
    /// a token that is simply wrong must not be retried in a loop, and an
    /// unchanged one would only be refused again. The caller owns the
    /// response it gets back. <paramref name="client"/> is the read client
    /// unless the caller needs a longer wait (the picker's search).
    /// </summary>
    private async Task<HttpResponseMessage> GetFromAgentRereadingTokenOnce(string path, HttpClient? client = null)
    {
        var response = await SendAgentGet(path, client);
        if (response.StatusCode != HttpStatusCode.Unauthorized || !TryRereadAgentToken()) return response;
        response.Dispose();
        return await SendAgentGet(path, client);
    }

    /// <summary>One GET to the agent with the token in the box now, on
    /// <paramref name="client"/>, or the read client when none is given.</summary>
    private async Task<HttpResponseMessage> SendAgentGet(string path, HttpClient? client = null)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + path);
        request.Headers.Add("X-Agent-Token", Token.Password);
        return await (client ?? _agentHttpClient).SendAsync(request);
    }

    /// <summary>
    /// The refusal to show when the agent will not take the token, naming
    /// the file the token came from when it did come from one. The user's
    /// own folders are written as %LOCALAPPDATA%, %OneDriveCommercial%,
    /// %OneDrive% or %USERPROFILE%, so neither the Windows user name nor a
    /// work OneDrive's organisation name reaches the screen or any report
    /// it is pasted into.
    /// </summary>
    private string DescribeTokenRefusal()
    {
        string? tokenSource = null;
        if (_agentTokenSourcePath is not null
            && string.Equals(_agentTokenReadFromFile, Token.Password, StringComparison.Ordinal))
        {
            tokenSource = AgentTokenMessage.ShortenForDisplay(
                _agentTokenSourcePath,
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
                Environment.GetEnvironmentVariable("OneDriveCommercial"),
                Environment.GetEnvironmentVariable("OneDrive"));
        }
        return AgentTokenMessage.Rejected(BaseUrl, tokenSource, string.IsNullOrWhiteSpace(Token.Password));
    }

    /// <summary>
    /// Where a saved agent token might live, checked in order. The
    /// LOCALAPPDATA path is where THIS app would ever save its own settings
    /// (never into the repo -- see the constraint on credentials); the
    /// agent/config.json walk-up covers the dev-tree / side-by-side layout
    /// where the agent and this app live in the same checkout.
    /// </summary>
    private static IEnumerable<string> CandidateConfigPaths()
    {
        // A launcher that names the config wins outright, and is the ONLY
        // candidate. Falling back to the others when it is missing would
        // quietly pick up a different agent's token, which is the exact bug
        // this override exists to fix. See App.AgentConfigOverride.
        if (!string.IsNullOrWhiteSpace(App.AgentConfigOverride))
        {
            yield return App.AgentConfigOverride!;
            yield break;
        }

        var localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (!string.IsNullOrEmpty(localAppData))
            yield return Path.Combine(localAppData, "DroboDashboardReborn", "config.json");

        // Walk up from the executable: dist/ -> windows/ -> repo root, then
        // down into agent/. Covers running from dist, from bin/, and in place.
        var here = AppContext.BaseDirectory;
        var directory = new DirectoryInfo(here);
        for (var levelsUp = 0; levelsUp < 6 && directory is not null; levelsUp++, directory = directory.Parent)
            yield return Path.Combine(directory.FullName, "agent", "config.json");
    }

    /// <summary>Whether <paramref name="url"/> names this machine. Only then
    /// can a config.json found here belong to the agent it points at.</summary>
    private static bool IsLoopback(string url) =>
        Uri.TryCreate(url, UriKind.Absolute, out var uri) &&
        (string.Equals(uri.Host, "127.0.0.1", StringComparison.Ordinal) ||
         string.Equals(uri.Host, "localhost", StringComparison.OrdinalIgnoreCase));

    private static SolidColorBrush BrushFromHex(string hex) =>
        new((Color)ColorConverter.ConvertFromString(hex));

    private string BaseUrl => AgentUrl.Text.TrimEnd('/');

    // ---------------------------------------------------------------
    // Landing page: pick a Drobo, or fall back to entering an address
    // ---------------------------------------------------------------

    /// <summary>
    /// Decides how the landing page starts: straight into searching if we
    /// already have a token (the common case, once autofill worked), or with
    /// the token box opened and explained if we don't.
    /// </summary>
    private async Task StartupSearchOrPrompt()
    {
        bool ready = IsLoopback(AgentUrl.Text) && !string.IsNullOrWhiteSpace(Token.Password);
        if (ready)
        {
            await SearchForDevices();
        }
        else
        {
            SetConnectionSettingsExpanded(true);
            TokenHelp.Visibility = Visibility.Visible;
            LandingSub.Text = "Enter your agent token below, then we'll search for it.";
        }
    }

    private async void RefreshBtn_Click(object sender, RoutedEventArgs e) => await SearchForDevices();

    /// <summary>
    /// Asks the agent what Drobos it can see (/api/discover). This is the
    /// agent's own mDNS search plus the one it's already talking to, and,
    /// when those do not hold the Drobo, the agent's search of this PC's own
    /// networks. It takes a few seconds, up to about 40 seconds when that
    /// search runs (hence its own client, AgentSearchTimeoutSeconds), and is
    /// cached briefly agent-side, so calling this again from Refresh is
    /// cheap.
    ///
    /// When auto-discovery is turned off (see AutoDiscoveryCheck_Changed),
    /// this never calls the agent at all -- the picker shows only whatever
    /// is in _manualDevices, all necessarily unverified, since nothing asked
    /// the network about them.
    /// </summary>
    private async Task SearchForDevices()
    {
        // Four callers can start a search, and nothing stopped two running at
        // once. The damaging order is: a slow discover is in flight, the user
        // unticks auto-discovery, the fast manual-only pass renders and sets
        // the caption "Showing manually added Drobos only" -- and then the old
        // discover lands and fills the list with network-found Drobos beneath
        // that caption. The screen would then assert something the app did not
        // do on this pass.
        //
        // Bumping the generation means the earlier search discards its own
        // result instead of overwriting the newer one. Toggling the setting
        // also counts as a change of world, which is why the bump is here at
        // the top rather than only in ChangeDrobo_Click.
        int generation = ++_generation;

        if (!_autoDiscoveryEnabled)
        {
            await ShowManualDevicesOnly(generation);
            return;
        }

        LandingSub.Text = "Pick the one you want to open.";
        SetSearching(true);
        try
        {
            using var response = await GetFromAgentRereadingTokenOnce("/api/discover", _agentSearchHttpClient);
            // A newer search started while this request was out: its answer,
            // a token refusal included, is about a search nobody is waiting
            // for. Until 2026-11-02 a refusal or failure here still reached
            // ShowDiscoverError, which empties the picker -- the newer
            // search's list with it.
            if (generation != _generation) return;

            if (response.StatusCode == HttpStatusCode.Unauthorized)
            {
                // The same refusal the status path shows, naming the file
                // and a second agent on the port: this picker is the first
                // screen a tester sees, and until 2026-11-25 it said only
                // "Enter the right one below."
                ShowDiscoverError(DescribeTokenRefusal());
                SetConnectionSettingsExpanded(true);
                TokenHelp.Visibility = Visibility.Visible;
                return;
            }
            response.EnsureSuccessStatusCode();

            var json = await response.Content.ReadAsStringAsync();
            var discovered = JsonDocument.Parse(json).RootElement;
            var probed = await ProbeManualDevices();
            // A newer search (or a Drobo switch) started while this one was in
            // the air. Its result is already on screen; ours is stale by
            // definition, so it is dropped rather than painted over the top.
            if (generation != _generation) return;
            RenderDevices(discovered, probed);
            await MaybeAutoConnectToRememberedDevice();
        }
        catch (Exception ex)
        {
            if (generation != _generation) return;   // superseded: see above
            ShowDiscoverError("Could not search the network. Is the agent running?  (" + ex.Message + ")");
        }
        finally
        {
            // Only the CURRENT search may clear the searching state. An older
            // one finishing late would otherwise re-enable Refresh and hide
            // the "Searching..." panel while the newer search is still going,
            // making a running search look finished.
            if (generation == _generation) SetSearching(false);
        }
    }

    /// <summary>
    /// The search with auto-discovery off: no /api/discover call, only the
    /// manually added addresses. They are still probed -- discovery being
    /// off means "don't broadcast", not "don't look", and the addresses were
    /// typed in precisely so they could be checked directly.
    /// </summary>
    private async Task ShowManualDevicesOnly(int generation)
    {
        LandingSub.Text = "Automatic discovery is off. Showing manually added Drobos only.";
        DiscoverErrorBox.Visibility = Visibility.Collapsed;
        var manualOnly = await ProbeManualDevices();
        if (generation != _generation) return;   // superseded while probing
        RenderDevices(null, manualOnly);
        await MaybeAutoConnectToRememberedDevice();
    }

    /// <summary>
    /// Skips the picker on the *first* search after launch if this is a
    /// Drobo we've connected to before (see DroboSettings). Matched by
    /// esa_id, not host -- a DHCP-reassigned address is still the same
    /// physical Drobo. One-shot: never fires again this run, so a later
    /// manual "Change Drobo" reliably lands on the picker instead of
    /// bouncing straight back to the same device.
    /// </summary>
    private async Task MaybeAutoConnectToRememberedDevice()
    {
        if (_autoConnectAttempted) return;
        _autoConnectAttempted = true;

        if (_rememberedDevice is null) return;

        var match = _devices.FirstOrDefault(d => !string.IsNullOrEmpty(d.EsaId) && d.EsaId == _rememberedDevice.EsaId);
        if (match is null)
        {
            // "Isn't showing up right now" is true and unhelpful. The most
            // common reason a remembered Drobo vanishes from this list is that
            // the PC has joined a different network -- mDNS is multicast, and
            // multicast does not cross a subnet boundary any more than the
            // status connection does. So the empty picker and the unreachable
            // dashboard are usually the same problem, and both deserve the same
            // answer. Asking costs one local API call and no network traffic.
            LandingSub.Text = $"Your usual Drobo ({_rememberedDevice.Name}) isn't showing up right now.";
            var why = await ExplainMissingDevice(_rememberedDevice.Host);
            if (why is not null) LandingSub.Text += "  " + why;
            return;
        }

        // Put back afterwards: when the agent turns the reconnect down, the
        // picker stays with its reason shown, and "Reconnecting…" over it
        // would say something that is no longer happening.
        var landingText = LandingSub.Text;
        LandingSub.Text = $"Reconnecting to {match.Name}…";
        await ConnectAndShowDashboard(match, chosenByPerson: false);
        LandingSub.Text = landingText;
    }

    /// <summary>
    /// Why a remembered Drobo might be missing from the picker, or null if we
    /// have nothing useful to say.
    ///
    /// Answers only the one question the agent can settle locally: is this PC
    /// even on that Drobo's network? Anything else -- powered off, unplugged,
    /// still booting -- is indistinguishable from here, so this stays silent
    /// rather than guessing between them.
    ///
    /// Never throws and never blocks the picker. A missing host, an older
    /// agent without the endpoint, or a Drobo we have only ever reached by
    /// mDNS (so no address was remembered) all come back as null, and the
    /// screen reads exactly as it did before this existed.
    /// </summary>
    private async Task<string?> ExplainMissingDevice(string? host)
    {
        if (string.IsNullOrWhiteSpace(host)) return null;
        try
        {
            var root = await FetchJson("/api/netcheck?host=" + Uri.EscapeDataString(host));
            if (!root.TryGetProperty("hint", out var hint) || hint.ValueKind != JsonValueKind.Object)
                return null;  // same network, or the agent couldn't tell
            var headline = GetStringOr(hint, "headline", "");
            var detail = GetStringOr(hint, "detail", "");
            return headline.Length == 0 ? null : (headline + " " + detail).Trim();
        }
        catch
        {
            return null;
        }
    }

    /// <summary>Shows or hides the "Searching..." state. Refresh is disabled
    /// while a search runs so a second click cannot start a parallel
    /// one.</summary>
    private void SetSearching(bool searching)
    {
        SearchingPanel.Visibility = searching ? Visibility.Visible : Visibility.Collapsed;
        RefreshBtn.IsEnabled = !searching;
        RefreshBtn.Content = searching ? "Searching…" : "Refresh";
        if (searching) DiscoverErrorBox.Visibility = Visibility.Collapsed;
    }

    /// <summary>Shows why the search failed, and empties the picker: rows
    /// from an earlier search would otherwise sit under the error looking
    /// current.</summary>
    private void ShowDiscoverError(string message)
    {
        DiscoverErrorText.Text = message;
        DiscoverErrorBox.Visibility = Visibility.Visible;
        EmptyStateBox.Visibility = Visibility.Collapsed;
        _devices.Clear();
    }

    /// <summary>
    /// Builds the picker list from the agent's /api/discover response (null
    /// when auto-discovery is off, meaning skip it entirely), plus any
    /// manually-added addresses that answered when probed, plus whatever is
    /// left in _manualDevices.
    ///
    /// A manual entry confirmed by either route gets tagged "MANUALLY ADDED"
    /// rather than duplicated. One that answered nothing still gets a row --
    /// a Drobo that is simply switched off should not vanish from the list --
    /// but an honest "NOT VERIFIED" badge, which now means what it says:
    /// we asked that address directly, this pass, and nothing answered.
    /// It used to mean only that automatic discovery hadn't happened to find
    /// it, which was a much weaker claim wearing the same words.
    /// </summary>
    private void RenderDevices(JsonElement? discoverRoot, List<JsonElement>? probedManual = null)
    {
        DiscoverErrorBox.Visibility = Visibility.Collapsed;

        var rows = new List<DiscoveredDeviceRow>();
        var manualMatched = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        foreach (var device in MergeProbedDevices(discoverRoot, probedManual))
            rows.Add(BuildDiscoveredRow(device, manualMatched));

        // Any manual address that answered nothing this pass. Still listed --
        // a Drobo that is switched off or unplugged should not disappear from
        // your own list -- but labelled for what it is.
        foreach (var manualDevice in _manualDevices)
        {
            if (manualMatched.Contains(manualDevice.Host)) continue;
            rows.Add(BuildUnverifiedManualRow(manualDevice));
        }

        _devices.Clear();
        foreach (var row in rows) _devices.Add(row);

        UpdateDevicesEmptyState(rows.Count);
    }

    /// <summary>
    /// The devices /api/discover reported, followed by any probed manual
    /// address it did not. The probed ones are merged in as though
    /// discovered, because in every sense that matters they were: the agent
    /// connected and read the device's own greeting. Only how we knew where
    /// to look differed. Anything the browse already reported is skipped so
    /// a Drobo found both ways gets one row.
    /// </summary>
    private static List<JsonElement> MergeProbedDevices(JsonElement? discoverRoot, List<JsonElement>? probedManual)
    {
        var devices = new List<JsonElement>();
        if (discoverRoot is { } root && root.TryGetProperty("devices", out var devicesArray) && devicesArray.ValueKind == JsonValueKind.Array)
            devices.AddRange(devicesArray.EnumerateArray());
        foreach (var device in probedManual ?? new List<JsonElement>())
        {
            var host = GetStringOr(device, "host", "");
            if (!devices.Any(other => string.Equals(GetStringOr(other, "host", ""), host, StringComparison.OrdinalIgnoreCase)))
                devices.Add(device);
        }
        return devices;
    }

    /// <summary>One picker row for a device that answered. A host that is
    /// also in the manual list is tagged MANUALLY ADDED rather than listed
    /// twice, and recorded in <paramref name="manualMatched"/> so it does not
    /// get a NOT VERIFIED row as well.</summary>
    private DiscoveredDeviceRow BuildDiscoveredRow(JsonElement device, HashSet<string> manualMatched)
    {
        var model = GetStringOr(device, "model", "");
        var firmware = GetStringOr(device, "firmware", "");
        var host = GetStringOr(device, "host", "");
        bool current = device.TryGetProperty("is_current", out var isCurrentElement) && isCurrentElement.ValueKind == JsonValueKind.True;

        var summaryParts = new[] { model, string.IsNullOrEmpty(firmware) ? "" : "firmware " + firmware, host }
            .Where(part => !string.IsNullOrEmpty(part));

        var row = new DiscoveredDeviceRow
        {
            Host = host,
            Port = GetInt32Or(device, "port", 0),
            Name = string.IsNullOrEmpty(GetStringOr(device, "name", "")) ? "Drobo" : GetStringOr(device, "name", "Drobo"),
            Model = model,
            Firmware = firmware,
            EsaId = GetStringOr(device, "esa_id", ""),
            IsCurrent = current,
            InUseVisibility = current ? Visibility.Visible : Visibility.Collapsed,
            Summary = string.Join("  ·  ", summaryParts),
        };

        if (string.IsNullOrEmpty(host) ||
            !_manualDevices.Any(manualDevice => string.Equals(manualDevice.Host, host, StringComparison.OrdinalIgnoreCase)))
            return row;

        manualMatched.Add(host);
        row.BadgeText = "MANUALLY ADDED";
        row.BadgeVisibility = Visibility.Visible;
        row.BadgeBackground = BrushFromHex("#12202E");
        row.BadgeForeground = AccentBrush;
        return row;
    }

    /// <summary>A manual address that did not answer this pass: still listed,
    /// with an honest NOT VERIFIED badge.</summary>
    private static DiscoveredDeviceRow BuildUnverifiedManualRow(DroboSettings.ManualDevice manualDevice) => new()
    {
        Host = manualDevice.Host,
        Port = manualDevice.Port,
        Name = manualDevice.Host,
        Summary = "Manually added" + (manualDevice.Port > 0 ? $"  ·  port {manualDevice.Port}" : "") + "  ·  didn't answer",
        BadgeText = "NOT VERIFIED",
        BadgeVisibility = Visibility.Visible,
        BadgeBackground = BrushFromHex("#2E2311"),
        BadgeForeground = WarningBrush,
    };

    /// <summary>The picker's empty state, worded for why it is empty: nothing
    /// answered, or discovery is switched off.</summary>
    private void UpdateDevicesEmptyState(int rowCount)
    {
        EmptyStateBox.Visibility = rowCount == 0 ? Visibility.Visible : Visibility.Collapsed;
        EmptyStateTitle.Text = _autoDiscoveryEnabled ? "No Drobos showed up." : "Automatic discovery is off.";
        EmptyStateDetail.Text = _autoDiscoveryEnabled
            ? "Automatic discovery doesn't work on every Windows network. You can enter its address yourself instead."
            : "Turn discovery back on in Settings, or add a Drobo's address there yourself.";
    }

    /// <summary>
    /// The row's Connect button. This app never opens a socket to the Drobo
    /// itself (see the ports 5000/5001 rule) -- it only ever talks to the
    /// agent's HTTP API. So Connect asks the agent to watch the clicked row's
    /// Drobo (POST /api/drobo/select, see SelectClickedDrobo) and opens the
    /// dashboard only once the agent has. Until 2026-11-20 it opened the
    /// agent's current Drobo whichever row was clicked, which was the wrong
    /// one with two Drobos and an unreachable one for a typed address.
    /// </summary>
    private async void DeviceConnectButton_Click(object sender, RoutedEventArgs e)
    {
        var row = (DiscoveredDeviceRow)((FrameworkElement)sender).DataContext;
        await ConnectAndShowDashboard(row);
    }

    /// <summary>Double-clicking anywhere else on the row connects too -- same
    /// destination as the Connect button. e.ClickCount is what tells a
    /// double-click apart from an ordinary single click, so a stray click on
    /// the row (not the button) does nothing by itself. Clicks that land on
    /// the Connect button never reach here: ButtonBase marks its own
    /// MouseLeftButtonDown handled before this bubbles up.</summary>
    private async void DeviceRow_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (e.ClickCount != 2) return;
        var row = (DiscoveredDeviceRow)((FrameworkElement)sender).DataContext;
        await ConnectAndShowDashboard(row);
    }

    private void EnterAddressManually_Click(object sender, RoutedEventArgs e)
    {
        SetConnectionSettingsExpanded(true);
        ManualHostInput.Focus();
    }

    /// <summary>
    /// Kept as a no-op so the several callers that used to open the settings
    /// panel still read sensibly.
    ///
    /// The panel is permanently visible now (see the XAML note): it used to be
    /// a collapsed card behind a toggle, which made the page jump every time it
    /// opened or closed. Callers like "the token was rejected, show them where
    /// to fix it" no longer need to reveal anything -- it is already on screen
    /// -- but deleting the calls would lose the record of WHY those moments
    /// wanted the user's attention pointed at settings.
    /// </summary>
    private void SetConnectionSettingsExpanded(bool expanded)
    {
        // Nothing to expand any more. Intentionally empty.
    }

    // ---------------------------------------------------------------
    // Settings: manually-added Drobos, and the auto-discovery toggle
    // ---------------------------------------------------------------

    /// <summary>
    /// Parses "host" or "host:port" from the input box, checks the address is
    /// really a Drobo, persists it (see DroboSettings.AddManualDevice --
    /// de-duplicated there by host+port), and re-runs the search so it shows up
    /// in the picker right away instead of waiting for the next Refresh.
    ///
    /// The check is the part that used to be missing. The agent can now probe
    /// one named address on demand (/api/discover?host=), so typing an address
    /// gets an answer immediately -- the device's own name and model back, or a
    /// plain statement that nothing there answered. Before this, a typo and a
    /// powered-off Drobo produced the same silent "NOT VERIFIED" row and no way
    /// to tell them apart.
    ///
    /// A failed probe still saves the entry. Somebody adding an address for a
    /// Drobo that is currently switched off is doing something reasonable, and
    /// throwing their input away to punish them for it would be worse than
    /// keeping it with an honest label.
    /// </summary>
    private async void AddManualDevice_Click(object sender, RoutedEventArgs e)
    {
        var typedAddress = ManualHostInput.Text.Trim();
        if (string.IsNullOrEmpty(typedAddress)) return;

        var (host, port) = ParseHostAndPort(typedAddress);
        if (string.IsNullOrEmpty(host)) return;

        DroboSettings.AddManualDevice(host, port);
        if (!_manualDevices.Any(manualDevice => string.Equals(manualDevice.Host, host, StringComparison.OrdinalIgnoreCase) && manualDevice.Port == port))
            _manualDevices.Add(new DroboSettings.ManualDevice { Host = host, Port = port });

        ManualHostInput.Clear();
        UpdateManualDevicesEmptyState();

        ManualAddResult.Text = $"Checking {host}…";
        ManualAddResult.Foreground = MutedBrush;
        ManualAddResult.Visibility = Visibility.Visible;

        var probe = await ProbeAddress(host);
        ShowProbeResult(host, probe.found, probe.device, probe.error);

        await SearchForDevices();
    }

    /// <summary>Splits "host" or "host:port". A port is taken only when what
    /// follows the last colon is a positive number, so anything else stays
    /// part of the host (port 0 meaning "not specified").</summary>
    private static (string host, int port) ParseHostAndPort(string typedAddress)
    {
        var colon = typedAddress.LastIndexOf(':');
        if (colon > 0 && int.TryParse(typedAddress[(colon + 1)..], out var parsedPort) && parsedPort > 0)
            return (typedAddress[..colon], parsedPort);
        return (typedAddress, 0);
    }

    /// <summary>The line under the address box after a probe: the device's own
    /// name in green, or the agent's reason in amber. Amber, not red: the
    /// entry is saved either way.</summary>
    private void ShowProbeResult(string host, bool found, JsonElement device, string? error)
    {
        if (found)
        {
            var name = device.ValueKind == JsonValueKind.Object
                ? GetStringOr(device, "name", "") : "";
            ManualAddResult.Text = $"Found {(string.IsNullOrEmpty(name) ? "a Drobo" : name)} at {host}.";
            ManualAddResult.Foreground = OkBrush;
            return;
        }
        ManualAddResult.Text = error ?? $"Nothing at {host} answered as a Drobo.";
        ManualAddResult.Foreground = WarningBrush;
    }

    /// <summary>
    /// Ask the agent whether one specific address is a Drobo.
    ///
    /// This is the targeted counterpart to the picker's automatic search: no
    /// multicast browse, just a connection to the address given and a read of
    /// whatever greeting comes back. It exists because mDNS is filtered outright
    /// on plenty of real networks -- corporate LANs, guest SSIDs, some consumer
    /// routers -- where browsing returns nothing however long it listens.
    ///
    /// Returns (found, device, error). Never throws: an agent that is down or too
    /// old to know this endpoint comes back as not-found with a readable reason,
    /// and the caller carries on.
    /// </summary>
    private async Task<(bool found, JsonElement device, string? error)> ProbeAddress(string host)
    {
        try
        {
            var root = await FetchJson("/api/discover?host=" + Uri.EscapeDataString(host));
            bool found = root.TryGetProperty("manual_found", out var foundElement)
                         && foundElement.ValueKind == JsonValueKind.True;
            if (!found)
                return (false, default, GetStringOr(root, "manual_error", $"Nothing at {host} answered as a Drobo."));

            return (true, FindDeviceByHost(root, host), null);
        }
        catch (Exception ex)
        {
            return (false, default, "Could not ask the agent to check that address: " + ex.Message);
        }
    }

    /// <summary>The entry for <paramref name="host"/> in a /api/discover
    /// answer's "devices", cloned so it outlives the document; default when
    /// the answer does not list it.</summary>
    private static JsonElement FindDeviceByHost(JsonElement root, string host)
    {
        if (!root.TryGetProperty("devices", out var devicesArray) || devicesArray.ValueKind != JsonValueKind.Array)
            return default;
        foreach (var device in devicesArray.EnumerateArray())
        {
            if (string.Equals(GetStringOr(device, "host", ""), host, StringComparison.OrdinalIgnoreCase))
                return device.Clone();
        }
        return default;
    }

    /// <summary>
    /// Check each manually-added address and return the ones that answered, as
    /// the agent described them.
    ///
    /// These are merged into the picker exactly as though discovery had found
    /// them, because in every sense that matters it did — the agent connected to
    /// the address and read the device's own greeting. Only the way we learned
    /// where to look was different, and the row says so with its badge.
    ///
    /// Cheap now that a named probe skips the multicast browse: one short
    /// connection per address, and there is realistically one address.
    /// </summary>
    private async Task<List<JsonElement>> ProbeManualDevices()
    {
        var confirmed = new List<JsonElement>();
        foreach (var manualDevice in _manualDevices.ToList())
        {
            if (string.IsNullOrWhiteSpace(manualDevice.Host)) continue;
            var (found, device, _) = await ProbeAddress(manualDevice.Host);
            if (found && device.ValueKind == JsonValueKind.Object) confirmed.Add(device);
        }
        return confirmed;
    }

    private async void RemoveManualDevice_Click(object sender, RoutedEventArgs e)
    {
        var manualDevice = (DroboSettings.ManualDevice)((FrameworkElement)sender).DataContext;
        DroboSettings.RemoveManualDevice(manualDevice.Host, manualDevice.Port);
        _manualDevices.Remove(manualDevice);
        UpdateManualDevicesEmptyState();
        await SearchForDevices();
    }

    private void UpdateManualDevicesEmptyState() =>
        ManualDevicesEmpty.Visibility = _manualDevices.Count == 0 ? Visibility.Visible : Visibility.Collapsed;

    // ---------------------------------------------------------------
    // Settings > PREFERENCES: how this app behaves
    // ---------------------------------------------------------------

    /// <summary>
    /// Fill in the two preference panels whose content comes from the AGENT
    /// rather than from this app's own settings file: whether email alerts are
    /// configured, and whether update checking is switched on.
    ///
    /// Both are agent-side settings deliberately. An SMTP password belongs in
    /// the agent's config.json -- which is gitignored and never leaves the
    /// machine -- not in this window and not in this app's settings file. So
    /// this reports what the agent says and offers a test button; it does not
    /// collect credentials.
    ///
    /// Never throws: an older agent that does not know these endpoints, or one
    /// that is not running, leaves the panels saying so rather than blanking.
    /// </summary>
    private async Task RefreshPreferencePanels()
    {
        try
        {
            var root = await FetchJson("/api/update");
            var state = GetStringOr(root, "state", "");
            PrefUpdateStatus.Text = state switch
            {
                "disabled"  => "Switched off. The agent is contacting nothing. To see whether there is a newer "
                               + "version, open the Releases page (the button below).",
                "current"   => $"You are on the latest version ({GetStringOr(root, "current_version", "?")}).",
                "available" => GetStringOr(root, "reason", "An update is available."),
                _           => GetStringOr(root, "reason", "Could not check just now."),
            };
        }
        catch (Exception ex)
        {
            PrefUpdateStatus.Text = "Could not ask the agent: " + ex.Message;
        }

        try
        {
            var root = await FetchJson("/api/emailalerts");
            bool configured = root.TryGetProperty("configured", out var configuredElement)
                              && configuredElement.ValueKind == JsonValueKind.True;
            PrefEmailStatus.Text = configured
                ? GetStringOr(root, "summary", "Email alerts are configured in the agent.")
                : "Not configured. Add an \"email\" block to the agent's config.json to turn this on.";
            PrefEmailTestBtn.IsEnabled = configured;
        }
        catch
        {
            // The endpoint may not exist yet -- the backend for this is being
            // built separately. Say so plainly rather than implying a fault.
            PrefEmailStatus.Text = "This agent does not offer email alerts yet.";
            PrefEmailTestBtn.IsEnabled = false;
        }
    }

    private async void PrefEmailTest_Click(object sender, RoutedEventArgs e)
    {
        PrefEmailTestBtn.IsEnabled = false;
        PrefEmailStatus.Text = "Sending a test email...";
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, BaseUrl + "/api/emailalerts/test");
            request.Headers.Add("X-Agent-Token", Token.Password);
            using var response = await _agentHttpClient.SendAsync(request);
            var body = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(body);
            PrefEmailStatus.Text = response.IsSuccessStatusCode
                ? GetStringOr(doc.RootElement, "message", "Sent. Check your inbox.")
                : GetStringOr(doc.RootElement, "error", $"The agent returned HTTP {(int)response.StatusCode}.");
        }
        catch (Exception ex)
        {
            PrefEmailStatus.Text = "Could not send: " + ex.Message;
        }
        finally
        {
            PrefEmailTestBtn.IsEnabled = true;
        }
    }

    // ---------------------------------------------------------------
    // Settings: desktop notifications
    // ---------------------------------------------------------------

    /// <summary>
    /// Build the notification switches from AlertNotifier.Categories.
    ///
    /// Generated rather than written in XAML so the list you can toggle and the
    /// list that actually matches alert keys stay the same list -- two
    /// hand-maintained copies would eventually disagree, and that failure looks
    /// like a switch marked "Drive problems" that silences nothing.
    /// </summary>
    private void LoadNotificationSettings(DroboSettings.Settings settings)
    {
        PrefNotifyMaster.IsChecked = settings.NotificationsEnabled;

        _notificationRows.Clear();
        foreach (var (id, label, description) in AlertNotifier.Categories)
        {
            _notificationRows.Add(new NotificationCategoryRow
            {
                Id = id,
                Label = label,
                Description = description,
                // Absent from the file counts as off, matching DroboSettings.
                Enabled = settings.NotificationCategories.TryGetValue(id, out var on) && on,
                MasterOn = settings.NotificationsEnabled,
            });
        }
        PrefNotifyList.ItemsSource = _notificationRows;
    }

    private void PrefNotifyMaster_Changed(object sender, RoutedEventArgs e)
    {
        if (_notificationRows.Count == 0) return;   // still starting up

        bool on = PrefNotifyMaster.IsChecked == true;
        foreach (var row in _notificationRows) row.MasterOn = on;
        SaveNotificationSettings();
    }

    private void PrefNotifyCategory_Changed(object sender, RoutedEventArgs e)
    {
        if (_notificationRows.Count == 0) return;
        SaveNotificationSettings();
    }

    /// <summary>
    /// Persist immediately on every toggle. No Apply button, and no waiting for
    /// the window to close: somebody switching a notification off is usually
    /// doing it BECAUSE it just annoyed them, and "it will stop after you
    /// restart" is not an acceptable answer to that.
    /// </summary>
    private void SaveNotificationSettings()
    {
        var settings = DroboSettings.LoadAll();
        settings.NotificationsEnabled = PrefNotifyMaster.IsChecked == true;
        foreach (var row in _notificationRows)
            settings.NotificationCategories[row.Id] = row.Enabled;
        DroboSettings.SaveAll(settings);
    }

    /// <summary>
    /// Toggling auto-discovery persists immediately and re-runs the search
    /// so the picker reflects it right away. Guarded by _settingsLoaded so
    /// the constructor's own IsChecked assignment (loading the saved value)
    /// doesn't re-save the same value or trigger a second, redundant search
    /// on top of StartupSearchOrPrompt.
    /// </summary>
    private async void AutoDiscoveryCheck_Changed(object sender, RoutedEventArgs e)
    {
        _autoDiscoveryEnabled = AutoDiscoveryCheck.IsChecked == true;
        if (!_settingsLoaded) return;

        DroboSettings.SetAutoDiscoveryEnabled(_autoDiscoveryEnabled);
        await SearchForDevices();
    }

    /// <summary>Tools tab, "Closing the window minimizes to the tray instead
    /// of exiting" -- opt-in, default off (see TrayIconManager.Window_Closing,
    /// which reads this same setting fresh on every close). Guarded by
    /// _settingsLoaded for the same reason as AutoDiscoveryCheck_Changed: the
    /// constructor's own IsChecked assignment must not re-save the value it
    /// just loaded.</summary>
    private void PrefCloseToTray_Changed(object sender, RoutedEventArgs e)
    {
        if (!_settingsLoaded) return;
        DroboSettings.SetCloseToTrayEnabled(PrefCloseToTray.IsChecked == true);
    }

    /// <summary>The agent-connection "Connect" button inside Settings -- same
    /// path as clicking a device row's Connect button, just with a hand-typed
    /// agent URL/token. This one connects to the agent directly rather than
    /// going through a discovered row, so nothing gets remembered here --
    /// only a row click/double-click knows which physical Drobo this is.</summary>
    private async void ConnectBtn_Click(object sender, RoutedEventArgs e) => await ConnectAndShowDashboard();

    /// <param name="device">The card that was clicked, if this connect came from
    /// one -- null for the manual Connect button. Only ever remembered when we
    /// actually have a serial to remember it by.</param>
    /// <param name="chosenByPerson">False for the start-up reconnect to the
    /// remembered Drobo, which must not re-pair the agent (see
    /// DroboSelection.RequestBody).</param>
    private async Task ConnectAndShowDashboard(DiscoveredDeviceRow? device = null, bool chosenByPerson = true)
    {
        if (device is not null && _selectInProgress) return;
        _statusPollTimer.Stop();
        if (device is not null && !await SelectClickedDrobo(device, chosenByPerson)) return;
        var (ok, error) = await RefreshStatus();
        if (ok)
        {
            _statusPollTimer.Start();
            ShowDashboard();
            RememberDevice(device);
        }
        else
        {
            ShowDiscoverError(error ?? "Could not connect.");
        }
    }

    /// <summary>
    /// Asks the agent to watch the Drobo on <paramref name="device"/>'s row,
    /// by its address and, when the row has one, its serial. Returns true
    /// when the dashboard should open; otherwise the agent's reason is on
    /// screen under the picker, whose rows stay as they are so another one
    /// can be tried.
    ///
    /// The agent reads the address's status greeting before it changes
    /// anything, so a row whose Drobo has gone, or whose address now answers
    /// as another box, is refused rather than opened. Sent with the write
    /// client's timeout: the agent answers only after its first reading of
    /// the chosen Drobo, which can take longer than a plain read.
    /// </summary>
    private async Task<bool> SelectClickedDrobo(DiscoveredDeviceRow device, bool chosenByPerson)
    {
        if (string.IsNullOrWhiteSpace(device.Host))
        {
            ShowConnectError("That row has no address for the agent to watch.");
            return false;
        }
        var landingTextBefore = LandingSub.Text;
        ShowPickerBusy(device);
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, BaseUrl + DroboSelection.Route);
            request.Headers.Add("X-Agent-Token", Token.Password);
            request.Content = new StringContent(
                JsonSerializer.Serialize(DroboSelection.RequestBody(device.Host, device.EsaId, chosenByPerson)),
                System.Text.Encoding.UTF8, "application/json");
            using var response = await _agentWriteHttpClient.SendAsync(request);
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(string.IsNullOrWhiteSpace(json) ? "{}" : json);
            var (outcome, problem) = DroboSelection.ReadAnswer((int)response.StatusCode, doc.RootElement, chosenByPerson);
            if (outcome != DroboSelection.Outcome.Refused) return true;
            ShowConnectError(DescribeConnectRefusal(response.StatusCode, problem));
            return false;
        }
        catch (Exception ex)
        {
            ShowConnectError("Cannot reach the agent. Is it running?  (" + ex.Message + ")");
            return false;
        }
        finally
        {
            ShowPickerBusy(null, landingTextBefore);
        }
    }

    /// <summary>
    /// Why Connect was refused, for the picker's error box. A refused token
    /// gets the search's own description, naming the file the token came
    /// from and a second agent on the port: until 2026-11-25 Connect said
    /// only "The agent rejected that token. Enter the right one below." The
    /// token is not read again and the request not resent here, as the
    /// search's is: the search that listed this row has already done that.
    /// </summary>
    private string DescribeConnectRefusal(HttpStatusCode statusCode, string? problem) =>
        statusCode == HttpStatusCode.Unauthorized
            ? DescribeTokenRefusal()
            : problem ?? "The agent could not switch to that Drobo.";

    /// <summary>
    /// While <paramref name="device"/> is being asked for, says so and
    /// disables the picker's rows; with null, enables them again and puts
    /// <paramref name="landingText"/> back. The agent answers only after a
    /// greeting read and a full first reading of the chosen Drobo, several
    /// seconds at worst, and without this the Connect button looked dead and
    /// each further click queued another change of Drobo behind the first.
    /// </summary>
    private void ShowPickerBusy(DiscoveredDeviceRow? device, string? landingText = null)
    {
        _selectInProgress = device is not null;
        DiscoveredDevices.IsEnabled = device is null;
        ManualDevicesList.IsEnabled = device is null;
        if (device is null)
        {
            if (landingText is not null) LandingSub.Text = landingText;
            return;
        }
        DiscoverErrorBox.Visibility = Visibility.Collapsed;
        var name = string.IsNullOrWhiteSpace(device.Name) ? device.Host : device.Name;
        LandingSub.Text = $"Asking the agent to watch {name}…";
    }

    /// <summary>Shows why Connect did not open a Drobo. Unlike
    /// ShowDiscoverError it leaves the picker's rows in place: the search
    /// worked, and the person may want the next row.</summary>
    private void ShowConnectError(string message)
    {
        DiscoverErrorText.Text = message;
        DiscoverErrorBox.Visibility = Visibility.Visible;
    }

    private void RememberDevice(DiscoveredDeviceRow? device)
    {
        if (device is null || string.IsNullOrEmpty(device.EsaId)) return;

        _rememberedDevice = new DroboSettings.RememberedDevice
        {
            EsaId = device.EsaId,
            Host = device.Host,
            Name = device.Name,
            Model = device.Model,
        };
        DroboSettings.RememberDevice(_rememberedDevice);
        UpdateForgetLinkVisibility();
    }

    private void ForgetDevice_Click(object sender, RoutedEventArgs e)
    {
        DroboSettings.ForgetDevice();
        _rememberedDevice = null;
        UpdateForgetLinkVisibility();
    }

    private void UpdateForgetLinkVisibility() =>
        ForgetDeviceLink.Visibility = _rememberedDevice is not null ? Visibility.Visible : Visibility.Collapsed;

    /// <summary>
    /// "Choose a different Drobo" -- the way back to the picker from the
    /// dashboard. Re-runs discovery (so a Drobo powered on since launch shows
    /// up), and deliberately does NOT touch _autoConnectAttempted: the user
    /// asked to see the picker, so the remembered device must not silently
    /// reconnect out from under them the moment the search finishes.
    /// </summary>
    private void ChangeDrobo_Click(object sender, RoutedEventArgs e)
    {
        _statusPollTimer.Stop();

        // The alerts of the Drobo we just left say nothing about the next one.
        // Without this, switching devices would either suppress a genuine
        // notification (same alert key on both) or fire one for a problem the
        // new device does not have.
        // Bumped BEFORE Reset(), and the order matters. A poll already in
        // flight will now see a changed generation and discard itself, so it
        // cannot land after this line and re-seed the notifier with the Drobo
        // we are walking away from.
        //
        // And both come BEFORE the search below starts. SearchForDevices
        // takes its own generation (++_generation) and runs to its first
        // await before returning here; until 2026-11-02 this bump came after
        // that, so the search the click had just started saw its generation
        // moved, dropped its own result and never cleared "Searching...",
        // and with auto-discovery off the manual entries never showed.
        _generation++;
        _alertNotifier.Reset();
        HideSettingsTabConfig();
        // A status token issued here is put away when the window leaves
        // this Drobo, as on a change of Drobo (see NoticeWhichDrobo).
        ForgetShownStatusToken();

        // Last, so the search is the newest piece of work there is.
        ShowLanding();
        _ = SearchForDevices();
    }

    /// <summary>The Settings tab's config was read from whichever Drobo we
    /// were connected to -- cleared out so a switch to a different device
    /// can't leave the old one's network settings on screen looking like they
    /// belong to the new one. Refresh reads them again.</summary>
    private void HideSettingsTabConfig()
    {
        SettingsGrid.Visibility = Visibility.Collapsed;
        SettingsEmpty.Visibility = Visibility.Visible;
        SettingsError.Visibility = Visibility.Collapsed;
        SettingsLinkWarningBox.Visibility = Visibility.Collapsed;
    }

    private void ShowLanding()
    {
        DashboardRoot.Visibility = Visibility.Collapsed;
        LandingRoot.Visibility = Visibility.Visible;
    }

    private void ShowDashboard()
    {
        LandingRoot.Visibility = Visibility.Collapsed;
        DashboardRoot.Visibility = Visibility.Visible;
        // Land on SHARES, not STATUS. The maintainer's call (2026-08-17): getting
        // to your files is what people open this app FOR; health is a glance
        // away on the next tab. SHARES is also first in the tab strip, so
        // "first tab" and "selected tab" agree and nobody lands on the third
        // of five. Selected by NAME -- see GoToShares_Click for why indices
        // were a trap here.
        MainTabs.SelectedItem = TabShares;
    }

    // Selected by NAME, not by position. These used to be hardcoded indices
    // (SHARES was 2, TOOLS was 4) which happened to be correct only because
    // the ALERTS tab uses a templated header and is easy to forget when
    // counting. Adding or reordering a single tab would have silently sent
    // this button to the wrong page and stopped the Tools tab ever refreshing.
    private void GoToShares_Click(object sender, RoutedEventArgs e) => MainTabs.SelectedItem = TabShares;

    // ---------------------------------------------------------------
    // Status polling (unchanged behaviour, just returns whether it worked)
    // ---------------------------------------------------------------

    /// <summary>
    /// The status timer's tick: one RefreshStatus, unless the last tick's is
    /// still out, in which case this tick is skipped rather than stacked on
    /// it. Until 2026-11-02 the timer awaited RefreshStatus directly, so
    /// against an agent that did not answer a new tick started every 10 s
    /// while the earlier ones were still waiting out their timeouts, and
    /// the footer's "Last attempt failed" came in bursts.
    /// ConnectAndShowDashboard stops the timer and calls RefreshStatus
    /// itself, so it is not held back by this.
    /// </summary>
    private async Task PollStatusOnce()
    {
        if (_statusPollInFlight) return;
        _statusPollInFlight = true;
        try
        {
            await RefreshStatus();
        }
        finally
        {
            _statusPollInFlight = false;
        }
    }

    /// <summary>
    /// One status tick: /api/status, then alerts and shares. Returns
    /// (ok, error) rather than throwing, because ConnectAndShowDashboard
    /// uses the first tick to decide whether to show the dashboard at all,
    /// and shows <c>error</c> on the picker when it cannot.
    ///
    /// The generation is checked at each point a "Change Drobo" click can
    /// have overtaken the request -- after the status read, in the failure
    /// path, and before the alerts and shares fetches -- so a status reading
    /// that lands after the user has left that Drobo is dropped rather than
    /// painted, and a stale tick returns (false, null). RefreshAlerts and
    /// RefreshShares are handed the same generation and check it after each
    /// of their own requests. Until 2026-11-02 neither did, and the 401
    /// (token refused) branch reported without a check, so a tick that had
    /// passed the last check here could still paint the old Drobo's alerts
    /// and shares -- and feed its alerts to the notifier.
    /// </summary>
    private async Task<(bool ok, string? error)> RefreshStatus()
    {
        // Which Drobo this poll belongs to. If the user leaves for the picker
        // while we are awaiting, everything below is about a device they are
        // no longer looking at -- see _generation.
        int generation = _generation;
        try
        {
            using var response = await GetFromAgentRereadingTokenOnce("/api/status");
            if (generation != _generation) return (false, null);

            if (response.StatusCode == HttpStatusCode.Unauthorized)
            {
                var msg = DescribeTokenRefusal();
                ShowAgentUnreachable(msg);
                return (false, msg);
            }
            response.EnsureSuccessStatusCode();

            var json = await response.Content.ReadAsStringAsync();
            // The user may have gone back to the picker while that was in the
            // air. Rendering now would repaint a dashboard they have left, and
            // -- worse -- would re-seed AlertNotifier with the OLD Drobo's
            // alerts, so the NEXT device would announce its standing problems
            // the instant it connected. That is precisely the interruption
            // AlertNotifier rule 2 exists to prevent.
            if (generation != _generation) return (false, null);
            RenderStatus(JsonDocument.Parse(json).RootElement);
        }
        catch (Exception ex)
        {
            if (generation != _generation) return (false, null);
            var msg = "Cannot reach the agent. Is it running?  (" + ex.Message + ")";
            ShowAgentUnreachable(msg);
            return (false, msg);
        }

        if (generation != _generation) return (false, null);

        // Alerts and shares are fetched on the same tick as status, using the
        // same HttpClient/timer/token -- but a failure in either must not
        // disturb the status/capacity/bays panels that already rendered
        // successfully.
        await RefreshAlerts(generation);
        await RefreshShares(generation);
        if (generation != _generation) return (false, null);

        // Tray tooltip/badge, from data this same tick already fetched --
        // see TrayIconManager.UpdateStatus. _alerts is the active-only list
        // RenderAlerts just brought up to date, so "any critical" here means "active
        // right now", not "ever happened".
        _trayIcon?.UpdateStatus(_lastDeviceName, _lastOverallState, _alerts.Any(a => a.Severity == "critical"));
        return (true, null);
    }

    // ---------------------------------------------------------------
    // Tools tab: ADVANCED CONFIGURATION -- the device writes, behind the
    // admin login.
    // ---------------------------------------------------------------

    /// <summary>
    /// The original Dashboard's default administrator credentials. This gate
    /// is an IN-APP safety catch, and it is important to be honest about
    /// that: the Drobo does not ask for a password for any of these writes --
    /// every one goes through on the plain device login (measured, repeatedly,
    /// on hardware). So matching admin/admin here stops accidental changes;
    /// it does not authenticate anything to the device, and the panel's own
    /// text says so. Compared case-insensitively on the user name (the
    /// original did) and exactly on the password.
    /// </summary>
    private const string AdminDefaultUser = "admin";
    private const string AdminDefaultPassword = "admin";
    private bool _adminUnlocked;

    private void AdminUnlock_Click(object sender, RoutedEventArgs e) => TryAdminUnlock();

    private void AdminPassword_KeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (e.Key == System.Windows.Input.Key.Enter) { e.Handled = true; TryAdminUnlock(); }
    }

    private void TryAdminUnlock()
    {
        bool ok = string.Equals(AdminUser.Text.Trim(), AdminDefaultUser, StringComparison.OrdinalIgnoreCase)
               && AdminPassword.Password == AdminDefaultPassword;
        if (!ok)
        {
            AdminLoginError.Text = "That is not the administrator sign-in. The default is user admin, password admin.";
            AdminLoginError.Visibility = Visibility.Visible;
            AdminPassword.Clear();
            AdminPassword.Focus();
            return;
        }
        _adminUnlocked = true;
        AdminLoginError.Visibility = Visibility.Collapsed;
        AdminPassword.Clear();                 // never keep it in the box once used
        AdvancedLocked.Visibility = Visibility.Collapsed;
        AdvancedUnlocked.Visibility = Visibility.Visible;
        _ = LoadAdvancedCurrentValues();
    }

    private void AdminLock_Click(object sender, RoutedEventArgs e)
    {
        _adminUnlocked = false;
        AdvancedUnlocked.Visibility = Visibility.Collapsed;
        AdvancedLocked.Visibility = Visibility.Visible;
        foreach (var resultBox in new[] { BrightnessResult, SpindownResult, AccessResult })
            resultBox.Visibility = Visibility.Collapsed;
        // The status-token card goes back to how it was before the first
        // unlock: no token on screen, no typed name, no list.
        ForgetShownStatusToken();
        StatusTokenNameBox.Clear();
        ForgetStatusTokenList();
        StatusTokensError.Visibility = Visibility.Collapsed;
    }

    /// <summary>
    /// Seed the controls from the device so "Apply" starts from what is
    /// actually set, and the share list is the real one; and read the
    /// status tokens again.
    ///
    /// The status-token card's reload starts first, without waiting for
    /// the Drobo reads: its first step puts away a token shown earlier, and
    /// it must do that at once, not after the brightness read has waited
    /// out an unanswering Drobo, or a token issued in the meantime would
    /// be put away the moment it was shown. It reads only the agent, so it
    /// takes nothing from the Drobo's command port.
    /// </summary>
    private async Task LoadAdvancedCurrentValues()
    {
        var statusTokenCardLoad = ReloadStatusTokenCard();
        await LoadBrightnessValue();
        await LoadAccessChoices();
        await statusTokenCardLoad;
    }

    /// <summary>Starts the brightness slider at the device's own value. A
    /// failed read leaves the slider's default, and the card still
    /// works.</summary>
    private async Task LoadBrightnessValue()
    {
        try
        {
            var leds = await FetchJson("/api/leds");
            // TryGetInt32, not GetInt32, which throws on 7.5.
            if (leds.TryGetProperty("dimming", out var dimmingElement) && dimmingElement.ValueKind == JsonValueKind.Number
                && dimmingElement.TryGetInt32(out var dimming))
            {
                BrightnessSlider.Value = dimming;
            }
        }
        catch { /* leave the default; the card still works */ }
    }

    /// <summary>Fills the share-access card's share and user boxes from one
    /// /api/shares answer. A failed read leaves the boxes as they were, and
    /// Apply then says what is missing.</summary>
    private async Task LoadAccessChoices()
    {
        try
        {
            var sharesRoot = await FetchJson("/api/shares");
            _accessChoicesEsaId = GetStringOr(sharesRoot, "esa_id", "");
            AccessShareBox.Items.Clear();
            // Distinct user names seen across every share, collected from the
            // same answer that fills the share box -- one fetch, never two.
            var users = new SortedSet<string>(StringComparer.OrdinalIgnoreCase);
            AddShareChoices(sharesRoot, users);
            if (AccessShareBox.Items.Count > 0) AccessShareBox.SelectedIndex = 0;

            // "Everyone" leads regardless of what the device listed: every
            // share has that guest account (see shares.py), and it is the
            // default the panel's own help text talks about.
            AccessUserBox.Items.Clear();
            AccessUserBox.Items.Add("Everyone");
            foreach (var name in users.Where(userName => !string.Equals(userName, "Everyone", StringComparison.OrdinalIgnoreCase)))
                AccessUserBox.Items.Add(name);
            AccessUserBox.Text = "Everyone";
        }
        catch { /* the boxes stay as they were; Apply will say so */ }
    }

    /// <summary>Adds every share's name to the share box, and every user name
    /// any share lists to <paramref name="users"/>.</summary>
    private void AddShareChoices(JsonElement sharesRoot, SortedSet<string> users)
    {
        if (!sharesRoot.TryGetProperty("shares", out var sharesArray) || sharesArray.ValueKind != JsonValueKind.Array)
            return;
        foreach (var share in sharesArray.EnumerateArray())
        {
            AccessShareBox.Items.Add(GetStringOr(share, "name", ""));
            AddUserNames(share, users);
        }
    }

    /// <summary>Adds the non-empty user names one share lists to
    /// <paramref name="users"/>.</summary>
    private static void AddUserNames(JsonElement share, SortedSet<string> users)
    {
        if (!share.TryGetProperty("users", out var usersArray) || usersArray.ValueKind != JsonValueKind.Array)
            return;
        foreach (var user in usersArray.EnumerateArray())
        {
            var userName = GetStringOr(user, "name", "");
            if (userName.Length > 0) users.Add(userName);
        }
    }

    private void BrightnessSlider_ValueChanged(object sender, RoutedPropertyChangedEventArgs<double> e)
    {
        if (BrightnessValueText != null) BrightnessValueText.Text = ((int)e.NewValue).ToString();
    }

    private void SpindownEnabled_Changed(object sender, RoutedEventArgs e)
    {
        if (SpindownDelay != null) SpindownDelay.IsEnabled = SpindownEnabled.IsChecked == true;
    }

    private async void BrightnessApply_Click(object sender, RoutedEventArgs e)
    {
        await ApplyConfig(BrightnessApplyBtn, BrightnessResult, "/api/config/brightness",
            new { value = (int)BrightnessSlider.Value }, _shownEsaId);
    }

    private async void SpindownApply_Click(object sender, RoutedEventArgs e)
    {
        object body;
        if (SpindownEnabled.IsChecked != true)
        {
            body = new { enabled = false };
        }
        else if (int.TryParse(SpindownDelay.Text.Trim(), out var delay) && delay > 0)
        {
            body = new { delay };
        }
        else
        {
            ShowConfigResult(SpindownResult, false, "Enter a whole number greater than 0 for the delay, or untick the box to turn spin-down off.");
            return;
        }
        await ApplyConfig(SpindownApplyBtn, SpindownResult, "/api/config/spindown", body, _shownEsaId);
    }

    private async void AccessApply_Click(object sender, RoutedEventArgs e)
    {
        var share = AccessShareBox.SelectedItem as string;
        var user = AccessUserBox.Text.Trim();
        var level = (AccessLevelBox.SelectedItem as ComboBoxItem)?.Tag as string;
        if (string.IsNullOrEmpty(share) || string.IsNullOrEmpty(user) || string.IsNullOrEmpty(level))
        {
            ShowConfigResult(AccessResult, false, "Pick a share, a user and an access level first.");
            return;
        }
        await ApplyConfig(AccessApplyBtn, AccessResult, "/api/config/share-access",
            new { share, user, access = level }, _accessChoicesEsaId);
    }

    /// <summary>
    /// POST one config write and show what the DEVICE said, not what we hoped.
    /// The agent's answer carries which of the four write outcomes it was (see
    /// WriteOutcome) and its own plain-English reason, and both are rendered
    /// verbatim rather than flattened to "done" or "failed" -- including the
    /// two awkward middles: a change the Drobo never acknowledged but which
    /// reads back, and a write nobody can settle either way.
    /// <paramref name="madeAgainstEsaId"/> is the Drobo the card's values came
    /// from, which the agent checks the change against (see
    /// DroboSelection.ChangeBody).
    /// </summary>
    private async Task ApplyConfig(Button button, CopyableText resultBox, string path, object body, string madeAgainstEsaId)
    {
        if (!_adminUnlocked) { ShowConfigResult(resultBox, false, "Sign in as administrator first."); return; }
        var label = button.Content;
        button.IsEnabled = false;
        button.Content = "Applying…";
        try
        {
            var (okStatus, root) = await PostWriteJson(path, body, madeAgainstEsaId);
            var outcome = WriteOutcomes.FromAgentAnswer(okStatus, root);
            ShowConfigResult(resultBox, outcome, outcome.Succeeded()
                ? BuildWriteSuccessMessage(root, outcome)
                : GetStringOr(root, "error", "The Drobo did not accept that change."));
            // Keep the Tools card's own read-out honest after a brightness
            // change -- and after an UNSETTLED one especially, since the
            // device's own number is the only thing that can say whether it
            // took. A refusal changed nothing and does not earn the read.
            if (path.EndsWith("/brightness")
                && (outcome.Succeeded() || outcome == WriteOutcome.Unsettled))
                _ = RefreshLedsReadout();
        }
        catch (Exception ex)
        {
            // No answer read: amber "may have been done" unless the request
            // cannot have reached the agent -- see FromTransportFailure.
            var outcome = WriteOutcomes.FromTransportFailure(ex);
            ShowConfigResult(resultBox, outcome, WriteOutcomes.DescribeTransportFailure(ex));
            if (path.EndsWith("/brightness") && outcome == WriteOutcome.Unsettled)
                _ = RefreshLedsReadout();
        }
        finally
        {
            button.IsEnabled = true;
            button.Content = label;
        }
    }

    /// <summary>
    /// The line to show for a write that SUCCEEDED: the agent's own words plus
    /// the suffixes this app adds. The read-back suffix is skipped for a write
    /// the Drobo never acknowledged -- the agent's message already explains
    /// that read-back, and saying it twice reads as if two separate things had
    /// been confirmed.
    /// </summary>
    private static string BuildWriteSuccessMessage(JsonElement root, WriteOutcome outcome)
    {
        var message = GetStringOr(root, "message", "Done.");
        if (outcome == WriteOutcome.Confirmed
            && root.TryGetProperty("verified", out var verifiedElement) && verifiedElement.ValueKind == JsonValueKind.True)
            message += "  Confirmed by reading it back.";
        if (root.TryGetProperty("unchanged", out var unchangedElement) && unchangedElement.ValueKind == JsonValueKind.True)
            message += "  (It was already set that way; nothing was sent.)";
        if (IsTrue(root, "simulated")) message += "  [simulated Drobo]";
        return message;
    }

    private async Task RefreshLedsReadout()
    {
        try
        {
            var leds = await FetchJson("/api/leds");
            if (leds.TryGetProperty("dimming", out var dimmingElement) && dimmingElement.ValueKind == JsonValueKind.Number
                && dimmingElement.TryGetInt32(out var dimming))
                DimmingValue.Text = dimming.ToString();
        }
        catch { }
    }

    /// <summary>
    /// Paint a write result, and the three colours are the point: green is
    /// done, red is "nothing happened", amber is "nobody can say whether it
    /// happened". Refusals used to be amber; they are red now precisely so
    /// amber can mean the unsettled case and nothing else — a case that must
    /// never look like either of its neighbours.
    /// </summary>
    private void ShowConfigResult(CopyableText box, WriteOutcome outcome, string text)
    {
        box.Text = text;
        box.Foreground = outcome switch
        {
            WriteOutcome.Confirmed or WriteOutcome.ConfirmedUnacknowledged => OkBrush,
            WriteOutcome.Unsettled => WarningBrush,
            _ => FailedBrush,
        };
        box.Visibility = Visibility.Visible;
    }

    /// <summary>The two-state form, for this app's OWN messages -- a value the
    /// agent was never asked about, an agent that could not be reached. No
    /// device was involved, so there is no third state to render.</summary>
    private void ShowConfigResult(CopyableText box, bool ok, string text) =>
        ShowConfigResult(box, ok ? WriteOutcome.Confirmed : WriteOutcome.Failed, text);

    /// <summary>POST a JSON body; returns (is2xx, parsed body). Unlike FetchJson
    /// it does NOT throw on a non-2xx status, because the agent puts the
    /// human-readable reason in the error body and that is what we show.</summary>
    private Task<(bool ok, JsonElement root)> PostJson(string path, object body) =>
        PostJsonWith(_agentHttpClient, path, JsonSerializer.Serialize(body));

    /// <summary>PostJson for a write that can reach the Drobo, with the
    /// write timeout. Until 2026-11-02 writes used the reads' 8 seconds,
    /// the same as one of the agent's own waits on the device, so the app
    /// gave up first and showed a failure for writes the agent went on to
    /// settle. The body carries <paramref name="madeAgainstEsaId"/>, the
    /// Drobo the change was made against, so the agent can refuse it if it
    /// now watches another (see DroboSelection.ChangeBody).</summary>
    private Task<(bool ok, JsonElement root)> PostWriteJson(string path, object body, string madeAgainstEsaId) =>
        PostJsonWith(_agentWriteHttpClient, path, DroboSelection.ChangeBody(body, madeAgainstEsaId));

    /// <summary>The POST behind PostJson and PostWriteJson, of a body already
    /// serialised.</summary>
    private async Task<(bool ok, JsonElement root)> PostJsonWith(HttpClient client, string path, string bodyJson)
    {
        var (statusCode, root) = await PostJsonForStatus(client, path, bodyJson);
        return (statusCode is >= 200 and <= 299, root);
    }

    /// <summary>PostJsonWith, keeping the HTTP status code itself, for a
    /// caller that tells a 404 (an agent older than the route) from the
    /// agent's other refusals.</summary>
    private async Task<(int statusCode, JsonElement root)> PostJsonForStatus(HttpClient client, string path, string bodyJson)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, BaseUrl + path);
        request.Headers.Add("X-Agent-Token", Token.Password);
        request.Content = new StringContent(bodyJson, System.Text.Encoding.UTF8, "application/json");
        using var response = await client.SendAsync(request);
        var json = await response.Content.ReadAsStringAsync();
        using var doc = JsonDocument.Parse(string.IsNullOrWhiteSpace(json) ? "{}" : json);
        return ((int)response.StatusCode, doc.RootElement.Clone());
    }

    /// <summary>GET a route and return its parsed body. Unlike PostJson this
    /// throws on a non-2xx status: its callers each have their own fallback
    /// text for any failure, so the agent's error body is not needed. The
    /// reads that do show the agent's wording on a failure (Settings,
    /// DroboApps) build their own request instead.</summary>
    private async Task<JsonElement> FetchJson(string path)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + path);
        request.Headers.Add("X-Agent-Token", Token.Password);
        using var response = await _agentHttpClient.SendAsync(request);
        response.EnsureSuccessStatusCode();
        var json = await response.Content.ReadAsStringAsync();
        using var doc = JsonDocument.Parse(json);
        return doc.RootElement.Clone(); // survives past `doc`'s disposal
    }

    /// <summary>Fetches the active alerts and the full list (two requests,
    /// because comparing them is how RenderAlerts tells active from
    /// resolved). A failure leaves the last alerts on screen with a small
    /// note, rather than blanking the tab.
    ///
    /// <paramref name="generation"/> is the status tick's: when the user
    /// leaves the Drobo while a request is out, the answer is dropped
    /// rather than painted, and above all is not handed to the notifier,
    /// which would otherwise learn the old Drobo's alerts as the new
    /// one's (see _generation).</summary>
    private async Task RefreshAlerts(int generation)
    {
        try
        {
            var activeRoot = await FetchJson("/api/alerts");
            if (generation != _generation) return;
            var allRoot = await FetchJson("/api/alerts?all=1");
            if (generation != _generation) return;
            RenderAlerts(activeRoot, allRoot);
            AlertsError.Visibility = Visibility.Collapsed;
        }
        catch
        {
            if (generation != _generation) return;   // about a Drobo left behind
            // Degrade gracefully: leave whatever alerts were last shown (or
            // the empty state) in place, and note that the fetch failed
            // without blanking anything else in the window.
            AlertsError.Text = "Alerts unavailable.";
            AlertsError.Visibility = Visibility.Visible;
        }
    }

    /// <summary>
    /// Hand the currently-active alerts to <see cref="AlertNotifier"/> and show
    /// whatever it decides is worth a desktop notification.
    ///
    /// Settings are re-read each tick rather than cached, so switching a
    /// category off takes effect immediately instead of at the next restart --
    /// which matters most in the exact moment somebody is switching it off
    /// because it just annoyed them.
    /// </summary>
    private void NotifyNewAlerts(List<AlertRow> active)
    {
        if (_trayIcon is null) return;

        var settings = DroboSettings.LoadAll();
        var notices = _alertNotifier.Evaluate(
            active.Select(a => (a.Key, a.Severity, a.Message)),
            settings.NotificationsEnabled,
            settings.NotificationCategories);

        foreach (var notice in notices)
            _trayIcon.ShowAlert(notice.Severity, notice.Message);
    }

    /// <summary>
    /// Builds the Alerts tab's Active/Resolved groups from the two
    /// /api/alerts responses.
    ///
    /// activeRoot (plain /api/alerts) lists only what's active right now;
    /// allRoot (?all=1) lists everything, active or since resolved. Comparing
    /// the keys that appear in both -- rather than trusting an "active" field
    /// name that might change -- is what tells us which of the "all" entries
    /// have actually cleared.
    /// </summary>
    private void RenderAlerts(JsonElement activeRoot, JsonElement allRoot)
    {
        var activeKeys = CollectAlertKeys(activeRoot);

        var activeList = new List<AlertRow>();
        var resolvedList = new List<AlertRow>();
        SplitAlerts(allRoot, activeKeys, activeList, resolvedList);

        SortBySeverityThenRecency(activeList);
        SortBySeverityThenRecency(resolvedList);

        // Desktop notifications. Everything about WHETHER to interrupt lives in
        // AlertNotifier -- it stays silent on the first pass after connecting,
        // never repeats a standing alert, and respects the per-category
        // switches, all of which default off. This just shows what it hands
        // back. See its class comment for why that separation exists.
        NotifyNewAlerts(activeList);

        ReplaceAlertRowsIfChanged(_alerts, activeList);
        ReplaceAlertRowsIfChanged(_resolvedAlerts, resolvedList);

        ActiveAlertsEmpty.Visibility = activeList.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        ResolvedAlertsEmpty.Visibility = resolvedList.Count == 0 ? Visibility.Visible : Visibility.Collapsed;

        UpdateAlertsTabIndicator(activeList);
    }

    /// <summary>
    /// Puts <paramref name="freshRows"/> on screen in place of
    /// <paramref name="shownRows"/>, unless they would show exactly the same
    /// thing, in which case the shown rows are left alone.
    ///
    /// Why: each alert's message is a CopyableText, and refilling the list
    /// destroys every one of them. Done on every 10-second poll, that took
    /// away a tester's selection and focus mid-copy, so Ctrl+C after a poll
    /// copied nothing (see AlertRowText).
    /// </summary>
    private static void ReplaceAlertRowsIfChanged(ObservableCollection<AlertRow> shownRows,
                                                  List<AlertRow> freshRows)
    {
        var shownText = shownRows.Select(row => row.ShownText).ToList();
        var freshText = freshRows.Select(row => row.ShownText).ToList();
        if (AlertRowText.SameInOrder(shownText, freshText)) return;

        shownRows.Clear();
        foreach (var row in freshRows) shownRows.Add(row);
    }

    /// <summary>Builds a row for every alert in the ?all=1 answer, into
    /// <paramref name="activeList"/> when its key is still active and into
    /// <paramref name="resolvedList"/> otherwise, in the answer's
    /// order.</summary>
    private static void SplitAlerts(JsonElement allRoot, HashSet<string> activeKeys,
                                    List<AlertRow> activeList, List<AlertRow> resolvedList)
    {
        if (!allRoot.TryGetProperty("alerts", out var allAlerts) || allAlerts.ValueKind != JsonValueKind.Array)
            return;
        foreach (var alert in allAlerts.EnumerateArray())
        {
            bool isActive = activeKeys.Contains(GetStringOr(alert, "key", ""));
            var row = BuildAlertRow(alert, isActive);
            if (isActive) activeList.Add(row);
            else resolvedList.Add(row);
        }
    }

    /// <summary>The "key" of every alert in one /api/alerts answer.</summary>
    private static HashSet<string> CollectAlertKeys(JsonElement alertsRoot)
    {
        var keys = new HashSet<string>();
        if (!alertsRoot.TryGetProperty("alerts", out var alerts) || alerts.ValueKind != JsonValueKind.Array)
            return keys;
        foreach (var alert in alerts.EnumerateArray())
            keys.Add(GetStringOr(alert, "key", ""));
        return keys;
    }

    /// <summary>One alert's row. An active alert sorts by when it was first
    /// seen; a resolved one by when it cleared, and says so.</summary>
    private static AlertRow BuildAlertRow(JsonElement alert, bool isActive)
    {
        var key = GetStringOr(alert, "key", "");
        var severity = GetStringOr(alert, "severity", "info");
        var (chipBg, chipFg) = SeverityBrushes(severity);

        var row = new AlertRow
        {
            Key = key,
            Severity = severity,
            SeverityText = severity.ToUpperInvariant(),
            Message = GetStringOr(alert, "message", ""),
            Since = "since " + FormatRelativeTime(GetDoubleOrZero(alert, "first_seen")),
            ChipBackground = chipBg,
            SeverityBrush = chipFg,
            Active = isActive,
        };

        if (isActive)
        {
            row.SortTimeUnixSeconds = GetDoubleOrZero(alert, "first_seen");
            return row;
        }
        var clearedAt = GetDoubleOrZero(alert, "cleared_at");
        row.ClearedText = "cleared " + FormatRelativeTime(clearedAt);
        row.SortTimeUnixSeconds = clearedAt;
        return row;
    }

    private static (Brush bg, Brush fg) SeverityBrushes(string severity) => severity switch
    {
        "critical" => (BrushFromHex("#301714"), FailedBrush),
        "warning"  => (BrushFromHex("#2E2311"), WarningBrush),
        "info"     => (BrushFromHex("#12202E"), AccentBrush),
        _          => (BrushFromHex("#22262E"), UnknownBrush),
    };

    /// <summary>Worst-first, newest-first within a severity band. TryGetValue
    /// avoids the falsy-zero trap -- see the SeverityRank comment above.</summary>
    private static void SortBySeverityThenRecency(List<AlertRow> list)
    {
        list.Sort((x, y) =>
        {
            int rx = SeverityRank.TryGetValue(x.Severity, out var vx) ? vx : int.MaxValue;
            int ry = SeverityRank.TryGetValue(y.Severity, out var vy) ? vy : int.MaxValue;
            return rx != ry ? rx.CompareTo(ry) : y.SortTimeUnixSeconds.CompareTo(x.SortTimeUnixSeconds);
        });
    }

    /// <summary>
    /// The Alerts tab header signals unread problems instead of a separate
    /// badge or dashboard widget: bold text plus a coloured dot while
    /// anything is active, completely plain (no dot at all) when nothing is
    /// -- the calm-by-default rule this app follows everywhere else.
    ///
    /// activeList is already sorted worst-first (see SortBySeverityThenRecency),
    /// so its first entry's own severity colour is exactly the dot colour:
    /// red for a critical alert, amber for a warning.
    /// </summary>
    private void UpdateAlertsTabIndicator(List<AlertRow> activeList)
    {
        if (activeList.Count == 0)
        {
            AlertsDot.Visibility = Visibility.Collapsed;
            AlertsTabText.FontWeight = FontWeights.Normal;
            return;
        }
        AlertsDot.Fill = activeList[0].SeverityBrush;
        AlertsDot.Visibility = Visibility.Visible;
        AlertsTabText.FontWeight = FontWeights.Bold;
    }

    /// <summary>Fetches /api/shares for the Shares tab on the status tick. A
    /// failure keeps the rows already shown and says so, for the same reason
    /// as RefreshAlerts.</summary>
    private Task RefreshShares() => RefreshShares(_generation);

    /// <summary>RefreshShares for the work of one generation -- the status
    /// tick's, or the current one for a refresh after a share action. An
    /// answer that lands after the user has left that Drobo is dropped, for
    /// the reason RefreshAlerts gives.</summary>
    private async Task RefreshShares(int generation)
    {
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + "/api/shares");
            request.Headers.Add("X-Agent-Token", Token.Password);
            using var response = await _agentHttpClient.SendAsync(request);
            if (generation != _generation) return;
            response.EnsureSuccessStatusCode();

            var json = await response.Content.ReadAsStringAsync();
            if (generation != _generation) return;
            RenderShares(JsonDocument.Parse(json).RootElement);
        }
        catch
        {
            if (generation != _generation) return;   // about a Drobo left behind
            // Same rule as alerts: a failed shares fetch must not blank
            // whatever was showing before, and must not disturb the Status tab.
            SharesError.Text = "Shares unavailable.";
            SharesError.Visibility = Visibility.Visible;
        }
    }

    /// <summary>
    /// Builds the Shares tab from one /api/shares answer: the guest-logon
    /// advice, the slow-link warning (mirrored onto the Settings tab), and
    /// one row per share with Windows' own live connection state merged in.
    /// The connection state is read from Windows here, never from the agent,
    /// because only this PC knows which shares it has open; for the simulator
    /// it comes from <c>_simulatedConnections</c> instead.
    /// </summary>
    private void RenderShares(JsonElement root)
    {
        SharesError.Visibility = Visibility.Collapsed;
        _sharesEsaId = GetStringOr(root, "esa_id", "");

        var advice = RenderGuestAdvice(root);
        RenderLinkWarning(root);

        // Rows: one per share, with the live Windows connection state merged
        // in. Windows knows this, not the agent -- it's entirely local to
        // this PC, so it's read fresh here rather than trusted from the API.
        var windowsConnections = SmbConnections.GetActiveConnections();

        // Only false when the agent positively knows the Drobo has no user
        // accounts. Absent or unknown leaves it true -- see ShareRow.CanSignIn
        // for why a control greyed out on a guess is worse than one that fails
        // with a reason.
        bool canSignIn = CanSignInFrom(advice);
        string? blockedReason = canSignIn ? null
            : "This Drobo has no user accounts, so there is no name to sign in "
              + "with. Create one in Drobo Dashboard and give it access to the "
              + "share, then connect with it here.";

        var rows = new List<ShareRow>();
        if (root.TryGetProperty("shares", out var sharesArray) && sharesArray.ValueKind == JsonValueKind.Array)
        {
            foreach (var share in sharesArray.EnumerateArray())
                rows.Add(BuildShareRow(share, windowsConnections, canSignIn, blockedReason));
        }

        _shares.Clear();
        foreach (var row in rows) _shares.Add(row);
        SharesEmpty.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    /// <summary>
    /// Guest-logon advice: a calm explanation of a Windows policy change, not
    /// an error -- see shares.py's access_advice for the full story. Its
    /// detail is also kept in <c>_lastGuestAdviceDetail</c> for the
    /// Connect-as dialog. Returns the advice object (default when absent),
    /// which also says whether signing in can work at all.
    /// </summary>
    private JsonElement RenderGuestAdvice(JsonElement root)
    {
        var advice = root.TryGetProperty("advice", out var adviceElement) && adviceElement.ValueKind == JsonValueKind.Object
            ? adviceElement : default;
        var headline = advice.ValueKind == JsonValueKind.Object ? GetStringOr(advice, "headline", "") : "";
        _lastGuestAdviceDetail = advice.ValueKind == JsonValueKind.Object ? GetStringOr(advice, "detail", "") : "";
        if (string.IsNullOrEmpty(headline))
        {
            GuestAdviceBox.Visibility = Visibility.Collapsed;
            return advice;
        }
        GuestAdviceHeadline.Text = headline;
        GuestAdviceDetail.Text = _lastGuestAdviceDetail;
        GuestAdviceBox.Visibility = Visibility.Visible;
        return advice;
    }

    /// <summary>
    /// Link-speed warning: the Drobo's own report of a slow network link.
    /// Mirrored onto the Settings tab's copy of the same box too -- both
    /// read from this one /api/shares answer, so they can never disagree,
    /// and Settings never needs a network fetch of its own for this part.
    /// </summary>
    private void RenderLinkWarning(JsonElement root)
    {
        var link = root.TryGetProperty("link", out var linkElement) && linkElement.ValueKind == JsonValueKind.Object ? linkElement : default;
        bool degraded = link.ValueKind == JsonValueKind.Object && IsTrue(link, "degraded");
        if (!degraded)
        {
            LinkWarningBox.Visibility = Visibility.Collapsed;
            SettingsLinkWarningBox.Visibility = Visibility.Collapsed;
            return;
        }
        LinkWarning.Text = GetStringOr(link, "note", "");
        LinkWarningBox.Visibility = Visibility.Visible;
        SettingsLinkWarning.Text = LinkWarning.Text;
        SettingsLinkWarningBox.Visibility = Visibility.Visible;
    }

    /// <summary>False only for an explicit <c>"can_sign_in": false</c> in the
    /// advice; a missing advice object or key leaves it true.</summary>
    private static bool CanSignInFrom(JsonElement advice) =>
        advice.ValueKind != JsonValueKind.Object
        || !advice.TryGetProperty("can_sign_in", out var canSignInElement)
        || canSignInElement.ValueKind != JsonValueKind.False;

    /// <summary>One share's row, with its connection state from Windows (or,
    /// for the simulator, from <c>_simulatedConnections</c>) and its per-user
    /// access line.</summary>
    private ShareRow BuildShareRow(JsonElement share, List<SmbConnections.ActiveConnection> windowsConnections,
                                   bool canSignIn, string? blockedReason)
    {
        var unc = GetStringOr(share, "unc", "");
        var match = windowsConnections.FirstOrDefault(connection =>
            string.Equals(connection.RemoteUnc.TrimEnd('\\'), unc.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase));
        bool connected = !string.IsNullOrEmpty(match.RemoteUnc);
        string? driveLetter = connected && !string.IsNullOrEmpty(match.LocalDeviceName) ? match.LocalDeviceName : null;
        if (IsSimulator)
        {
            // Windows' own list is meaningless for a simulated share.
            connected = _simulatedConnections.TryGetValue(unc, out var simLetter);
            driveLetter = connected ? simLetter : null;
        }
        bool timeMachine = IsTrue(share, "time_machine");
        var usersText = DescribeUserAccess(share);

        return new ShareRow
        {
            Name = GetStringOr(share, "name", ""),
            Unc = unc,
            IsTimeMachine = timeMachine,
            TimeMachineVisibility = timeMachine ? Visibility.Visible : Visibility.Collapsed,
            IsConnected = connected,
            DriveLetter = driveLetter,
            ConnectionText = (connected
                ? (driveLetter != null ? $"Connected as {driveLetter}" : "Connected (no drive letter)")
                : "Not connected")
                + (IsSimulator && connected ? "  ·  simulated" : ""),
            CanSignIn = canSignIn,
            SignInBlockedReason = blockedReason,
            UsersText = usersText,
            UsersVisibility = usersText.Length == 0 ? Visibility.Collapsed : Visibility.Visible,
        };
    }

    /// <summary>
    /// Per-user access. Each user's "access" description is the agent's own
    /// wording (shares.py's ACCESS_LEVELS) shown verbatim -- it hedges
    /// honestly about the codes nobody has confirmed, and that hedging must
    /// reach the user intact. The fallback below only covers a record that
    /// arrived with a code but no description at all. Empty when the share
    /// lists no users.
    /// </summary>
    private static string DescribeUserAccess(JsonElement share)
    {
        if (!share.TryGetProperty("users", out var usersArray) || usersArray.ValueKind != JsonValueKind.Array)
            return "";

        var userAccessParts = new List<string>();
        foreach (var user in usersArray.EnumerateArray())
        {
            if (user.ValueKind != JsonValueKind.Object) continue;
            userAccessParts.Add(DescribeOneUserAccess(user));
        }
        return userAccessParts.Count == 0 ? "" : "Access: " + string.Join("  ·  ", userAccessParts);
    }

    /// <summary>"name: access" for one user record.</summary>
    private static string DescribeOneUserAccess(JsonElement user)
    {
        var userName = GetStringOr(user, "name", "");
        if (userName.Length == 0) userName = "(unnamed)";
        var described = GetStringOr(user, "access", "");
        if (described.Length == 0)
        {
            var code = GetStringOr(user, "access_code", "");
            described = code.Length == 0 ? "access unknown"
                                         : $"code {code} (not yet mapped)";
        }
        return $"{userName}: {described}";
    }

    /// <summary>
    /// Double-clicking a share row opens it -- the same thing the Open button
    /// does, through the same code, so it prompts for the Drobo login first if
    /// the share is not connected yet. Single clicks fall through untouched so
    /// the row's own buttons keep working; only a double-click acts.
    /// </summary>
    private void ShareRow_MouseLeftButtonDown(object sender, System.Windows.Input.MouseButtonEventArgs e)
    {
        if (e.ClickCount != 2) return;
        // A double-click that landed ON a button must not ALSO open the share
        // -- the button's own click already fired. Only act for the row body.
        if (e.OriginalSource is DependencyObject source && FindAncestorButton(source) != null) return;
        e.Handled = true;
        ShareOpen_Click(sender, e);
    }

    /// <summary>The nearest Button at or above <paramref name="element"/> in the
    /// visual tree, or null -- how a row's double-click tells "on a button"
    /// from "on the row".</summary>
    private static System.Windows.Controls.Button? FindAncestorButton(DependencyObject element)
    {
        while (element != null)
        {
            if (element is System.Windows.Controls.Button button) return button;
            element = System.Windows.Media.VisualTreeHelper.GetParent(element);
        }
        return null;
    }

    /// <summary>Open = browse the share's files in this app. An unconnected
    /// share is signed in to first, because Windows would refuse the
    /// unauthenticated read the browser would otherwise make.</summary>
    private async void ShareOpen_Click(object sender, RoutedEventArgs e)
    {
        var row = (ShareRow)((FrameworkElement)sender).DataContext;

        if (!row.IsConnected)
        {
            // Opening an unconnected share would just get silently refused by
            // Windows (the guest logon Windows 11 blocks) -- ask for
            // credentials first instead of launching Explorer at a path it
            // can't reach.
            bool connected = await PromptConnect(row);
            if (!connected) return;
        }

        if (IsSimulator)
        {
            MessageBox.Show(this,
                $"You are signed in to {row.Name} on the simulated Drobo. It is a pretend " +
                "device with no real files, so there is nothing to browse. On a real Drobo " +
                "this opens the share's files.",
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Information);
            return;
        }

        // Open = view the files IN THIS APP (maintainer's call, 2026-08-17). It
        // used to hand the UNC path to Explorer. The browser window has its
        // own "Open in Explorer" button for anyone who wants the old behaviour,
        // so nothing is lost -- it is one click further away instead of the
        // default. The session established above is what lets it read.
        try
        {
            var browser = new ShareBrowserWindow(row.Name, row.Unc) { Owner = this };
            browser.Show();
        }
        catch (Exception ex)
        {
            MessageBox.Show(this, "Could not open the share: " + ex.Message,
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Warning);
        }
    }

    private async void ShareConnectAs_Click(object sender, RoutedEventArgs e)
    {
        var row = (ShareRow)((FrameworkElement)sender).DataContext;
        await PromptConnect(row);
    }

    private async Task<bool> PromptConnect(ShareRow row)
    {
        var dialog = new ConnectShareDialog(row.Name, row.Unc, SmbConnections.NextFreeDriveLetter(), _lastGuestAdviceDetail,
                                            IsSimulator ? SimulatedSignIn(row) : null)
        {
            Owner = this,
        };
        // Connected-but-not-saved counts as connected however the dialog was
        // closed, its title-bar button included -- see ConnectShareDialog.
        bool ok = dialog.ShowDialog() == true || dialog.ConnectedButLoginNotSaved;
        if (ok) await RefreshShares();
        return ok;
    }

    /// <summary>
    /// The Connect dialog's login check when the agent runs the simulator:
    /// asks the simulated Drobo, and records a success in
    /// _simulatedConnections. Returns a Win32 code, so the dialog shows the
    /// same wording for a wrong password as it would against real hardware.
    /// </summary>
    private Func<string?, string, string, Task<int>> SimulatedSignIn(ShareRow row) =>
        async (driveLetter, username, password) =>
        {
            const int ERROR_BAD_NETPATH = 53;       // "The Drobo didn't answer."
            const int ERROR_UNEXP_NET_ERR = 59;
            try
            {
                var (ok, root) = await PostJson("/api/mock/sign-in",
                    new { share = row.Name, username, password });
                if (!ok) return ERROR_UNEXP_NET_ERR;
                int code = GetInt32Or(root, "win32_error", ERROR_UNEXP_NET_ERR);
                if (code == 0) _simulatedConnections[row.Unc] = driveLetter;
                return code;
            }
            catch
            {
                return ERROR_BAD_NETPATH;
            }
        };

    /// <summary>Ends Windows' session to the share (its drive letter if it has
    /// one, else the UNC path), then refreshes the rows so the button reflects
    /// what Windows now says. A simulated share is only forgotten
    /// locally.</summary>
    private async void ShareDisconnect_Click(object sender, RoutedEventArgs e)
    {
        var row = (ShareRow)((FrameworkElement)sender).DataContext;
        if (!row.IsConnected) return;

        if (IsSimulator)
        {
            _simulatedConnections.Remove(row.Unc);
            await RefreshShares();
            return;
        }

        // The IsConnected check above happens BEFORE the await, so on its own
        // it does not stop a second click: both pass it while the first
        // disconnect is still running, and the second one then fails because
        // the drive is already gone -- popping an error dialog at someone whose
        // only crime was double-clicking. Disabling the button for the duration
        // is the fix; re-enabled in `finally` so a thrown disconnect cannot
        // leave a dead button behind.
        var button = sender as System.Windows.Controls.Button;
        if (button is not null)
        {
            if (!button.IsEnabled) return;   // already disconnecting this row
            button.IsEnabled = false;
        }

        try
        {
            string target = row.DriveLetter ?? row.Unc;
            int code = await Task.Run(() => SmbConnections.Disconnect(target));
            if (code != 0)
            {
                MessageBox.Show(this, SmbConnections.DescribeError(code, _lastGuestAdviceDetail),
                    "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Warning);
            }
            await RefreshShares();
        }
        finally
        {
            // RefreshShares rebuilds the rows, so this button may already be
            // detached from the visual tree by now -- setting IsEnabled on it
            // is harmless either way.
            if (button is not null) button.IsEnabled = true;
        }
    }

    private async void NewShare_Click(object sender, RoutedEventArgs e)
    {
        // The rendered rows double as the duplicate list for the dialog's
        // inline check. If they are stale (or never loaded), the agent's own
        // check still answers with a 400 the dialog shows verbatim.
        var existing = _shares.Select(s => s.Name).ToList();
        // The Drobo that list was read from, which the create is made
        // against, kept now: the list is read again on every tick while the
        // dialog is open.
        var sharesEsaId = _sharesEsaId;
        var dialog = new NewShareDialog(existing,
            name => PostShareWrite("/api/shares/create", new { name }, sharesEsaId))
        {
            Owner = this,
        };
        if (dialog.ShowDialog() == true)
        {
            // The dialog closes for a success AND for a write nobody could
            // settle, so the outcome comes back with the message: the refresh
            // below is what shows whether an unsettled create actually landed.
            ShowConfigResult(ShareManageResult, dialog.ResultOutcome, dialog.ResultMessage);
            await RefreshShares();
        }
    }

    private async void ShareDelete_Click(object sender, RoutedEventArgs e)
    {
        var row = (ShareRow)((FrameworkElement)sender).DataContext;
        // The Drobo this row was read from, kept now for the same reason as
        // in NewShare_Click: if the agent watches another Drobo by the time
        // Delete is pressed, the agent refuses rather than delete that
        // Drobo's share of the same name.
        var sharesEsaId = _sharesEsaId;
        var dialog = new DeleteShareDialog(row.Name,
            confirmName => PostShareWrite("/api/shares/delete",
                new { name = row.Name, confirm_name = confirmName }, sharesEsaId))
        {
            Owner = this,
        };
        if (dialog.ShowDialog() == true)
        {
            ShowConfigResult(ShareManageResult, dialog.ResultOutcome, dialog.ResultMessage);
            await RefreshShares();
        }
    }

    /// <summary>
    /// One share create/delete POST, packaged for the dialogs: the same
    /// outcome reading and message-building as ApplyConfig (the agent's words
    /// verbatim, the read-back suffix only where it adds something, the
    /// simulated tag), but returned to the caller instead of rendered into a
    /// fixed result box -- the dialog shows a plain failure inline, and hands
    /// anything else back to the Shares tab, which has the share list to show
    /// beside it. One request per call; retrying is the user's decision, never
    /// this method's, and least of all after an unsettled write.
    /// </summary>
    private async Task<(WriteOutcome outcome, string message)> PostShareWrite(string path, object body, string madeAgainstEsaId)
    {
        try
        {
            var (okStatus, root) = await PostWriteJson(path, body, madeAgainstEsaId);
            var outcome = WriteOutcomes.FromAgentAnswer(okStatus, root);
            return (outcome, outcome.Succeeded()
                ? BuildWriteSuccessMessage(root, outcome)
                : GetStringOr(root, "error", "The Drobo did not accept that."));
        }
        catch (Exception ex)
        {
            // Unsettled closes the dialog, so a create or delete that may
            // have applied is not one click from being sent again.
            return (WriteOutcomes.FromTransportFailure(ex), WriteOutcomes.DescribeTransportFailure(ex));
        }
    }

    /// <summary>The agent's model strings carry runs of internal padding
    /// (e.g. "ACME      DISK-3000A") -- collapse them to single spaces for display.</summary>
    private static string CollapseWhitespace(string text) =>
        string.Join(" ", text.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));

    /// <summary>Turns a unix-seconds timestamp into "4m ago"-style text.</summary>
    private static string FormatRelativeTime(double unixSeconds)
    {
        if (unixSeconds <= 0) return "unknown";
        var then = DateTimeOffset.FromUnixTimeMilliseconds((long)(unixSeconds * 1000));
        var span = DateTimeOffset.UtcNow - then;
        if (span.TotalSeconds < 0) return "just now";
        if (span.TotalMinutes < 1) return "just now";
        if (span.TotalMinutes < 60) return $"{(int)span.TotalMinutes}m ago";
        if (span.TotalHours < 24) return $"{(int)span.TotalHours}h ago";
        return $"{(int)span.TotalDays}d ago";
    }

    /// <summary>The header's state when the AGENT could not be read (down,
    /// or the token rejected): the neutral "unreachable" pill and the reason
    /// under the device name. The numbers below are left as they were.</summary>
    private void ShowAgentUnreachable(string message)
    {
        SetOverallStatePill("unreachable", UnknownBrush, "#22262E", "#39424D");
        SettingsFirmware.Text = "Not connected to a Drobo";
        DeviceSub.Text = message;
        Footer.Text = "Last attempt failed at " + DateTime.Now.ToString("HH:mm:ss");

        // This path is "cannot reach the AGENT", which is a different problem
        // from "cannot reach the Drobo" -- and the banner's claim comes from the
        // agent, so with the agent gone we have no current reading to show. Left
        // on screen it would be a stale assertion about a check nobody has run
        // since. Clear it.
        ShowNetworkHint(default);
    }

    /// <summary>
    /// Show (or hide) the standing firmware note.
    ///
    /// Gated on the agent's <c>notable</c> flag alone. Which versions matter,
    /// and why, live in drobo_nasd/firmware.py — if that judgement ever changes
    /// this window needs no edit, and there is no second copy of the rule to
    /// drift out of step with the web dashboard.
    /// </summary>
    private void ShowFirmwareAdvisory(JsonElement advisory)
    {
        bool notable = advisory.ValueKind == JsonValueKind.Object
                       && advisory.TryGetProperty("notable", out var notableElement)
                       && notableElement.ValueKind == JsonValueKind.True;
        if (!notable)
        {
            FirmwareBox.Visibility = Visibility.Collapsed;
            return;
        }
        FirmwareHeadline.Text = GetStringOr(advisory, "headline", "");
        FirmwareDetail.Text = GetStringOr(advisory, "detail", "");
        FirmwareBox.Visibility = Visibility.Visible;
    }

    /// <summary>
    /// Show (or hide) the "this PC is on a different network" banner.
    ///
    /// The check itself lives in the agent, in drobo_nasd.netcheck -- one
    /// implementation, so this window and the web dashboard can never end up
    /// telling you different stories about the same two addresses. All this
    /// does is render what it was handed.
    ///
    /// Pass <c>default</c> to hide it. Every field is optional on the wire, but
    /// the banner is never shown with an empty headline: a warning strip with
    /// no text in it is worse than no warning strip.
    /// </summary>
    private void ShowNetworkHint(JsonElement hint)
    {
        if (hint.ValueKind != JsonValueKind.Object)
        {
            NetworkBox.Visibility = Visibility.Collapsed;
            return;
        }

        var headline = GetStringOr(hint, "headline", "");
        if (headline.Length == 0)
        {
            NetworkBox.Visibility = Visibility.Collapsed;
            return;
        }

        NetworkHeadline.Text = headline;
        NetworkDetail.Text = GetStringOr(hint, "detail", "");
        NetworkCaveat.Text = GetStringOr(hint, "caveat", "");
        NetworkDetail.Visibility = NetworkDetail.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        NetworkCaveat.Visibility = NetworkCaveat.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        NetworkBox.Visibility = Visibility.Visible;
    }

    /// <summary>
    /// Temperature and uptime for the device header, when we have them.
    ///
    /// The chassis temperature comes from a command the Drobo answers only
    /// sometimes, so a reading can be a few minutes old. It is therefore shown
    /// WITH its age, always -- an old number presented as current would be a
    /// lie, and the whole point of this reading is that you can trust it.
    /// When the device hasn't answered yet, both are simply absent rather than
    /// shown as a dash or a zero.
    /// </summary>
    private static string FormatDeviceExtras(JsonElement device)
    {
        var extras = new System.Text.StringBuilder();
        AppendTemperature(extras, device);

        if (device.TryGetProperty("uptime_seconds", out var uptimeElement)
            && uptimeElement.ValueKind == JsonValueKind.Number
            && uptimeElement.TryGetInt64(out var uptimeSeconds))
        {
            var days = uptimeSeconds / 86400;
            var hours = (uptimeSeconds % 86400) / 3600;
            extras.Append("  ·  up ");
            extras.Append(days > 0 ? $"{days} day{(days == 1 ? "" : "s")}{(hours > 0 ? $" {hours}h" : "")}"
                    : hours > 0 ? $"{hours}h"
                    : $"{Math.Max(1, uptimeSeconds / 60)}m");
        }

        return extras.ToString();
    }

    /// <summary>The chassis temperature, followed by its age whenever the agent
    /// says when it was read -- see FormatDeviceExtras for why the age is
    /// shown.</summary>
    private static void AppendTemperature(System.Text.StringBuilder extras, JsonElement device)
    {
        if (!device.TryGetProperty("temperature_c", out var temperatureElement)
            || temperatureElement.ValueKind != JsonValueKind.Number)
            return;

        // Rounded rather than GetInt32, which throws on 41.5.
        extras.Append($"  ·  {temperatureElement.GetDouble():0} °C");
        if (!device.TryGetProperty("temperature_at", out var measuredAtElement)
            || measuredAtElement.ValueKind != JsonValueKind.Number)
            return;

        var ageSeconds = DateTimeOffset.UtcNow.ToUnixTimeSeconds() - (long)measuredAtElement.GetDouble();
        extras.Append(ageSeconds < 90 ? " (just now)"
                : ageSeconds < 3600 ? $" ({ageSeconds / 60}m ago)"
                : $" ({ageSeconds / 3600}h ago)");
    }

    /// <summary>
    /// Paints the header and the Status tab from one /api/status answer. A
    /// payload with no reading in it changes only the state (pill, banners,
    /// footer) and leaves the last real figures on screen -- the comment at
    /// the top of the method says why.
    /// </summary>
    private void RenderStatus(JsonElement status)
    {
        // NOT every /api/status payload is a reading, and this method used to
        // assume otherwise. Two ways that went wrong, both found by review on
        // 2026-07-28:
        //
        //  1. CRASH. An agent that has started but not yet finished its first
        //     poll answers {"reachable": false, "error": "no reading taken
        //     yet", ...} with NO device, capacity or drives keys at all. The
        //     unguarded GetProperty("device") below threw KeyNotFoundException,
        //     inside an async void handler, which in WPF means the app simply
        //     disappears. Connecting to a just-started agent is not an exotic
        //     case -- START DROBO DASHBOARD.bat launches both together.
        //
        //  2. LIES. When the Drobo is unreachable the agent sends a Snapshot
        //     built from defaults: zero capacity, blank device, no drives.
        //     Painting those over the panels replaced the last known-good
        //     reading with "0 B / 0 B" and an empty bay list -- which reads as
        //     "your array is empty", not "we could not ask just now".
        //
        // Both are the same mistake. A payload with no reading in it updates
        // the STATE (pill, banners, footer) and leaves the NUMBERS alone,
        // because the last real reading is still the best information we have
        // and stale-but-labelled beats confidently wrong.
        // "reachable" is part of the test, not just key presence: an
        // unreachable poll DOES carry all three keys, filled with a default
        // Snapshot's zeros. Case 2 above is precisely that payload, so a
        // presence check alone would let it through and repaint the panels.
        bool reachableNow = status.TryGetProperty("reachable", out var reachableElement)
                            && reachableElement.ValueKind == JsonValueKind.True;
        // `device` is fetched on its own line rather than inside the && chain:
        // short-circuiting would leave it definitely-unassigned for the code
        // after the guard, which the compiler rightly refuses.
        bool hasDevice = status.TryGetProperty("device", out var device)
                         && device.ValueKind == JsonValueKind.Object;
        // Kinds, not just presence: `"capacity": null` or `"drives": null`
        // threw inside the renderers until 2026-11-02, which RefreshStatus
        // reported as "Cannot reach the agent".
        bool hasReading = reachableNow && hasDevice
                          && status.TryGetProperty("capacity", out var capacityElement)
                          && capacityElement.ValueKind == JsonValueKind.Object
                          && status.TryGetProperty("drives", out var drivesElement)
                          && drivesElement.ValueKind == JsonValueKind.Array;

        if (!hasReading)
        {
            RenderNoReading(status);
            return;
        }

        RenderDeviceHeader(status, device);
        RenderOverallState(status);

        var packHealth = ReadPackHealth(status);
        RenderCapacity(status, packHealth);
        RenderRebuildNotice(packHealth);
        RenderDriveBays(status);

        RenderPerformance(status);
        RenderHardwareHealth(status);
        RenderVolumes(status);

        Footer.Text = "Updated " + DateTime.Now.ToString("HH:mm:ss") + "  ·  polling every 10s";
    }

    /// <summary>A payload with no reading in it: the state is updated (pill,
    /// subtitle, footer, network banner) and every figure below is left as the
    /// last real reading painted it.</summary>
    private void RenderNoReading(JsonElement status)
    {
        SetOverallStatePill("unreachable", UnknownBrush, "#22262E", "#39424D");
        SettingsFirmware.Text = "Not connected to a Drobo";
        DeviceSub.Text = GetStringOr(status, "error", "Waiting for the first reading from the agent.");
        Footer.Text = "No reading at " + DateTime.Now.ToString("HH:mm:ss");
        _lastOverallState = "unreachable";
        ShowNetworkHint(status.TryGetProperty("network_hint", out var networkHintElement)
                        && networkHintElement.ValueKind == JsonValueKind.Object ? networkHintElement : default);
    }

    /// <summary>The device name, the firmware line on the Settings tab, and the
    /// subtitle under the name. Also notices a change of driver, because a
    /// simulated connection must never survive a switch to real
    /// hardware, and a change of Drobo (see NoticeWhichDrobo).</summary>
    private void RenderDeviceHeader(JsonElement status, JsonElement device)
    {
        DeviceName.Text = GetStringOr(device, "name", "Drobo");
        SettingsFirmware.Text = $"{GetStringOr(device, "firmware", "unknown")}  ({GetStringOr(device, "model", "Drobo")})";

        // A different driver means a different Drobo: a simulated connection
        // must never survive a switch to real hardware, or the Shares tab would
        // claim a real share is open when Windows has no session to it.
        var source = GetStringOr(status, "source", "");
        if (!string.Equals(source, _lastDriverName, StringComparison.OrdinalIgnoreCase))
            _simulatedConnections.Clear();
        _lastDriverName = source;
        NoticeWhichDrobo(GetStringOr(device, "serial", ""));

        DeviceSub.Text = $"{GetStringOr(device, "model", "")}  ·  firmware {GetStringOr(device, "firmware", "?")}"
                       + $"  ·  {GetStringOr(device, "ip", "")}  ·  {GetStringOr(status, "source", "")} driver"
                       + FormatDeviceExtras(device);
    }

    /// <summary>
    /// Remembers which Drobo this window shows and, when a reading is of a
    /// different one, puts away what was read from the first and could be
    /// acted on: the DroboApps list (Refresh reads the new one's), the
    /// Advanced Configuration card's values (read again if the card is open),
    /// the Settings tab's network settings, and the results of the first
    /// Drobo's changes. The share list needs nothing here: it is read again
    /// on every tick. A status token on screen is put away too: tokens are
    /// the agent's, not a Drobo's, but a secret belongs on screen only while
    /// it is being copied, and a change of Drobo means that moment has gone.
    ///
    /// The agent can be switched to another Drobo while this window shows the
    /// first -- from a browser page (POST /api/drobo/select), or by a restart
    /// that finds the other unit. Until 2026-11-21 this app noticed a change
    /// of driver but not of Drobo, and no change said which Drobo it was made
    /// against, so a share deleted from a list still showing Drobo A went to
    /// Drobo B's share of the same name. Each change now carries the serial
    /// it was made against and the agent refuses it when it watches another;
    /// this keeps the window from offering such changes in the first place.
    /// </summary>
    private void NoticeWhichDrobo(string serial)
    {
        bool anotherDrobo = DroboSelection.IsAnotherDrobo(_shownEsaId, serial);
        if (!string.IsNullOrEmpty(serial)) _shownEsaId = serial;
        if (!anotherDrobo) return;

        ForgetDroboAppsList();
        foreach (var resultBox in new[] { ShareManageResult, BrightnessResult, SpindownResult, AccessResult })
            resultBox.Visibility = Visibility.Collapsed;
        IdentifyResultBox.Visibility = Visibility.Collapsed;
        HideSettingsTabConfig();
        ForgetShownStatusToken();
        if (_adminUnlocked) _ = LoadAdvancedCurrentValues();
    }

    /// <summary>Clears the DroboApps list and what was said about it, as
    /// before the first Refresh.</summary>
    private void ForgetDroboAppsList()
    {
        _droboApps.Clear();
        DroboAppsSdk.Text = "";
        DroboAppsError.Visibility = Visibility.Collapsed;
        DroboAppsActionResult.Visibility = Visibility.Collapsed;
        DroboAppsEmpty.Text = "Press Refresh to see what's installed on your Drobo.";
        DroboAppsEmpty.Visibility = Visibility.Visible;
    }

    /// <summary>The overall-state pill, the network and firmware banners, and
    /// the name and state remembered for the tray icon. Runs after
    /// RenderDeviceHeader, whose device name it remembers.</summary>
    private void RenderOverallState(JsonElement status)
    {
        var state = GetStringOr(status, "overall_state", "unknown");
        var reachable = IsTrue(status, "reachable");
        state = reachable ? state : "unreachable";
        switch (state)
        {
            case "ok":       SetOverallStatePill(state, OkBrush, "#10281B", "#46C07A"); break;
            case "warning":  SetOverallStatePill(state, WarningBrush, "#2E2311", "#E9A83C"); break;
            case "failed":   SetOverallStatePill(state, FailedBrush, "#301714", "#E2564B"); break;
            default:         SetOverallStatePill(state, UnknownBrush, "#22262E", "#39424D"); break;
        }

        // "unreachable" on its own reads as "your NAS has died". Often it
        // means nothing more than that Windows has auto-joined a different
        // Wi-Fi network, and the array is healthy throughout -- so when the
        // agent can tell that is what
        // happened, say so here rather than let someone go and check on a Drobo
        // that is fine. network_hint is null unless the device is unreachable
        // AND the mismatch actually explains it, so its presence is the whole
        // test; see monitor._network_hint.
        ShowNetworkHint(status.TryGetProperty("network_hint", out var networkHintElement)
                        && networkHintElement.ValueKind == JsonValueKind.Object ? networkHintElement : default);

        // A standing note about the running firmware, for the two builds Drobo
        // withdrew. `notable` is the agent's single decision -- this window
        // never has to know which versions those are.
        ShowFirmwareAdvisory(status.TryGetProperty("firmware_advisory", out var firmwareAdvisoryElement)
                             && firmwareAdvisoryElement.ValueKind == JsonValueKind.Object ? firmwareAdvisoryElement : default);

        // Remembered for the tray icon's tooltip/badge -- see RefreshStatus(),
        // which hands these to TrayIconManager.UpdateStatus once alerts for
        // this same tick are in too.
        _lastDeviceName = DeviceName.Text;
        _lastOverallState = state;
    }

    /// <summary>The fill levels at which the capacity bar turns red and amber,
    /// used only when the device has not reported its own (see
    /// RenderCapacity).</summary>
    private const double DefaultRedThresholdFraction = 0.95;
    private const double DefaultYellowThresholdFraction = 0.85;

    /// <summary>The status payload's pack_health object, or default when it
    /// is absent.</summary>
    private static JsonElement ReadPackHealth(JsonElement status) =>
        status.TryGetProperty("pack_health", out var packHealthElement) && packHealthElement.ValueKind == JsonValueKind.Object
            ? packHealthElement : default;

    /// <summary>The CAPACITY card: the five figures and the bar, coloured by
    /// the device's own thresholds when it has sent them.</summary>
    private void RenderCapacity(JsonElement status, JsonElement packHealth)
    {
        var capacity = status.GetProperty("capacity");
        long usedBytes = GetInt64OrZero(capacity, "used_bytes"), freeBytes = GetInt64OrZero(capacity, "free_bytes");
        long usableBytes = GetInt64OrZero(capacity, "usable_bytes"), rawBytes = GetInt64OrZero(capacity, "raw_bytes");
        double usedFraction = GetDoubleOrZero(capacity, "used_fraction");
        CapUsed.Text = FormatBytes(usedBytes);
        CapFree.Text = FormatBytes(freeBytes);
        CapUsable.Text = FormatBytes(usableBytes);
        // A real 5N reports no protection figure; FormatProtection says so
        // in words rather than printing an unmeasured 0 B.
        CapProt.Text = FormatProtection(capacity);
        CapRaw.Text = FormatBytes(rawBytes);

        // The device reports its own alert levels (mRedThreshold/mYellowThreshold,
        // as fractions) in pack_health -- prefer those over the hardcoded
        // defaults whenever it has actually told us, same rule monitor.py's
        // own evaluation follows server-side.
        double redThreshold = ReadThresholdFraction(packHealth, "red_threshold_fraction", DefaultRedThresholdFraction);
        double yellowThreshold = ReadThresholdFraction(packHealth, "yellow_threshold_fraction", DefaultYellowThresholdFraction);
        CapBar.Background = usedFraction >= redThreshold ? FailedBrush : usedFraction >= yellowThreshold ? WarningBrush : AccentBrush;
        double filled = Math.Max(0, Math.Min(1.0, usedFraction));
        CapBarFillCol.Width = new GridLength(filled, GridUnitType.Star);
        CapBarRestCol.Width = new GridLength(1 - filled, GridUnitType.Star);
    }

    /// <summary>One of pack_health's threshold fractions, or
    /// <paramref name="defaultFraction"/> when the device did not send it as a
    /// number.</summary>
    private static double ReadThresholdFraction(JsonElement packHealth, string key, double defaultFraction) =>
        packHealth.ValueKind == JsonValueKind.Object
        && packHealth.TryGetProperty(key, out var thresholdElement) && thresholdElement.ValueKind == JsonValueKind.Number
            ? thresholdElement.GetDouble() : defaultFraction;

    /// <summary>
    /// Calm by default: this notice only appears when the pack is actually
    /// rebuilding or was double-degraded -- see PackHealth's docstring in
    /// models.py. Wording matches webui.py's rebuildPanel exactly, so the
    /// two front-ends never say something different about the same array.
    /// </summary>
    private void RenderRebuildNotice(JsonElement packHealth)
    {
        long doubleDegraded = packHealth.ValueKind == JsonValueKind.Object ? GetInt64OrZero(packHealth, "double_degraded_count") : 0;
        long relayout = packHealth.ValueKind == JsonValueKind.Object ? GetInt64OrZero(packHealth, "relayout_count") : 0;
        if (doubleDegraded > 0)
        {
            RebuildNote.Text = $"Double-degraded count is {doubleDegraded} -- two drives were degraded at "
                              + "once; the array's protection may have been exhausted.";
            RebuildBox.Visibility = Visibility.Visible;
        }
        else if (relayout > 0)
        {
            RebuildNote.Text = $"Relayout count is {relayout} -- rebuilding, this is normal after a drive change.";
            RebuildBox.Visibility = Visibility.Visible;
        }
        else
        {
            RebuildBox.Visibility = Visibility.Collapsed;
        }
    }

    /// <summary>
    /// The drive bays -- one dense line per bay; the 5N has exactly five bays
    /// and the agent reports exactly five (esatm._trim_phantom_slots already
    /// strips a phantom sixth), so this never needs to page.
    /// </summary>
    private void RenderDriveBays(JsonElement status)
    {
        _bays.Clear();
        foreach (var drive in status.GetProperty("drives").EnumerateArray())
        {
            bool present = IsTrue(drive, "present");
            int bay = GetInt32Or(drive, "bay", 0);
            _bays.Add(present ? BuildDriveRow(drive, bay) : BuildEmptyBayRow(bay));
        }
    }

    private static DriveRow BuildEmptyBayRow(int bay) => new()
    {
        BayLabel = "Bay " + bay, ModelSerial = "empty bay", Firmware = "",
        Size = "", StateText = "empty", StateBrush = MutedBrush, Stripe = BrushFromHex("#39424D"),
    };

    /// <summary>One occupied bay: model and serial, state (with temperature
    /// when the drive reports one), size, and the error-count and SSD-life
    /// flags only when they are worth a look.</summary>
    private static DriveRow BuildDriveRow(JsonElement drive, int bay)
    {
        var driveState = GetStringOr(drive, "state", "unknown");
        var brush = driveState switch { "ok" => OkBrush, "warning" => WarningBrush, "failed" => FailedBrush, _ => UnknownBrush };
        double? temperatureC = drive.TryGetProperty("temperature_c", out var temperatureElement) && temperatureElement.ValueKind == JsonValueKind.Number
            ? temperatureElement.GetDouble() : (double?)null;
        var stateWithTemperature = temperatureC.HasValue ? $"{driveState}  {temperatureC:0.0}°C" : driveState;

        var model = CollapseWhitespace(GetStringOr(drive, "model", "disk"));
        var serial = GetStringOr(drive, "serial", "");
        var modelSerial = string.IsNullOrEmpty(serial) ? model : $"{model}  ·  {serial}";

        // Noisy extras only when they matter -- a healthy drive shows
        // neither of these, so the array reads clean at a glance and a
        // sick one stands out instead of "0 errors" cluttering every row.
        long errorCount = GetInt64OrZero(drive, "error_count");
        long ssdLifePercent = drive.TryGetProperty("ssd_life_remaining", out var ssdLifeElement) && ssdLifeElement.ValueKind == JsonValueKind.Number
                              && ssdLifeElement.TryGetInt64(out var ssdLifeReported)
            ? ssdLifeReported : 100;
        var flagParts = new List<string>();
        if (errorCount > 0) flagParts.Add($"{errorCount} error{(errorCount == 1 ? "" : "s")}");
        if (ssdLifePercent < 100) flagParts.Add($"life {ssdLifePercent}%");
        var flags = string.Join("  ·  ", flagParts);

        return new DriveRow
        {
            BayLabel = "Bay " + bay,
            ModelSerial = modelSerial,
            Firmware = GetStringOr(drive, "firmware_rev", ""),
            Size = FormatBytes(GetInt64OrZero(drive, "capacity_bytes")),
            StateText = stateWithTemperature,
            StateBrush = brush,
            Stripe = brush,
            Flags = flags,
            // Amber for both -- a nonzero error count and reduced SSD life
            // are both "worth a look", not "this drive has failed" (a real
            // failure is StateText/StateBrush's job, from the drive's own
            // reported state). Matches the web dashboard, which colours
            // both the same var(--warn) amber.
            FlagsBrush = WarningBrush,
            FlagsVisibility = flagParts.Count == 0 ? Visibility.Collapsed : Visibility.Visible,
        };
    }

    /// <summary>
    /// The volumes the pack is carved into — what Windows shows as drive letters.
    ///
    /// <para>
    /// Read from the status greeting, so this costs no extra command and no
    /// extra connection to a device that measurably tires under load.
    /// </para>
    /// <para>
    /// The care here is about not lying with a true number. The device reports
    /// a per-volume maximum of about 70 TB. That is a ceiling the volume may
    /// grow to — not its size, and emphatically not free space. A typical
    /// array holds far less usable, so "70 TB" shown alone would read as headroom
    /// that does not exist. It is labelled as a limit and the pack's real
    /// capacity is rendered directly beneath it, always together.
    /// </para>
    /// </summary>
    private void RenderVolumes(JsonElement status)
    {
        _volumes.Clear();

        if (!status.TryGetProperty("volumes", out var volumes) || volumes.ValueKind != JsonValueKind.Array
            || volumes.GetArrayLength() == 0)
        {
            // No volumes reported. Say nothing rather than showing an empty card.
            VolumesCard.Visibility = Visibility.Collapsed;
            return;
        }

        var capacity = status.TryGetProperty("capacity", out var capacityElement) && capacityElement.ValueKind == JsonValueKind.Object
            ? capacityElement : default;
        long usableBytes = capacity.ValueKind == JsonValueKind.Object ? GetInt64OrZero(capacity, "usable_bytes") : 0;
        string packHolds = usableBytes > 0 ? "pack holds " + FormatBytes(usableBytes) : "";

        int volumeCount = 0;
        foreach (var volume in volumes.EnumerateArray())
        {
            _volumes.Add(BuildVolumeRow(volume, packHolds));
            volumeCount++;
        }

        VolumesIntro.Text = BuildVolumesIntro(volumeCount, GetInt64OrZero(status, "max_volumes"));
        VolumesCard.Visibility = Visibility.Visible;
    }

    /// <summary>One volume's row. The "can grow to" ceiling and the pack's real
    /// capacity are set together or not at all -- see VolumeRow for why one
    /// must never be shown without the other.</summary>
    private static VolumeRow BuildVolumeRow(JsonElement volume, string packHolds)
    {
        long lun = GetInt64OrZero(volume, "lun");
        string name = GetStringOr(volume, "name", "");
        if (string.IsNullOrWhiteSpace(name))
            name = "Volume " + (lun + 1);   // the device's own name, or none invented

        var detailParts = new List<string>();
        // Explicit presence check: a volume reporting zero partitions is
        // not the same as one that reported none, and 0 is falsy.
        if (volume.TryGetProperty("partition_count", out var partitionCountElement) && partitionCountElement.ValueKind == JsonValueKind.Number
            && partitionCountElement.TryGetInt64(out var partitionCount))
            detailParts.Add(partitionCount == 1 ? "1 partition" : partitionCount + " partitions");
        string uniqueId = GetStringOr(volume, "unique_id", "");
        if (!string.IsNullOrEmpty(uniqueId)) detailParts.Add("id " + uniqueId);

        long ceilingBytes = GetInt64OrZero(volume, "max_size_bytes");
        return new VolumeRow
        {
            Name = name,
            Detail = string.Join("  ·  ", detailParts),
            Ceiling = ceilingBytes > 0 ? "can grow to " + FormatBytes(ceilingBytes) : "",
            PackHolds = ceilingBytes > 0 ? packHolds : "",
        };
    }

    /// <summary>The sentence above the volume list: how many volumes, out of
    /// how many the device could hold (when it says), and what a volume
    /// is.</summary>
    private static string BuildVolumesIntro(int volumeCount, long maxVolumeCount)
    {
        var intro = volumeCount == 1
            ? "Your Drobo presents its storage as a single volume"
            : $"Your Drobo presents its storage as {volumeCount} volumes";
        if (maxVolumeCount > 0) intro += $", out of {maxVolumeCount} it could hold";
        intro += ". A volume is what appears in Windows as a drive letter; it grows "
               + "as you add drives rather than being a fixed slice.";
        return intro;
    }

    /// <summary>Older than this, the figures carry their age: the agent's
    /// 120s refresh (sysinfo_seconds) plus a minute's slack for the poll
    /// that shows it. Same threshold as webui.py's ACTIVITY_STALE_SECONDS.</summary>
    private const double PerfStaleSeconds = 180;

    /// <summary>
    /// RECENT ACTIVITY on the Status tab. NOT a live throughput reading --
    /// see PerformanceInfo's docstring in models.py and parse_performance's
    /// in sdk/drobo_nasd/sysinfo.py. The device's own counters lag ~25s in both
    /// directions, on top of the agent only re-asking every 120s
    /// (sysinfo_seconds), so this can read Idle while the array is genuinely
    /// busy, and can keep showing motion for a couple of minutes after
    /// activity actually stopped.
    ///
    /// "measured" is the only thing that distinguishes "never reported" from
    /// "genuinely idle" -- the counters themselves default to 0 either way,
    /// so checking read/write/iops directly for presence would be exactly
    /// the falsy-zero trap this app avoids elsewhere (see SeverityRank's
    /// comment above). Absent "performance" is treated the same as
    /// measured=false: IsTrue() already returns false for a missing property,
    /// which is the right default here.
    /// </summary>
    private void RenderPerformance(JsonElement status)
    {
        var perf = status.TryGetProperty("performance", out var performanceElement) && performanceElement.ValueKind == JsonValueKind.Object
            ? performanceElement : default;
        bool measured = perf.ValueKind == JsonValueKind.Object && IsTrue(perf, "measured");

        if (!measured)
        {
            PerfUnknown.Visibility = Visibility.Visible;
            PerfIdle.Visibility = Visibility.Collapsed;
            PerfActive.Visibility = Visibility.Collapsed;
            PerfAge.Visibility = Visibility.Collapsed;
            return;
        }

        // A failed fetch keeps the last figures, and the command port can stop
        // answering for half an hour -- so past one missed refresh, say how old
        // they are, as FormatDeviceExtras does for the temperature. measured_at is
        // absent from an older agent; GetDoubleOrZero() then gives 0 and no age
        // shows.
        double measuredAt = GetDoubleOrZero(perf, "measured_at");
        bool stale = measuredAt > 0
                     && DateTimeOffset.UtcNow.ToUnixTimeSeconds() - measuredAt > PerfStaleSeconds;
        PerfAge.Text = stale
            ? "Last read " + FormatRelativeTime(measuredAt) + " -- the Drobo has not sent newer figures since."
            : "";
        PerfAge.Visibility = stale ? Visibility.Visible : Visibility.Collapsed;

        long readMegabytesPerSecond = GetInt64OrZero(perf, "read_mb_per_s");
        long writeMegabytesPerSecond = GetInt64OrZero(perf, "write_mb_per_s");
        long iops = GetInt64OrZero(perf, "iops");
        bool allZero = readMegabytesPerSecond == 0 && writeMegabytesPerSecond == 0 && iops == 0;

        PerfUnknown.Visibility = Visibility.Collapsed;
        PerfIdle.Visibility = allZero ? Visibility.Visible : Visibility.Collapsed;
        PerfActive.Visibility = allZero ? Visibility.Collapsed : Visibility.Visible;
        if (!allZero)
        {
            PerfRead.Text = $"{readMegabytesPerSecond} MB/s";
            PerfWrite.Text = $"{writeMegabytesPerSecond} MB/s";
            PerfIops.Text = iops.ToString(System.Globalization.CultureInfo.InvariantCulture);
        }
    }

    /// <summary>
    /// BATTERY, POWER &amp; FAN on the Status tab -- the hardware health
    /// readings the status payload already carries (battery/power/fan in
    /// Snapshot.to_dict). Everything here is optional on the wire, because
    /// the real driver cannot read all three on every firmware: a missing
    /// object or state renders as a neutral UNKNOWN pill, and the detail
    /// figures (charge, RPM) simply stay blank when absent -- never a guess,
    /// never a crash.
    /// </summary>
    private void RenderHardwareHealth(JsonElement status)
    {
        var battery = status.TryGetProperty("battery", out var batteryElement) && batteryElement.ValueKind == JsonValueKind.Object ? batteryElement : default;
        var power = status.TryGetProperty("power", out var powerElement) && powerElement.ValueKind == JsonValueKind.Object ? powerElement : default;
        var fan = status.TryGetProperty("fan", out var fanElement) && fanElement.ValueKind == JsonValueKind.Object ? fanElement : default;

        SetHealthPill(BatteryPill, BatteryPillText, ReadHealthState(battery));
        SetHealthPill(PsuPill, PsuPillText, ReadHealthState(power));
        SetHealthPill(FanPill, FanPillText, ReadHealthState(fan));

        BatteryDetail.Text = battery.ValueKind == JsonValueKind.Object
                             && battery.TryGetProperty("charge_pct", out var chargeElement)
                             && chargeElement.ValueKind == JsonValueKind.Number
            ? $"{chargeElement.GetDouble():0.#}% charge" : "";
        FanDetail.Text = fan.ValueKind == JsonValueKind.Object
                         && fan.TryGetProperty("rpm", out var rpm)
                         && rpm.ValueKind == JsonValueKind.Number
            ? $"{rpm.GetDouble():0} RPM" : "";

        // The device's own words about a problem, verbatim -- empty on a
        // healthy unit, so the line only appears when there is something to say.
        var notes = new List<string>();
        var batteryNote = battery.ValueKind == JsonValueKind.Object ? GetStringOr(battery, "note", "") : "";
        if (batteryNote.Length > 0) notes.Add(batteryNote);
        var powerNote = power.ValueKind == JsonValueKind.Object ? GetStringOr(power, "note", "") : "";
        if (powerNote.Length > 0) notes.Add(powerNote);
        HardwareHealthNote.Text = string.Join(Environment.NewLine, notes);
        HardwareHealthNote.Visibility = notes.Count == 0 ? Visibility.Collapsed : Visibility.Visible;
    }

    /// <summary>A battery/power/fan object's "state", or "unknown" when the
    /// object or its state is missing.</summary>
    private static string ReadHealthState(JsonElement element) =>
        element.ValueKind == JsonValueKind.Object ? GetStringOr(element, "state", "unknown") : "unknown";

    /// <summary>One health pill: the state word in the same colours the drive
    /// bays and the header pill use for it. An unrecognised state is still
    /// SHOWN (the device's word, uppercased), just in the neutral colours --
    /// same rule as the raw status codes elsewhere: report, don't interpret.</summary>
    private void SetHealthPill(Border pill, TextBlock text, string state)
    {
        var (fg, bg) = state switch
        {
            "ok"      => (OkBrush, "#10281B"),
            "warning" => (WarningBrush, "#2E2311"),
            "failed"  => (FailedBrush, "#301714"),
            _         => (UnknownBrush, "#22262E"),
        };
        text.Text = string.IsNullOrEmpty(state) ? "UNKNOWN" : state.ToUpperInvariant();
        text.Foreground = fg;
        pill.Background = BrushFromHex(bg);
    }

    /// <summary>The header's overall-state pill: the state word, its colour,
    /// and the pill's fill and outline as hex.</summary>
    private void SetOverallStatePill(string text, Brush fg, string bg, string border)
    {
        StateText.Text = text;
        StateText.Foreground = fg;
        StatePill.Background = BrushFromHex(bg);
        StatePill.BorderBrush = BrushFromHex(border);
    }

    // ---------------------------------------------------------------
    // Settings tab: read-only view of the Drobo's own network configuration
    // ---------------------------------------------------------------

    private async void SettingsRefreshBtn_Click(object sender, RoutedEventArgs e) => await RefreshSettingsConfig();

    /// <summary>
    /// Fetches /api/droboconfig?section=network on demand -- never on the
    /// 10s poll timer. This opens a second connection to the command port,
    /// and that port has been measured to stop answering for a while after
    /// heavy use (see docs/command-surface.md), while network configuration
    /// itself almost never changes. So the user asks for it, explicitly,
    /// only when they actually want to look at it.
    /// </summary>
    private async Task RefreshSettingsConfig()
    {
        SettingsRefreshBtn.IsEnabled = false;
        SettingsRefreshBtn.Content = "Reading…";
        SettingsError.Visibility = Visibility.Collapsed;
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + "/api/droboconfig?section=network");
            request.Headers.Add("X-Agent-Token", Token.Password);
            using var response = await _agentHttpClient.SendAsync(request);
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;

            if (!response.IsSuccessStatusCode)
            {
                // The agent already writes a plain-English reason into "error"
                // for exactly this case -- no live Drobo connection yet, or the
                // command port refused/timed out (502/503). Show that instead
                // of a bare HTTP status code.
                SettingsError.Text = GetStringOr(root, "error", $"The agent returned HTTP {(int)response.StatusCode}.");
                SettingsError.Visibility = Visibility.Visible;
                return;
            }

            var networkConfig = root.TryGetProperty("config", out var configElement)
                      && configElement.TryGetProperty("DRINASConfig", out var nasConfigElement)
                      && nasConfigElement.TryGetProperty("DRINasNetworkConfig", out var networkElement)
                ? networkElement : default;

            if (networkConfig.ValueKind != JsonValueKind.Object)
            {
                // The device answered but with nothing usable this time -- the
                // same ambiguous "empty" reply docs/command-surface.md
                // describes for other commands. Not an error, just try again.
                SettingsError.Text = "The Drobo answered, but without any network configuration this time. Try Refresh again.";
                SettingsError.Visibility = Visibility.Visible;
                return;
            }

            RenderNetworkConfig(networkConfig);

            SettingsEmpty.Visibility = Visibility.Collapsed;
            SettingsGrid.Visibility = Visibility.Visible;
        }
        catch (Exception ex)
        {
            SettingsError.Text = "Could not reach the agent.  (" + ex.Message + ")";
            SettingsError.Visibility = Visibility.Visible;
        }
        finally
        {
            SettingsRefreshBtn.IsEnabled = true;
            SettingsRefreshBtn.Content = "Refresh";
        }
    }

    /// <summary>Fills the Settings tab's network fields from the device's own
    /// DRINasNetworkConfig, verbatim, with a dash for anything it left
    /// empty.</summary>
    private void RenderNetworkConfig(JsonElement networkConfig)
    {
        var ipConfig = networkConfig.TryGetProperty("IPConfig", out var ipElement) && ipElement.ValueKind == JsonValueKind.Object ? ipElement : default;
        var jumbo = networkConfig.TryGetProperty("JumboFramesConfig", out var jumboElement) && jumboElement.ValueKind == JsonValueKind.Object ? jumboElement : default;

        SettingsDeviceName.Text = DashIfEmpty(GetStringOr(networkConfig, "NasName", ""));
        SettingsWorkgroup.Text = DashIfEmpty(GetStringOr(networkConfig, "NasWorkgroup", ""));
        SettingsIp.Text = DashIfEmpty(ipConfig.ValueKind == JsonValueKind.Object ? GetStringOr(ipConfig, "IP", "") : "");
        SettingsSubnet.Text = DashIfEmpty(ipConfig.ValueKind == JsonValueKind.Object ? GetStringOr(ipConfig, "Subnet", "") : "");
        SettingsGateway.Text = DashIfEmpty(ipConfig.ValueKind == JsonValueKind.Object ? GetStringOr(ipConfig, "Gateway", "") : "");

        var dns = ipConfig.ValueKind == JsonValueKind.Object
            ? string.Join(", ", new[] { GetStringOr(ipConfig, "DNS1", ""), GetStringOr(ipConfig, "DNS2", "") }.Where(server => !string.IsNullOrEmpty(server)))
            : "";
        SettingsDns.Text = DashIfEmpty(dns);

        var mtuBytesText = jumbo.ValueKind == JsonValueKind.Object ? GetStringOr(jumbo, "MTUSize", "") : "";
        bool jumboOn = jumbo.ValueKind == JsonValueKind.Object && GetStringOr(jumbo, "Enabled", "0") == "1";
        SettingsJumbo.Text = string.IsNullOrEmpty(mtuBytesText) ? "—" : $"{(jumboOn ? "On" : "Off")}  ·  MTU {mtuBytesText}";

        var portSpeedMbpsText = GetStringOr(networkConfig, "PortSpeed", "");
        var duplex = GetStringOr(networkConfig, "PortDuplex", "");
        SettingsPort.Text = string.IsNullOrEmpty(portSpeedMbpsText) ? "—"
            : $"{portSpeedMbpsText} Mbit/s" + (string.IsNullOrEmpty(duplex) ? "" : $", {duplex} duplex");
    }

    /// <summary>An em dash for a field the device left empty, so an empty
    /// value reads as "not set" rather than as a layout gap.</summary>
    private static string DashIfEmpty(string text) => string.IsNullOrEmpty(text) ? "—" : text;

    // ---------------------------------------------------------------
    // Tools tab: version info, and the few actions that are safe and
    // actually work in this read-only phase
    // ---------------------------------------------------------------

    private string? _guidePath;

    /// <summary>Set while InitToolsTab is programmatically selecting a
    /// DiagnosticsPrefCombo item, so DiagnosticsPrefCombo_SelectionChanged
    /// knows not to treat that as the user changing the preference and
    /// re-save the same value it just loaded.</summary>
    private bool _initializingDiagnosticsPref;

    /// <summary>Runs once at startup -- the app's own version doesn't depend on
    /// being connected to anything, so there's no reason to wait for that.</summary>
    private void InitToolsTab()
    {
        // The SDK appends a "+<git-sha>" build-metadata suffix automatically
        // (source-revision stamping) -- plumbing detail, not something the
        // user needs on a version line. AppVersion keeps just the x.y.z the
        // csproj declares; app.log's entries use the same one.
        var version = AppErrorLog.AppVersion();
        ToolsAppVersion.Text = $"Drobo Dashboard REBORN  v{version}";
        SettingsAppVersion.Text = $"Drobo Dashboard REBORN  v{version}";

        _guidePath = FindGuidePath();
        OpenGuideBtn.Visibility = _guidePath is null ? Visibility.Collapsed : Visibility.Visible;

        _initializingDiagnosticsPref = true;
        var diagnosticsPreference = DroboSettings.LoadAll().DiagnosticsPreference;
        DiagnosticsPrefCombo.SelectedIndex = diagnosticsPreference switch
        {
            DroboSettings.DiagnosticsPreference.Clipboard => 1,
            DroboSettings.DiagnosticsPreference.File => 2,
            _ => 0,
        };
        _initializingDiagnosticsPref = false;
    }

    /// <summary>The "When copying diagnostics:" dropdown next to the button -- lets
    /// the user change their mind later without hunting down settings.json
    /// themselves, same as ticking "Remember my choice" does the first time.</summary>
    private void DiagnosticsPrefCombo_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_initializingDiagnosticsPref) return;
        var diagnosticsPreference = DiagnosticsPrefCombo.SelectedIndex switch
        {
            1 => DroboSettings.DiagnosticsPreference.Clipboard,
            2 => DroboSettings.DiagnosticsPreference.File,
            _ => DroboSettings.DiagnosticsPreference.Ask,
        };
        DroboSettings.SetDiagnosticsPreference(diagnosticsPreference);
    }

    /// <summary>
    /// Where docs/accessing-your-files.md lives relative to wherever this app
    /// happens to be running from -- the same walk-up-from-the-exe trick
    /// CandidateConfigPaths uses for the agent's config.json, since a dev
    /// checkout and an installed copy don't put the exe at the same depth
    /// under the repo root. Missing is not an error: the button just hides,
    /// rather than opening to a "file not found" surprise.
    /// </summary>
    private static string? FindGuidePath()
    {
        var here = AppContext.BaseDirectory;
        var directory = new DirectoryInfo(here);
        for (var levelsUp = 0; levelsUp < 6 && directory is not null; levelsUp++, directory = directory.Parent)
        {
            var candidate = Path.Combine(directory.FullName, "docs", "accessing-your-files.md");
            if (File.Exists(candidate)) return candidate;
        }
        return null;
    }

    /// <summary>
    /// Refreshes on-demand content when a main tab is opened. Tabs are
    /// matched by TabItem reference, never by position -- the tab order has
    /// been reshuffled before, and an index would follow it silently. Tools
    /// info is refreshed on every visit, not just once at connect: /api/ping
    /// needs no token and costs the agent nothing, so there's no reason for
    /// the uptime figure to sit stale the way the network config deliberately does.
    /// </summary>
    private async void MainTabs_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        // SelectionChanged is a bubbling routed event: the inner SettingsTabs
        // and every ComboBox in the window raise it too, and those land here.
        // Without this gate, picking a combo item re-ran these refreshes.
        if (!ReferenceEquals(e.OriginalSource, MainTabs)) return;
        if (ReferenceEquals(MainTabs.SelectedItem, TabTools)) await RefreshToolsInfo();
        // The PREFERENCES panels read agent-side state (is email configured, is
        // update checking on), so they are refreshed when the tab is opened
        // rather than polled -- neither changes without somebody changing it.
        if (ReferenceEquals(MainTabs.SelectedItem, TabSettings)) await RefreshPreferencePanels();
    }

    /// <summary>The agent's version and uptime for the Tools tab, from
    /// /api/ping, which needs no token -- so it still answers when the token
    /// is wrong, and the version line can help sort that out.</summary>
    private async Task RefreshToolsInfo()
    {
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + "/api/ping");
            using var response = await _agentHttpClient.SendAsync(request);
            response.EnsureSuccessStatusCode();
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            var agentVersion = GetStringOr(root, "version", "?");
            var uptime = GetInt64OrZero(root, "uptime_seconds");
            ToolsAgentVersion.Text = $"Agent v{agentVersion}  ·  up {FormatUptime(uptime)}";
        }
        catch (Exception ex)
        {
            ToolsAgentVersion.Text = "Agent: unreachable  (" + ex.Message + ")";
        }
    }

    /// <summary>"3 days 4h", "5h 12m" or "7m": the two largest units only,
    /// because an uptime is read at a glance.</summary>
    private static string FormatUptime(long uptimeSeconds)
    {
        if (uptimeSeconds <= 0) return "just started";
        var days = uptimeSeconds / 86400;
        var hours = (uptimeSeconds % 86400) / 3600;
        var minutes = (uptimeSeconds % 3600) / 60;
        if (days > 0) return $"{days} day{(days == 1 ? "" : "s")}" + (hours > 0 ? $" {hours}h" : "");
        if (hours > 0) return $"{hours}h" + (minutes > 0 ? $" {minutes}m" : "");
        return $"{Math.Max(1, minutes)}m";
    }

    /// <summary>Where every release is published. The update check ships
    /// switched off (decided 2026-11-20 to stay that way for now), so this
    /// page is the way a tester finds out a newer version exists; the
    /// agent's "Check for Updates" shortcut prints the same address.</summary>
    private const string ReleasesPageUrl = "https://github.com/LoopEriksen/Drobo-Dashboard-REBORN/releases";

    /// <summary>Opens the Releases page in the default browser, from the
    /// Updates card. Nothing in the app fetches it; the browser does, because
    /// the person asked.</summary>
    private void OpenReleasesPage_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            Process.Start(new ProcessStartInfo(ReleasesPageUrl) { UseShellExecute = true });
        }
        catch (Exception ex)
        {
            MessageBox.Show(this, "Could not open the Releases page: " + ex.Message + Environment.NewLine
                + "The address is " + ReleasesPageUrl,
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Warning);
        }
    }

    private void OpenWebDashboard_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            Process.Start(new ProcessStartInfo(BaseUrl) { UseShellExecute = true });
        }
        catch (Exception ex)
        {
            MessageBox.Show(this, "Could not open the web dashboard: " + ex.Message,
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Warning);
        }
    }

    /// <summary>
    /// "Copy diagnostics": the current /api/status reply, as DiagnosticsReport's
    /// readable text, either on the clipboard or in a file. Since 2026-11-20
    /// this is the copy made for posting publicly (BuildPublicText), with the
    /// serials, names and addresses replaced by placeholders: until then the
    /// clipboard carried the raw JSON and the file every identifying value
    /// twice, and testers were asked to remove them by hand, which in practice
    /// meant leaving diagnostics out. The unmasked copy is a button of its own
    /// (CopyUnmaskedDiagnostics_Click), clearly labelled as not for posting.
    ///
    /// The maintainer asked, in their own words, to be asked once ("copy to
    /// clipboard or save to a file") with a way to make it stick so they don't
    /// get nagged every time -- DroboSettings.DiagnosticsPreference is that
    /// stored answer, changeable afterwards from the combo box added next to
    /// this button. It lives here on the Tools tab,
    /// right next to the button it configures, so the setting and its
    /// effect are visible in one glance. Both buttons follow it.
    /// </summary>
    private async void CopyDiagnostics_Click(object sender, RoutedEventArgs e) =>
        await CopyDiagnostics(masked: true);

    /// <summary>The unmasked copy, for the tester's own use: the same
    /// destination choice, with the real values in. Its status line and the
    /// file's own header both say it is not for posting.</summary>
    private async void CopyUnmaskedDiagnostics_Click(object sender, RoutedEventArgs e) =>
        await CopyDiagnostics(masked: false);

    /// <summary>
    /// Fetches /api/status, builds the masked or unmasked report and sends it
    /// where the stored preference (or this one answer) says. Every failure
    /// lands on the status line, since this is a button press and a dialog
    /// for "the agent is not running" would be louder than the problem.
    /// </summary>
    private async Task CopyDiagnostics(bool masked)
    {
        var savedSettings = DroboSettings.LoadAll();
        var diagnosticsPreference = savedSettings.DiagnosticsPreference;

        if (diagnosticsPreference == DroboSettings.DiagnosticsPreference.Ask)
        {
            var answer = AskDiagnosticsPreference(masked);
            if (answer is null) return;
            diagnosticsPreference = answer.Value;
        }

        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + "/api/status");
            request.Headers.Add("X-Agent-Token", Token.Password);
            using var response = await _agentHttpClient.SendAsync(request);
            response.EnsureSuccessStatusCode();
            var json = await response.Content.ReadAsStringAsync();
            // The remembered Drobo is passed so its serial is masked even when
            // the reply's device block is empty, as after an identity mismatch.
            var reportText = masked
                ? DiagnosticsReport.BuildPublicText(json, savedSettings.Remembered)
                : DiagnosticsReport.BuildText(json);

            if (diagnosticsPreference == DroboSettings.DiagnosticsPreference.File)
                SaveDiagnosticsToFile(reportText, masked);
            else
            {
                Clipboard.SetText(reportText);
                ToolsActionStatus.Text = masked
                    ? "Copied to the clipboard, with serial numbers, names and addresses replaced by placeholders -- ready to paste into a public issue."
                    : "Copied the UNMASKED diagnostics. They include your serial numbers, names and addresses -- for your own use, not for posting.";
            }
        }
        catch (Exception ex)
        {
            ToolsActionStatus.Text = "Could not copy diagnostics: " + ex.Message;
        }
        ToolsActionStatus.Visibility = Visibility.Visible;
    }

    /// <summary>
    /// Asks "clipboard or file?" for this one copy, and stores the answer when
    /// "Remember my choice" is ticked (moving the Tools tab's combo to match
    /// without re-saving it). Null when the dialog was cancelled, so nothing
    /// is copied.
    /// </summary>
    private DroboSettings.DiagnosticsPreference? AskDiagnosticsPreference(bool masked)
    {
        var dialog = new DiagnosticsChoiceDialog(masked) { Owner = this };
        var answered = dialog.ShowDialog();
        if (answered != true || dialog.Result == DiagnosticsChoiceDialog.Choice.Cancelled)
            return null;

        var diagnosticsPreference = dialog.Result == DiagnosticsChoiceDialog.Choice.File
            ? DroboSettings.DiagnosticsPreference.File
            : DroboSettings.DiagnosticsPreference.Clipboard;

        if (dialog.RememberChoice)
        {
            DroboSettings.SetDiagnosticsPreference(diagnosticsPreference);
            _initializingDiagnosticsPref = true;
            DiagnosticsPrefCombo.SelectedIndex = diagnosticsPreference == DroboSettings.DiagnosticsPreference.File ? 2 : 1;
            _initializingDiagnosticsPref = false;
        }
        return diagnosticsPreference;
    }

    /// <summary>Standard Windows save dialog defaulting to Documents, then writes
    /// the report text the caller built -- readable text, not JSON alone, since
    /// a file is meant to be read by a person, possibly days later, possibly
    /// not by whoever clicked the button. The unmasked copy's file name says
    /// UNMASKED, so it is not mistaken for the one to attach.</summary>
    private void SaveDiagnosticsToFile(string reportText, bool masked)
    {
        var dialog = new SaveFileDialog
        {
            FileName = masked
                ? $"drobo-diagnostics-{DateTime.Now:yyyy-MM-dd-HHmm}.txt"
                : $"drobo-diagnostics-UNMASKED-{DateTime.Now:yyyy-MM-dd-HHmm}.txt",
            DefaultExt = ".txt",
            Filter = "Text file (*.txt)|*.txt|All files (*.*)|*.*",
            InitialDirectory = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments),
        };
        if (dialog.ShowDialog(this) != true)
            return; // user cancelled -- leave ToolsActionStatus as it was, nothing happened

        File.WriteAllText(dialog.FileName, reportText);
        ToolsActionStatus.Text = masked
            ? "Saved to " + dialog.FileName + ", with serial numbers, names and addresses replaced by placeholders -- ready to attach to a public issue."
            : "Saved the UNMASKED diagnostics to " + dialog.FileName + ". They include your serial numbers, names and addresses -- for your own use, not for posting.";
    }

    /// <summary>
    /// Renders docs/accessing-your-files.md to a styled HTML page (see
    /// MarkdownGuide) and opens that instead of the raw .md file -- Notepad,
    /// Windows' usual shell default for .md, showed the maintainer a wall of
    /// unrendered "#" and "**", which is a poor way to hand a non-expert a
    /// help document. .html's own shell default is a browser, so UseShellExecute
    /// here gets us there without hardcoding a browser path.
    /// </summary>
    private void OpenGuide_Click(object sender, RoutedEventArgs e)
    {
        if (_guidePath is null) return;
        try
        {
            var htmlPath = MarkdownGuide.ConvertFileToHtml(_guidePath);
            Process.Start(new ProcessStartInfo(htmlPath) { UseShellExecute = true });
        }
        catch (Exception ex)
        {
            MessageBox.Show(this, "Could not open the guide: " + ex.Message,
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Warning);
        }
    }

    // ---------------------------------------------------------------
    // Backing up to an external drive
    // ---------------------------------------------------------------

    /// <summary>Polls /api/backup/status while a backup runs. Null when idle.</summary>
    private DispatcherTimer? _backupPollTimer;

    /// <summary>True while a backup status read is out, so a slow one (up to
    /// AgentRequestTimeoutSeconds) is not overlapped by the next 2-second
    /// tick. See PollBackupOnce.</summary>
    private bool _backupPollInFlight;

    /// <summary>The backup poll's interval -- see StartBackupPolling for why it
    /// is shorter than the status poll's.</summary>
    private const int BackupPollIntervalSeconds = 2;

    /// <summary>
    /// True only once the agent has PLANNED this exact source/destination/mirror
    /// combination and allowed it.
    ///
    /// This is the UI half of the agent's two-step gate: /api/backup/start
    /// additionally demands confirm:true, but the button should not even be
    /// clickable until the agent has agreed, so the refusals are read before
    /// anything is written rather than after. Any edit to the paths or the
    /// mirror box clears it, because a plan for different inputs says nothing
    /// about these ones.
    /// </summary>
    private bool _backupPlanApproved;

    private void BackupPathChanged(object sender, RoutedEventArgs e)
    {
        // Changing anything invalidates the previous plan. Without this you
        // could check a safe destination, then edit the box to something the
        // agent would refuse, and still have an enabled Start button.
        _backupPlanApproved = false;
        if (BackupStartBtn is not null) BackupStartBtn.IsEnabled = false;
        if (BackupPlanBox is not null) BackupPlanBox.Visibility = Visibility.Collapsed;
    }

    private void BackupPathChanged(object sender, TextChangedEventArgs e) =>
        BackupPathChanged(sender, (RoutedEventArgs)e);

    /// <summary>
    /// Offer the Drobo's own shares as the source, rather than making somebody
    /// remember UNC syntax. Falls back to a plain prompt if the share list has
    /// not loaded -- the box is editable either way.
    /// </summary>
    private void BackupPickSource_Click(object sender, RoutedEventArgs e)
    {
        if (_shares.Count == 0)
        {
            MessageBox.Show(this,
                "No shares have loaded yet. Open the Shares tab first, or type the "
                + "folder yourself -- for example \\\\10.0.0.50\\Photos.",
                "Drobo Dashboard REBORN", MessageBoxButton.OK, MessageBoxImage.Information);
            return;
        }

        // A share already mapped to a drive letter copies faster and avoids a
        // second authentication, so prefer that path when there is one.
        var picker = new System.Windows.Controls.ContextMenu();
        foreach (var share in _shares)
        {
            var path = string.IsNullOrEmpty(share.DriveLetter) ? share.Unc : share.DriveLetter + "\\";
            var item = new System.Windows.Controls.MenuItem { Header = $"{share.Name}   ({path})" };
            var chosen = path;
            item.Click += (_, _) => { BackupSource.Text = chosen; };
            picker.Items.Add(item);
        }
        picker.PlacementTarget = (UIElement)sender;
        picker.IsOpen = true;
    }

    private void BackupPickDest_Click(object sender, RoutedEventArgs e)
    {
        // WinForms' folder browser, available because UseWindowsForms is already
        // on for the tray icon. WPF has no folder picker of its own.
        using var dialog = new System.Windows.Forms.FolderBrowserDialog
        {
            Description = "Choose a folder on your external drive",
            UseDescriptionForTitle = true,
            ShowNewFolderButton = true,
        };
        if (dialog.ShowDialog() == System.Windows.Forms.DialogResult.OK)
            BackupDest.Text = dialog.SelectedPath;
    }

    /// <summary>
    /// Ask the agent what a backup WOULD do. Copies nothing.
    ///
    /// Its refusals and warnings are shown verbatim rather than reworded here:
    /// the agent is the thing that decides, so it should be the thing that
    /// explains, and two descriptions of the same rule would eventually
    /// disagree.
    /// </summary>
    private async void BackupCheck_Click(object sender, RoutedEventArgs e)
    {
        BackupCheckBtn.IsEnabled = false;
        try
        {
            var body = JsonSerializer.Serialize(new
            {
                source = BackupSource.Text.Trim(),
                destination = BackupDest.Text.Trim(),
                mirror = BackupMirror.IsChecked == true,
            });
            var root = await PostSerializedJson("/api/backup/plan", body);

            bool allowed = root.TryGetProperty("allowed", out var allowedElement)
                           && allowedElement.ValueKind == JsonValueKind.True;
            var lines = CollectPlanMessages(root);

            if (lines.Count > 0)
            {
                BackupPlanText.Text = string.Join("\n\n", lines.Where(line => line.Length > 0));
                BackupPlanBox.Visibility = Visibility.Visible;
            }
            else
            {
                BackupPlanBox.Visibility = Visibility.Collapsed;
            }

            _backupPlanApproved = allowed;
            BackupStartBtn.IsEnabled = allowed;
            BackupStatus.Text = allowed
                ? "Checked. Nothing has been copied yet -- press Start backup to run it."
                : "This cannot run as set up. See above.";
        }
        catch (Exception ex)
        {
            BackupPlanBox.Visibility = Visibility.Collapsed;
            BackupStatus.Text = "Could not ask the agent: " + ex.Message;
            _backupPlanApproved = false;
            BackupStartBtn.IsEnabled = false;
        }
        finally
        {
            BackupCheckBtn.IsEnabled = true;
        }
    }

    /// <summary>
    /// Starts the backup the agent just approved. Only reachable after a
    /// successful Check (see _backupPlanApproved), it asks once more only
    /// when mirroring is on, because only a mirror deletes. The agent's own
    /// refusal, if any, is shown as it worded it.
    /// </summary>
    private async void BackupStart_Click(object sender, RoutedEventArgs e)
    {
        // Belt and braces: the button should be disabled, but a stale click
        // queued before an edit must not slip through either.
        if (!_backupPlanApproved) return;
        if (!ConfirmMirrorIfOn()) return;

        BackupStartBtn.IsEnabled = false;
        BackupCheckBtn.IsEnabled = false;
        try
        {
            var body = JsonSerializer.Serialize(new
            {
                source = BackupSource.Text.Trim(),
                destination = BackupDest.Text.Trim(),
                mirror = BackupMirror.IsChecked == true,
                confirm = true,
            });
            var root = await PostSerializedJson("/api/backup/start", body);
            if (root.TryGetProperty("error", out var errorElement))
            {
                BackupStatus.Text = errorElement.GetString() ?? "The agent refused to start it.";
                BackupCheckBtn.IsEnabled = true;
                return;
            }
            BackupStatus.Text = "Backing up...";
            BackupBar.Visibility = Visibility.Visible;
            BackupTail.Visibility = Visibility.Visible;
            StartBackupPolling();
        }
        catch (Exception ex)
        {
            BackupStatus.Text = "Could not start the backup: " + ex.Message;
            BackupCheckBtn.IsEnabled = true;
        }
    }

    /// <summary>The plan's refusals, then its warnings, in the agent's own
    /// words and order.</summary>
    private static List<string> CollectPlanMessages(JsonElement root)
    {
        var lines = new List<string>();
        foreach (var key in new[] { "refusals", "warnings" })
        {
            if (!root.TryGetProperty(key, out var messages) || messages.ValueKind != JsonValueKind.Array)
                continue;
            foreach (var item in messages.EnumerateArray())
                lines.Add(item.GetString() ?? "");
        }
        return lines;
    }

    /// <summary>
    /// Mirroring deletes. A confirmation dialog for an ordinary copy would be
    /// noise, but for this one it is the last chance to notice. True when the
    /// backup may go ahead: mirror is off, or the user said Yes.
    /// </summary>
    private bool ConfirmMirrorIfOn()
    {
        if (BackupMirror.IsChecked != true) return true;

        var answer = MessageBox.Show(this,
            "Mirror is on.\n\nAnything in the backup folder that is not on the Drobo "
            + "will be DELETED from the backup, including files you may have deleted "
            + "from the Drobo by mistake.\n\nRun the backup with mirroring on?",
            "Drobo Dashboard REBORN", MessageBoxButton.YesNo, MessageBoxImage.Warning,
            MessageBoxResult.No);
        return answer == MessageBoxResult.Yes;
    }

    /// <summary>
    /// Poll the agent while a copy runs.
    ///
    /// Two seconds rather than the dashboard's ten: this is the one screen
    /// where somebody is actively watching, and a copy of a full array can run
    /// for hours, so it needs to look alive. The timer stops itself the moment
    /// the job finishes -- a poll loop that outlives its job is how you end up
    /// hammering an endpoint forever.
    /// </summary>
    private void StartBackupPolling()
    {
        _backupPollTimer?.Stop();
        _backupPollTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(BackupPollIntervalSeconds) };
        _backupPollTimer.Tick += async (_, _) => await PollBackupOnce();
        _backupPollTimer.Start();
    }

    /// <summary>
    /// One backup status read: the last few lines of robocopy's output while
    /// it runs, the agent's summary when it ends. The timer stops on the
    /// first answer that says the job is over -- and on a failed read too,
    /// since a poll loop that keeps going after it has lost the agent would
    /// only repeat the error.
    ///
    /// One read at a time, and only for the timer that asked: a tick is
    /// skipped while the last read is out, and an answer that lands after
    /// polling stopped (or restarted for a new job) is dropped. Until
    /// 2026-11-02 reads could overlap, and a late one could repaint the
    /// finished or lost message with an older reading.
    /// </summary>
    private async Task PollBackupOnce()
    {
        if (_backupPollInFlight) return;
        _backupPollInFlight = true;
        try
        {
            await ReadBackupStatusOnce(_backupPollTimer);
        }
        finally
        {
            _backupPollInFlight = false;
        }
    }

    /// <summary>The body of PollBackupOnce: one read, rendered only while
    /// <paramref name="pollTimer"/> is still the poll that is running.</summary>
    private async Task ReadBackupStatusOnce(DispatcherTimer? pollTimer)
    {
        try
        {
            var root = await FetchJson("/api/backup/status");
            if (pollTimer is null || pollTimer != _backupPollTimer) return;
            bool running = root.TryGetProperty("running", out var runningElement)
                           && runningElement.ValueKind == JsonValueKind.True;

            ShowBackupTail(root);

            if (running)
            {
                BackupStatus.Text = "Backing up...";
                return;
            }

            StopBackupPolling();

            bool ok = root.TryGetProperty("ok", out var okElement) && okElement.ValueKind == JsonValueKind.True;
            var summary = GetStringOr(root, "summary", "");
            var error = GetStringOr(root, "error", "");
            BackupStatus.Text = (ok ? "Finished. " : "Finished with problems. ")
                                + summary + (error.Length > 0 ? "  " + error : "");
        }
        catch (Exception ex)
        {
            if (pollTimer is null || pollTimer != _backupPollTimer) return;
            StopBackupPolling();
            BackupStatus.Text = "Lost contact with the agent while backing up: " + ex.Message
                                + "  The copy may still be running -- press Check to look again.";
        }
    }

    /// <summary>The last few lines of robocopy's output, when the status has
    /// them. Robocopy is chatty and the point here is "it is still moving",
    /// not a full transcript.</summary>
    private void ShowBackupTail(JsonElement root)
    {
        if (!root.TryGetProperty("tail", out var tail) || tail.ValueKind != JsonValueKind.Array)
            return;
        var recent = tail.EnumerateArray()
                         .Select(line => line.GetString() ?? "")
                         .Where(line => line.Length > 0)
                         .TakeLast(4);
        BackupTail.Text = string.Join("\n", recent);
    }

    /// <summary>Stops the backup poll and puts the card back in its idle state
    /// (bar hidden, Check enabled) -- shared by the "finished" and "lost the
    /// agent" paths so neither can forget a step.</summary>
    private void StopBackupPolling()
    {
        _backupPollTimer?.Stop();
        _backupPollTimer = null;
        BackupBar.Visibility = Visibility.Collapsed;
        BackupCheckBtn.IsEnabled = true;
    }

    /// <summary>
    /// POST an already-serialised JSON body and return the parsed response,
    /// whatever its status. The backup routes put their answer in the body
    /// either way -- /api/backup/plan lists refusals in a 200, and
    /// /api/backup/start refuses with a 4xx whose "error" says why -- and that
    /// text is what the Backup card shows, so the status is deliberately not
    /// checked here: the caller reads the body's own fields instead.
    ///
    /// Named apart from <see cref="PostJson(string, object)"/> on purpose:
    /// that one serialises its body and returns the status too, and with a
    /// shared name a string passed to it would silently pick this overload.
    /// </summary>
    private async Task<JsonElement> PostSerializedJson(string path, string body)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, BaseUrl + path)
        {
            Content = new StringContent(body, System.Text.Encoding.UTF8, "application/json"),
        };
        request.Headers.Add("X-Agent-Token", Token.Password);
        using var response = await _agentHttpClient.SendAsync(request);
        var json = await response.Content.ReadAsStringAsync();
        using var doc = JsonDocument.Parse(json);
        return doc.RootElement.Clone();
    }

    /// <summary>
    /// Read the LED brightness the Drobo reports, and whether it is in
    /// shop-display mode.
    ///
    /// On demand rather than polled: neither changes unless somebody changes
    /// it, and each read costs a connection to a command port that stops
    /// answering under sustained use.
    ///
    /// The number is shown exactly as the device sends it. The firmware names
    /// eCmdGetDimming and gives its id but documents nothing about the scale,
    /// so rendering 59 as "59%" would be inventing a unit -- the agent ships a
    /// plain-English note saying so, and it is displayed rather than dropped.
    /// </summary>
    private async void ReadLeds_Click(object sender, RoutedEventArgs e)
    {
        ReadLedsBtn.IsEnabled = false;
        DimmingNote.Text = "Asking the Drobo…";
        try
        {
            var root = await FetchJson("/api/leds");

            if (root.TryGetProperty("dimming", out var dimmingElement) && dimmingElement.ValueKind == JsonValueKind.Number
                && dimmingElement.TryGetInt32(out var dimming))
            {
                DimmingValue.Text = dimming.ToString();
                DimmingNote.Text = GetStringOr(root, "scale_note", "");
            }
            else
            {
                DimmingValue.Text = "—";
                DimmingNote.Text = GetStringOr(root, "error",
                    "The Drobo didn't report a brightness this time. It sometimes "
                    + "stops answering this command for a while; try again shortly.");
            }

            RenderDemoMode(root);
        }
        catch (Exception ex)
        {
            DimmingValue.Text = "—";
            DimmingNote.Text = "Could not ask the agent: " + ex.Message;
        }
        finally
        {
            ReadLedsBtn.IsEnabled = true;
        }
    }

    /// <summary>The shop-display (demo) mode warning, from the same /api/leds
    /// answer.</summary>
    private void RenderDemoMode(JsonElement root)
    {
        // Demo mode is shown ONLY on an explicit yes. Absent means the
        // device didn't say, which is not the same as "no" -- and a warning
        // strip appearing because of a missing field would be worse than
        // useless on an ordinary array.
        // THREE states, not two. The agent sends true, false, or null --
        // and null means "the device did not tell us", which is NOT the
        // same as "no".
        //
        // This used to be a plain if/else on `== True`, so an unknown
        // answer took the else branch and silently retracted a demo-mode
        // warning that a previous read had put up on measured grounds.
        // Demo mode means the capacity figures are FABRICATED, so with-
        // drawing that warning because a command timed out tells the user
        // their numbers are real when nothing established that. Unknown
        // now leaves whatever is on screen exactly as it is.
        bool haveAnswer = root.TryGetProperty("demo_mode", out var demoModeElement)
                          && (demoModeElement.ValueKind == JsonValueKind.True
                              || demoModeElement.ValueKind == JsonValueKind.False);
        if (!haveAnswer) return;   // no measurement, no change

        bool inDemo = demoModeElement.ValueKind == JsonValueKind.True;
        if (!inDemo)
        {
            DemoModeBox.Visibility = Visibility.Collapsed;
            return;
        }

        var scale = root.TryGetProperty("scale_factor", out var scaleFactorElement)
                    && scaleFactorElement.ValueKind == JsonValueKind.Number
            ? $" (scale factor {scaleFactorElement.GetDouble():0.##})" : "";
        DemoModeText.Text =
            "This Drobo is in shop-display (demo) mode" + scale + ". In that mode it "
            + "reports invented capacity rather than what the drives actually hold, so "
            + "the capacity figures in this app are not real until it is turned off.";
        DemoModeBox.Visibility = Visibility.Visible;
    }

    // ---------------------------------------------------------------
    // Tools tab: Identify -- the first control in this app's history that
    // reaches out and changes something on the Drobo itself, rather than
    // just reading it
    // ---------------------------------------------------------------

    /// <summary>
    /// POST /api/identify -- flashes the Drobo's front lights so the user can
    /// tell which physical box is which. Deliberately a POST, never a GET: a
    /// GET must never carry a side effect (a browser or link-prefetcher would
    /// happily fire one), and this is the one endpoint in the whole app that
    /// changes anything on the hardware. Sent as HttpMethod.Post via
    /// SendAsync rather than the bare PostAsync(url, content) overload -- see
    /// the inline comment below for why.
    ///
    /// Still genuinely low-stakes -- it only asks for some lights to blink,
    /// and the original Dashboard's own warning says the mode ends after 15
    /// minutes (an end never watched on this unit) -- so this doesn't dress
    /// it up as scary (on the one 5N tested, the default setting moved no
    /// light at all; TesterNotes.IdentifyCardText says so before the click):
    /// no confirmation dialog, no red styling, just the same PrimaryButton
    /// look as an ordinary "do a thing" action elsewhere in the app. What it
    /// does get is weight appropriate to being the only write in the app: a
    /// plain-English line explaining the effect BEFORE the click (see the
    /// XAML, shown unconditionally, not just on hover/tooltip), the button
    /// disabled for the duration of the request so it can't be double-fired,
    /// and an honest result afterwards -- the agent's own message text, never
    /// a guess, with a SIMULATED chip whenever "simulated" comes back true so
    /// a demo blink can never be mistaken for the real thing.
    /// </summary>
    private async void IdentifyBtn_Click(object sender, RoutedEventArgs e) =>
        await SendIdentify(query: "", busyLabel: "Identifying…");

    /// <summary>
    /// Stop a blink that is already running, by sending interval 0.
    ///
    /// Identify is a MODE, not a pulse -- Drobo Dashboard's own warning says
    /// the lights blink continuously for 15 minutes, and the same button stops
    /// them. A control that starts something lasting and offers no way out is
    /// the kind of thing people don't press twice.
    ///
    /// The stop value itself is still a GUESS: no capture shows the off press,
    /// so 0 is inference from the UI being a single toggle driven by one
    /// command. It is a safe guess -- zero is exactly what an ABSENT interval
    /// already behaved like for months, so it cannot do worse than the empty
    /// Params this module used to send.
    /// </summary>
    private async void IdentifyStopBtn_Click(object sender, RoutedEventArgs e) =>
        await SendIdentify(query: "?interval=0", busyLabel: "Stopping…");

    /// <summary>
    /// The one POST both buttons make. Shared so start and stop cannot drift
    /// apart in their error handling, which is where this kind of pair usually
    /// rots -- one of them grows a fix the other never gets.
    /// </summary>
    private async Task SendIdentify(string query, string busyLabel)
    {
        // Both buttons go down together. They hit the same command port, which
        // measurably dislikes connection volume, and "Stop" racing "Identify"
        // would produce an order nobody chose.
        var startLabel = IdentifyBtn.Content;
        var stopLabel = IdentifyStopBtn.Content;
        IdentifyBtn.IsEnabled = false;
        IdentifyStopBtn.IsEnabled = false;
        if (query.Length == 0) { IdentifyBtn.Content = busyLabel; }
        else { IdentifyStopBtn.Content = busyLabel; }
        IdentifyResultBox.Visibility = Visibility.Collapsed;
        try
        {
            // A real POST, built as its own HttpRequestMessage (same
            // convention every other call in this file uses) rather than a
            // bare _agentHttpClient.PostAsync(url, content) -- that overload has nowhere
            // to hang the X-Agent-Token header without mutating _agentHttpClient's
            // shared DefaultRequestHeaders, which the 10s poll timer and this
            // click could then race on. HttpMethod.Post + SendAsync is what
            // actually goes out on the wire as POST; there is no GetAsync
            // anywhere on this path.
            using var request = new HttpRequestMessage(HttpMethod.Post, BaseUrl + "/api/identify" + query);
            request.Headers.Add("X-Agent-Token", Token.Password);
            // The body names the Drobo the press was made against, so the
            // agent refuses it if it now watches another; the interval stays
            // in the query.
            request.Content = new StringContent(DroboSelection.ChangeBody(new { }, _shownEsaId),
                                                System.Text.Encoding.UTF8, "application/json");
            using var response = await _agentHttpClient.SendAsync(request);
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;

            if (!response.IsSuccessStatusCode)
            {
                // The agent already writes a plain-English reason into "error"
                // for both failure cases it can hit here -- no live Drobo
                // connection yet (503), or the device refused/didn't answer
                // the command (502). Show that instead of a bare status code.
                ShowIdentifyResult(GetStringOr(root, "error", $"The agent returned HTTP {(int)response.StatusCode}."),
                    ok: false, simulated: false);
                return;
            }

            // IsTrue(), not a truthy/falsy read -- "simulated" is a real boolean
            // from the agent and false is exactly as meaningful as true here.
            ShowIdentifyResult(GetStringOr(root, "message", "Sent."), ok: true, simulated: IsTrue(root, "simulated"));
        }
        catch (Exception ex)
        {
            ShowIdentifyResult("Could not reach the agent.  (" + ex.Message + ")", ok: false, simulated: false);
        }
        finally
        {
            IdentifyBtn.IsEnabled = true;
            IdentifyStopBtn.IsEnabled = true;
            IdentifyBtn.Content = startLabel;
            IdentifyStopBtn.Content = stopLabel;
        }
    }

    private void ShowIdentifyResult(string text, bool ok, bool simulated)
    {
        IdentifyResultText.Text = text;
        IdentifyResultText.Foreground = ok ? OkBrush : WarningBrush;
        IdentifySimulatedBadge.Visibility = ok && simulated ? Visibility.Visible : Visibility.Collapsed;
        IdentifyResultBox.Visibility = Visibility.Visible;
    }

    // ---------------------------------------------------------------
    // Tools tab: DroboApps -- add-on software installed ON the Drobo, not
    // the drives or shares covered elsewhere
    // ---------------------------------------------------------------

    private async void DroboAppsRefreshBtn_Click(object sender, RoutedEventArgs e) => await RefreshDroboApps();

    /// <summary>
    /// GET /api/droboapps on demand -- never on the 10s poll. Same reasoning
    /// as RefreshSettingsConfig: this is a second connection to the command
    /// port, which has been measured to stop answering for a while after
    /// heavy use, while the set of installed DroboApps changes about never.
    /// </summary>
    private async Task RefreshDroboApps()
    {
        DroboAppsRefreshBtn.IsEnabled = false;
        DroboAppsRefreshBtn.Content = "Reading…";
        DroboAppsError.Visibility = Visibility.Collapsed;
        // A fresh read supersedes whatever the last Start/Stop press said.
        DroboAppsActionResult.Visibility = Visibility.Collapsed;
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, BaseUrl + "/api/droboapps");
            request.Headers.Add("X-Agent-Token", Token.Password);
            using var response = await _agentHttpClient.SendAsync(request);
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;

            if (!response.IsSuccessStatusCode)
            {
                // Covers both failure shapes the agent can return here: no
                // live Drobo connection yet (503, plain {"error": ...}, no
                // "apps" key at all) and a command-port failure once
                // connected (502, {"error": ..., "apps": []}). Either way,
                // show the agent's own reason and clear the list rather than
                // leaving a stale one on screen looking current.
                ShowDroboAppsUnavailable(GetStringOr(root, "error", $"The agent returned HTTP {(int)response.StatusCode}."));
                return;
            }

            RenderDroboApps(root);
        }
        catch (Exception ex)
        {
            ShowDroboAppsUnavailable("Could not reach the agent.  (" + ex.Message + ")");
        }
        finally
        {
            DroboAppsRefreshBtn.IsEnabled = true;
            DroboAppsRefreshBtn.Content = "Refresh";
        }
    }

    /// <summary>Shows why the DroboApps list could not be read, and clears the
    /// list, so a stale one never sits under the error looking
    /// current.</summary>
    private void ShowDroboAppsUnavailable(string message)
    {
        ForgetDroboAppsList();
        DroboAppsError.Text = message;
        DroboAppsError.Visibility = Visibility.Visible;
    }

    /// <summary>
    /// Builds the DroboApps list from a successful /api/droboapps response.
    /// "running" and "has_web_ui" are already the plain booleans a person
    /// would say out loud -- the agent flips the device's own inverted
    /// "Stopped" field before this ever sees it (see droboapps.py's
    /// parse_droboapps) -- so this reads them straight with IsTrue(), no
    /// re-inverting and no falsy-default shortcuts.
    /// </summary>
    private void RenderDroboApps(JsonElement root)
    {
        var sdk = GetStringOr(root, "sdk_version", "");
        DroboAppsSdk.Text = string.IsNullOrEmpty(sdk) ? "" : $"SDK {sdk}";

        var rows = new List<DroboAppRow>();
        if (root.TryGetProperty("apps", out var appsArray) && appsArray.ValueKind == JsonValueKind.Array)
        {
            foreach (var app in appsArray.EnumerateArray())
            {
                bool running = IsTrue(app, "running");
                bool hasWebUi = IsTrue(app, "has_web_ui");
                var status = GetStringOr(app, "status", "");
                rows.Add(new DroboAppRow
                {
                    Name = GetStringOr(app, "name", ""),
                    Version = GetStringOr(app, "version", ""),
                    Description = GetStringOr(app, "description", ""),
                    Status = status,
                    StatusVisibility = string.IsNullOrEmpty(status) ? Visibility.Collapsed : Visibility.Visible,
                    Running = running,
                    RunningText = running ? "RUNNING" : "STOPPED",
                    RunningBrush = running ? OkBrush : MutedBrush,
                    RunningChipBackground = running ? BrushFromHex("#10281B") : BrushFromHex("#22262E"),
                    HasWebUi = hasWebUi,
                    WebUiVisibility = hasWebUi ? Visibility.Visible : Visibility.Collapsed,
                    ActionVerb = running ? "Stop" : "Start",
                });
            }
        }

        _droboApps.Clear();
        foreach (var row in rows) _droboApps.Add(row);

        DroboAppsEmpty.Text = "No DroboApps reported.";
        DroboAppsEmpty.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    /// <summary>
    /// One app row's Start/Stop press -- POST /api/droboapps/action, wired
    /// like ApplyConfig (button down while in flight, the agent's own words
    /// shown verbatim either way) but with the read-back rendered instead of
    /// merely mentioned. A 200 already carries the agent's post-action
    /// re-read of the whole app list, taken on the device side precisely so
    /// UIs don't spend a fourth command-port connection re-fetching -- so the
    /// rows are rebuilt from the response. That read-back may honestly still
    /// show the old state: services settle asynchronously, the agent's
    /// message words that case, and per its contract an unflipped chip is
    /// not a failure and never auto-retried.
    /// </summary>
    private async void DroboAppActionBtn_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button button || button.Tag is not DroboAppRow row) return;
        var verb = row.ActionVerb;
        button.IsEnabled = false;
        button.Content = verb == "Stop" ? "Stopping…" : "Starting…";
        DroboAppsActionResult.Visibility = Visibility.Collapsed;
        try
        {
            var (okStatus, root) = await PostWriteJson("/api/droboapps/action",
                new { name = row.Name, action = verb }, _shownEsaId);
            if (okStatus && IsTrue(root, "ok"))
            {
                ShowDroboAppActionAccepted(root);
            }
            else
            {
                // The agent labels a Start/Stop whose answer was lost
                // "outcome": "unknown" (it may have been taken): amber, not
                // the red of a refusal. An answer without "outcome" stays red.
                ShowConfigResult(DroboAppsActionResult, WriteOutcomes.FromAgentAnswer(okStatus, root),
                    GetStringOr(root, "error", "The Drobo did not accept that."));
            }
        }
        catch (Exception ex)
        {
            ShowConfigResult(DroboAppsActionResult, WriteOutcomes.FromTransportFailure(ex),
                             WriteOutcomes.DescribeTransportFailure(ex));
        }
        finally
        {
            // After a successful render this button belongs to a replaced,
            // detached row, so restoring it is harmless either way.
            button.IsEnabled = true;
            button.Content = verb;
        }
    }

    /// <summary>An accepted Start/Stop: the agent's message (tagged when the
    /// Drobo is simulated), and the rows rebuilt from the agent's post-action
    /// re-read when it sent one.</summary>
    private void ShowDroboAppActionAccepted(JsonElement root)
    {
        var message = GetStringOr(root, "message", "Done.");
        if (IsTrue(root, "simulated")) message += "  [simulated Drobo]";
        ShowConfigResult(DroboAppsActionResult, true, message);
        // "apps" is omitted when the agent's post-action re-read
        // failed; its message already says "accepted, unconfirmed"
        // then, and the stale rows stay put -- pressing Refresh is
        // the user's call, not this handler's.
        if (root.TryGetProperty("apps", out var apps) && apps.ValueKind == JsonValueKind.Array)
            RenderDroboApps(root);
    }

    private async void EventLogRefreshBtn_Click(object sender, RoutedEventArgs e) => await RefreshEventLog();

    /// <summary>
    /// GET /api/eventlog on demand -- never on the 10s poll. Unlike DroboApps
    /// this costs the agent nothing (it answers from the snapshot it already
    /// holds; no extra device connection), but the log only grows when
    /// something happens, so a timer would catch nothing a Refresh press
    /// does not.
    /// </summary>
    private async Task RefreshEventLog()
    {
        EventLogRefreshBtn.IsEnabled = false;
        EventLogRefreshBtn.Content = "Reading…";
        EventLogError.Visibility = Visibility.Collapsed;
        try
        {
            var root = await FetchJson("/api/eventlog");
            RenderEventLog(root);
        }
        catch (Exception ex)
        {
            // Failing to FETCH is an error; an empty log is a normal answer
            // (see RenderEventLog). Leave whatever was last shown in place.
            EventLogError.Text = "Could not read the event log.  (" + ex.Message + ")";
            EventLogError.Visibility = Visibility.Visible;
        }
        finally
        {
            EventLogRefreshBtn.IsEnabled = true;
            EventLogRefreshBtn.Content = "Refresh";
        }
    }

    /// <summary>
    /// Builds the EVENT LOG card's rows from a /api/eventlog response, shown
    /// newest first on the assumption the log appends newest last -- true of
    /// the simulator by construction, and the usual way of log files; which
    /// end of the real device's file is newest is one of the things an
    /// eventual reply capture will confirm. An empty list gets a plain
    /// explanation rather than error styling: an idle Drobo, or an agent that
    /// has not completed its first device-log fetch yet, honestly has nothing
    /// to show.
    /// </summary>
    private void RenderEventLog(JsonElement root)
    {
        var rows = CollectEventLogRows(root);
        rows.Reverse();

        _eventLog.Clear();
        foreach (var row in rows) _eventLog.Add(row);

        EventLogEmpty.Text = "The Drobo returned no event log entries. The agent reads the device's "
                           + "own log every few minutes, so right after it starts an empty list here "
                           + "is normal, not a fault -- try Refresh again shortly.";
        EventLogEmpty.Visibility = rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    /// <summary>A row for every object in the answer's "events", in the
    /// answer's order (oldest first, as the log is written).</summary>
    private static List<EventLogRow> CollectEventLogRows(JsonElement root)
    {
        var rows = new List<EventLogRow>();
        if (!root.TryGetProperty("events", out var eventsArray) || eventsArray.ValueKind != JsonValueKind.Array)
            return rows;
        foreach (var logEntry in eventsArray.EnumerateArray())
        {
            if (logEntry.ValueKind != JsonValueKind.Object) continue;
            rows.Add(BuildEventLogRow(logEntry));
        }
        return rows;
    }

    /// <summary>One log line's row.</summary>
    private static EventLogRow BuildEventLogRow(JsonElement logEntry)
    {
        // Real-hardware entries arrive with the SDK's NOT_DECODED
        // markers -- severity "" and ts 0.0 -- because the reply's
        // line format was never captured (see drobo_nasd/eventlog.py).
        // Those get a neutral LOG chip and no separate time, NOT an
        // "INFO from 1970": the verbatim device line is the message,
        // so whatever timestamp the device wrote is still on screen.
        var severity = GetStringOr(logEntry, "severity", "info");
        var (chipBg, chipFg) = SeverityBrushes(severity);

        // The numeric timestamp, rendered in THIS PC's local time --
        // never ts_iso, which is both local to wherever the agent runs
        // and a false 1970 date for an undecoded ts of 0.
        double timestampSeconds = GetDoubleOrZero(logEntry, "ts");
        var when = timestampSeconds > 0
            ? DateTimeOffset.FromUnixTimeMilliseconds((long)(timestampSeconds * 1000))
                .ToLocalTime().ToString("yyyy-MM-dd HH:mm:ss")
            : "";

        return new EventLogRow
        {
            SeverityText = severity.Length == 0 ? "LOG" : severity.ToUpperInvariant(),
            When = when,
            Message = GetStringOr(logEntry, "message", ""),
            ChipBackground = chipBg,
            SeverityBrush = chipFg,
        };
    }

    // ---------------------------------------------------------------
    // Tools tab, Advanced Configuration: status tokens for companion
    // services. The agent's own setting, never a Drobo write: nothing in
    // this region sends a byte to the Drobo, so no esa_id goes with it.
    // The rules and words live in StatusTokenText.cs.
    // ---------------------------------------------------------------

    /// <summary>The id of the status token on screen in the card, or ""
    /// when none is, so that revoking that token takes it off the screen
    /// as well. The token itself is held only by StatusTokenShownText, and
    /// only until ForgetShownStatusToken.</summary>
    private string _shownStatusTokenId = "";

    /// <summary>Moves on every time ForgetShownStatusToken puts the card's
    /// token away (Lock, a change of Drobo, a reload, a revoke of the token
    /// shown, the window hidden to the tray), so an issue or a list read
    /// whose answer arrives afterwards can tell that the card it was asked
    /// from is gone: the issue does not show its token on the card that
    /// replaced it, and the list read does not refill a locked card.</summary>
    private int _statusTokenCardVersion;

    private async void StatusTokensRefreshBtn_Click(object sender, RoutedEventArgs e) => await ReloadStatusTokenCard();

    /// <summary>
    /// Puts the shown token away whenever the window is hidden. With
    /// close-to-tray on, closing the window only hides it
    /// (TrayIconManager), and a token left on screen would still be there
    /// for whoever restored it from the tray, which the card's other
    /// put-aways (Lock, a change of Drobo, a reload) never covered.
    /// Minimising does not hide the window, and leaves the token. Putting
    /// it away also drops a list read still in flight
    /// (RefreshStatusTokenList), so the list is read again when the window
    /// is shown and the card is still unlocked: a token issued just before
    /// the window was hidden would otherwise be missing from it until the
    /// next Refresh.
    /// </summary>
    private void PutStatusTokenAwayWhenHidden()
    {
        IsVisibleChanged += async (_, e) =>
        {
            if (e.NewValue is false)
            {
                ForgetShownStatusToken();
                return;
            }
            if (_adminUnlocked) await RefreshStatusTokenList();
        };
    }

    /// <summary>
    /// Puts away a token shown earlier, then reads the list again. A reload
    /// takes the token off the screen because the agent will never show it
    /// again: once copied it has nothing more to do here, and somebody
    /// passing the screen later should not find it.
    /// </summary>
    private Task ReloadStatusTokenCard()
    {
        ForgetShownStatusToken();
        return RefreshStatusTokenList();
    }

    /// <summary>
    /// GET /api/status-tokens: the tokens issued, and the status listener's
    /// state when the agent reports it. Built here rather than through
    /// FetchJson, which throws on a non-2xx, because the status code
    /// matters: a 404 is an agent older than status tokens, said plainly
    /// (StatusTokenText.DescribeFailure). A failure clears the list, so a
    /// stale one never sits under the error looking current. An answer
    /// that arrives after the card was put away (_statusTokenCardVersion)
    /// is dropped: until 2026-12-10 a read still in flight when Lock was
    /// pressed refilled the list inside the locked card.
    /// </summary>
    private async Task RefreshStatusTokenList()
    {
        StatusTokensRefreshBtn.IsEnabled = false;
        StatusTokensError.Visibility = Visibility.Collapsed;
        int cardVersion = _statusTokenCardVersion;
        try
        {
            using var response = await GetFromAgentRereadingTokenOnce("/api/status-tokens");
            var json = await response.Content.ReadAsStringAsync();
            using var doc = JsonDocument.Parse(string.IsNullOrWhiteSpace(json) ? "{}" : json);
            if (cardVersion != _statusTokenCardVersion) return;
            if (!response.IsSuccessStatusCode)
            {
                ShowStatusTokensUnavailable(StatusTokenText.DescribeFailure((int)response.StatusCode, doc.RootElement));
                return;
            }
            RenderStatusTokens(doc.RootElement);
        }
        catch (Exception ex)
        {
            if (cardVersion != _statusTokenCardVersion) return;
            ShowStatusTokensUnavailable("Could not reach the agent.  (" + ex.Message + ")");
        }
        finally
        {
            StatusTokensRefreshBtn.IsEnabled = true;
        }
    }

    /// <summary>Fills the card from a successful GET /api/status-tokens
    /// answer: the rows, the empty-list line, and the listener's line
    /// (collapsed when an older agent does not report one).</summary>
    private void RenderStatusTokens(JsonElement root)
    {
        _statusTokens.Clear();
        foreach (var listing in StatusTokenText.ParseTokenList(root, TimeZoneInfo.Local)) _statusTokens.Add(listing);
        StatusTokensEmpty.Visibility = _statusTokens.Count == 0 ? Visibility.Visible : Visibility.Collapsed;

        var listenerText = StatusTokenText.DescribeListener(root);
        StatusListenerText.Text = listenerText;
        StatusListenerText.Visibility = listenerText.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
    }

    /// <summary>Shows why the list could not be read, with the list
    /// cleared.</summary>
    private void ShowStatusTokensUnavailable(string message)
    {
        ForgetStatusTokenList();
        StatusTokensError.Text = message;
        StatusTokensError.Visibility = Visibility.Visible;
    }

    /// <summary>Clears the rows, the empty-list line and the listener's
    /// line, as before the first read.</summary>
    private void ForgetStatusTokenList()
    {
        _statusTokens.Clear();
        StatusTokensEmpty.Visibility = Visibility.Collapsed;
        StatusListenerText.Text = "";
        StatusListenerText.Visibility = Visibility.Collapsed;
    }

    /// <summary>
    /// Issue a token: the name checked here first (StatusTokenText.NameProblem),
    /// then POST /api/status-tokens. PostJson's request, not PostWriteJson's:
    /// a status token is the agent's setting, not a change to a Drobo, so it
    /// carries no esa_id and waits no write timeout; PostJsonForStatus keeps
    /// the status code, so an older agent's 404 is said as such. On success
    /// the token is shown once, and the list is read again WITHOUT the reload
    /// that would put the new token straight away. An answer that arrives
    /// after the card was put away (Lock, a change of Drobo, a reload) is not
    /// shown at all: see NoteTokenIssuedAfterCardLeft. One that never arrives
    /// or cannot be read may still have issued a token: see
    /// NoteIssueUnanswered.
    /// </summary>
    private async void StatusTokenIssueBtn_Click(object sender, RoutedEventArgs e)
    {
        if (!_adminUnlocked) return;
        var problem = StatusTokenText.NameProblem(StatusTokenNameBox.Text);
        if (problem is not null)
        {
            ShowConfigResult(StatusTokensResult, false, problem);
            return;
        }
        StatusTokenIssueBtn.IsEnabled = false;
        int cardVersion = _statusTokenCardVersion;
        try
        {
            var (statusCode, root) = await PostJsonForStatus(_agentHttpClient, "/api/status-tokens",
                JsonSerializer.Serialize(new { token_name = StatusTokenText.TrimmedName(StatusTokenNameBox.Text) }));
            bool ok = statusCode is >= 200 and <= 299;
            if (cardVersion != _statusTokenCardVersion)
            {
                await NoteTokenIssuedAfterCardLeft(ok);
                return;
            }
            var issued = ok ? StatusTokenText.ParseIssuedToken(root) : null;
            if (issued is null)
            {
                ShowConfigResult(StatusTokensResult, false, StatusTokenText.DescribeIssueFailure(statusCode, root));
                if (ok) await RefreshStatusTokenList();
                return;
            }
            ShowIssuedStatusToken(issued);
            StatusTokenNameBox.Clear();
            await RefreshStatusTokenList();
        }
        catch (Exception ex)
        {
            await NoteIssueUnanswered(ex.Message);
        }
        finally
        {
            StatusTokenIssueBtn.IsEnabled = true;
        }
    }

    /// <summary>
    /// An issue whose answer never arrived or could not be read: the agent
    /// did not answer within _agentHttpClient's timeout, the connection
    /// dropped, or the body was not JSON. The agent may have issued and
    /// saved a token all the same, one nobody has seen, so the card says to
    /// revoke a new entry, and reads the list, where it would show. Until
    /// 2026-12-10 it said only that the agent could not be reached, and such
    /// a token stayed valid unnoticed until the next Refresh. Locked, it
    /// says nothing: the next unlock reads the list.
    /// </summary>
    private async Task NoteIssueUnanswered(string failureDetail)
    {
        if (!_adminUnlocked) return;
        ShowConfigResult(StatusTokensResult, false, StatusTokenText.DescribeIssueUnanswered(failureDetail));
        await RefreshStatusTokenList();
    }

    /// <summary>
    /// An issue answered after the card it was asked from was put away: the
    /// owner locked the card, switched Drobo or reloaded it while the agent
    /// was answering. The token is not shown, because the card on screen now
    /// was never asked for it, and after Lock nothing should hold it. While
    /// the card is unlocked it says a token was issued unseen, to be revoked,
    /// and reads the list; locked, it says nothing, and the next unlock reads
    /// the list, where the token shows.
    /// </summary>
    private async Task NoteTokenIssuedAfterCardLeft(bool issuedOk)
    {
        if (!issuedOk || !_adminUnlocked) return;
        ShowConfigResult(StatusTokensResult, false, StatusTokenText.IssuedUnseenSentence);
        await RefreshStatusTokenList();
    }

    /// <summary>Puts a just-issued token on screen, the one time it is
    /// shown, with the line that says so.</summary>
    private void ShowIssuedStatusToken(StatusTokenText.IssuedToken issued)
    {
        _shownStatusTokenId = issued.TokenId;
        StatusTokenShownText.Text = issued.StatusToken;
        StatusTokenShownPanel.Visibility = Visibility.Visible;
        ShowConfigResult(StatusTokensResult, true, $"Issued \"{issued.TokenName}\".");
    }

    /// <summary>Takes the shown token off the screen and forgets which one
    /// it was, with the result line that spoke about it. Called on Lock, on
    /// a change of Drobo, on every reload of the card and when the window is
    /// hidden (PutStatusTokenAwayWhenHidden).</summary>
    private void ForgetShownStatusToken()
    {
        _statusTokenCardVersion++;
        StatusTokenShownText.Clear();
        StatusTokenShownPanel.Visibility = Visibility.Collapsed;
        _shownStatusTokenId = "";
        StatusTokensResult.Visibility = Visibility.Collapsed;
    }

    private void StatusTokenCopyBtn_Click(object sender, RoutedEventArgs e) =>
        CopyStatusTokenPrivately(StatusTokenShownText.Text);

    /// <summary>
    /// Every way to copy the shown token goes through
    /// CopyStatusTokenPrivately: Ctrl+C (and any other Copy command) is
    /// caught on its way down to the box, before the box's own copy, which
    /// would put the token on the clipboard with nothing asking Windows to
    /// keep it out of clipboard history; and the right-click menu is one
    /// whose Copy does the same. The whole token is copied whatever is
    /// selected: part of a token opens nothing.
    /// </summary>
    private void KeepStatusTokenCopiesPrivate()
    {
        CommandManager.AddPreviewExecutedHandler(StatusTokenShownText, (_, e) =>
        {
            if (e.Command != ApplicationCommands.Copy) return;
            e.Handled = true;
            CopyStatusTokenPrivately(StatusTokenShownText.Text);
        });
        var copyItem = new MenuItem { Header = "Copy", InputGestureText = "Ctrl+C" };
        copyItem.Click += (_, _) => CopyStatusTokenPrivately(StatusTokenShownText.Text);
        var copyMenu = new ContextMenu();
        copyMenu.Items.Add(copyItem);
        StatusTokenShownText.ContextMenu = copyMenu;
    }

    /// <summary>
    /// Puts <paramref name="statusToken"/> on the clipboard with the formats
    /// that ask Windows to keep it out of clipboard history, cloud
    /// clipboard and clipboard monitors (StatusTokenText.ClipboardPrivacyFormats).
    /// Copied with flush, so the token stays on the clipboard after this
    /// app closes. Another program can hold the clipboard open for a
    /// moment, and the copy then throws; the result line says so.
    /// </summary>
    private void CopyStatusTokenPrivately(string statusToken)
    {
        if (string.IsNullOrEmpty(statusToken)) return;
        var clipboardData = new DataObject();
        clipboardData.SetText(statusToken, TextDataFormat.UnicodeText);
        foreach (var (formatName, formatBytes) in StatusTokenText.ClipboardPrivacyFormats())
        {
            clipboardData.SetData(formatName, new MemoryStream(formatBytes, 0, formatBytes.Length,
                                                               writable: false, publiclyVisible: true));
        }
        try
        {
            Clipboard.SetDataObject(clipboardData, true);
            ShowConfigResult(StatusTokensResult, true,
                "Copied. Windows was asked to keep it out of clipboard history and cloud clipboard.");
        }
        catch (ExternalException)
        {
            ShowConfigResult(StatusTokensResult, false,
                "Could not copy: the clipboard is in use by another program. Try Copy again in a moment.");
        }
    }

    /// <summary>
    /// One row's Revoke: asked first (StatusTokenText.RevokeQuestion, the
    /// ConfirmMirrorIfOn pattern, No as the default), then POST
    /// /api/status-tokens/revoke. When the token on screen is the one being
    /// revoked, it is put away at once, whatever the answer: the owner has
    /// said it should not be used. The agent's own words are shown either
    /// way, and the list is read again. An answer that arrives after the
    /// card was put away (_statusTokenCardVersion) is not shown on the card
    /// that replaced it: see NoteRevokeAnsweredAfterCardLeft. One that never
    /// arrives or cannot be read may have revoked the token or not: see
    /// NoteRevokeUnanswered.
    /// </summary>
    private async void StatusTokenRevokeBtn_Click(object sender, RoutedEventArgs e)
    {
        if (!_adminUnlocked) return;
        if (sender is not Button button || button.Tag is not StatusTokenText.TokenListing token) return;
        var answer = MessageBox.Show(this, StatusTokenText.RevokeQuestion(token), "Drobo Dashboard REBORN",
            MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No);
        if (answer != MessageBoxResult.Yes || !_adminUnlocked) return;

        if (string.Equals(token.TokenId, _shownStatusTokenId, StringComparison.Ordinal)) ForgetShownStatusToken();
        button.IsEnabled = false;
        // Taken after the put-away just above, which moves it on purpose.
        int cardVersion = _statusTokenCardVersion;
        try
        {
            var (ok, root) = await PostJson("/api/status-tokens/revoke", new { token_id = token.TokenId });
            if (cardVersion != _statusTokenCardVersion)
            {
                await NoteRevokeAnsweredAfterCardLeft();
                return;
            }
            ShowConfigResult(StatusTokensResult, ok,
                ok ? $"Revoked \"{token.TokenName}\"." : GetStringOr(root, "error", "The agent did not revoke it."));
            await RefreshStatusTokenList();
        }
        catch (Exception ex)
        {
            await NoteRevokeUnanswered(token, cardVersion, ex.Message);
        }
        finally
        {
            // After a refresh this button belongs to a replaced row, so
            // restoring it is harmless either way.
            button.IsEnabled = true;
        }
    }

    /// <summary>
    /// A revoke answered, or left unanswered, after the card it was asked
    /// from was put away: the owner locked the card, switched Drobo or
    /// reloaded it, or the window was hidden, while the agent was answering.
    /// Until 2026-12-10 the answer was shown all the same, on a card that
    /// never asked, even a locked one. Now nothing is said; while the card
    /// is unlocked the list is read again, because a reload's own read may
    /// have come before the agent revoked the token. Locked, the next unlock
    /// reads the list.
    /// </summary>
    private async Task NoteRevokeAnsweredAfterCardLeft()
    {
        if (!_adminUnlocked) return;
        await RefreshStatusTokenList();
    }

    /// <summary>
    /// A revoke whose answer never arrived or could not be read: the agent
    /// did not answer within _agentHttpClient's timeout, the connection
    /// dropped, or the body was not JSON. The agent may have revoked the
    /// token all the same, or not, so the card says it cannot tell
    /// (StatusTokenText.DescribeRevokeUnanswered) and reads the list, which
    /// shows whether the token is still there, as NoteIssueUnanswered does
    /// for an issue. Until 2026-12-10 it said only that the agent could not
    /// be reached, and the list went on showing the token as before. On a
    /// card put away meanwhile, NoteRevokeAnsweredAfterCardLeft.
    /// </summary>
    private async Task NoteRevokeUnanswered(StatusTokenText.TokenListing token, int cardVersion, string failureDetail)
    {
        if (cardVersion != _statusTokenCardVersion)
        {
            await NoteRevokeAnsweredAfterCardLeft();
            return;
        }
        ShowConfigResult(StatusTokensResult, false, StatusTokenText.DescribeRevokeUnanswered(token, failureDetail));
        await RefreshStatusTokenList();
    }
}
