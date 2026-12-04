import math
from pbe_editor.core.placement.common import (
    can_swap_centers,
    exact_swap_gain,
    find_sector_neighbors,
)


def compute_connectivity_order(movable, positions, center_offsets, r_mat, is_manhattan: bool):
    """
    Шаг 1 (Селютин): упорядочение подвижных элементов по убыванию взвешенной связности:
    Q_i = sum_j (r_ij * d_ij).
    """
    scores = []
    for i in movable:
        cxi = positions[i][0] + center_offsets[i][0]
        cyi = positions[i][1] + center_offsets[i][1]
        q_i = 0.0
        for j in movable:
            if j == i or r_mat[i][j] == 0.0:
                continue
            cxj = positions[j][0] + center_offsets[j][0]
            cyj = positions[j][1] + center_offsets[j][1]
            d = (abs(cxi - cxj) + abs(cyi - cyj)) if is_manhattan else math.hypot(cxi - cxj, cyi - cyj)
            q_i += r_mat[i][j] * d
        scores.append((i, q_i))
    scores.sort(key=lambda t: (-t[1], t[0]))
    return [i for i, _ in scores]


def find_best_neighbor_swap(
    i, movable_set, positions, bboxes, center_offsets, inner_rect, B, mod_nets, active_nets, is_manhattan
):
    """Шаг 2 (Селютин): поиск наилучшего допустимого парного обмена для элемента i."""
    best_gain = 1e-9
    best_j = None
    best_swap = None
    for j in find_sector_neighbors(i, movable_set, positions, center_offsets):
        swapped = can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is None:
            continue
        gain = exact_swap_gain(
            i, j, swapped, positions, center_offsets, mod_nets, active_nets, is_manhattan
        )
        if gain > best_gain:
            best_gain = gain
            best_j = j
            best_swap = swapped
    return best_j, best_swap


def run_ordered_classic(
    r_mat,
    initial_positions,
    inner_rect,
    bboxes,
    center_offsets,
    B,
    fixed_elem,
    metric_name,
    active_nets,
    max_iters=200,
    threads=1,
):
    """
    Главная функция Реализации 3: Упорядоченный классический алгоритм (Селютин В.А.).
    Выполняется последовательно (многопоточность не применяется, т.к. каждый принятый
    обмен немедленно меняет позиции и пересчитывает порядок связности Q_i):
      1. Вычисление взвешенной связности Q_i и сортировка элементов по убыванию.
      2. Последовательный перебор элементов и поиск лучшего обмена с соседями.
      3. Применение первого улучшающего обмена и обновление порядка Q_i.
    """
    n = len(r_mat)
    positions = [initial_positions[i] for i in range(n)]
    if n < 2:
        return {i: positions[i] for i in range(n)}

    mod_nets = [[] for _ in range(n)]
    for code, mods in active_nets.items():
        for m_idx in mods:
            mod_nets[m_idx].append(code)

    movable = [i for i in range(n) if fixed_elem is None or i != fixed_elem]
    if len(movable) < 2:
        return {i: positions[i] for i in range(n)}

    movable_set = set(movable)
    is_manhattan = (metric_name == "manhattan")
    order = compute_connectivity_order(movable, positions, center_offsets, r_mat, is_manhattan)

    for _ in range(max_iters):
        improved = False
        for i in order:
            best_j, best_swap = find_best_neighbor_swap(
                i, movable_set, positions, bboxes, center_offsets,
                inner_rect, B, mod_nets, active_nets, is_manhattan
            )
            if best_j is not None and best_swap is not None:
                positions[i] = (best_swap[0], best_swap[1])
                positions[best_j] = (best_swap[2], best_swap[3])
                improved = True
                order = compute_connectivity_order(movable, positions, center_offsets, r_mat, is_manhattan)
                break
        if not improved:
            break

    return {i: positions[i] for i in range(n)}