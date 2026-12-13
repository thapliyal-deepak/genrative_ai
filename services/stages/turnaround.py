"""Split a turnaround sheet into its panels, headless.

The mechanical half of the Turnaround Split node: find where the panels are and
write each one out. Which panel is which view stays a human decision — that is
what the node's cells and the batch queue's four slots are for — so this returns
panels in left-to-right order and says nothing about their meaning.

Detection is a vertical content-density projection, so it works offline and
handles sheets whose panels are not equal quarters. When no gaps are found the
fallback is four equal strips — but only for an image wide enough to be a sheet
at all. Something squarer is one drawing of one thing, and it comes back as one
panel: quartering it invented four views that did not exist, and a sword sliced
into four slivers reconstructed as two round balls.
"""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from services import metrics
from services.stages import fetch
from services.stages.base import LogFn, StageError, logger


@dataclass(frozen=True)
class Panels:
    """What the split found, not just where it wrote it.

    `detected` separates the two outcomes that produce identical-looking output
    but mean different things: gaps were found in the sheet, or none were and it
    fell back to four equal strips. A sheet of unequal panels that silently got
    the fallback is the case worth showing an operator, because that is when the
    panels are wrong and no amount of reassigning them helps.
    """
    paths: list[str] = field(default_factory=list)
    cuts: list[int] = field(default_factory=list)
    detected: bool = False
    width: int = 0

    @property
    def widths(self) -> list[int]:
        return [self.cuts[i + 1] - self.cuts[i] for i in range(len(self.cuts) - 1)]

    def summary(self) -> str:
        """One line an operator can act on."""
        n = len(self.paths)
        if not n:
            return "no panels"
        if self.detected:
            how = "content-detected"
        elif n == 1:
            how = "no gaps found and too tall to be a sheet — left whole"
        else:
            how = "even quarters — no gaps found"
        return f"{n} panel(s), {how}"


def column_cuts(img, w: int, h: int) -> tuple[list[int], bool]:
    """find_column_cuts, plus whether the cuts came from real gaps.

    The flag used to be inferred by comparing the cuts against even quarters,
    which reads a tidy sheet as a failure: four panels laid out at exactly one
    quarter each — anything composed by a tool rather than drawn by hand — has
    real gutters *and* matches the fallback exactly. The finder knows which
    branch it took, so it says so instead.
    """
    return _cuts_and_found(img, w, h)


def find_column_cuts(img, w: int, h: int) -> list[int]:
    """Where to cut, without saying how the answer was reached."""
    return _cuts_and_found(img, w, h)[0]


def _raw_gap_width(density: list[float], center: int, w: int,
                   gap_thresh: float) -> int:
    """The gap's true width at `center`, measured on the *unsmoothed* density.

    Smoothing shrinks every quiet run by up to `win` on each side, so measuring
    the smoothed run and comparing it against a threshold expressed in image
    pixels rejects real gutters: on a 1140px sheet (win 22, min 45) nothing
    narrower than ~90px could ever pass, and a 60px gutter measured 35. The
    smoothed signal locates the gap; the raw signal says how wide it is.

    Takes `density` as an argument rather than closing over it, which is the one
    behaviour-neutral thing that could be said about the field failure: the error
    was a subscript landing on a closure *cell* instead of the list, and this was
    the only closed-over list being subscripted. That is a symptom of the running
    bytecode disagreeing with the frame's variable layout, which this cannot
    cause — an argument is a plain local. Not a proven fix; a removed suspect.
    """
    lo = hi = max(0, min(center, w - 1))
    while lo > 0 and density[lo - 1] <= gap_thresh:
        lo -= 1
    while hi < w - 1 and density[hi + 1] <= gap_thresh:
        hi += 1
    return hi - lo + 1


# The test is the shape of the *panels* the fallback would produce, not of the
# sheet: a panel holds one view of one object, so it is never a sliver. Measured
# against the 20 sheets in test_images/prop_turnarounds, the narrowest quarter a
# real sheet would yield is 0.44 (fire_extinguisher, 1011x573 -> 252x573), while
# the sword that reconstructed as two balls yields 0.165 (270x405 -> 67x405).
# 0.30 sits between them with room on both sides. Aspect of the sheet alone is
# not enough — that sheet is only 1.76:1, and three others are squarer still.
_MIN_PANEL_ASPECT = 0.30


