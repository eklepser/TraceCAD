import math
from multiprocessing import Pool
from pbe_editor.core.placement.common import (
    within_inner,
    boxes_overlap,
    collides_any,
    can_swap_centers,
    center_nets_wire,
    find_sector_neighbors,
)
from pbe_editor.core.placement.matrix_classic import (
    build_distance_matrix,
    compute_weighted_matrix,
    calc_matrix_delta_ij,
)


_MATRIX_STATIC_STATE = None


def _init_matrix_static_worker(static_state):
    global _MATRIX_STATIC_STATE
    _MATRIX_STATIC_STATE = static_state


def calc_matrix_move_to_cell_delta(i, gx, gy, r_mat, p_mat, centers, center_offsets, is_manhattan):
    """
    Матричный расчёт приращения ΔL_{i -> g} при переносе элемента i в свободную клетку g = (gx, gy):
    ΔL_{i -> g} = sum_{k != i} (r_ik * d(g, k) - p_ik).
    """
    ncxi = gx + center_offsets[i][0]
    ncyi = gy + center_offsets[i][1]
    r_i = r_mat[i]
    p_i = p_mat[i]
    delta = 0.0
    for k, (cxk, cyk) in enumerate(centers):
        if k == i or r_i[k] == 0.0:
            continue
        d_new = (abs(ncxi - cxk) + abs(ncyi - cyk)) if is_manhattan else math.hypot(ncxi - cxk, ncyi - cyk)
        delta += r_i[k] * d_new - p_i[k]
    return delta


def evaluate_matrix_element_moves(i, positions, d_mat, p_mat, state, top_k=10):
    """Оценка парных обменов ΔL_ij и переносов в пустоты сетки ΔL_{i -> g} для элемента i."""
    inner_rect = state['inner_rect']
    bboxes = state['bboxes']
    center_offsets = state['center_offsets']
    B = state['B']
    step_g = state['step_g']
    r_mat = state['r_mat']
    movable_set = state['movable_set']
    is_manhattan = state['is_manhattan']
    mod_nets = state['mod_nets']
    active_nets = state['active_nets']
    n = len(positions)

    lb_i = bboxes[i]
    cur_xi, cur_yi = positions[i]
    centers = [
        (positions[k][0] + center_offsets[k][0], positions[k][1] + center_offsets[k][1])
        for k in range(n)
    ]

    raw_candidates = []

    # 1. Матричные парные обмены с соседними элементами (ΔL_ij < 0)
    for j in find_sector_neighbors(i, movable_set, positions, center_offsets):
        delta_ij = calc_matrix_delta_ij(i, j, r_mat, d_mat, p_mat)
        if delta_ij >= -1e-9:
            continue
        swapped = can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is not None:
            raw_candidates.append((-delta_ij, j, swapped[0], swapped[1], swapped[2], swapped[3]))

    # 2. Векторные переносы в свободные узлы сетки с шагом C (ΔL_{i -> g} < 0)
    ix_lo = math.ceil((inner_rect[0] - lb_i[0]) / step_g - 1e-9)
    ix_hi = math.floor((inner_rect[2] - lb_i[2]) / step_g + 1e-9)
    iy_lo = math.ceil((inner_rect[1] - lb_i[1]) / step_g - 1e-9)
    iy_hi = math.floor((inner_rect[3] - lb_i[3]) / step_g + 1e-9)

    for ix in range(ix_lo, ix_hi + 1):
        gx = ix * step_g
        for iy in range(iy_lo, iy_hi + 1):
            gy = iy * step_g
            if abs(gx - cur_xi) < 1e-9 and abs(gy - cur_yi) < 1e-9:
                continue
            if collides_any(gx, gy, lb_i, positions, bboxes, B, i):
                continue
            delta_ig = calc_matrix_move_to_cell_delta(
                i, gx, gy, r_mat, p_mat, centers, center_offsets, is_manhattan
            )
            if delta_ig < -1e-9:
                raw_candidates.append((-delta_ig, -1, gx, gy, 0.0, 0.0))

    if not raw_candidates:
        return []

    raw_candidates.sort(key=lambda x: -x[0])
    exact_moves = []
    for _neg_delta, j, nxi, nyi, nxj, nyj in raw_candidates[:top_k]:
        if j >= 0:
            affected = sorted(set(mod_nets[i]) | set(mod_nets[j]))
            before = center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
            after = center_nets_wire(
                affected, positions, center_offsets, active_nets, is_manhattan,
                override={i: (nxi, nyi), j: (nxj, nyj)},
            )
        else:
            affected = mod_nets[i]
            before = center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
            after = center_nets_wire(
                affected, positions, center_offsets, active_nets, is_manhattan,
                override={i: (nxi, nyi)},
            )
        gain = before - after
        if gain > 1e-9:
            exact_moves.append((gain, i, j, nxi, nyi, nxj, nyj))

    exact_moves.sort(key=lambda x: (-x[0], x[1], x[2]))
    return exact_moves[:3]


