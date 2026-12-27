"""
集計・統計モジュール。分類済みのメールから、表（CSV）・グラフ（PNG）・まとめ（report.html）を作る。

出力にメールの件名・本文は含めない（各メールは迷惑メール.jp のURLで参照する）。
"""
import base64
import csv
import html
import math
from collections import Counter
from datetime import date
from pathlib import Path

import matplotlib
matplotlib.use("Agg")                               # 画面の無い環境でもグラフを保存できるようにする
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import font_manager
from matplotlib.colors import LinearSegmentedColormap


UNCLASSIFIED = "未分類"
OTHER_GENRE_ID = 13
COUNT_LABELS = {
    "all": "文字数（ひらがな化後、タグ=1文字）",
    "codebook": "8bit値の列の長さ（対応表にある文字とタグだけ）",
}
MAX_BARS = 70                                       # 棒グラフに並べる項目の上限（表には全項目を出す）
MIN_SHAPE_N = 5                                     # これより少ない分類は、分布のグラフから除く

BLUE, INK, INK2, GRID = "#257de0", "#191919", "#666666", "#e3e3e3"
SEQUENTIAL = LinearSegmentedColormap.from_list("blue", ["#ffffff", "#cce3fd", "#84b9f3", "#257de0", "#0e3d7e"])
FONTS = ["Yu Gothic", "Meiryo", "MS Gothic", "Hiragino Sans", "Noto Sans CJK JP", "Noto Sans JP",
         "IPAexGothic", "IPAGothic", "TakaoGothic", "Noto Serif CJK JP"]

STAT_NAMES = ["通数", "平均", "標準偏差", "最小", "第1四分位", "中央値", "第3四分位", "90%点", "95%点", "99%点", "最大"]


# ---------------------------------------------------------------- 統計値
def describe(values: np.ndarray) -> list:
    """STAT_NAMES の順の統計値。標準偏差は標本標準偏差（n-1で割る）。"""
    if not len(values):
        return [0] + [""] * (len(STAT_NAMES) - 1)
    q1, median, q3, p90, p95, p99 = np.percentile(values, [25, 50, 75, 90, 95, 99])
    deviation = round(float(np.std(values, ddof=1)), 1) if len(values) > 1 else ""
    return [len(values), round(float(np.mean(values)), 1), deviation, int(values.min()),
            *(round(float(q), 1) for q in (q1, median, q3, p90, p95, p99)), int(values.max())]


def nice_width(values: np.ndarray) -> int:
    """ヒストグラムの階級の幅（Freedman-Diaconis の規則を、きりのよい値に丸める）。"""
    q1, q3, p99 = np.percentile(values, [25, 75, 99])
    raw = 2 * (q3 - q1) / len(values) ** (1 / 3) or p99 / 40 or 1
    raw = max(raw, p99 / 60)                        # 細かくなりすぎないようにする
    base = 10 ** math.floor(math.log10(raw))
    return max(1, int(next(base * step for step in (1, 2, 2.5, 5, 10) if base * step >= raw * 0.999)))


