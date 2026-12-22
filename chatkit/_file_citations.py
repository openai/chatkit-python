import re

from .types import Annotation

_MARKER = re.compile(r"\ue200filecite(?:\ue202turn[0-9]+file[0-9]+)+\ue201")
_PREFIX = "\ue200filecite\ue202turn"


class FileCitationText:
    """Filter Responses file search markers within a single output text part."""

    def __init__(self) -> None:
        self.pending = ""
        self._offset = 0
        self._removed: list[tuple[int, int]] = []

    def append(self, text: str, *, final: bool = False) -> str:
        text = self.pending + text
        self.pending = ""

        # Only the last opening delimiter can start a marker split across deltas.
        start = text.rfind("\ue200")
        if start < 0:
            self._offset += len(text)
            return text

        if not final:
            tail = text[start:]
            if _PREFIX.startswith(tail) or (
                tail.startswith(_PREFIX) and not re.search(r"[\s\ue201]", tail)
            ):
                self.pending = tail
                text = text[:start]

        def remove(match: re.Match[str]) -> str:
            self._removed.append((
                self._offset + match.start(),
                self._offset + match.end(),
            ))
            return ""

        clean = _MARKER.sub(remove, text)
        self._offset += len(text)
        return clean

    def adjust(self, annotation: Annotation) -> Annotation:
        """Map original offsets into visible text, including inside a marker."""
        index = annotation.index
        if index is None or not self._removed:
            return annotation
        removed = sum(
            min(index, end) - start for start, end in self._removed if start < index
        )
        return annotation.model_copy(update={"index": index - removed})
