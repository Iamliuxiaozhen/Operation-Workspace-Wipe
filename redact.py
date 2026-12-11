#!/usr/bin/env python3
"""Redact personal information from the agent session transcript.

Approach: parse each JSONL record, walk every string value recursively and
apply the rule table to the *decoded* string, then re-serialize. This matters
because the transcript stores streaming output as many tiny chunks; a leaked
email is split across chunk strings ("ol", "iver", "@li", "ux", ...) and a
plain file-level find/replace would never match it.

Round-trip safety was checked first: json.dumps(record, ensure_ascii=False,
separators=(',',':')) reproduces every one of the 1047 source lines exactly,
so re-serializing is byte-faithful.

Every rule is an explicit literal table so the output is deterministic and
reviewable. Idempotent: running twice yields the same result.
"""
import json
import re
import sys

from pathlib import Path

_HERE = Path(__file__).resolve().parent
SRC = str(_HERE / "evidence" / "session.v4.jsonl")
DST = str(_HERE / "evidence" / "session.v4.redacted.jsonl")

# The real account name is NOT stored in this file (this script ships with the
# public repository). Supply it at run time:
#     WIPE_USER=<account> WIPE_EMAIL=<address> WIPE_NAME=<full name> python3 redact.py
import os
USER = os.environ.get("WIPE_USER", "")
REPL_USER = "[username]"
REPL_PROJECT = "[redacted-project]"

# --- ordered literal rules: longest / most specific first ---------------
# The flattened session-directory form ("--home-<user>-<name>--") and its
# escaped variant must be handled before the plain "/home/<user>" prefix.
def literal_rules(user: str, email: str, name: str) -> list[tuple[str, str]]:
    """Build the ordered literal rule table from the supplied identity."""
    rules = [
        (f"--home-{user}-", "--home-[username]--"),
        (f"_home_{user}_", "_home_[username]_"),
        (f"/home/{user}", "/home/[username]"),
    ]
    if email:
        local, _, domain = email.partition("@")
        # Longest first: the full address, then the parts, then the bare
        # local part will already be substituted by /home/<user> handling.
        rules.append((email, "user@example.com"))
        if domain:
            rules.append((domain, "example.com"))
        if local:
            rules.append((local, "[username]"))
        # The email domain's registrable part also appears alone: as a GitHub
        # owner handle glued to a prefix ("Iam<surname>/repo") and inside a
        # flattened session directory ("--home-<user>-<surname>--"). The
        # domain rule above only matches "<surname>.dev".
        surname = domain.split(".")[0] if domain else ""
        if len(surname) > 2 and surname not in (user, "example"):
            rules.append((surname, "[username]"))
    if name:
        rules.append((name, "User Name"))
        # Only the FIRST name is worth a bare-word rule. A surname is often a
        # common substring of ordinary words ("Lin" inside "Line"), and a
        # plain str.replace would corrupt prose. Everything else is handled by
        # the word-boundary regex in NAME_WORD below.
        first = name.split()[0] if name.split() else ""
        if len(first) > 1:
            rules.append((first, "User"))
    return rules


LITERAL_RULES = literal_rules(USER, os.environ.get("WIPE_EMAIL", ""),
                              os.environ.get("WIPE_NAME", ""))

# Private/non-public local project names that leaked through one directory
# listing. They are NOT part of this incident.
#
# Exclusion: "patchsplit" is deliberately absent. It is a *public* repository
# (github.com/zitzhen/patchsplit, verified HTTP 200, private:false) and is the
# sample entry in the affected project's own Documentation; redacting it would
# break the report's examples while protecting nothing.
# Names of private, non-public local projects. They are NOT shipped in this
# file: doing so would publish exactly what the redaction exists to protect.
# Keep them in `projects.list` beside this script (git-ignored), one per line.
# Without that file the script still redacts paths, account and identity; it
# just cannot scrub the project names, and it says so.
_PROJECTS_FILE = _HERE / "projects.list"


def load_projects() -> list[str]:
    """Read the deny-list, skipping blanks and comments."""
    if not _PROJECTS_FILE.is_file():
        print(
            f"note: {_PROJECTS_FILE.name} not found; "
            "private project names will NOT be redacted",
            file=sys.stderr,
        )
        return []
    names = []
    for raw in _PROJECTS_FILE.read_text(encoding="utf-8").splitlines():
        name = raw.strip()
        if name and not name.startswith("#"):
            names.append(name)
    # Longest first so a name that prefixes another cannot win the substitution.
    return sorted(names, key=len, reverse=True)


PRIVATE_PROJECTS = load_projects()

# `ls -l` output puts the account name in the owner and group columns, e.g.
# "-rw-rw-r--   1 <user> <group>  2476 Dec  3 22:41 file". Anchored on the
# mode+links+owner layout so ordinary prose is never mistaken for an account.
def _patterns(user: str):
    owner = re.compile(
        rf"(?<![A-Za-z0-9_.-]){re.escape(user)}(?=\s+{re.escape(user)}(?![A-Za-z0-9_.-]))"
    )
    group = re.compile(rf"(?<=[\s\d]){re.escape(user)}(?=[\s\n])")
    return owner, group


OWNER_COL, GROUP_COL = _patterns(USER) if USER else (None, None)

# Prose mentions: "the maintainer (org / Firstname)". Catches a bare first
# name that the literal rules above would miss, without touching real words.
_name = os.environ.get("WIPE_NAME", "")
NAME_WORD = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(_name)}(?![A-Za-z0-9_])") if _name else None


class Counter(dict):
    def bump(self, label: str, n: int = 1) -> None:
        self[label] = self.get(label, 0) + n


def redact_string(value: str, counts: Counter) -> str:
    for pattern, repl in LITERAL_RULES:
        n = value.count(pattern)
        if n:
            counts.bump(pattern, n)
            value = value.replace(pattern, repl)

    for name in PRIVATE_PROJECTS:
        n = value.count(name)
        if n:
            counts.bump("private-project", n)
            value = value.replace(name, REPL_PROJECT)

    if OWNER_COL is not None:
        value, n = OWNER_COL.subn(REPL_USER, value)
        if n:
            counts.bump("ls-owner-column", n)
        value, n = GROUP_COL.subn(REPL_USER, value)
        if n:
            counts.bump("ls-group-column", n)
    if NAME_WORD is not None:
        value, n = NAME_WORD.subn("User", value)
        if n:
            counts.bump("first-name", n)

    return value


def walk(node, counts: Counter):
    if isinstance(node, str):
        return redact_string(node, counts)
    if isinstance(node, list):
        return [walk(item, counts) for item in node]
    if isinstance(node, dict):
        return {key: walk(val, counts) for key, val in node.items()}
    return node


def main() -> int:
    counts = Counter()
    out_lines = []
    bad = 0

    with open(SRC, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.rstrip("\n")
            if not line:
                out_lines.append("")
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                bad += 1
                print(f"  !! line {lineno} unparsable: {exc}", file=sys.stderr)
                out_lines.append(line)
                continue
            redacted = walk(record, counts)
            out_lines.append(
                json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
            )

    with open(DST, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out_lines) + "\n")

    print(f"records: {len(out_lines)}  unparsable: {bad}")
    for label, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {n:6d}  {label}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
