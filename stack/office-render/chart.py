"""Draw one chart from a JSON spec with matplotlib; server.py runs it.

Usage: chart.py SPEC.json OUT.(png|svg|pdf)

The spec is data, never code:
  {"chart": "line" | "bar" | "barh" | "scatter" | "area" | "pie" | "hist",
   "csv": "x,a,b\\n1,2,3\\n...",   # first row is the header
   "x": "x", "y": ["a", "b"],      # columns; y defaults to all but x
   "title": "", "xlabel": "", "ylabel": "",
   "stacked": false, "logy": false}
x is the category or x axis column (the labels, for pie). For hist, x
is unused and y defaults to every numeric column; the axes then show
the value and its count. A pie plots exactly one y column. logy is refused for
pie and, for barh, scales the value axis, which is horizontal there.
"""

import io
import json
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402 (after the backend is set)
import pandas as pd  # noqa: E402

_CHARTS = ("line", "bar", "barh", "scatter", "area", "pie", "hist")


def draw(spec, out):
    """Render spec to the file out; raise ValueError for a bad spec."""
    chart = spec.get("chart", "line")
    if chart not in _CHARTS:
        raise ValueError(f"chart must be one of {', '.join(_CHARTS)}")
    frame = pd.read_csv(io.StringIO(spec.get("csv", "")))
    if frame.empty:
        raise ValueError("csv has no rows")
    if chart == "hist":
        x = None
        y = spec.get("y") or list(frame.select_dtypes("number").columns)
    else:
        x = spec.get("x") or frame.columns[0]
        y = spec.get("y") or [col for col in frame.columns if col != x]
    missing = [col for col in [x, *y] if col and col not in frame.columns]
    if missing:
        raise ValueError(f"no such column: {', '.join(missing)}")
    if not y:
        raise ValueError("no column to plot")
    if chart == "pie" and (len(y) != 1 or spec.get("logy")):
        raise ValueError("a pie plots exactly one y column, without logy")
    plt.style.use("seaborn-v0_8-whitegrid")
    fig, axes = plt.subplots(figsize=(10, 6), dpi=150)
    if chart == "scatter":
        for col in y:
            axes.scatter(frame[x], frame[col], label=col, s=24)
    elif chart == "pie":
        axes.pie(frame[y[0]], labels=frame[x], autopct="%1.0f%%",
                 startangle=90)
        axes.axis("equal")
    elif chart == "hist":
        frame[y].plot.hist(ax=axes, alpha=0.7, bins=20)
    else:
        frame.plot(x=x, y=y, kind=chart, ax=axes,
                   stacked=bool(spec.get("stacked")))
    if spec.get("logy"):
        (axes.set_xscale if chart == "barh" else axes.set_yscale)("log")
    axes.set_title(spec.get("title", ""), fontsize=15, pad=12)
    category = spec.get("xlabel") or (x if x else ", ".join(y))
    value = spec.get("ylabel") or ("count" if chart == "hist" else "")
    if chart == "barh":  # categories run down the side
        axes.set_ylabel(category)
        axes.set_xlabel(value)
    elif chart != "pie":
        axes.set_xlabel(category)
        axes.set_ylabel(value)
    if chart != "pie" and (len(y) > 1 or chart == "scatter"):
        axes.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(out)


if __name__ == "__main__":
    try:
        with open(sys.argv[1], encoding="utf-8") as handle:
            draw(json.load(handle), sys.argv[2])
    except (ValueError, KeyError, TypeError, pd.errors.ParserError) as err:
        sys.exit(f"chart: {err}")
