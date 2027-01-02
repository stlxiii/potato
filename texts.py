"""Text files: what's in them, and changing lines without touching anything else. Works on bytes in
memory only; worker.py is what writes a changed file."""
import hashlib
import re

OLD_DOS = {".nfo", ".diz"}  # often drawn with the characters of old PCs
CONTROLS = bytes(set(range(32)) - set(b"\t\n\r\f\b\x1a\x1b")) + b"\x7f"  # hardly ever in text
BOMS = ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"), (b"\xef\xbb\xbf", "utf-8"))
CHANGED = "The file has changed since you opened it, so nothing was saved. Reload the page to see it as it is now."
ENDING = re.compile(r"(\r\n|\n|\r)")


def decode(data: bytes, suffix: str, cut: bool = False) -> tuple[str, bytes, str]:
    """The text in data, the mark it starts with (if any), and how it's encoded. With cut, data is only the
    start of a file. ValueError if it isn't text."""
    bom, codec = next(((b, c) for b, c in BOMS if data.startswith(b)), (b"", "utf-8"))
    data = data[len(bom):]
    if codec != "utf-8":
        text = data.decode(codec, errors="replace")
        if "\0" in text:
            raise ValueError("not a text file")
        return text, bom, codec
    controls = len(data) - len(data.translate(None, CONTROLS))
    if b"\0" in data or controls > len(data) * 0.03 or data.startswith(b"%PDF-"):
        raise ValueError("not a text file")
    for trim in range(4 if cut else 1):  # the cut may split a character in two
        try:
            return data[:len(data) - trim].decode("utf-8"), bom, "utf-8"
        except UnicodeDecodeError:
            pass
    codec = "cp437" if suffix.lower() in OLD_DOS else "cp1252"  # older files
    return data.decode(codec, errors="replace"), bom, codec


def lines(text: str) -> list[str]:
    """The lines of a text, without their endings. Like edit(), only line breaks count, not the other
    characters Python's splitlines() breaks at."""
    return ENDING.split(text)[::2]


def version(data: bytes) -> str:
    """Tells a file's content apart from any other."""
    return hashlib.sha256(data).hexdigest()


def editable(data: bytes, suffix: str) -> bool:
    """Whether potato reads every character, so that writing the text again gives the same file."""
    try:
        text, bom, codec = decode(data, suffix)
        return bom + text.encode(codec) == data
    except ValueError:
        return False


def edit(data: bytes, suffix: str, changes: list) -> bytes:
    """data with some lines changed: changes holds [line number from 0, new text]. Everything else stays as
    it is, to the byte. ValueError, in words for the page, if that can't be done."""
    if not editable(data, suffix):
        raise ValueError("This file has characters potato can't read, so it can't be edited here.")
    text, bom, codec = decode(data, suffix)
    parts = ENDING.split(text)
    if not isinstance(changes, list) or not changes:
        raise ValueError("There's nothing to change.")
    for change in changes:
        if not (isinstance(change, list) and len(change) == 2 and type(change[0]) is int and isinstance(change[1], str)
                and 0 <= change[0] * 2 < len(parts)):
            raise ValueError("That line isn't in the file.")
        number, new = change
        if re.search(r"[\r\n\0]", new):
            raise ValueError("A line can't have a line break in it.")
        parts[number * 2] = new
    text = "".join(parts)
    try:
        out = bom + text.encode(codec)
    except UnicodeEncodeError as exc:
        if codec.startswith("utf"):
            raise ValueError("That has a character that can't be saved.") from None
        raise ValueError(f"This file is in an older encoding that has no “{text[exc.start]}”, so that can't be saved.") from None
    try:
        same = decode(out, suffix)[0] == text
    except ValueError:
        same = False
    if not same:  # it would read as another encoding next time
        raise ValueError("The file couldn't be read the same way after that change, so it wasn't saved.")
    return out
