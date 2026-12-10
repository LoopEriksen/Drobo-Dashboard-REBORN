using System;
using System.Buffers;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text;
using System.Text.Json;

namespace DroboDashboardReborn;

/// <summary>
/// The rules and the words behind the Tools tab's status-token card: what
/// is wrong with a typed name, what GET /api/status-tokens lists, what POST
/// /api/status-tokens hands back once, and what the agent says about its
/// status listener.
///
/// Why it exists: a companion service (another program on the owner's own
/// network, such as a photo server) needs the Drobo's capacity, rebuild
/// state and alerts, and must never be handed the admin token for that,
/// since the admin token opens everything, deleting a share included. So
/// the agent issues it a status token of its own, shows that token once,
/// and keeps only its SHA-256. Until 2026-12-10 the only way to issue or
/// revoke one was to hand-write a request with the admin token; this card
/// does it behind the in-app administrator sign-in. Nothing here reaches
/// the Drobo: status tokens belong to the agent on this PC.
///
/// Kept apart from MainWindow, with no WPF in it, so its rules are checked
/// without a window (see DroboDashboardReborn.Tests). Public, as
/// TesterNotes is, because the XAML reads <see cref="ShownOnceSentence"/>
/// through x:Static and the token list binds to <see cref="TokenListing"/>.
/// </summary>
public static class StatusTokenText
{
    /// <summary>One status token as the card lists it: the id it is revoked
    /// by, its name, and its two times as this PC's local time.</summary>
    public sealed record TokenListing(string TokenId, string TokenName, string IssuedText, string LastUsedText)
    {
        /// <summary>
        /// What a screen reader calls this row's Revoke button (the XAML
        /// binds AutomationProperties.Name to it). Every row's button reads
        /// "Revoke…" on screen, and a screen reader that hears only that
        /// cannot tell the rows apart; the name and the issue date say which
        /// token, the date because two tokens may share a name, as
        /// RevokeQuestion has it.
        /// </summary>
        public string RevokeButtonName => $"Revoke the status token \"{TokenName}\", issued {IssuedText}";
    }

    /// <summary>
    /// The answer to an issue: the one time the token exists anywhere but
    /// in the companion's own settings.
    ///
    /// ToString leaves the token out. A record prints every member by
    /// default, and a record that reaches a log line, a debugger tooltip or
    /// a failed test's printout would otherwise carry the secret with it.
    /// </summary>
    public sealed record IssuedToken(string TokenId, string TokenName, string StatusToken)
    {
        public override string ToString() =>
            $"IssuedToken {{ TokenId = {TokenId}, TokenName = {TokenName}, StatusToken = [not shown] }}";
    }

    /// <summary>The agent's own limit, status_tokens.MAX_TOKEN_NAME_CHARACTERS,
    /// counted in code points as Python counts them.</summary>
    public const int MaxTokenNameCharacters = 64;

    /// <summary>Under the token, while it is on screen.</summary>
    public const string ShownOnceSentence =
        "Shown this once: it will not be shown again, because the agent keeps only a digest of it. "
        + "Put it straight into the companion's own secret settings, never into a file others can read, "
        + "a URL, a log or a screenshot.";

    /// <summary>A token's "last used" when the agent has not seen it since
    /// it started: the agent keeps that time in memory only.</summary>
    public const string NotUsedSinceStart = "not since the agent started";

    /// <summary>A token's "issued" when the agent's answer gave no usable
    /// time.</summary>
    public const string UnknownTime = "unknown";

    /// <summary>What a 404 from GET /api/status-tokens means: an agent
    /// from before status tokens, which does not know the route.</summary>
    public const string OlderAgentSentence =
        "This agent does not offer status tokens; it is older than this app. Update the agent, then try again.";

    /// <summary>NameProblem's answer for a blank name. The agent refuses
    /// one too: the list is what the owner revokes by, and a nameless row
    /// says nothing about which companion it would shut out.</summary>
    public const string NameMissingSentence =
        "Give the token a name first: the companion it is for, such as \"photo server\".";

