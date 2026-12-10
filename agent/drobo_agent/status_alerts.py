"""
The fixed sentences a companion's status token reads in place of each
alert's message.

An alert's message is written for the Drobo's owner, and it can carry
identity: the "unreachable" message ends with the driver's own error,
which can name the Drobo's serial, the serial and name of a Drobo that
answered in its place, the addresses and ports tried, MAC addresses and
this PC's networks; a drive's message names its model. Until this
module the status token read all of that, and docs/companion-services.md
had to warn a companion not to pass it on.

So a reader let in by a status token, on the main port or on the
status listener, gets each alert with its key, severity and times as
they are, and its message replaced by one fixed sentence per alert
kind. A bay number is put into the sentence from the alert's KEY,
never from its message: parsing free text is how something unintended
slips through, and a key is the monitor's own pattern. Percentages and
temperatures are left out on purpose, because /api/capacity and
/api/health carry the numbers exactly. The admin token, the Windows
app and the browser dashboard keep the owner's full text.

The keys below are exactly the ones monitor.py's alert rules can
raise, written as docs/companion-services.md writes them;
agent/tests/test_agent.py holds the three together, so a key added to
monitor.py with no sentence here fails it.

Imports only re, so it can be read in one sitting and checked by eye.
"""

from __future__ import annotations

import re

#: The sentence a status-token reader gets in place of each alert's
#: message, by alert key. <bay> in a sentence is filled from the key;
#: nothing is ever taken from the message.
FIXED_ALERT_SENTENCES = {
    "unreachable": ("The agent cannot reach the Drobo, so its other "
                    "readings are not current."),
    "drive-failed-<bay>": ("The drive in bay <bay> has failed. Replace it "
                           "as soon as possible."),
    "drive-warning-<bay>": "The drive in bay <bay> reports a problem.",
    "drive-errors-<bay>": "The drive in bay <bay> has reported errors.",
    "temp-warning-<bay>": "The drive in bay <bay> is running warm.",
    "temp-critical-<bay>": ("The drive in bay <bay> is above the critical "
                            "temperature."),
    "chassis-temp-warning": "The Drobo is running warm inside.",
    "chassis-temp-critical": ("The Drobo is above the critical temperature "
                              "inside."),
    "battery-warning": "The cache battery is weak.",
    "battery-failed": "The cache battery has failed.",
    "fan-warning": "A cooling fan reports a problem.",
    "fan-failed": "A cooling fan has failed.",
    "power-warning": "The power supply reports a problem.",
    "power-failed": "The power supply has failed.",
    "capacity-warning": "The Drobo is filling up.",
    "capacity-critical": "The Drobo is nearly full.",
    "relayout": ("The Drobo is rebuilding (relayout). This is normal after "
                 "a drive change."),
    "double-degraded": ("Two drives were degraded at once; the Drobo's "
                        "protection may be exhausted."),
    # <field> is left out of the sentence: the key already carries it.
    "pack-status-<field>": ("A pack status code differs from the only "
                            "healthy value this software has seen; what "
                            "it means is not known."),
}

#: What a placeholder in a key above may stand for. Anything else in
#: that place gets UNDESCRIBED_ALERT_SENTENCE, never a sentence built
#: from it.
KEY_PLACEHOLDER_PATTERNS = {"<bay>": r"[0-9]{1,2}", "<field>": r"[a-z_]{1,32}"}

#: The sentence for a key no pattern above matches: an alert added to
#: monitor.py and not yet here, or a key that is not one of ours.
UNDESCRIBED_ALERT_SENTENCE = (
    "The Drobo has an alert this agent has no fixed sentence for; its owner "
    "can read it in the Windows app or the browser dashboard.")

#: The fields of an alert a status-token reader gets, in the order the
#: admin's answer has them; "message" is replaced. A field the monitor
#: adds later is left out until it is added here, so a new field cannot
#: carry identity to a companion unnoticed (the companion's answer is
#: compared with the admin's, message aside, by test_agent.py).
_ALERT_FIELDS = ("key", "severity", "message", "first_seen", "last_seen",
                 "cleared_at", "active")

_PLACEHOLDER = re.compile(r"<[a-z]+>")


def _key_matcher(key_pattern: str) -> re.Pattern:
    """
    A compiled pattern that matches the keys `key_pattern` stands for,
    each placeholder a named group of what KEY_PLACEHOLDER_PATTERNS
    lets it be.
    """
    matcher_text = ""
    text_start = 0
    for placeholder in _PLACEHOLDER.finditer(key_pattern):
        group_name = placeholder.group(0)[1:-1]
        matcher_text += re.escape(key_pattern[text_start:placeholder.start()])
        matcher_text += (f"(?P<{group_name}>"
                         f"{KEY_PLACEHOLDER_PATTERNS[placeholder.group(0)]})")
        text_start = placeholder.end()
    matcher_text += re.escape(key_pattern[text_start:])
    return re.compile(matcher_text)


#: (matcher, sentence) for each key pattern, compiled once.
_KEY_MATCHERS = tuple((_key_matcher(key_pattern), sentence)
                      for key_pattern, sentence
                      in FIXED_ALERT_SENTENCES.items())


def fixed_sentence_for(alert_key) -> str:
    """
    The fixed sentence for an alert with this key: its pattern's
    sentence with <bay> filled from the key, or
    UNDESCRIBED_ALERT_SENTENCE when no pattern matches the whole key.
    """
    if not isinstance(alert_key, str):
        return UNDESCRIBED_ALERT_SENTENCE
    for key_matcher, sentence in _KEY_MATCHERS:
        key_match = key_matcher.fullmatch(alert_key)
        if key_match is None:
            continue
        for group_name, group_value in key_match.groupdict().items():
            sentence = sentence.replace(f"<{group_name}>", group_value)
        return sentence
    return UNDESCRIBED_ALERT_SENTENCE


def with_fixed_sentences(alerts: list[dict]) -> list[dict]:
    """
    Copies of `alerts` as a status-token reader gets them: key,
    severity, first_seen, last_seen, cleared_at and active as they are,
    and the message replaced by fixed_sentence_for(key). The monitor's
    own dicts are never changed.
    """
    return [_with_fixed_sentence(alert) for alert in alerts]


def _with_fixed_sentence(alert: dict) -> dict:
    """One alert as with_fixed_sentences gives it."""
    answered_alert = {field_name: alert[field_name]
                      for field_name in _ALERT_FIELDS if field_name in alert}
    answered_alert["message"] = fixed_sentence_for(alert.get("key"))
    return answered_alert
