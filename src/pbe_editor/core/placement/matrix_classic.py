import math
from pbe_editor.core.placement.common import (
    can_swap_centers,
    exact_swap_gain,
)


def build_distance_matrix(positions, center_offsets, is_manhattan: bool):
    """Шаг 1 (Сапрыкин): построение симметричной матрицы расстояний D = ||d_ij|| между центрами."""
    n = len(positions)
    centers = [
        (positions[i][0] + center_offsets[i][0], positions[i][1] + center_offsets[i][1])
        for i in range(n)
    ]
    d_mat = [[0.0] * n for _ in range(n)]
    for i in range(n):
        xi, yi = centers[i]
        for j in range(i + 1, n):
            xj, yj = centers[j]
            d = (abs(xi - xj) + abs(yi - yj)) if is_manhattan else math.hypot(xi - xj, yi - yj)
            d_mat[i][j] = d
            d_mat[j][i] = d
    return d_mat


def compute_weighted_matrix(r_mat, d_mat):
    """Шаг 2 (Сапрыкин): вычисление матрицы взвешенных длин P = R * D (p_ij = r_ij * d_ij, p_ii = 0)."""
    n = len(r_mat)
    p_mat = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i != j:
                p_mat[i][j] = r_mat[i][j] * d_mat[i][j]
    return p_mat


def calc_matrix_delta_ij(i, j, r_mat, d_mat, p_mat):
    """
    Шаг 3 (Сапрыкин): расчёт приращения целевой функции ΔL_ij по матрицам R, D, P:
    ΔL_ij = sum_{k != i, j} (r_ik * d_jk + r_jk * d_ik - p_ik - p_jk).
    Отрицательное значение ΔL_ij < 0 означает уменьшение суммарной длины связей.
    """
    n = len(r_mat)
    delta = 0.0
    r_i, r_j = r_mat[i], r_mat[j]
    d_i, d_j = d_mat[i], d_mat[j]
    p_i, p_j = p_mat[i], p_mat[j]
    for k in range(n):
        if k == i or k == j:
            continue
        delta += r_i[k] * d_j[k] + r_j[k] * d_i[k] - p_i[k] - p_j[k]
    return delta


def compute_delta_candidates(
    all_pairs, r_mat, d_mat, p_mat, positions, bboxes, center_offsets,
    inner_rect, B, mod_nets, active_nets, is_manhattan
):
    """Формирование списка допустимых пар с ΔL_ij < 0."""
    improving = []
    for i, j in all_pairs:
        delta_l = calc_matrix_delta_ij(i, j, r_mat, d_mat, p_mat)
        if delta_l >= -1e-9:
            continue
        swapped = can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is None:
            continue
        gain_mst = exact_swap_gain(
            i, j, swapped, positions, center_offsets, mod_nets, active_nets, is_manhattan
        )
        if gain_mst > 1e-9:
            improving.append((gain_mst, -delta_l, i, j, swapped))
    return improving


def select_and_apply_independent_swaps(
    candidates, positions, bboxes, center_offsets, inner_rect, B, mod_nets, active_nets, is_manhattan
):
    """Шаг 4 (Сапрыкин): отбор и одновременное применение неконфликтующих пар перестановок."""
    candidates.sort(key=lambda t: (-t[0], -t[1], t[2], t[3]))
    used_elements = set()
    applied_count = 0
    for _gain_mst, _neg_delta, i, j, _swapped in candidates:
        if i in used_elements or j in used_elements:
            continue
        swapped_now = can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped_now is None:
            continue
        gain_now = exact_swap_gain(
            i, j, swapped_now, positions, center_offsets, mod_nets, active_nets, is_manhattan
        )
        if gain_now <= 1e-9:
            continue
        positions[i] = (swapped_now[0], swapped_now[1])
        positions[j] = (swapped_now[2], swapped_now[3])
        used_elements.add(i)
        used_elements.add(j)
        applied_count += 1
    return applied_count


def run_matrix_classic(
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
    Главная функция Реализации 1: Матричный классический алгоритм (Сапрыкин А.Н.).
    Выполняется последовательно в одном потоке:
      1. Построение матриц R, D, P = R * D.
      2. Расчёт матрицы приращений ΔL_ij для всех допустимых пар.
      3. Выбор максимального независимого набора неконфликтующих пар с ΔL_ij < 0.
      4. Перестановка элементов и пересчёт матриц D и P до стабилизации решения.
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

    is_manhattan = (metric_name == "manhattan")
    all_pairs = [
        (movable[ix], movable[iy])
        for ix in range(len(movable))
        for iy in range(ix + 1, len(movable))
    ]

    for _ in range(max_iters):
        d_mat = build_distance_matrix(positions, center_offsets, is_manhattan)
        p_mat = compute_weighted_matrix(r_mat, d_mat)

        candidates = compute_delta_candidates(
            all_pairs, r_mat, d_mat, p_mat, positions, bboxes, center_offsets,
            inner_rect, B, mod_nets, active_nets, is_manhattan
        )
        if not candidates:
            break

        applied = select_and_apply_independent_swaps(
            candidates, positions, bboxes, center_offsets, inner_rect,
            B, mod_nets, active_nets, is_manhattan
        )
        if applied == 0:
            break

    return {i: positions[i] for i in range(n)}