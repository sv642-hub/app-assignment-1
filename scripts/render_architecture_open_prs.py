"""Draw docs/architecture.yaml with the open pull requests on top.

Usage, from the repo root:
    uv run python scripts/render_architecture_open_prs.py

Reads docs/architecture.yaml (what is on main) and docs/architecture-open-prs.yaml
(the open PRs), and writes docs/architecture-open-prs.svg. Boxes that gain
pink lines grow, and everything below them moves down, so no text overflows.
Convert the SVG to PNG with any browser; CI does not check this picture, because
it goes stale each time a PR merges.
"""

import argparse
import sys
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import render_architecture as base
import yaml

ROOT = base.ROOT
OVERLAY = ROOT / "docs" / "architecture-open-prs.yaml"
TARGET = ROOT / "docs" / "architecture-open-prs.svg"

PINK = "#db2777"
PINK_BG = "#fdf2f8"
KINDS = ("open", "off")
OK = {"passing": "#15803d", "approved": "#15803d", "clean": "#15803d"}
BAD = {"changes requested": "#b91c1c", "conflicts": "#b91c1c"}
Box = list[float]
TOP = 32  # room for the second legend row


class OverlayError(ValueError):
    """The overlay file names something that is not in the architecture."""


def load_overlay(doc: dict[str, Any], path: Path = OVERLAY) -> dict[str, Any]:
    """Read the overlay and check it against the architecture components."""
    overlay = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, lines in overlay["items"].items():
        if name not in doc["components"]:
            raise OverlayError(f"items.{name}: no such component in architecture.yaml")
        for line in lines:
            if line["kind"] not in KINDS or not line.get("text"):
                raise OverlayError(f"items.{name}: bad line {line}")
    listed = {row["pr"] for row in overlay["prs"]}
    for name, lines in overlay["items"].items():
        for line in lines:
            if line["pr"] not in listed:
                raise OverlayError(f"items.{name}: #{line['pr']} is not in prs")
    return overlay  # type: ignore[no-any-return]


def pr_mark(kind: str, cx: float, cy: float) -> str:
    """Return the dashed pink mark for an open-PR line."""
    label = "PR" if kind == "open" else "off"
    return (
        f'<circle cx="{base.num(cx)}" cy="{base.num(cy)}" r="9" fill="#fff" '
        f'stroke="{PINK}" stroke-width="2" stroke-dasharray="3 2"/>'
        + base.text(cx, cy + 3.5, label, 8.5, PINK, bold=True, anchor="middle")
    )


