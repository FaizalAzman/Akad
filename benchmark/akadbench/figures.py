"""Figures for the report (PDF, print): expressiveness levels, rule size, runtime scaling.

    uv run python -m akadbench.figures

Colours: tools take the first five slots of a validated categorical palette in a
fixed order; expressiveness levels (ordered) take one blue ramp, light to dark.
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
TOOL_COLOUR = {"dbt": "#257de0", "gx": "#f47230", "pandera": "#00b894", "akad_baseline": "#f2a600",
               "akad": "#ee7fac"}
TOOL_MARKER = {"dbt": "s", "gx": "^", "pandera": "D", "akad_baseline": "v", "akad": "o"}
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
    ax.hlines(ys, lo, hi, color="#cfcfcf", linewidth=5, zorder=1, label="range of the four baselines")
    ax.scatter(wide[best], ys, s=30, marker=TOOL_MARKER[best], color=TOOL_COLOUR[best], zorder=3,
               edgecolor="white", linewidth=0.8, label=f"{NAME[best]} (smallest baseline median)")
    ax.scatter(wide["akad"], ys, s=34, marker="o", color=TOOL_COLOUR["akad"], zorder=4, edgecolor=INK,
               linewidth=0.6, label="Akad-ext")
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
    # direct labels at the line ends, pushed apart where two lines end close together
    ends.sort()
    placed: list[float] = []
    for y, x, tool in ends:
        ly = y
        while any(abs(ly / p - 1) < 0.22 for p in placed):
            ly *= 1.25
        placed.append(ly)
        if ly != y:                                   # a moved label gets a thin leader to its line end
            ax.plot([x * 1.03, x * 1.12], [y, ly], color=MUTED, linewidth=0.5)
        ax.text(x * (1.14 if ly != y else 1.08), ly, NAME[tool], color=INK, fontsize=8, va="center")
    ax.set_xlabel("snapshot rows in the batch (log scale)")
    ax.set_ylabel("median time per batch, seconds (log scale)")
    ax.grid(color=GRID, linewidth=0.6, which="major")
    ax.set_axisbelow(True)
    ax.set_xlim(right=med["snapshot_rows"].max() * 2.6)
    save(fig, "fig-scaling.pdf")


def main() -> int:
    levels_figure()
    size_figure()
    if (TABLES / "scaling_raw.csv").exists():
        scaling_figure()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
