"""FTF-R008-P2a2b-F1 -- no start script passes a secret on a command line.

A command line is readable by every process in the container (/proc/<pid>/cmdline) and by users on
the node, so a credential must reach a program through a file or its environment, never its
arguments. Used by both placement proofs (test_internal_placement.py, compact; and
test_internal_production.py, the chart), each over its own scripts.

Two rules, checked on the script text:

1. A Secret file's value is read only by a bare read (``$(secret x)``, ``$(cat /run/secrets/x)``
   or ``$(< /run/secrets/x)``) that is the whole value of an assignment, alone on its line or as
   the environment prefix of one command, or as an argument of the shell builtin ``printf``. It
   is never inside a command's arguments (``cmd "$(secret x)"``, ``$(fn "$(secret x)")``,
   ``$(fn `cat /run/secrets/x`)``).
2. None of the argument forms that carry a credential appears: ``--pw``, ``--password``,
   ``--api-key``, ``hash.sh -p``, ``-v pw=``, ``-keypass``, ``-kspass``, ``-tspass``, ``pass:``,
   a bare ``-storepass ``, and no inline program reads ``argv`` (a value handed to it as an
   argument).

The live checks complement this: during start-up, no process's command line holds a mounted
secret's value.
"""

from __future__ import annotations

import re

# A read of a Secret file: the `secret` helper, or any command substitution or backtick
# expression that names /run/secrets/ (cat, a redirect `$(< …)`, head, a quoted path, `cat --`).
_READ = re.compile(r"\$\(\s*secret\b|\$\([^()]*/run/secrets/|`[^`]*/run/secrets/")
# The whole value of an assignment, and nothing but a read: `$(secret x)`, `$(cat /run/secrets/x)`
# or `$(< /run/secrets/x)` (optionally quoted). A substitution that hands the read to another
# command (`$(hash "$(secret x)")`, `$(hash `cat /run/secrets/x`)`) is that command's argument.
_NAME = r"""(?:[A-Za-z0-9_.${}-]+|"[A-Za-z0-9_.${}-]+")"""
_PATH = r"""(?:/run/secrets/[A-Za-z0-9_.${}-]+|"/run/secrets/[A-Za-z0-9_.${}-]+")"""
_PURE = (
    r"""\$\(\s*(?:secret\s+"""
    + _NAME
    + r"""|cat\s+(?:--\s+)?"""
    + _PATH
    + r"""|<\s*"""
    + _PATH
    + r""")\s*\)"""
)
_ASSIGN = re.compile(
    r"""^\s*(?:local\s+|export\s+)?[A-Za-z_][A-Za-z0-9_]*=(?:"""
    + _PURE
    + r"""|"(?:"""
    + _PURE
    + r""")")(?:\s*$|\s+\S)"""
)
# Argument forms that carry a credential: the CLIs' password flags, Java keystore passwords, an
# openssl `pass:` source, a bare `-storepass ` (keytool's `-storepass:env` is the safe form), and
# any inline program reading its own arguments (`sys.argv`, `from sys import argv`).
FORBIDDEN = (
    "--pw",
    "--password",
    "--api-key",
    "hash.sh -p",
    "-v pw=",
    "argv",
    "-keypass",
    "-kspass",
    "-tspass",
    "pass:",
    "-storepass ",
)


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
            tail = "" if form.endswith((" ", ":")) else r"(?![A-Za-z0-9_])"
            if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(form) + tail, code):
                findings.append(f"{name}:{number}: `{form}` passes a value on a command line")
    return findings