def _matrix_grid_worker(args):
    indices, positions, d_mat, p_mat = args
    out = []
    for i in indices:
        out.extend(evaluate_matrix_element_moves(i, positions, d_mat, p_mat, _MATRIX_STATIC_STATE))
    return out


def apply_matrix_batch_moves(moves, positions, bboxes, inner_rect, B, r_mat):
    """Групповое применение неконфликтующих и несвязанных матричных ходов за одну итерацию."""
    moves.sort(key=lambda x: (-x[0], x[1], x[2]))
    locked_elems = set()
    used_holes = set()
    applied_pairs = []
    applied = 0

    for _gain, i, j, nxi, nyi, nxj, nyj in moves:
        if i in locked_elems or (j >= 0 and j in locked_elems):
            continue
        lb_i = bboxes[i]
        if not within_inner(nxi, nyi, lb_i, inner_rect):
            continue
        if collides_any(nxi, nyi, lb_i, positions, bboxes, B, i, j):
            continue

        if j >= 0:
            if any(
                r_mat[i][u] > 0 or (v >= 0 and r_mat[i][v] > 0) or r_mat[j][u] > 0 or (v >= 0 and r_mat[j][v] > 0)
                for u, v in applied_pairs
            ):
                continue
            lb_j = bboxes[j]
            if not within_inner(nxj, nyj, lb_j, inner_rect):
                continue
            if boxes_overlap(nxi, nyi, lb_i, nxj, nyj, lb_j, B):
                continue
            if collides_any(nxj, nyj, lb_j, positions, bboxes, B, i, j):
                continue
            positions[i] = (nxi, nyi)
            positions[j] = (nxj, nyj)
            locked_elems.add(i)
            locked_elems.add(j)
            applied_pairs.append((i, j))
        else:
            hole_key = (round(nxi, 6), round(nyi, 6))
            if hole_key in used_holes:
                continue
            if any(r_mat[i][u] > 0 or (v >= 0 and r_mat[i][v] > 0) for u, v in applied_pairs):
                continue
            positions[i] = (nxi, nyi)
            locked_elems.add(i)
            used_holes.add(hole_key)
            applied_pairs.append((i, -1))
        applied += 1

    return applied


def run_matrix_updated(
    r_mat,
    initial_positions,
    inner_rect,
    bboxes,
    center_offsets,
    B,
    C,
    fixed_elem,
    metric_name,
    active_nets,
    max_iters=60,
    threads=1,
):
    """
    Главная функция Реализации 2: Матричный обновленный алгоритм.
    Пул процессов создаётся однократно перед основным циклом итераций.
    Последовательность шагов:
      1. Построение матриц R, D и P = R * D.
      2. Параллельный расчёт матричных приращений ΔL_ij (обмены) и ΔL_{i -> g} (свободные узлы сетки C).
      3. Групповой отбор неконфликтующих и несвязанных ходов за итерацию.
      4. Обновление координат и пересчёт матриц D и P до сходимости.
    """
    n = len(r_mat)
    positions = [initial_positions[i] for i in range(n)]
    if n == 0:
        return {}

    mod_nets = [[] for _ in range(n)]
    for code, mods in active_nets.items():
        for m_idx in mods:
            mod_nets[m_idx].append(code)

    is_manhattan = (metric_name == "manhattan")
    movable = sorted(i for i in range(n) if fixed_elem is None or i != fixed_elem)
    if not movable:
        return {i: positions[i] for i in range(n)}

    usable_w = inner_rect[2] - inner_rect[0]
    usable_h = inner_rect[3] - inner_rect[1]
    step_g = max(0.25, C)
    if (usable_w / step_g) * (usable_h / step_g) > 12000:
        step_g = max(step_g, math.sqrt((usable_w * usable_h) / 12000.0))

    static_state = {
        'inner_rect': inner_rect,
        'bboxes': bboxes,
        'center_offsets': center_offsets,
        'B': B,
        'step_g': step_g,
        'r_mat': r_mat,
        'movable_set': set(movable),
        'is_manhattan': is_manhattan,
        'mod_nets': mod_nets,
        'active_nets': active_nets,
    }

    pool = None
    if threads > 1:
        try:
            pool = Pool(processes=threads, initializer=_init_matrix_static_worker, initargs=(static_state,))
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            d_mat = build_distance_matrix(positions, center_offsets, is_manhattan)
            p_mat = compute_weighted_matrix(r_mat, d_mat)

            moves = []
            if pool is not None:
                n_chunks = max(1, threads * 2)
                chunk_size = max(1, (len(movable) + n_chunks - 1) // n_chunks)
                batches = [
                    (movable[s:s + chunk_size], positions, d_mat, p_mat)
                    for s in range(0, len(movable), chunk_size)
                ]
                for part in pool.map(_matrix_grid_worker, batches, chunksize=1):
                    moves.extend(part)
            else:
                _init_matrix_static_worker(static_state)
                moves = _matrix_grid_worker((movable, positions, d_mat, p_mat))

            if not moves:
                break

            applied = apply_matrix_batch_moves(moves, positions, bboxes, inner_rect, B, r_mat)
            if applied == 0:
                break
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return {i: positions[i] for i in range(n)}