"""Conservative source-line boundaries for numbered figure captions."""
import re

# OCR may concatenate the period-prefixed next item after a closing bracket.
ENTRY_BOUNDARY = r'(?:(?<!\S)|(?<=[）)；;]))'
NUMBER = re.compile(ENTRY_BOUNDARY+r'([1-9]\d{0,2}(?:\s*[~～—–、,，-]\s*[1-9]\d{0,2})*)\s*[.．、)）]\s*(?!\d)')
HEADING_PREFIX = re.compile(r'^\s*(?:图(?:版)?|表|照片)\s*[一二三四五六七八九十百〇零两\d]+(?:[.．]\d+)*[.．]?')
HEADING = re.compile(r'^\s*(?:图(?:版)?|表|照片)\s*(?=[一二三四五六七八九十百〇零两\d])')
PAGE_PREFIX = re.compile(r'^\s*[（(]\s*\d+\s*[/／]\s*\d+\s*[）)]\s*')
CODE_TAIL = re.compile(r'^[A-Za-z0-9０-９⓪①-⑳：:∶﹕－—–~～、,，(（\s-]*(?:[）)]|$)')


def paren_depth(text):
    depth = 0
    for char in text:
        if char in '(（':
            depth += 1
        elif char in ')）' and depth:
            depth -= 1
    return depth


def top_level_matches(pattern, text):
    depth = 0
    cursor = 0
    for match in pattern.finditer(text):
        for char in text[cursor:match.start()]:
            if char in '(（':
                depth += 1
            elif char in ')）' and depth:
                depth -= 1
        if not depth:
            yield match
        cursor = match.start()


def caption_rows(rows, x0, x1, anchor_bottom, *, initial_text=''):
    """Choose one adjacent run below a known heading, excluding other columns."""
    chosen = []
    floor = anchor_bottom
    depth = paren_depth(initial_text)
    for box, raw, source in rows:
        left, top, right, bottom = box
        text = PAGE_PREFIX.sub('', raw.strip(), count=1)
        if not text or bottom <= top:
            continue
        overlap = min(x1, right) - max(x0, left)
        if overlap < min(right-left, x1-x0) * .5:
            continue
        if HEADING.match(text):
            break
        if top - floor > max(18, (bottom - top) * 1.2):
            break
        # A wrapped code list may start on a fresh line with no ordinal.
        # Don't use arbitrary prose as continuation, even within the same OCR block.
        tail = CODE_TAIL.match(text)
        wrapped = bool(tail and tail.end() and (depth or (
            chosen and text.startswith(('(', '（')) and tail[0].endswith((')', '）')))))
        if not NUMBER.match(text) and not wrapped:
            break
        chosen.append((box, text, source))
        floor = max(floor, bottom)
        depth = paren_depth('('*depth+text)
    return chosen


def without_heading_number(text):
    # Keep offsets intact for evidence spans; an inline figure number is
    # never itself a specimen ordinal.
    return HEADING_PREFIX.sub(lambda m: ' '*len(m[0]), text, count=1)


def ordinal_spans(text):
    markers = list(top_level_matches(NUMBER,text))
    for index, marker in enumerate(markers):
        end = markers[index+1].start() if index+1<len(markers) else len(text)
        yield marker, end