def axis_limit(values: np.ndarray, width: int) -> int:
    """グラフの横軸の終わり。99%点が入る階級まで。"""
    return (int(np.percentile(values, 99)) // width + 1) * width


def month_keys(since: str, until: str) -> list[str]:
    start, end = date.fromisoformat(since), date.fromisoformat(until)
    count = (end.year - start.year) * 12 + end.month - start.month + 1
    return [f"{start.year + (start.month - 1 + n) // 12}-{(start.month - 1 + n) % 12 + 1:02d}"
            for n in range(count)]


# ---------------------------------------------------------------- グラフ
def _setup_style() -> None:
    installed = {font.name for font in font_manager.fontManager.ttflist}
    font = next((name for name in FONTS if name in installed), None)
    if font is None:
        print("[注意] 日本語フォントが見つからないので、グラフの日本語が□になります。")
    plt.rcParams.update({
        "font.family": [font] if font else ["sans-serif"], "font.size": 10,
        "text.color": INK, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
        "axes.edgecolor": GRID, "axes.linewidth": 0.8, "axes.spines.top": False,
        "axes.spines.right": False, "axes.axisbelow": True, "grid.color": GRID, "grid.linewidth": 0.8,
        "xtick.major.size": 0, "ytick.major.size": 0, "axes.titlelocation": "left",
        "axes.titlesize": 12, "axes.unicode_minus": False, "savefig.dpi": 200, "savefig.bbox": "tight",
    })


def _thousands(axis) -> None:
    axis.set_major_formatter(lambda value, _: f"{value:,.0f}" if value == int(value) else f"{value:g}")


def _save(fig, path: Path) -> Path:
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path


def plot_histogram(values: np.ndarray, width: int, label: str, path: Path) -> Path:
    limit = axis_limit(values, width)
    shown = values[values < limit]
    fig, ax = plt.subplots(figsize=(8.4, 4.6))
    counts, _, _ = ax.hist(shown, bins=np.arange(0, limit + width, width), color=BLUE,
                           edgecolor="white", linewidth=0.8)
    median, mean = float(np.median(values)), float(np.mean(values))
    top = counts.max() * 1.18
    ax.set_ylim(0, top)
    # 中央値と平均が近いときに文字が重ならないよう、小さい方は線の左、大きい方は線の右に書く
    for value, name in ((median, "中央値"), (mean, "平均")):
        ax.axvline(value, color=INK2, linewidth=1.5, linestyle=(0, (6, 4)))
        left = value == min(median, mean) and median != mean
        near_edge = value < limit * 0.12
        ax.annotate(f"{name} {value:,.0f}", (value, top * (0.97 if name == "中央値" else 0.90)),
                    xytext=(-5 if left and not near_edge else 5, 0), textcoords="offset points",
                    ha="right" if left and not near_edge else "left", va="top", fontsize=9)
    ax.set_xlim(0, limit)
    ax.grid(axis="y")
    ax.set_xlabel(label)
    ax.set_ylabel("通数")
    _thousands(ax.xaxis)
    _thousands(ax.yaxis)
    hidden = len(values) - len(shown)
    note = f"n={len(values):,}、階級の幅 {width:,} 文字"
    if hidden:
        note += f"。{limit:,} 文字以上の {hidden:,} 通は図の外（最大 {int(values.max()):,} 文字）"
    ax.set_title("本文の文字数の分布", pad=24)
    ax.text(0, 1.03, note, transform=ax.transAxes, fontsize=9, color=INK2)
    return _save(fig, path)


def plot_small_multiples(groups: list[tuple[str, np.ndarray]], width: int, limit: int, title: str,
                         label: str, path: Path) -> Path | None:
    """分類ごとのヒストグラム。通数が違っても形を比べられるよう、縦軸は分類内の割合にする。"""
    groups = [(name, values) for name, values in groups if len(values) >= MIN_SHAPE_N]
    if not groups:
        return None
    columns = min(3, len(groups))
    lines = math.ceil(len(groups) / columns)
    fig, axes = plt.subplots(lines, columns, figsize=(3.3 * columns + 0.6, 2.1 * lines + 0.9),
                             sharex=True, sharey=True, squeeze=False, layout="constrained")
    bins = np.arange(0, limit + width, width)
    for ax, (name, values) in zip(axes.flat, groups):
        shown = values[values < limit]
        ax.hist(shown, bins=bins, weights=np.full(len(shown), 100 / len(values)), color=BLUE,
                edgecolor="white", linewidth=0.4)
        ax.axvline(np.median(values), color=INK2, linewidth=1.2, linestyle=(0, (6, 4)))
        ax.set_title(f"{name}\n", fontsize=9.5)
        ax.text(0, 1.03, f"n={len(values):,}、中央値 {np.median(values):,.0f}",
                transform=ax.transAxes, fontsize=8, color=INK2)
        ax.grid(axis="y")
        ax.set_xlim(0, limit)
        _thousands(ax.xaxis)
    for ax in axes.flat[len(groups):]:
        ax.set_visible(False)
    for ax in axes.flat[max(0, len(groups) - columns):len(groups)]:
        ax.tick_params(labelbottom=True)
    fig.supxlabel(label, fontsize=9.5, color=INK2)
    fig.supylabel("分類内の割合（%）", fontsize=9.5, color=INK2)
    fig.suptitle(f"{title}（破線は中央値）", x=0.01, ha="left", fontsize=12)
    return _save(fig, path)


def plot_bars(counts: list[tuple[str, int]], title: str, path: Path) -> Path:
    if len(counts) > MAX_BARS:
        rest = counts[MAX_BARS:]
        counts = counts[:MAX_BARS] + [(f"ほか {len(rest)} 項目", sum(count for _, count in rest))]
    names, values = [name for name, _ in counts], [count for _, count in counts]
    fig, ax = plt.subplots(figsize=(8.4, 0.3 * len(counts) + 1.1))
    ax.barh(range(len(counts)), values, height=0.62, color=BLUE)
    ax.set_yticks(range(len(counts)), names, color=INK)
    ax.set_ylim(len(counts) - 0.4, -0.6)
    ax.set_xlim(0, max(values + [1]) * 1.1)
    for y, value in enumerate(values):
        ax.annotate(f"{value:,}", (value, y), xytext=(4, 0), textcoords="offset points",
                    va="center", fontsize=9)
    ax.set_xticks([])
    ax.spines["bottom"].set_visible(False)
    ax.set_title(f"{title}（通）", pad=8)
    return _save(fig, path)


def plot_months(months: list[tuple[str, int]], since: str, until: str, path: Path) -> Path:
    fig, ax = plt.subplots(figsize=(8.4, 3.6))
    ax.bar(range(len(months)), [count for _, count in months], width=0.55, color=BLUE)
    ax.set_xticks(range(len(months)), [month.replace("-", "/") for month, _ in months], fontsize=8.5,
                  rotation=45 if len(months) > 14 else 0)
    ax.grid(axis="y")
    ax.set_ylabel("通数")
    _thousands(ax.yaxis)
    ax.set_title("受信月別の通数", pad=24)
    ax.text(0, 1.04, f"期間は {since} 〜 {until}。最初と最後の月は、月の途中までの分だけ",
            transform=ax.transAxes, fontsize=9, color=INK2)
    return _save(fig, path)


def plot_box(groups: list[tuple[str, np.ndarray]], title: str, label: str, path: Path) -> Path | None:
    groups = [(name, values) for name, values in groups if len(values) >= MIN_SHAPE_N]
    if not groups:
        return None
    fig, ax = plt.subplots(figsize=(8.4, 0.42 * len(groups) + 1.5))
    ax.boxplot([values for _, values in groups], orientation="horizontal", whis=(5, 95),
               showfliers=False, widths=0.5, patch_artist=True,
               boxprops={"facecolor": "#b6d5f8", "edgecolor": BLUE}, medianprops={"color": INK, "linewidth": 2},
               whiskerprops={"color": BLUE}, capprops={"color": BLUE})
    ax.set_yticks(range(1, len(groups) + 1), [f"{name}（n={len(values):,}）" for name, values in groups],
                  color=INK)
    ax.invert_yaxis()
    ax.set_xlim(left=0)
    ax.grid(axis="x")
    _thousands(ax.xaxis)
    ax.set_xlabel(label)
    ax.set_title(title, pad=24)
    ax.text(0, 1.0, "箱は第1〜第3四分位、太線は中央値、ひげは5%点〜95%点", transform=ax.transAxes,
            fontsize=9, color=INK2, va="bottom")
    return _save(fig, path)


def plot_heatmap(sources: list[str], requirements: list[str], table: np.ndarray, path: Path) -> Path:
    totals = table.sum(axis=1)
    share = 100 * table / np.maximum(totals, 1)[:, None]
    fig, ax = plt.subplots(figsize=(1.25 * len(requirements) + 3.2, 0.44 * len(sources) + 2))
    mesh = ax.pcolormesh(share, cmap=SEQUENTIAL, vmin=0, vmax=100, edgecolors="white", linewidth=2)
    for y, x in np.ndindex(share.shape):
        if table[y, x]:
            ax.text(x + 0.5, y + 0.5, f"{share[y, x]:.0f}", ha="center", va="center", fontsize=9,
                    color="white" if share[y, x] >= 55 else INK)
    ax.set_xticks(np.arange(len(requirements)) + 0.5,
                  [name.replace("・", "・\n", 1) for name in requirements], color=INK, fontsize=9)
    ax.set_yticks(np.arange(len(sources)) + 0.5,
                  [f"{name}（n={total:,}）" for name, total in zip(sources, totals)], color=INK)
    ax.invert_yaxis()
    for spine in ax.spines.values():
        spine.set_visible(False)
    bar = fig.colorbar(mesh, ax=ax, fraction=0.025, pad=0.02)
    bar.outline.set_visible(False)
    bar.set_label("送信元分類の中での割合（%）")
    ax.set_title("送信元分類ごとの要件分類の内訳（%）", pad=10)
    return _save(fig, path)


# ---------------------------------------------------------------- 出力
def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:      # Excelで開けるようBOM付き
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def _html_table(header: list[str], rows: list[list]) -> str:
    def cell(value) -> str:
        if isinstance(value, (int, float)):
            return f"<td class=n>{value:,}</td>"
        return f"<td>{html.escape(str(value))}</td>"
    head = "".join(f"<th>{html.escape(name)}</th>" for name in header)
    body = "".join("<tr>" + "".join(map(cell, row)) + "</tr>" for row in rows)
    return f"<div class=scroll><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _image(path: Path | None, alt: str) -> str:
    if path is None:
        return ""
    data = base64.b64encode(path.read_bytes()).decode()
    return f'<img alt="{html.escape(alt)}" src="data:image/png;base64,{data}">'


_CSS = """
body{font-family:"Yu Gothic","Hiragino Sans","Noto Sans JP",sans-serif;color:#191919;background:#fff;
max-width:960px;margin:2rem auto;padding:0 1rem;line-height:1.7}
h1{font-size:1.5rem}h2{font-size:1.2rem;margin-top:2.5rem;border-bottom:1px solid #e3e3e3;padding-bottom:.3rem}
.tiles{display:flex;flex-wrap:wrap;gap:1.5rem 2.5rem;margin:1.2rem 0}.tiles b{display:block;font-size:1.6rem}
.tiles span,.note{color:#666;font-size:.88rem}img{max-width:100%;height:auto;display:block;margin:1rem 0}
.scroll{overflow-x:auto}table{border-collapse:collapse;font-size:.85rem;white-space:nowrap}
th,td{padding:.3rem .6rem;border-bottom:1px solid #e3e3e3;text-align:left}th{color:#666;font-weight:600}
td.n{text-align:right;font-variant-numeric:tabular-nums}
"""


def build(conn, rows, period: tuple[str, str], out: Path, count: str, bin_width: int | None) -> Path:
    """rows（spam_stats_db.load_counted の結果）を集計して out に保存し、report.html の場所を返す。"""
    _setup_style()
    figures, tables = out / "figures", out / "tables"
    for folder in (figures, tables):
        folder.mkdir(parents=True, exist_ok=True)
        for old in [*folder.glob("*.png"), *folder.glob("*.csv")]:    # 前回の結果を混ぜない
            old.unlink()

    label = COUNT_LABELS[count]
    column = {"all": "char_count", "codebook": "codebook_count"}[count]
    requirement_names = [row[0] for row in conn.execute(
        "SELECT requirement_genre_name FROM requirement_genres ORDER BY requirement_genre_id")]
    values = np.array([row[column] for row in rows])
    source = np.array([row["source_name"] for row in rows])
    item = np.array([row["item_name"] for row in rows])
    requirement = np.array([row["requirement_name"] for row in rows])

    # 並び順: 通数の多い順。「その他」「未分類」は最後
    def ranked(labels: np.ndarray, last: tuple[str, ...] = ()) -> list[tuple[str, int]]:
        return sorted(Counter(labels.tolist()).items(), key=lambda x: (x[0] in last, -x[1], x[0]))

    other = (*(row["source_name"] for row in rows if row["source_genre_id"] == OTHER_GENRE_ID), UNCLASSIFIED)
    by_source, by_requirement = ranked(source, other), ranked(requirement, (UNCLASSIFIED,))
    by_item = ranked(item)
    # 期間内のメールが無かった分類・項目も、0通として載せる
    all_items = conn.execute("SELECT item_name, source_genre_name FROM stats_items "
                             "JOIN source_genres USING (source_genre_id) ORDER BY item_order").fetchall()
    genre_of_item = {name: genre for name, genre in all_items}

    def with_zeros(ranking: list[tuple[str, int]], names) -> list[tuple[str, int]]:
        return ranking + [(name, 0) for name in dict.fromkeys(names) if name not in dict(ranking)]

    by_item = with_zeros(by_item, genre_of_item)
    by_source = with_zeros(by_source, genre_of_item.values())
    by_requirement = with_zeros(by_requirement, requirement_names)

    # ---- 表
    def grouped(labels: np.ndarray, ranking) -> list[list]:
        result = []
        for name, number in ranking:
            stats = describe(values[labels == name])
            result.append([name, number, round(100 * number / len(rows), 1), *stats[1:]])
        return result

    group_header = ["通数", "割合(%)"] + [f"文字数_{name}" for name in STAT_NAMES[1:]]
    overall = [[COUNT_LABELS[key], *describe(np.array([row[col] for row in rows]))]
               for key, col in (("all", "char_count"), ("codebook", "codebook_count"))]
    source_rows, requirement_rows = grouped(source, by_source), grouped(requirement, by_requirement)
    item_rows = [[genre_of_item[row[0]], *row] for row in grouped(item, by_item)]
    source_names = [name for name, _ in by_source]
    requirement_order = requirement_names + [UNCLASSIFIED] * (UNCLASSIFIED in dict(by_requirement))
    pairs = Counter(zip(source.tolist(), requirement.tolist()))
    cross = np.array([[pairs[s, r] for r in requirement_order] for s in source_names])
    cross_rows = [[name, *map(int, line), int(line.sum())] for name, line in zip(source_names, cross)]
    month_count = Counter(row["received_at"][:7] for row in rows)
    months = [(month, month_count[month]) for month in month_keys(*period)]
    width = bin_width or nice_width(values)
    bin_count = Counter((values // width).tolist())
    histogram = [[b * width, (b + 1) * width - 1, bin_count[b]] for b in range(max(bin_count) + 1)]
    domains = Counter((row["from_address"] or "").rpartition("@")[2].lower() or "（不明）" for row in rows)

    _write_csv(tables / "01_文字数_全体.csv", ["数え方", *STAT_NAMES], overall)
    _write_csv(tables / "02_文字数_ヒストグラム.csv", ["以上", "以下", "通数"], histogram)
    _write_csv(tables / "03_送信元分類.csv", ["送信元分類", *group_header], source_rows)
    _write_csv(tables / "04_小分類.csv", ["送信元分類", "小分類", *group_header], item_rows)
    _write_csv(tables / "05_要件分類.csv", ["要件分類", *group_header], requirement_rows)
    _write_csv(tables / "06_送信元x要件.csv", ["送信元分類", *requirement_order, "合計"], cross_rows)
    _write_csv(tables / "07_受信月.csv", ["受信月", "通数"], [list(month) for month in months])
    _write_csv(tables / "08_送信元ドメイン.csv", ["ドメイン", "通数"], [list(d) for d in domains.most_common()])
    _write_csv(tables / "09_メール一覧.csv",
               ["mail_id", "URL", "受信日時", "送信元分類", "小分類", "要件分類", "文字数", "8bit値の列の長さ",
                "タグの個数", "載っていたページ数"],
               [[row[key] for key in ("mail_id", "url", "received_at", "source_name", "item_name",
                                      "requirement_name", "char_count", "codebook_count", "tag_count",
                                      "page_count")] for row in rows])

    # ---- グラフ
    limit = axis_limit(values, width)
    shape_width = width * 2 if limit / width > 30 else width          # 小さい図では階級を粗くする
    shape_limit = math.ceil(limit / shape_width) * shape_width
    source_groups = [(name, values[source == name]) for name in source_names]
    requirement_groups = [(name, values[requirement == name]) for name, _ in by_requirement]
    fig_histogram = plot_histogram(values, width, label, figures / "01_文字数_ヒストグラム.png")
    fig_source = plot_bars(by_source, "送信元分類別の通数", figures / "02_送信元分類.png")
    fig_requirement = plot_bars(by_requirement, "要件分類別の通数", figures / "03_要件分類.png")
    fig_item = plot_bars([x for x in by_item if x[1]], "小分類別の通数", figures / "04_小分類.png")
    fig_cross = plot_heatmap(source_names, requirement_order, cross, figures / "05_送信元x要件.png")
    fig_box_source = plot_box(source_groups, "送信元分類別の文字数", label, figures / "06_文字数_送信元分類_箱ひげ図.png")
    fig_box_requirement = plot_box(requirement_groups, "要件分類別の文字数", label,
                                   figures / "07_文字数_要件分類_箱ひげ図.png")
    fig_shape_source = plot_small_multiples(source_groups, shape_width, shape_limit, "送信元分類別の文字数の分布",
                                            label, figures / "08_文字数_送信元分類_ヒストグラム.png")
    fig_shape_requirement = plot_small_multiples(requirement_groups, shape_width, shape_limit,
                                                 "要件分類別の文字数の分布", label,
                                                 figures / "09_文字数_要件分類_ヒストグラム.png")
    fig_month = plot_months(months, *period, figures / "10_受信月.png")

    # ---- まとめ（HTML）
    pending = conn.execute("SELECT COUNT(*) FROM stats_mails").fetchone()[0] - len(rows)
    unread = conn.execute("SELECT COUNT(*) FROM stats_pages WHERE fetched_at IS NULL").fetchone()[0]
    pages = sum(row["page_count"] for row in rows)
    notes = []
    if unread or pending:
        notes.append(f"途中までの集計です（未取得 {unread:,} ページ、分類がまだのメール {pending:,} 通）。")
    if pages > len(rows):
        notes.append(f"期間内のメールがあったページは {pages:,}。件名と送信元アドレスが同じ "
                     f"{pages - len(rows):,} ページ分は重複として除きました。")
    multiple = sum(row["item_count"] > 1 for row in rows)
    if multiple:
        notes.append(f"複数の小分類に載っているメール {multiple:,} 通は、先に取得した小分類だけで数えました。")
    empty = int((np.array([row["char_count"] for row in rows]) == 0).sum())
    if empty:
        notes.append(f"本文が空のメール {empty:,} 通は、0文字として含めました。")
    small = [name for name, group in source_groups + requirement_groups if 0 < len(group) < MIN_SHAPE_N]
    if small:
        notes.append(f"{MIN_SHAPE_N} 通未満の分類（{'、'.join(small)}）は、箱ひげ図と分類別ヒストグラムから除きました。")

    median = np.median(values)
    tiles = [("メール", f"{len(rows):,} 通"), ("小分類", f"{len(all_items)} 項目"),
             ("文字数の中央値", f"{median:,.0f}"), ("文字数の平均", f"{np.mean(values):,.0f}")]
    sections = [
        ("本文の文字数", [_image(fig_histogram, "本文の文字数のヒストグラム"),
                    _html_table(["数え方", *STAT_NAMES], overall)]),
        ("送信元分類", [_image(fig_source, "送信元分類別の通数"),
                   _html_table(["送信元分類", *group_header], source_rows),
                   _image(fig_box_source, "送信元分類別の文字数の箱ひげ図"),
                   _image(fig_shape_source, "送信元分類別の文字数のヒストグラム")]),
        ("小分類", [_image(fig_item, "小分類別の通数"),
                 _html_table(["送信元分類", "小分類", *group_header], item_rows)]),
        ("要件分類", [_image(fig_requirement, "要件分類別の通数"),
                  _html_table(["要件分類", *group_header], requirement_rows),
                  _image(fig_box_requirement, "要件分類別の文字数の箱ひげ図"),
                  _image(fig_shape_requirement, "要件分類別の文字数のヒストグラム")]),
        ("送信元分類と要件分類の関係", [_image(fig_cross, "送信元分類ごとの要件分類の内訳"),
                           _html_table(["送信元分類", *requirement_order, "合計"], cross_rows)]),
        ("受信月", [_image(fig_month, "受信月別の通数"),
                 _html_table(["受信月", "通数"], [list(month) for month in months])]),
    ]
    definitions = [
        "通数: 1ページにつき1通（期間内で一番新しい受信報告）を数える。件名と送信元アドレスが同じものは1通にまとめる"
        "（mails テーブルの重複の基準）。SMS・電話は含まない。",
        "文字数: 見えない文字を除いた本文から個人情報・固有名詞をタグに置き換え、pykakasi でひらがなにした後の長さ。"
        "タグは1個を1文字、改行・空白・記号も1文字とする。件名は含まない。",
        "8bit値の列の長さ: 上のうち、8bit対応表にある文字（改行を含む）とタグだけを数えたもの。空白や、「ー」「、」「。」以外の記号は入らない。",
        "送信元分類: 小分類が属する大分類（mails.source_genre_id）。要件分類: requirement_classifier.py が自動でつけたもの"
        "（mails.requirement_genre_id）。DBの値を確認画面で直してから集計し直すと、直した値で数える。",
        "標準偏差は標本標準偏差（n-1で割る）。",
    ]
    page = [f"<!DOCTYPE html><html lang=ja><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>迷惑メール.jp 集計結果</title><style>{_CSS}</style>",
            f"<h1>迷惑メール.jp 集計結果</h1><p>受信日 {period[0]} 〜 {period[1]}</p><div class=tiles>",
            *(f"<div><span>{name}</span><b>{value}</b></div>" for name, value in tiles), "</div>",
            "".join(f"<p class=note>{html.escape(note)}</p>" for note in notes)]
    for title, parts in sections:
        page += [f"<h2>{title}</h2>", *parts]
    page += ["<h2>数え方</h2><ul class=note>", *(f"<li>{html.escape(d)}</li>" for d in definitions), "</ul></html>"]
    path = out / "report.html"
    path.write_text("\n".join(page), encoding="utf-8")

    print(f"メール {len(rows):,} 通 / 文字数 平均 {np.mean(values):,.1f}・中央値 {median:,.1f}・最大 {values.max():,}")
    for note in notes:
        print(f"  {note}")
    return path