def draw_box(
    name: str,
    comp: dict[str, Any],
    extra: list[dict[str, Any]],
    at: Box,
    measure: bool = False,
) -> Any:
    """Return a box's SVG, or with `measure` the height its text needs."""
    x, y, w, _ = at
    status = base.box_status(comp["items"])
    label, stroke, fill, label_color, dashed = base.STATUS[status]
    if status == "todo" and extra:
        stroke, fill, dashed = PINK, PINK_BG, True
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    out = [
        base.text(x + w - base.PAD, y + 22, label, 12, label_color, True, "end"),
    ]
    right = base.width(label, 12, True) + 10
    tag = comp.get("tag")
    if extra:
        pill = f"+{len(extra)} PR{'s' if len(extra) > 1 else ''}"
        pw = base.width(pill, 11.5, True) + 14
        px = x + w - base.PAD - pw - (0 if tag else right)
        py = y + 32 if tag else y + 9
        out.append(
            f'<rect x="{base.num(px)}" y="{base.num(py)}" width="{base.num(pw)}" '
            f'height="18" rx="9" fill="{PINK}"/>'
        )
        out.append(base.text(px + pw / 2, py + 13, pill, 11.5, "#fff", True, "middle"))
        if not tag:
            right += pw + 8
    title_w = w - 2 * base.PAD - right
    cursor = y + 24
    lines = base.wrap(comp["title"], title_w, 16.5, True)
    for index, line in enumerate(lines):
        tag_svg = (
            f'<tspan dx="8" font-size="12" font-weight="400" fill="#475569">'
            f"{escape(tag)}</tspan>"
            if tag and index == len(lines) - 1
            else ""
        )
        out.append(
            f'<text x="{base.num(x + base.PAD)}" y="{base.num(cursor)}" '
            f'font-size="16.5" font-weight="700" fill="#0f172a">'
            f"{escape(line)}{tag_svg}</text>"
        )
        cursor += 20
    owner = comp["owner"]
    owner_text = f"Owner: {owner}" if owner else "Owner: not assigned"
    for line in base.wrap(owner_text, w - 2 * base.PAD, 12.5, True):
        out.append(
            base.text(
                x + base.PAD,
                cursor - 2,
                line,
                12.5,
                base.OWNER if owner else base.UNOWNED,
                True,
            )
        )
        cursor += 16
    cursor += 6
    text_x = x + base.PAD + 25
    rows: list[tuple[str, str]] = [base.item_mark(i) for i in comp["items"]]
    rows += [(e["kind"], f"#{e['pr']} {e['text']}") for e in extra]
    for kind, content in rows:
        is_pr = kind in KINDS
        if is_pr and kind == "off":
            content += " (off by default)"
        wrapped = base.wrap(content, w - 2 * base.PAD - 25, base.ITEM_SIZE)
        out.append(
            pr_mark(kind, x + base.PAD + 9, cursor - 5)
            if is_pr
            else base.mark(kind, x + base.PAD + 9, cursor - 5)
        )
        for j, line in enumerate(wrapped):
            if is_pr and j == 0:
                tag_pr, _, rest = line.partition(" ")
                out.append(
                    f'<text x="{base.num(text_x)}" y="{base.num(cursor)}" '
                    f'font-size="{base.ITEM_SIZE}" fill="#0f172a">'
                    f'<tspan font-weight="700" fill="{PINK}">{escape(tag_pr)}</tspan>'
                    f" {escape(rest)}</text>"
                )
            else:
                color = base.MUTED if kind == "todo" else "#0f172a"
                out.append(base.text(text_x, cursor, line, base.ITEM_SIZE, color))
            cursor += base.ITEM_LINE
        cursor += 4
    need = cursor - base.ITEM_LINE + 6 - y
    if measure:
        return need
    h = at[3]
    rect = (
        f'<rect x="{base.num(x)}" y="{base.num(y)}" width="{base.num(w)}" '
        f'height="{base.num(h)}" rx="7" fill="{fill}" stroke="{stroke}" '
        f'stroke-width="2"{dash}/>'
    )
    return f'<g id="{escape(name)}">{rect}{"".join(out)}</g>'


def relayout(
    doc: dict[str, Any], overlay: dict[str, Any]
) -> tuple[dict[str, Box], dict[str, float]]:
    """Grow boxes to fit the PR lines and push what is below them down.

    Each box keeps its original gap to the boxes above it that overlap it
    sideways. Returns the new boxes and each box's vertical shift.
    """
    old: dict[str, Box] = {k: list(v) for k, v in doc["layout"]["boxes"].items()}
    height: dict[str, float] = {}
    for name, (x, y, w, h) in old.items():
        need = draw_box(
            name,
            doc["components"][name],
            overlay["items"].get(name, []),
            [x, y, w, h],
            measure=True,
        )
        height[name] = max(h, need + 8) if overlay["items"].get(name) else h
    new_y: dict[str, float] = {}
    rows: dict[float, list[str]] = {}
    for name, box in old.items():
        rows.setdefault(box[1], []).append(name)
    for row_y in sorted(rows):
        # Boxes that start on the same line stay on the same line.
        top = row_y
        for name in rows[row_y]:
            x, y, w, _ = old[name]
            for other, (ox, oy, ow, oh) in old.items():
                if other in new_y and oy + oh <= y + 1 and ox < x + w and x < ox + ow:
                    top = max(top, new_y[other] + height[other] + (y - oy - oh))
        for name in rows[row_y]:
            new_y[name] = top
    boxes = {n: [old[n][0], new_y[n] + TOP, old[n][2], height[n]] for n in old}
    return boxes, {n: new_y[n] - old[n][1] for n in old}


