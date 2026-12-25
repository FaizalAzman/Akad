"""Figures for the report (PDF, print): expressiveness levels, rule size, runtime scaling.

    uv run python -m akadbench.figures

Colours: the three baselines take blue, orange and aqua, which stay apart for readers with
colour-vision deficiency in every pairing. Akad, the tool under study, is near-black: it differs by
lightness, also in greyscale print. Expressiveness levels (ordered) take one blue ramp, light to dark.
Every series is also labelled directly or told apart by marker shape, so no
figure depends on colour alone.
"""
from __future__ import annotations

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from akadbench.tables import BASELINES, FIG, NAME, TABLES, TOOLS, catalogue  # noqa: E402

INK, MUTED, GRID = "#191919", "#666666", "#e3e3e3"
TOOL_COLOUR = {"dbt": "#257de0", "gx": "#f47230", "pandera": "#00b894", "akad": "#191919"}
TOOL_MARKER = {"dbt": "s", "gx": "^", "pandera": "D", "akad": "o"}
LEVEL_COLOUR = {"E0": "#9dc8f7", "E1": "#519ced", "E2": "#1b64be", "E3": "#0e3d7e"}
LEVEL_INK = {"E0": INK, "E1": INK, "E2": "#ffffff", "E3": "#ffffff"}

plt.rcParams.update({
    "font.family": "serif", "font.size": 8.5, "axes.edgecolor": MUTED, "axes.labelcolor": INK,
    "xtick.color": MUTED, "ytick.color": INK, "axes.spines.top": False, "axes.spines.right": False,
    "axes.linewidth": 0.6, "pdf.fonttype": 42, "legend.frameon": False,
})


def save(fig, name: str) -> None:
    FIG.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG / name, bbox_inches="tight")
    plt.close(fig)
    print("wrote", name)


def levels_figure() -> None:
    art = pd.read_csv(TABLES / "artefacts.csv").merge(catalogue(), on="rule")
    art = art[art["headline"]]
    groups = [("row", "Row-level rules (17)"), ("set", "Set-level rules (12)"), ("multi", "Multi-month rules (6)")]
    fig, axes = plt.subplots(1, 3, figsize=(6.6, 1.9), sharey=True)
    for ax, (group, title) in zip(axes, groups, strict=True):
        total = int((catalogue().query("headline")["group"] == group).sum())
        for y, tool in enumerate(TOOLS):
            g = art[(art["tool"] == tool) & (art["group"] == group)]
            left = 0
            for level in ("E0", "E1", "E2", "E3"):
                n = int((g["level"] == level).sum())
                if not n:
                    continue
                ax.barh(y, n, left=left, height=0.62, color=LEVEL_COLOUR[level], edgecolor="white", linewidth=1.2)
                ax.text(left + n / 2, y, str(n), ha="center", va="center", fontsize=7.5, color=LEVEL_INK[level])
                left += n
        ax.set_xlim(0, total)
        ax.set_title(title, fontsize=8.5, color=INK, loc="left")
        ax.set_yticks(range(len(TOOLS)), [NAME[t] for t in TOOLS])
        ax.invert_yaxis()
        ax.tick_params(length=0)
        ax.set_xticks([0, total])
        ax.spines["left"].set_visible(False)
    handles = [plt.Rectangle((0, 0), 1, 1, color=LEVEL_COLOUR[lv]) for lv in LEVEL_COLOUR]
    labels = ["E0 declared", "E1 query or lambda written", "E2 new code unit", "E3 code outside the tool"]
    fig.legend(handles, labels, loc="upper center", ncol=4, bbox_to_anchor=(0.5, 1.13), fontsize=7.5,
               handlelength=1.2, columnspacing=1.4)
    fig.supxlabel("number of headline rules", fontsize=8, color=MUTED, y=-0.08)
    save(fig, "fig-levels.pdf")


def size_figure() -> None:
    cat = catalogue()
    art = pd.read_csv(TABLES / "artefacts.csv").merge(cat, on="rule")
    art = art[art["headline"] & (art["group"] != "row") & art["tokens"].notna()]
    wide = art.pivot(index="rule", columns="tool", values="tokens")
    order = [r for r in cat["rule"] if r in wide.index]
    wide = wide.loc[order]
    best = wide[BASELINES].median().idxmin()            # the baseline with the smallest median
    fig, ax = plt.subplots(figsize=(6.2, 4.3))
    ys = list(range(len(order)))
    lo, hi = wide[BASELINES].min(axis=1), wide[BASELINES].max(axis=1)
    ax.hlines(ys, lo, hi, color="#cfcfcf", linewidth=5, zorder=1, label=f"range of the {len(BASELINES)} baselines")
    ax.scatter(wide[best], ys, s=30, marker=TOOL_MARKER[best], color=TOOL_COLOUR[best], zorder=3,
               edgecolor="white", linewidth=0.8, label=f"{NAME[best]} (smallest baseline median)")
    ax.scatter(wide["akad"], ys, s=34, marker="o", color=TOOL_COLOUR["akad"], zorder=4, edgecolor=INK,
               linewidth=0.6, label="Akad")
    ax.set_xscale("log")
    ax.set_xticks([20, 50, 100, 200, 500, 1000], ["20", "50", "100", "200", "500", "1,000"])
    ax.minorticks_off()
    ax.set_yticks(ys, [f"{r}  {cat.set_index('rule').loc[r, 'cls']}" for r in order])
    ax.invert_yaxis()
    ax.set_xlabel("tokens of the rule's own code (log scale)")
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.tick_params(axis="y", length=0)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, 1.09), ncol=3, fontsize=7.5, handletextpad=0.5,
              columnspacing=1.2)
    save(fig, "fig-size.pdf")


