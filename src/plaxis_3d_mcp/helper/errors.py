"""Errors the helper reports back to the server."""

import re


class HelperError(Exception):
    """A failure with a stable code, a message for the user and optional details."""

    def __init__(self, code, message, details=None, retryable=False):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.details = details
        self.retryable = retryable

    def as_dict(self):
        out = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if self.details is not None:
            out["details"] = self.details
        return out


_CRASH = re.compile(r"exception class\s*:\s*(\S+).*?exception message\s*:\s*(.+?)(?:\s+main thread|$)",
                    re.S)
STALE_OUTPUT = ("PLAXIS Output failed inside its project database (%s). Output's open project most likely changed "
                "on disk after it was opened (recalculated or saved again from Input, or saved under another name): "
                "open the results again with open_results.")


def crash_summary(text):
    """(exception class, message) of a PLAXIS crash report ("Internal Server Error ... exception class : ESQLiteApi
    ... main thread ..."), or None for an ordinary PLAXIS message."""

    if "exception class" not in text:
        return None
    match = _CRASH.search(text)
    return (match.group(1).strip(), match.group(2).strip()) if match else ("unknown", "")


def plaxis_text(exc):
    """The useful line of a PLAXIS scripting exception (its own words), without the noise; a crash report becomes
    its exception class and message (the system details and stack trace are left out)."""

    text = str(exc).replace("\r", "")
    text = text.replace("Unsuccessful command:", "").strip()
    crash = crash_summary(text)
    if crash:
        return "PLAXIS crashed internally: %s: %s" % crash
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    return " ".join(lines)[:2000] if lines else exc.__class__.__name__


def from_plaxis(exc, message, code="PLAXIS_ERROR"):
    """Wrap an exception raised by PLAXIS, keeping PLAXIS's reason in the message."""

    if isinstance(exc, HelperError):
        return exc
    crash = crash_summary(str(exc))
    if crash and "SQLite" in crash[0]:
        return HelperError("OUTPUT_STALE", "%s %s" % (message, STALE_OUTPUT % ": ".join(c for c in crash if c)))
    return HelperError(code, "%s PLAXIS said: %s" % (message, plaxis_text(exc)))