def _fallback_cuts(w: int, h: int) -> list[int]:
    """Cuts to use when no gutters were found.

    Four equal strips only when quartering would produce panels shaped like
    views. Otherwise the image is one drawing of one thing, and quartering it
    invents four views that do not exist: a 270x405 sword became four 67x405
    slivers holding 3.6%, 10.3%, 4.3% and 1.5% of a blade, and the multi-view
    reconstructor turned those four contradictory silhouettes into two round
    balls. One panel — the image itself — is the honest answer there, and the
    useful one, because a single view reconstructs fine.

    Still four strips for a sheet with no detectable gutters: panels drawn edge
    to edge have no gap to find, and quarters are the right guess for them.
    """
    if h and ((w / 4) / h) >= _MIN_PANEL_ASPECT:
        sw = w // 4
        return [0, sw, sw * 2, sw * 3, w]
    return [0, w]


def _figure_cuts(gray, w: int, h: int, light: bool) -> list[int]:
    """Cuts between separate figures on a backdrop the main pass cannot read.

    The main pass compares every pixel with one background value and wants
    gutters w/25 wide. A photographic sheet breaks both: a shaded studio wall
    and ruled guide lines count as content in the gutters, and A-pose hands
    leave gaps of 1-2%. Five figures like that were cut into equal quarters,
    through an arm and down the middle of the back view.

    So the background here is read from each row, which follows a vertical
    gradient and cancels a horizontal guide line outright, and columns are read
    unsmoothed. A pixel is backdrop if it matches either of two levels: the
    row's median, or its quartile on the backdrop's side (upper on a light
    sheet). The median alone fails at hip height, where five figures with their
    hands out cover more than half the row; the quartile alone fails on a wall
    lit from one side, where it reads only the bright end. Columns of content are grouped into runs, and only runs tall
    enough to be a figure count, which drops dimension lines' end marks and
    labels. Returns [] unless two or more figures of similar height stand apart.
    """
    scan_h = max(1, int(h * 0.88))
    data = gray.crop((0, 0, w, scan_h)).tobytes()
    density = [0] * w
    top, bottom = [scan_h] * w, [-1] * w
    for y in range(scan_h):
        row = data[y * w:(y + 1) * w]
        levels = sorted(row)
        mid, far = levels[w // 2], levels[w * 3 // 4 if light else w // 4]
        for x, value in enumerate(row):
            if abs(value - mid) >= 40 and abs(value - far) >= 40:
                density[x] += 1
                top[x] = min(top[x], y)
                bottom[x] = y

    # A few stray pixels are noise, not a bridge between two figures.
    floor = max(2, scan_h // 100)
    min_gap = max(3, w // 200)
    runs: list[list[int]] = []                  # [first, last] content columns
    for x in range(w):
        if density[x] <= floor:
            continue
        if runs and x - runs[-1][1] <= min_gap:
            runs[-1][1] = x
        else:
            runs.append([x, x])

    figures = [(a, b, max(bottom[a:b + 1]) - min(top[a:b + 1]))
               for a, b in runs if b - a + 1 >= w // 40]
    figures = [f for f in figures if f[2] >= scan_h * 0.3]
    if len(figures) < 2:
        return []
    # Views of one subject are drawn to one scale. Very different heights mean
    # these are parts of something, not views of it.
    heights = [f[2] for f in figures]
    if min(heights) < max(heights) * 0.7:
        return []
    inner = [(figures[i][1] + figures[i + 1][0]) // 2
             for i in range(len(figures) - 1)]
    return [0] + inner + [w]


def _cuts_and_found(img, w: int, h: int) -> tuple[list[int], bool]:
    """Vertical content-density projection — works offline.

    Returns (cuts, found_gaps). found_gaps is False on every fallback path: an
    empty image, a blank one, or one whose gaps are all inside the margins.

    Bottom 12 % of the image is excluded so angle labels (0°, 45° …) don't
    inflate gap density and produce wrong cuts.
    """
    if w == 0 or h == 0:
        return [0, w], False
    fallback = _fallback_cuts(w, h)

    gray   = img.convert("L")
    pixels = gray.load()

    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    bg      = sum(corners) / 4
    fg_diff = 40
    scan_h  = max(1, int(h * 0.88))

    density: list[float] = []
    for x in range(w):
        if bg >= 128:
            count = sum(1 for y in range(scan_h) if bg - pixels[x, y] >= fg_diff)
        else:
            count = sum(1 for y in range(scan_h) if pixels[x, y] - bg >= fg_diff)
        density.append(float(count))

    win = max(5, w // 50)
    smooth: list[float] = []
    for i in range(w):
        lo = max(0, i - win); hi = min(w, i + win + 1)
        smooth.append(sum(density[lo:hi]) / (hi - lo))

    peak = max(smooth) if smooth else 0.0
    if peak == 0.0:
        return fallback, False

    gap_thresh    = peak * 0.06
    min_gap_width = max(4, w // 25)

    in_gap = False; g_start = 0; gap_centers: list[int] = []
    for x, s in enumerate(smooth):
        if s <= gap_thresh:
            if not in_gap:
                in_gap = True; g_start = x
        else:
            if in_gap:
                center = (g_start + x) // 2
                if _raw_gap_width(density, center, w, gap_thresh) >= min_gap_width:
                    gap_centers.append(center)
                in_gap = False
    if in_gap:
        center = (g_start + w) // 2
        if _raw_gap_width(density, center, w, gap_thresh) >= min_gap_width:
            gap_centers.append(center)

    margin   = w // 12
    internal = [g for g in gap_centers if margin < g < w - margin]
    merged   = [0, w]
    if internal:
        cuts = [0] + internal + [w]
        min_panel = w // 20; merged = [cuts[0]]
        for c in cuts[1:]:
            if c - merged[-1] >= min_panel:
                merged.append(c)
        # A wide margin has a "gap" in it too. Cutting there made a blank first
        # panel, which was then suggested as the front view.
        if len(merged) > 2 and max(smooth[:merged[1]]) <= gap_thresh:
            del merged[1]
        if len(merged) > 2 and max(smooth[merged[-2]:]) <= gap_thresh:
            del merged[-2]

    # Only a sheet-shaped image gets the closer look: anything squarer is one
    # drawing, and the space beside an arm is not a gutter. It wins when it
    # separates views the main pass left sharing a panel.
    if len(fallback) > 2:
        figures = _figure_cuts(gray, w, h, bg >= 128)
        if len(figures) > len(merged):
            return figures, True

    if len(merged) > 2:
        # True even when merging leaves the cuts at even quarters: the gutters
        # were measured, which is the thing being reported.
        return merged, True
    if internal:
        return [0, w], False            # only margins: one drawing, left whole
    return fallback, False


def split(image: str, *, out_dir: str = "", log: Optional[LogFn] = None) -> list[str]:
    """Cut a turnaround sheet into panel files, left to right.

    image may be a local path or a URL (fetched first). Returns the panel paths;
    the caller decides which is front, right, back or left. Use analyse() when
    the caller also needs to show *how* the sheet was read.
    """
    return analyse(image, out_dir=out_dir, log=log).paths


def analyse(image: str, *, out_dir: str = "",
            log: Optional[LogFn] = None) -> Panels:
    """split(), and report the cuts it used and whether it detected them."""
    say = logger(log)
    try:
        from PIL import Image
    except ImportError:
        raise StageError("Pillow not installed — run: pip install Pillow")

    local = fetch.run(image, dest_dir=out_dir or "", ext="jpg", log=say) \
        if not fetch.local_path(image) else image
    if not Path(local).exists():
        raise StageError(f"Turnaround image not found: {image}")

    with metrics.stage("turnaround.split"):
        img = Image.open(local).convert("RGB")
        w, h = img.size
        cuts, detected = column_cuts(img, w, h)
        folder = out_dir or tempfile.mkdtemp(prefix="ta_split_")
        Path(folder).mkdir(parents=True, exist_ok=True)
        stem = Path(local).stem

        paths: list[str] = []
        for i in range(len(cuts) - 1):
            out = Path(folder) / f"{stem}_panel{i + 1}.jpg"
            img.crop((cuts[i], 0, cuts[i + 1], h)).save(
                str(out), format="JPEG", quality=95)
            paths.append(str(out))
        result = Panels(paths=paths, cuts=cuts, detected=detected, width=w)
        say(f"Split {Path(local).name} into {result.summary()}")
        if not detected and len(paths) == 1:
            say(f"  no column gaps found, and at {w}x{h} this is not the shape a "
                f"four-panel sheet has — left whole rather than cut into four "
                f"slivers of one drawing")
        elif not detected:
            say("  no column gaps found — the sheet was cut into four equal "
                "strips, which is wrong if its panels are unequal")
        else:
            say(f"  panel widths: {', '.join(str(x) for x in result.widths)} px "
                f"of {w}")

    if not paths:
        raise StageError("No panels found in the turnaround image")
    return result