    /// <summary>NameProblem's answer past MaxTokenNameCharacters.</summary>
    public const string NameTooLongSentence = "A token name is at most 64 characters.";

    /// <summary>NameProblem's answer for a control character, a
    /// right-to-left override or the like (see IsPrintableRune).</summary>
    public const string NameNotPrintableSentence = "A token name can only hold printable characters.";

    /// <summary>The listener's line when it is switched off, which is the
    /// default. It says where the switch is, because the card is where an
    /// owner looks when a companion on another machine cannot connect.</summary>
    public const string ListenerOffSentence =
        "Status listener: off. A companion on this PC can use the agent's own address; one on another "
        + "machine needs the listener (status_listener in the agent's config.json; see "
        + "docs/companion-services.md).";

    /// <summary>The listener's line when it is on but not listening and
    /// the agent sent no reason, which a current agent never does.</summary>
    public const string ListenerNoReasonSentence = "Status listener: not listening; the agent gave no reason.";

    /// <summary>The card's line for a token issued while the card was being
    /// put away (Lock, a change of Drobo, a reload, the window hidden): it
    /// was not shown, so nobody has it, and it should not stay
    /// valid.</summary>
    public const string IssuedUnseenSentence =
        "A token was issued after this card was put away or reloaded, so it is not shown. "
        + "Revoke the new entry in the list, then issue another.";

    /// <summary>Said whenever an issue may have left a token nobody has
    /// seen: one that is never handed to a companion should not stay
    /// valid.</summary>
    public const string RevokeNewEntrySentence = "If a new entry shows in the list, revoke it, then issue another.";

    /// <summary>
    /// The characters Python's str.strip removes from either end of a
    /// name, as the agent trims it: .NET's own whitespace, and also U+001C
    /// to U+001F (the file, group, record and unit separators), which
    /// Python counts as whitespace and string.Trim() does not. Until
    /// 2026-12-10 the card trimmed with string.Trim(), so a name that began
    /// or ended with one of those was refused here as not printable,
    /// though the agent would have trimmed it and accepted the name.
    /// </summary>
    private static readonly char[] PythonWhitespace =
    {
        '\t', '\n', '\v', '\f', '\r', '\u001c', '\u001d', '\u001e', '\u001f', ' ', '\u0085', '\u00a0',
        '\u1680', '\u2000', '\u2001', '\u2002', '\u2003', '\u2004', '\u2005', '\u2006', '\u2007',
        '\u2008', '\u2009', '\u200a', '\u2028', '\u2029', '\u202f', '\u205f', '\u3000',
    };

    /// <summary>The latest Unix time shown as a date: the last day of year
    /// 9999 at midnight UTC, so adding any time zone's offset still fits a
    /// DateTimeOffset. A later number is not a time the agent wrote.</summary>
    private const long LatestShownUnixSeconds = 253_402_214_400;

    /// <summary>
    /// Why <paramref name="typedName"/> would be refused, or null when it is
    /// fine. Mirrors the agent's own check (status_tokens._checked_token_name)
    /// in its order: trimmed as Python trims (TrimmedName), not blank,
    /// printable as Python's str.isprintable means it, and at most 64 code
    /// points. A convenience only, so the user hears at once rather than
    /// after a round trip; the agent decides, and its 400 is shown when the
    /// two differ.
    /// </summary>
    public static string? NameProblem(string typedName)
    {
        var trimmedName = TrimmedName(typedName);
        if (trimmedName.Length == 0) return NameMissingSentence;
        if (!IsPrintable(trimmedName)) return NameNotPrintableSentence;
        if (trimmedName.EnumerateRunes().Count() > MaxTokenNameCharacters) return NameTooLongSentence;
        return null;
    }

    /// <summary>
    /// <paramref name="typedName"/> trimmed as the agent trims a token's
    /// name (Python's str.strip, PythonWhitespace): what NameProblem checks,
    /// and what the card sends.
    /// </summary>
    public static string TrimmedName(string typedName) => (typedName ?? "").Trim(PythonWhitespace);

