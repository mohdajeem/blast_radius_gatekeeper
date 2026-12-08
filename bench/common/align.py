"""Where a returned snippet sits in its source file.

Snippets carry no line numbers, and many are deliberately not verbatim (pruned bodies,
reconstructed import headers), so position is recovered from the text:

  exact_position   the snippet occurs as one contiguous block, character for character
                   (trailing whitespace aside). This is what a SEARCH/REPLACE edit needs, and
                   so the definition of "editable" the editability eval holds the engine to.
  covered_lines    the file lines the snippet shows, matched in order, for pruned snippets
                   too. Used for fix-line recall and precision.
"""


def file_lines(text):
    return [l.rstrip() for l in text.replace("\r\n", "\n").split("\n")]


def _trimmed(code):
    lines = file_lines(code or "")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def exact_position(code, flines):
    """1-based first line of the snippet as a contiguous verbatim block, or None."""
    snip = _trimmed(code)
    if not snip:
        return None
    n = len(snip)
    for i, line in enumerate(flines):
        if line == snip[0] and flines[i:i + n] == snip:
            return i + 1
    return None


def covered_lines(code, flines, window=600):
    """1-based file lines the snippet shows. Every non-blank snippet line is matched, in order,
    to the next identical (whitespace-stripped) file line; the start that matches the most lines
    wins. Lines the snippet invents (pruning markers, reconstructed headers) match nothing."""
    pos = exact_position(code, flines)
    snip = _trimmed(code)
    if pos is not None:
        return {pos + k for k, l in enumerate(snip) if l.strip()}
    want = [l.strip() for l in snip if l.strip()]
    if not want:
        return set()
    stripped = [l.strip() for l in flines]
    best = set()
    starts = [i for i, l in enumerate(stripped) if l == want[0]] or \
             [i for i, l in enumerate(stripped) if l in set(want[:5])]
    for s in starts[:200]:
        got, j = set(), s
        for w in want:
            k = j
            limit = min(len(stripped), s + window)
            while k < limit and stripped[k] != w:
                k += 1
            if k < limit:
                got.add(k + 1)
                j = k + 1
        if len(got) > len(best):
            best = got
    return best
