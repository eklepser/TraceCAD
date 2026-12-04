import argparse
import importlib
import inspect
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
if SRC_DIR.exists() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from pbe_editor.core.placement import (  
    BoardSnapshot as _BoardSnapshot,
    Metric,
    OptimizationMode,
    PairwiseAlgoVersion,
    PairwiseDirectiveMode,
    PairwiseParams,
    PairwisePlacer,
)


def _ensure_qapp():
    try:
        from PySide6.QtWidgets import QApplication

        if QApplication.instance() is None:
            QApplication([])
    except Exception:
        pass


def _load_board_readonly(brd_path: Path):
    _ensure_qapp()
    brd_str = str(brd_path)
    original_bytes = brd_path.read_bytes()

    allowed_loaders = (
        ("pbe_editor.io.brd_reader", "load_brd"),
        ("pbe_editor.io.brd_reader", "read_brd"),
        ("pbe_editor.io.brd_parser", "parse_brd"),
        ("pbe_editor.io.brd_parser", "load_brd"),
        ("pbe_editor.io.brd", "load_brd"),
        ("pbe_editor.io.brd", "read_brd"),
        ("common.io.brd_reader", "load_brd"),
        ("common.io.brd_reader", "read_brd"),
        ("common.io.brd_parser", "parse_brd"),
    )

    for mod_name, fn_name in allowed_loaders:
        try:
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, fn_name, None)
        except Exception:
            continue
        if callable(fn):
            board = fn(brd_str)
            if not brd_path.exists() or brd_path.read_bytes() != original_bytes:
                brd_path.write_bytes(original_bytes)
            return board

    for rel_py in sorted(SRC_DIR.rglob("*.py")):
        low_stem = rel_py.stem.lower()
        if any(bad in low_stem for bad in ("save", "write", "export", "dialog", "window")):
            continue
        rel_mod = ".".join(rel_py.relative_to(SRC_DIR).with_suffix("").parts)
        try:
            mod = importlib.import_module(rel_mod)
        except Exception:
            continue

        for name, obj in inspect.getmembers(mod):
            low = name.lower()
            if name.startswith("_"):
                continue
            if any(bad in low for bad in ("save", "write", "export", "create", "new", "clear", "reset")):
                continue
            if not any(good in low for good in ("load_brd", "read_brd", "parse_brd", "open_brd", "import_brd")):
                continue
            if inspect.isfunction(obj):
                try:
                    board = obj(brd_str)
                except Exception:
                    continue
                if not brd_path.exists() or brd_path.read_bytes() != original_bytes:
                    brd_path.write_bytes(original_bytes)
                if board is not None:
                    return board

    raise RuntimeError(f"Не удалось загрузить файл платы: {brd_path}")


def _fmt_val_pct(before: float, after: float) -> str:
    if before <= 0:
        return f"{after:.2f} (0.0 %)"
    pct = (after - before) / before * 100.0
    return f"{after:.2f} ({pct:+.1f} %)"


def _format_table(title: str, rows: list[list[str]]) -> str:
    headers = [
        "Метрика",
        "Выбор фикс. эл.",
        "Потоки",
        "Евкл. после (мм)",
        "Манх. после (мм)",
        "Время разм. (мс)",
        "Евкл. опт. (мм)",
        "Манх. опт. (мм)",
        "Время опт. (мс)",
    ]
    all_rows = [headers] + rows
    col_widths = [
        max(len(str(row[c])) for row in all_rows)
        for c in range(len(headers))
    ]

    def _render_row(row):
        cells = []
        for idx, val in enumerate(row):
            s = str(val)
            if idx <= 1:
                cells.append(f"{s:<{col_widths[idx]}}")
            else:
                cells.append(f"{s:>{col_widths[idx]}}")
        return "\t".join(cells)

    lines = [title, _render_row(headers)]
    for r in rows:
        lines.append(_render_row(r))
    return "\n".join(lines)