    /// <summary>
    /// Whether every character of <paramref name="text"/> is printable.
    /// Read rune by rune, because a lone surrogate half is not a character
    /// at all to Python (it is category Cs there), while EnumerateRunes
    /// would quietly turn it into a printable U+FFFD.
    /// </summary>
    private static bool IsPrintable(string text)
    {
        var remaining = text.AsSpan();
        while (!remaining.IsEmpty)
        {
            if (Rune.DecodeFromUtf16(remaining, out var rune, out int charsRead) != OperationStatus.Done)
                return false;
            if (!IsPrintableRune(rune)) return false;
            remaining = remaining[charsRead..];
        }
        return true;
    }

    /// <summary>
    /// Python's str.isprintable for one code point: every "Other" (control,
    /// format, surrogate, private use, unassigned) and every "Separator" is
    /// refused, except the ordinary space. A newline or a right-to-left
    /// override in a name could make one token read as another in the list
    /// the owner revokes by, which is why the agent refuses them.
    /// </summary>
    private static bool IsPrintableRune(Rune rune)
    {
        if (rune.Value == ' ') return true;
        return Rune.GetUnicodeCategory(rune) switch
        {
            UnicodeCategory.Control or UnicodeCategory.Format or UnicodeCategory.Surrogate
                or UnicodeCategory.PrivateUse or UnicodeCategory.OtherNotAssigned
                or UnicodeCategory.SpaceSeparator or UnicodeCategory.LineSeparator
                or UnicodeCategory.ParagraphSeparator => false,
            _ => true,
        };
    }

    /// <summary>
    /// The tokens in a GET /api/status-tokens answer, in the agent's order
    /// (oldest first), with times in <paramref name="zone"/>. An entry that
    /// is not an object or has no token_id is skipped: without an id it
    /// cannot be revoked, and a row that cannot be revoked only misleads.
    /// An answer without a "status_tokens" list gives an empty list rather
    /// than throwing mid-render.
    /// </summary>
    public static IReadOnlyList<TokenListing> ParseTokenList(JsonElement root, TimeZoneInfo zone)
    {
        var listings = new List<TokenListing>();
        if (!TryGetMember(root, "status_tokens", out var tokens) || tokens.ValueKind != JsonValueKind.Array)
            return listings;
        foreach (var entry in tokens.EnumerateArray())
        {
            var listing = ParseTokenEntry(entry, zone);
            if (listing is not null) listings.Add(listing);
        }
        return listings;
    }

    /// <summary>One listed token, or null when it has no usable id.</summary>
    private static TokenListing? ParseTokenEntry(JsonElement entry, TimeZoneInfo zone)
    {
        var tokenId = JsonHelpers.GetStringOr(entry, "token_id", "");
        if (tokenId.Length == 0) return null;
        return new TokenListing(
            tokenId,
            JsonHelpers.GetStringOr(entry, "token_name", ""),
            LocalTimeText(UnixSecondsOrNull(entry, "created_at"), zone, UnknownTime),
            LocalTimeText(UnixSecondsOrNull(entry, "last_used_at"), zone, NotUsedSinceStart));
    }

    /// <summary>
    /// The issued token in a POST /api/status-tokens answer, or null unless
    /// both token_id and status_token are non-empty text. Null rather than a
    /// half-filled record, because a token shown without its id could not
    /// be matched to its row when it is revoked.
    /// </summary>
    public static IssuedToken? ParseIssuedToken(JsonElement root)
    {
        var tokenId = JsonHelpers.GetStringOr(root, "token_id", "");
        var statusToken = JsonHelpers.GetStringOr(root, "status_token", "");
        if (tokenId.Length == 0 || statusToken.Length == 0) return null;
        return new IssuedToken(tokenId, JsonHelpers.GetStringOr(root, "token_name", ""), statusToken);
    }

