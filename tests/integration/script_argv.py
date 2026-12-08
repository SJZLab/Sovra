"""FTF-R008-P2a2b-F1 -- no start script passes a secret on a command line.

A command line is readable by every process in the container (/proc/<pid>/cmdline) and by users on
the node, so a credential must reach a program through a file or its environment, never its
arguments. Used by both placement proofs (test_internal_placement.py, compact; and
test_internal_production.py, the chart), each over its own scripts.

Two rules, checked on the script text:

1. A Secret file's value (``$(secret x)`` or ``$(cat /run/secrets/x)``) is read only as the whole
   value of an assignment, alone on its line or as the environment prefix of one command, or as
   an argument of the shell builtin ``printf``. It is never inside a command's arguments
   (``cmd "$(secret x)"``, ``$(fn "$(secret x)")``).
2. None of the argument forms that carry a credential appears: ``--pw``, ``--password``,
   ``--api-key``, ``hash.sh -p``, ``-v pw=``, and no inline program reads ``sys.argv`` (a value
   handed to ``python -c`` as an argument).

The live checks complement this: during start-up, no process's command line holds a mounted
secret's value.
"""

from __future__ import annotations

import re

_READ = re.compile(r"\$\((?:secret\b|cat\s+/run/secrets/)")
_ASSIGN = re.compile(
    r"""^\s*(?:local\s+|export\s+)?[A-Za-z_][A-Za-z0-9_]*=(?:\$\((?:secret|cat)\s+[^()]+\)|"\$\((?:secret|cat)\s+[^()]+\)")(?:\s*$|\s+\S)"""
)
FORBIDDEN = ("--pw", "--password", "--api-key", "hash.sh -p", "-v pw=", "sys.argv")


def argv_secret_findings(name: str, text: str) -> list[str]:
    """Every line of `text` (the script `name`) that breaks either rule, as a finding."""
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        if not code.strip():
            continue
        reads = len(_READ.findall(code))
        # `printf` is a shell builtin: its arguments are never a process's command line (the
        # health checks hand curl its credential this way, on stdin).
        builtin = code.lstrip().startswith("printf ")
        if reads and not builtin and (reads != 1 or not _ASSIGN.match(code)):
            findings.append(f"{name}:{number}: a secret is read inside a command's arguments")
        for form in FORBIDDEN:
            if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(form) + r"(?![A-Za-z0-9_])", code):
                findings.append(f"{name}:{number}: `{form}` passes a value on a command line")
    return findings