class Mapper:
    """Move points of the old layout to where they land in the new one."""

    def __init__(self, old: dict[str, Box], new: dict[str, Box]) -> None:
        """Remember both layouts."""
        self.old = old
        self.new = new

    def y(self, px: float, py: float) -> float:
        """Return the new y for a point at the old (px, py)."""
        return self.anchor(px, py)[1]

    def anchor(self, px: float, py: float) -> tuple[str, float]:
        """Return the nearest box and the new y for a point at the old (px, py)."""
        near = [
            n for n, (x, _, w, _) in self.old.items() if x - 30 <= px <= x + w + 30
        ] or list(self.old)

        def distance(n: str) -> float:
            """Return how far a box is from the point, vertically."""
            _, y, _, h = self.old[n]
            return 0 if y <= py <= y + h else min(abs(py - y), abs(py - y - h))

        name = min(near, key=distance)
        _, oy, _, oh = self.old[name]
        _, ny, _, nh = self.new[name]
        if py >= oy + oh:
            return name, py + (ny + nh) - (oy + oh)
        return name, py + ny - oy  # ny already includes TOP

    def contained(self, area: list[float]) -> list[str]:
        """Return the boxes whose centre lies inside an old area."""
        ax, ay, aw, ah = area
        return [
            n
            for n, (x, y, w, h) in self.old.items()
            if ax <= x + w / 2 <= ax + aw and ay <= y + h / 2 <= ay + ah
        ]

    def area(self, area: list[float]) -> list[float]:
        """Return an area that wraps its moved boxes with the old margins."""
        names = self.contained(area)
        ax, ay, aw, ah = area
        top = min(self.old[n][1] for n in names)
        bottom = max(self.old[n][1] + self.old[n][3] for n in names)
        new_top = min(self.new[n][1] for n in names) - (top - ay)
        new_bottom = max(self.new[n][1] + self.new[n][3] for n in names) + max(
            ay + ah - bottom, 14
        )
        return [ax, new_top, aw, new_bottom - new_top]

    def arrow(self, arrow: dict[str, Any]) -> dict[str, Any]:
        """Return an arrow with its points moved, keeping lines straight."""
        pts = arrow["points"]
        ys = [self.y(px, py) for px, py in pts]
        last = len(pts) - 1
        for _ in range(2):
            for i in range(last):
                if pts[i][1] == pts[i + 1][1]:
                    if i + 1 != last and i + 1 != 0:
                        ys[i + 1] = ys[i]
                    elif i != 0 and i != last:
                        ys[i] = ys[i + 1]
        for i in range(last, 0, -1):
            if pts[i][1] == pts[i - 1][1] and i - 1 != 0:
                ys[i - 1] = ys[i]
        if last == 1 and pts[0][1] == pts[1][1]:
            # A straight line between two boxes: keep it level if both boxes
            # still overlap at that height.
            spans = [self.new[self.anchor(px, py)[0]] for px, py in pts]
            for pick in (ys[0], ys[1]):
                if all(b[1] <= pick <= b[1] + b[3] for b in spans):
                    ys = [pick, pick]
                    break
        out = dict(arrow)
        out["points"] = [[px, ny] for (px, _), ny in zip(pts, ys, strict=True)]
        if "label_at" in arrow:
            lx, ly = arrow["label_at"]
            near = min(range(len(pts)), key=lambda i: abs(pts[i][0] - lx))
            out["label_at"] = [lx, ly + ys[near] - pts[near][1]]
        return out


def legend(y: float) -> str:
    """Return the two legend rows."""
    out = [base.render_legend(y)]
    y += 30
    x = 32.0
    out.append(pr_mark("open", x + 9, y - 5))
    out.append(base.text(x + 25, y, "In an open PR (not merged)", 16, PINK, True))
    x += 25 + base.width("In an open PR (not merged)", 16, True) + 30
    out.append(
        f'<rect x="{base.num(x)}" y="{base.num(y - 14)}" width="30" height="18" '
        f'rx="4" fill="{PINK_BG}" stroke="{PINK}" stroke-width="2" '
        'stroke-dasharray="5 3"/>'
    )
    label = "Box exists only in open PRs"
    out.append(base.text(x + 38, y, label, 16, "#334155"))
    x += 38 + base.width(label, 16) + 30
    pill = "+N PRs"
    out.append(
        f'<rect x="{base.num(x)}" y="{base.num(y - 14)}" width="56" height="18" '
        f'rx="9" fill="{PINK}"/>'
    )
    out.append(base.text(x + 28, y - 1, pill, 11.5, "#fff", True, "middle"))
    label = "How many open PRs touch the box"
    out.append(base.text(x + 66, y, label, 16, "#334155"))
    x += 66 + base.width(label, 16) + 30
    out.append(
        f'<text x="{base.num(x)}" y="{base.num(y)}" font-size="16" fill="#334155">'
        "Solid boxes and lines are on main</text>"
    )
    return "".join(out)