    /// <summary>
    /// What the card says when an issue did not hand back a token, from the
    /// HTTP status and the answer. A 2xx with no token means the agent may
    /// have issued one nobody can now see: the owner is told to revoke it,
    /// since a token that is never handed to a companion should not stay
    /// valid. A 404 is an agent older than status tokens, said as the list's
    /// own 404 is (OlderAgentSentence) rather than as its bare "not found".
    /// Otherwise the agent's own refusal, as it worded it.
    /// </summary>
    public static string DescribeIssueFailure(int statusCode, JsonElement root)
    {
        if (statusCode is >= 200 and <= 299)
            return "The agent's answer carried no token. " + RevokeNewEntrySentence;
        if (statusCode == 404) return OlderAgentSentence;
        return JsonHelpers.GetStringOr(root, "error", "The agent did not issue a token.");
    }

    /// <summary>
    /// What the card says when an issue got no answer it could read: the
    /// request failed or timed out, or the answer was not JSON. The agent
    /// may have issued and saved a token before that, so the owner is told
    /// to revoke a new entry (RevokeNewEntrySentence), as for a 2xx that
    /// carried no token. <paramref name="failureDetail"/> is the
    /// exception's message, never the answer's text, which might hold the
    /// token.
    /// </summary>
    public static string DescribeIssueUnanswered(string failureDetail) =>
        $"No answer from the agent could be read.  ({failureDetail}) " + RevokeNewEntrySentence;

    /// <summary>
    /// What the card says when a revoke got no answer it could read: the
    /// request failed or timed out, or the answer was not JSON. The agent
    /// may have revoked the token before that, or may not, so the card
    /// says neither, and the list is read again to show which: until
    /// 2026-12-10 it said only that the agent could not be reached, and the
    /// list went on showing the token as it was before the revoke.
    /// <paramref name="failureDetail"/> is the exception's message.
    /// </summary>
    public static string DescribeRevokeUnanswered(TokenListing token, string failureDetail) =>
        $"No answer from the agent could be read, so \"{token.TokenName}\" may or may not be revoked.  "
        + $"({failureDetail}) The list, read again, shows whether it is still there; if it is, revoke it again.";

    /// <summary>
    /// One line on the status listener from a GET /api/status-tokens
    /// answer, or "" when the answer has no "status_listener" object: an
    /// agent from before the listener, about which there is nothing true to
    /// say. A listener that is off but carries a reason (an "enabled" that
    /// is neither true nor false) says the reason, so the owner learns why
    /// the switch they set did not take.
    ///
    /// The agent's reason follows a colon, as on the agent's console
    /// ("[status-listener] not listening: ..."). Until 2026-12-10 it
    /// followed a full stop, where its lower-case first letter read as a
    /// slip; it is not capitalised instead, because many reasons begin with
    /// a key (status_listener.port), and "Status_listener.port" is not the
    /// key in config.json.
    /// </summary>
    public static string DescribeListener(JsonElement root)
    {
        if (!TryGetMember(root, "status_listener", out var listener) || listener.ValueKind != JsonValueKind.Object)
            return "";
        var reason = JsonHelpers.GetStringOr(listener, "not_listening_reason", "");
        if (!JsonHelpers.IsTrue(listener, "enabled"))
            return reason.Length == 0 ? ListenerOffSentence : "Status listener: off: " + reason;
        if (JsonHelpers.IsTrue(listener, "listening")) return DescribeListening(listener);
        return reason.Length == 0 ? ListenerNoReasonSentence : "Status listener: not listening: " + reason;
    }

    /// <summary>The listening listener's address and the clients it lets
    /// in, as the agent reports them.</summary>
    private static string DescribeListening(JsonElement listener)
    {
        var bindAddress = JsonHelpers.GetStringOr(listener, "bind", "?");
        var port = JsonHelpers.GetInt32Or(listener, "port", 0);
        var portText = port > 0 ? port.ToString(CultureInfo.InvariantCulture) : "?";
        var allowedClients = StringsIn(listener, "allowed_clients");
        var allowedText = allowedClients.Count > 0 ? string.Join(", ", allowedClients) : "no listed client";
        return $"Status listener: on, at {bindAddress}:{portText}, for {allowedText} only. "
             + "It answers the three status reads to a status token, and nothing else.";
    }

