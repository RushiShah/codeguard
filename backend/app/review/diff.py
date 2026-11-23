"""Unified diff patch parser (head-side added/modified line ranges)."""

import re

# Linear, non-backtracking: fixed literals and digit runs only.
_HUNK_RE = re.compile(r"@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@")


def parse_patch(patch: str | None, line_count: int | None = None) -> list[tuple[int, int]]:
    """Return inclusive 1-based head-side ranges of added/modified lines.

    ``patch=None`` means the patch is unavailable: the whole file is
    treated as changed when ``line_count`` is a positive number.
    Never raises on malformed input; garbage lines are ignored.
    """
    if patch is None:
        if line_count is not None and line_count > 0:
            return [(1, line_count)]
        return []

    ranges: list[tuple[int, int]] = []
    start = 0  # start of the open range, 0 = none
    end = 0
    head = 0
    old_left = 0
    new_left = 0
    match = _HUNK_RE.match

    for line in patch.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if line.startswith("@@"):
            m = match(line)
            if m is None:
                old_left = new_left = 0
                continue
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            head = int(m.group(3))
            continue
        if old_left <= 0 and new_left <= 0:
            continue
        c = line[:1]
        if c == "+":
            if new_left <= 0:
                continue
            if start and head == end + 1:
                end = head
            else:
                if start:
                    ranges.append((start, end))
                start = end = head
            head += 1
            new_left -= 1
        elif c == "-":
            if old_left > 0:
                old_left -= 1
        elif c == " " or c == "":
            head += 1
            old_left -= 1
            new_left -= 1
        # anything else (e.g. "\ No newline at end of file", garbage): ignored

    if start:
        ranges.append((start, end))
    return _merge(ranges)


def _merge(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1] + 1:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out