def scaling_figure() -> None:
    raw = pd.read_csv(TABLES / "scaling_raw.csv")
    med = raw.groupby(["tool", "snapshot_rows"], sort=False)["runtime_s"].median().reset_index()
    fig, ax = plt.subplots(figsize=(5.6, 3.4))
    ends = []
    for tool in TOOLS:
        g = med[med["tool"] == tool].sort_values("snapshot_rows")
        if g.empty:
            continue
        ax.plot(g["snapshot_rows"], g["runtime_s"], color=TOOL_COLOUR[tool], linewidth=1.6, marker=TOOL_MARKER[tool],
                markersize=5, markeredgecolor="white", markeredgewidth=0.6)
        ends.append((float(g["runtime_s"].iloc[-1]), float(g["snapshot_rows"].iloc[-1]), tool))
    ax.set_xscale("log")
    ax.set_yscale("log")
    # direct labels at the line ends, in the line's colour; lines that end close together are
    # labelled as a group, spread evenly around their mean, each with a thin leader to its line end
    ends.sort()
    groups: list[list[tuple[float, float, str]]] = []
    for end in ends:
        if groups and end[0] / groups[-1][-1][0] - 1 < 0.3:
            groups[-1].append(end)
        else:
            groups.append([end])
    for group in groups:
        centre = 1.0
        for y, _, _ in group:
            centre *= y ** (1 / len(group))
        for i, (y, x, tool) in enumerate(group):
            ly = y if len(group) == 1 else centre * 1.45 ** (i - (len(group) - 1) / 2)
            if len(group) > 1:
                ax.plot([x * 1.03, x * 1.12], [y, ly], color=TOOL_COLOUR[tool], linewidth=0.6)
            ax.text(x * (1.14 if len(group) > 1 else 1.08), ly, NAME[tool], color=TOOL_COLOUR[tool], fontsize=8,
                    va="center", fontweight="bold")
    ax.set_xlabel("snapshot rows in the batch (log scale)")
    ax.set_ylabel("median time per batch, seconds (log scale)")
    ax.grid(color=GRID, linewidth=0.6, which="major")
    ax.set_axisbelow(True)
    ax.set_xlim(right=med["snapshot_rows"].max() * 2.6)
    save(fig, "fig-scaling.pdf")


def drafts_figure() -> None:
    """Wrong rules in the first draft: one dot per session, one panel per input condition."""
    from akadbench.session_tables import PACK_NAME, PACKS, load, wrong_counts

    data = load()
    counts = wrong_counts(data[data["pack"].isin(PACKS)], "draft")
    top = max(int(counts.max()), 5)
    fig, axes = plt.subplots(1, len(PACKS), figsize=(6.6, 1.75), sharey=True, sharex=True)
    for ax, pack in zip(axes, PACKS, strict=True):
        for y, tool in enumerate(TOOLS):
            values = [int(v) for (p, t, _), v in counts.items() if p == pack and t == tool]
            for i, v in enumerate(sorted(values)):             # equal values stay visible: one lane per session
                ax.scatter(v, y + (i - (len(values) - 1) / 2) * 0.24, s=26, marker=TOOL_MARKER[tool],
                           color=TOOL_COLOUR[tool], edgecolor=INK, linewidth=0.5, zorder=3, clip_on=False)
        ax.set_title(PACK_NAME[pack].replace(", ", ",\n"), fontsize=8, color=INK, loc="left")
        ax.set_xlim(-0.4, top + 0.4)
        ax.xaxis.set_major_locator(plt.MaxNLocator(integer=True, nbins=5))
        ax.set_yticks(range(len(TOOLS)), [NAME[t] for t in TOOLS])
        ax.set_ylim(len(TOOLS) - 0.5, -0.5)
        ax.grid(axis="x", color=GRID, linewidth=0.6)
        ax.set_axisbelow(True)
        ax.tick_params(length=0)
        ax.spines["left"].set_visible(False)
    fig.supxlabel("wrong rules in the first draft (of 35), one mark per session", fontsize=8, color=MUTED, y=-0.1)
    fig.subplots_adjust(wspace=0.12)
    save(fig, "fig-drafts.pdf")


def main() -> int:
    levels_figure()
    size_figure()
    if (TABLES / "scaling_raw.csv").exists():
        scaling_figure()
    if (TABLES / "sessions.csv").exists():
        drafts_figure()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
