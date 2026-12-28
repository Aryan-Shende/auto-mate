"""Make untrusted text safe to print to a terminal or save in a report that gets `cat`-ed.

Text written by an agent, a repository, a test run or a ticket can contain terminal escape sequences (cursor moves,
screen clears, hidden text, window-title writes), carriage returns that overwrite what came before, and bidi controls
that visually reorder text. Any of those can make a report say something different from what it contains, such as a
fake "approved" line. This removes them and keeps ordinary text, newlines and tabs.
"""

from __future__ import annotations

import re

_ESCAPE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"  # CSI: cursor, colours, erase
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC: window title, hyperlinks, clipboard
    r"|[P_^X][^\x1b]*(?:\x1b\\)?"  # DCS / APC / PM / SOS strings
    r"|[ -/]*[0-~]"  # two-character and intermediate-byte escapes
    r")",
    re.S,
)
# C0 controls except \t and \n (this removes \r and a lone ESC too), DEL, C1 controls, and bidi override/isolate marks.
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\x80-\x9f‪-‮⁦-⁩]")


def strip_control(text: str) -> str:
    return _CONTROL.sub("", _ESCAPE.sub("", text))