def _benchmark_single_board(brd_path: Path, board_idx: int, total_boards: int) -> str:
    board = _load_board_readonly(brd_path)
    snapshot = _BoardSnapshot(board)
    base_res = PairwisePlacer(snapshot, PairwiseParams(A=2.0, B=2.0, C=1.25)).run()
    init_euc = base_res.init_wire_euclidean
    init_man = base_res.init_wire_manhattan

    versions = [
        ("Таблица 1 — Матричный классический", PairwiseAlgoVersion.MATRIX_CLASSIC),
        ("Таблица 2 — Матричный обновленный", PairwiseAlgoVersion.MATRIX_UPDATED),
        ("Таблица 3 — Упорядоченный классический", PairwiseAlgoVersion.ORDERED_CLASSIC),
        ("Таблица 4 — Упорядоченный обновленный", PairwiseAlgoVersion.ORDERED_UPDATED),
    ]
    metrics = [
        ("Евкл.", Metric.EUCLIDEAN),
        ("Манх.", Metric.MANHATTAN),
    ]
    directives = [
        ("Размер", PairwiseDirectiveMode.LARGEST),
        ("Связ.", PairwiseDirectiveMode.MOST_CONNECTED),
    ]
    thread_counts = [1, 2, 4]

    conn_count = 0
    nets = {}
    for i, mod in enumerate(snapshot.modules):
        for pad_net in mod["pad_nets"].values():
            if pad_net.net_code > 0 and pad_net.net_name:
                nets.setdefault(pad_net.net_code, set()).add(i)
    for mod_set in nets.values():
        if len(mod_set) >= 2:
            conn_count += len(mod_set) - 1

    section_lines = [
        f"=== Схема [{board_idx}/{total_boards}]: {brd_path.name} ===",
        f"Корпусов: {len(snapshot.modules)} | Связей: {conn_count}",
        f"Исходная длина по Евклиду: {init_euc:.2f} мм",
        f"Исходная длина по Манхэттену: {init_man:.2f} мм",
        "Параметры: A = 2.00 мм, B = 2.00 мм, C = 1.25 мм, d = C/2",
        "",
    ]

    total_runs = len(versions) * len(metrics) * len(directives) * len(thread_counts)
    step = 0

    for table_title, algo_ver in versions:
        rows = []
        for metric_label, metric_enum in metrics:
            for dir_label, dir_enum in directives:
                for threads in thread_counts:
                    step += 1
                    print(
                        f"[{brd_path.name}] [{step}/{total_runs}] {table_title} | "
                        f"{metric_label} | {dir_label} | потоков: {threads}"
                    )
                    params = PairwiseParams(
                        A=2.0,
                        B=2.0,
                        C=1.25,
                        algo_version=algo_ver,
                        metric=metric_enum,
                        directive_mode=dir_enum,
                        optimization_mode=OptimizationMode.D_C2,
                        threads=threads,
                    )
                    res = PairwisePlacer(snapshot, params).run()
                    rows.append(
                        [
                            metric_label,
                            dir_label,
                            str(threads),
                            _fmt_val_pct(init_euc, res.pair_wire_euclidean),
                            _fmt_val_pct(init_man, res.pair_wire_manhattan),
                            f"{res.pair_time_seconds * 1000.0:.1f}",
                            _fmt_val_pct(res.pair_wire_euclidean, res.wire_euclidean),
                            _fmt_val_pct(res.pair_wire_manhattan, res.wire_manhattan),
                            f"{res.opt_time_seconds * 1000.0:.1f}",
                        ]
                    )
        section_lines.append(_format_table(table_title, rows))
        section_lines.append("")

    return "\n".join(section_lines)


def run_batch(target_path: Path, out_path: Path | None):
    if target_path.is_dir():
        brd_files = sorted(
            p for p in target_path.iterdir()
            if p.is_file() and p.suffix.lower() == ".brd"
        )
        if not brd_files:
            raise FileNotFoundError(f"В директории {target_path} не найдено файлов .brd")
        final_out = out_path if out_path is not None else (target_path / "all_boards_results.txt")
    elif target_path.is_file():
        brd_files = [target_path]
        final_out = (
            out_path
            if out_path is not None
            else target_path.with_name(f"{target_path.stem}_results.txt")
        )
    else:
        raise FileNotFoundError(f"Путь не найден: {target_path}")

    all_sections = []
    total_boards = len(brd_files)
    for idx, brd_file in enumerate(brd_files, start=1):
        print(f"\n>>> Обработка платы {idx}/{total_boards}: {brd_file.name}")
        section_text = _benchmark_single_board(brd_file, idx, total_boards)
        all_sections.append(section_text)
        final_out.write_text("\n\n".join(all_sections), encoding="utf-8")

    print(f"\nГотово. Все результаты ({total_boards} схем) сохранены в: {final_out}")


def main():
    parser = argparse.ArgumentParser(
        description="Пакетный замер 4 реализаций алгоритма парных перестановок"
    )
    parser.add_argument("target", help="Путь к файлу схемы (.brd) или к папке с файлами .brd")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Путь к общему выходному текстовому файлу (по умолчанию all_boards_results.txt)",
    )
    args = parser.parse_args()

    target_path = Path(args.target).resolve()
    out_path = Path(args.output).resolve() if args.output else None
    run_batch(target_path, out_path)


if __name__ == "__main__":
    main()