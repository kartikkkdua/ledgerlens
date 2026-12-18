"""Plain data types shared by the extraction steps.

Coordinates inside the pipeline are in "page units" of the source (PDF points
for a text layer, pixels for OCR). Every bbox that leaves the pipeline is
normalised to fractions of the page width/height so the viewer can draw it on
any rendering of the page.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Word:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    conf: float = 100.0  # 0-100; text-layer words are 100
    ink: str = ""  # "color" when the strokes are coloured pen ink (likely handwriting)

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return self.y1 - self.y0


@dataclass
class Line:
    words: list[Word]
    # Filled by layout analysis
    cells: list[list[Word]] = field(default_factory=list)
    column: str = "full"  # full | left | right
    kind: str = "text"  # text | heading | table_header | table_row
    section: str = ""
    flagged: bool = False
    flag_reason: str = ""
    reread_from: str | None = None  # original OCR text if a re-read replaced it

    @property
    def text(self) -> str:
        if self.cells:
            return "  ".join(" ".join(w.text for w in c) for c in self.cells)
        return " ".join(w.text for w in self.words)

    @property
    def x0(self) -> float:
        return min(w.x0 for w in self.words)

    @property
    def x1(self) -> float:
        return max(w.x1 for w in self.words)

    @property
    def y0(self) -> float:
        return min(w.y0 for w in self.words)

    @property
    def y1(self) -> float:
        return max(w.y1 for w in self.words)

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        hs = sorted(w.h for w in self.words)
        return hs[len(hs) // 2] if hs else 0.0

    @property
    def conf(self) -> float:
        if not self.words:
            return 0.0
        return sum(w.conf for w in self.words) / len(self.words)

    @property
    def min_conf(self) -> float:
        return min((w.conf for w in self.words), default=0.0)


def bbox_of(words: list[Word]) -> tuple[float, float, float, float]:
    return (
        min(w.x0 for w in words),
        min(w.y0 for w in words),
        max(w.x1 for w in words),
        max(w.y1 for w in words),
    )


@dataclass
class PageWords:
    """Raw words for one page plus how they were obtained."""

    page_no: int  # 1-based
    width: float
    height: float
    words: list[Word]
    method: str  # text_layer | ocr
    rotation: int = 0  # degrees applied to make the page upright (OCR only)
    ocr_lines: list[list[Word]] | None = None  # OCR engine's own line grouping
    notes: list[str] = field(default_factory=list)