def table(overlay: dict[str, Any], top: float, width: float) -> tuple[str, float]:
    """Return the PR table's SVG and its bottom edge."""
    out = [
        base.text(30, top + 22, "All open pull requests", 24, bold=True),
        base.text(
            30,
            top + 46,
            "Checks and reviews are for each PR's current commit as of "
            f'{overlay["as_of"]}. "None yet" means no approval or change request '
            "on that commit.",
            15,
            "#475569",
        ),
    ]
    y = top + 84
    out.append(
        f'<rect x="22" y="{base.num(y - 18)}" width="{base.num(width - 44)}" '
        'height="24" fill="#f1f5f9"/>'
    )
    cols = [30, 90, 850, 1030, 1160, 1400]
    heads = ["PR", "What it changes", "Author", "Checks", "Review", "Merge state"]
    for cx, head in zip(cols, heads, strict=True):
        out.append(base.text(cx, y, head, 13, "#334155", True))
    y += 8
    for row in overlay["prs"]:
        y += 25
        out.append(base.text(cols[0], y, f"#{row['pr']}", 14.5, PINK, True))
        out.append(base.text(cols[1], y, row["title"], 14.5))
        out.append(base.text(cols[2], y, row["author"], 14.5, "#475569"))
        for col, key in zip(cols[3:], ("checks", "review", "merge"), strict=True):
            value = row[key]
            color = OK.get(value) or BAD.get(value) or "#64748b"
            if value == "commented":
                color = "#b45309"
            out.append(base.text(col, y, value, 14.5, color, True))
    return "".join(out), y + 30


def render(doc: dict[str, Any], overlay: dict[str, Any]) -> str:
    """Return the diagram with the open PRs as SVG."""
    base.validate(doc)
    layout = doc["layout"]
    width_px = layout["size"][0]
    boxes, _ = relayout(doc, overlay)
    old = {k: list(v) for k, v in layout["boxes"].items()}
    m = Mapper(old, boxes)
    colors = dict(base.ARROW_KINDS)
    markers = "".join(
        f'<marker id="arrow-{kind}" viewBox="0 0 10 10" refX="9" refY="5" '
        f'markerWidth="7" markerHeight="7" orient="auto">'
        f'<path d="M0 0L10 5L0 10z" fill="{color}"/></marker>'
        for kind, (color, _) in colors.items()
    )
    areas = [{**a, "at": m.area(a["at"])} for a in layout.get("areas") or []]
    diagram_bottom = max(a["at"][1] + a["at"][3] for a in areas) + 20
    table_svg, bottom = table(overlay, diagram_bottom + 30, width_px)
    height_px = int(bottom + 10)
    body = [
        f'<rect width="{width_px}" height="{height_px}" fill="#fff"/>',
        base.text(30, 50, overlay["title"], 34, bold=True),
        base.text(32, 84, overlay["subtitle"], 18, "#475569"),
        legend(118),
        *(base.render_area(a) for a in areas),
    ]
    for name, comp in doc["components"].items():
        body.append(draw_box(name, comp, overlay["items"].get(name, []), boxes[name]))
    for note in layout.get("notes") or []:
        nx, ny, nw = note["at"]
        ny = m.y(nx, ny)
        color = base.UNOWNED if note.get("color") == "red" else "#334155"
        for index, line in enumerate(base.wrap(note["text"], nw, 14.5)):
            body.append(base.text(nx, ny + 14 + index * 19, line, 14.5, color))
    body += [base.render_arrow(m.arrow(a)) for a in layout.get("arrows") or []]
    body.append(table_svg)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" '
        f'height="{height_px}" viewBox="0 0 {width_px} {height_px}" '
        f'font-family="{base.FONT}">\n'
        "<!-- Generated by scripts/render_architecture_open_prs.py from "
        "docs/architecture.yaml and docs/architecture-open-prs.yaml. -->\n"
        f"<title>{escape(overlay['title'])}</title>\n"
        f"<defs>{markers}</defs>\n" + "\n".join(body) + "\n</svg>\n"
    )


def main(argv: list[str] | None = None) -> int:
    """Write docs/architecture-open-prs.svg."""
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    doc = base.load()
    try:
        svg = render(doc, load_overlay(doc))
    except (OverlayError, base.ArchitectureError) as exc:
        print(f"Problem: {exc}", file=sys.stderr)
        return 2
    TARGET.write_text(svg, encoding="utf-8")
    print(f"Wrote {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
