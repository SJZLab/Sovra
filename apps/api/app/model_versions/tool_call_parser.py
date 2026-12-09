"""FTF-1006-P2 -- which engine tool-call parser a chat template calls for
(FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 68.3).

One pinned table, read in two places: import weights validation records the parser of a verified
template on the model version (`model_versions.tool_call_parser`), and `serving start` re-derives
it from the verified files and refuses a deployment whose files no longer agree with the record.

The table is an INFERENCE from the template's text, never the proof (Section 36: runtime flags
are validated against the exact engine version; do not presume tool compatibility). The proof is
the serving readiness probe: a recorded parser the engine does not really parse calls with is
never ready. Every parser name here is checked against the pinned engine's own parser registry
in CI.

A template is tool-capable when it reads the `tools` variable. It gets a parser only when it
carries the call markup of exactly one row; no tools, unknown markup or the markup of two rows
is None: the version is served without tool calls (it is not an import failure).
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["TOOL_CALL_MARKUP", "TOOL_CALL_PARSERS", "infer_tool_call_parser"]

# the call markup a template renders -> the pinned engine's parser that reads that markup back
TOOL_CALL_MARKUP: Final = (
    ("<tool_call>", "hermes"),
    ("<|python_tag|>", "llama3_json"),
    ("[TOOL_CALLS]", "mistral"),
)
TOOL_CALL_PARSERS: Final = tuple(parser for _markup, parser in TOOL_CALL_MARKUP)
_READS_TOOLS: Final = re.compile(r"\btools\b")


def infer_tool_call_parser(chat_template: str | None) -> str | None:
    """The parser for one chat template text, or None (see module doc)."""
    if type(chat_template) is not str or _READS_TOOLS.search(chat_template) is None:
        return None
    parsers = [parser for markup, parser in TOOL_CALL_MARKUP if markup in chat_template]
    return parsers[0] if len(parsers) == 1 else None