    /// <summary>
    /// The card's words for a GET /api/status-tokens that failed. A 404 is
    /// an agent that does not know the route, said plainly rather than as
    /// the agent's bare "not found"; anything else is the agent's own
    /// reason, or the status code when it gave none.
    /// </summary>
    public static string DescribeFailure(int statusCode, JsonElement root)
    {
        if (statusCode == 404) return OlderAgentSentence;
        return JsonHelpers.GetStringOr(root, "error", $"The agent answered HTTP {statusCode}.");
    }

    /// <summary>The confirmation before a revoke: it names the token by
    /// name and date, as the list does, because two tokens may share a
    /// name, and says that it cannot be undone.</summary>
    public static string RevokeQuestion(TokenListing token) =>
        $"Revoke the status token \"{token.TokenName}\" (issued {token.IssuedText})?\n\n"
        + "The companion using it is refused from its next request. This cannot be undone; "
        + "you can issue a new token afterwards.";

    /// <summary>
    /// <paramref name="unixSeconds"/> as "yyyy-MM-dd HH:mm" in
    /// <paramref name="zone"/>, or <paramref name="whenMissing"/> when
    /// there is no time or it is outside what a date can hold. The agent
    /// sends whole Unix seconds; this PC's local time is what its owner
    /// reads a clock in, whatever zone the agent's PC is set to.
    /// </summary>
    public static string LocalTimeText(long? unixSeconds, TimeZoneInfo zone, string whenMissing)
    {
        if (unixSeconds is not long seconds || seconds < 0 || seconds > LatestShownUnixSeconds) return whenMissing;
        var instant = TimeZoneInfo.ConvertTime(DateTimeOffset.FromUnixTimeSeconds(seconds), zone);
        return instant.ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture);
    }

    /// <summary>
    /// The clipboard formats that ask Windows to keep a copy out of
    /// clipboard history (Win+V), out of cloud clipboard, and away from
    /// clipboard monitors, each with the bytes Windows documents for it:
    /// "ExcludeClipboardContentFromMonitorProcessing" counts by being
    /// present at all, and the two "Can..." formats are a DWORD 0, meaning
    /// no. Windows is asked; nothing promises that every clipboard tool
    /// honours it. New arrays on every call, so no caller can change what
    /// the next copy sends.
    /// </summary>
    public static IReadOnlyDictionary<string, byte[]> ClipboardPrivacyFormats() => new Dictionary<string, byte[]>
    {
        ["ExcludeClipboardContentFromMonitorProcessing"] = new byte[sizeof(uint)],
        ["CanIncludeInClipboardHistory"] = new byte[sizeof(uint)],
        ["CanUploadToCloudClipboard"] = new byte[sizeof(uint)],
    };

    /// <summary>The member <paramref name="name"/> of an object, or false
    /// when <paramref name="element"/> is not an object (JsonHelpers' own
    /// TryGetMember is private; this is its twin, for the same
    /// reason).</summary>
    private static bool TryGetMember(JsonElement element, string name, out JsonElement value)
    {
        value = default;
        return element.ValueKind == JsonValueKind.Object && element.TryGetProperty(name, out value);
    }

    /// <summary>A whole number of seconds at <paramref name="name"/>, or
    /// null when it is missing, null or not a number. A fraction is
    /// rounded down, as Python's int() would.</summary>
    private static long? UnixSecondsOrNull(JsonElement entry, string name)
    {
        if (!TryGetMember(entry, name, out var value) || value.ValueKind != JsonValueKind.Number) return null;
        if (value.TryGetInt64(out var wholeSeconds)) return wholeSeconds;
        if (!value.TryGetDouble(out var seconds) || seconds < 0 || seconds > LatestShownUnixSeconds) return null;
        return (long)Math.Floor(seconds);
    }

    /// <summary>The strings in the array at <paramref name="name"/>, in
    /// order, skipping anything that is not text; empty when there is no
    /// such array.</summary>
    private static List<string> StringsIn(JsonElement element, string name)
    {
        var strings = new List<string>();
        if (!TryGetMember(element, name, out var array) || array.ValueKind != JsonValueKind.Array) return strings;
        foreach (var item in array.EnumerateArray())
        {
            if (item.ValueKind == JsonValueKind.String) strings.Add(item.GetString() ?? "");
        }
        return strings;
    }
}
