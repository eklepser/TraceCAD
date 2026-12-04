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
from pbe_editor.core.placement.ordered_classic import compute_connectivity_order


_ORDERED_GRID_STATE = None


def _init_ordered_grid_worker(state):
    global _ORDERED_GRID_STATE
    _ORDERED_GRID_STATE = state


def evaluate_ordered_element_moves(i, positions, state, top_k=10):
    """Оценка обменов с соседями и переносов в свободные узлы сетки C для элемента i."""
    inner_rect = state['inner_rect']
    bboxes = state['bboxes']
    center_offsets = state['center_offsets']
    B = state['B']
    step_g = state['step_g']
    r_mat = state['r_mat']
    adj = state['adj']
    movable_set = state['movable_set']
    is_manhattan = state['is_manhattan']
    mod_nets = state['mod_nets']
    active_nets = state['active_nets']
    n = len(positions)

    lb_i = bboxes[i]
    ox_i, oy_i = center_offsets[i]
    cur_xi, cur_yi = positions[i]
    cur_cxi, cur_cyi = cur_xi + ox_i, cur_yi + oy_i
    neighbors_i = adj[i]

    elem_centers = [
        (positions[k][0] + center_offsets[k][0], positions[k][1] + center_offsets[k][1])
        for k in range(n)
    ]

    cur_fast_i = 0.0
    for s, w in neighbors_i:
        scx, scy = elem_centers[s]
        dx = abs(cur_cxi - scx)
        dy = abs(cur_cyi - scy)
        cur_fast_i += w * ((dx + dy) if is_manhattan else math.hypot(dx, dy))

    candidates = []

    # 1. Кандидаты на обмен центрами с соседними корпусами
    for j in find_sector_neighbors(i, movable_set, positions, center_offsets):
        swapped = can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is None:
            continue
        new_xi, new_yi, new_xj, new_yj = swapped
        ox_j, oy_j = center_offsets[j]
        cur_xj, cur_yj = positions[j]

        ncxi, ncyi = new_xi + ox_i, new_yi + oy_i
        ncxj, ncyj = new_xj + ox_j, new_yj + oy_j
        cur_cxj, cur_cyj = cur_xj + ox_j, cur_yj + oy_j

        fast_gain = 0.0
        for s, w in neighbors_i:
            if s == j:
                continue
            scx, scy = elem_centers[s]
            d_old = (abs(cur_cxi - scx) + abs(cur_cyi - scy)) if is_manhattan else math.hypot(cur_cxi - scx, cur_cyi - scy)
            d_new = (abs(ncxi - scx) + abs(ncyi - scy)) if is_manhattan else math.hypot(ncxi - scx, ncyi - scy)
            fast_gain += w * (d_old - d_new)
        for s, w in adj[j]:
            if s == i:
                continue
            scx, scy = elem_centers[s]
            d_old = (abs(cur_cxj - scx) + abs(cur_cyj - scy)) if is_manhattan else math.hypot(cur_cxj - scx, cur_cyj - scy)
            d_new = (abs(ncxj - scx) + abs(ncyj - scy)) if is_manhattan else math.hypot(ncxj - scx, ncyj - scy)
            fast_gain += w * (d_old - d_new)
        wij = r_mat[i][j]
        if wij > 0.0:
            d_old = (abs(cur_cxi - cur_cxj) + abs(cur_cyi - cur_cyj)) if is_manhattan else math.hypot(cur_cxi - cur_cxj, cur_cyi - cur_cyj)
            d_new = (abs(ncxi - ncxj) + abs(ncyi - ncyj)) if is_manhattan else math.hypot(ncxi - ncxj, ncyi - ncyj)
            fast_gain += wij * (d_old - d_new)

        if fast_gain > 1e-9:
            candidates.append((fast_gain, j, new_xi, new_yi, new_xj, new_yj))

    # 2. Кандидаты на перенос в свободные узлы сетки с шагом C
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
            ncxi, ncyi = gx + ox_i, gy + oy_i
            new_fast_i = 0.0
            for s, w in neighbors_i:
                scx, scy = elem_centers[s]
                dx = abs(ncxi - scx)
                dy = abs(ncyi - scy)
                new_fast_i += w * ((dx + dy) if is_manhattan else math.hypot(dx, dy))
            fast_gain = cur_fast_i - new_fast_i
            if fast_gain > 1e-9:
                candidates.append((fast_gain, -1, gx, gy, 0.0, 0.0))

    if not candidates:
        return []

    candidates.sort(key=lambda x: -x[0])
    exact_moves = []
    for _fg, j, nxi, nyi, nxj, nyj in candidates[:top_k]:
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
    return exact_moves[:1]


def _ordered_grid_worker(args):
    indices, positions = args
    out = []
    for i in indices:
        out.extend(evaluate_ordered_element_moves(i, positions, _ORDERED_GRID_STATE))
    return out


def apply_ordered_moves(moves, positions, bboxes, inner_rect, B):
    """Применение лучших непересекающихся ходов в порядке приоритета связности."""
    locked_elems = set()
    used_holes = set()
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
        else:
            hole_key = (round(nxi, 6), round(nyi, 6))
            if hole_key in used_holes:
                continue
            positions[i] = (nxi, nyi)
            locked_elems.add(i)
            used_holes.add(hole_key)
        applied += 1

    return applied


def run_ordered_updated(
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
    Главная функция Реализации 4: Упорядоченный обновленный алгоритм.
    Последовательность шагов:
      1. Упорядочение подвижных элементов по убыванию взвешенной связности Q_i.
      2. Параллельная оценка для каждого элемента обменов с соседями и переносов в узлы сетки C.
      3. Применение найденных улучшающих ходов с контролем зазоров A и B.
      4. Пересчёт порядка связности Q_i до прекращения улучшений.
    """
    n = len(r_mat)
    positions = [initial_positions[i] for i in range(n)]
    if n == 0:
        return {}

    adj = [
        [(j, r_mat[i][j]) for j in range(n) if j != i and r_mat[i][j] > 0.0]
        for i in range(n)
    ]

    mod_nets = [[] for _ in range(n)]
    for code, mods in active_nets.items():
        for m_idx in mods:
            mod_nets[m_idx].append(code)

    is_manhattan = (metric_name == "manhattan")
    raw_movable = [i for i in range(n) if fixed_elem is None or i != fixed_elem]
    if not raw_movable:
        return {i: positions[i] for i in range(n)}

    usable_w = inner_rect[2] - inner_rect[0]
    usable_h = inner_rect[3] - inner_rect[1]
    step_g = max(0.25, C)
    if (usable_w / step_g) * (usable_h / step_g) > 12000:
        step_g = max(step_g, math.sqrt((usable_w * usable_h) / 12000.0))

    state = {
        'inner_rect': inner_rect,
        'bboxes': bboxes,
        'center_offsets': center_offsets,
        'B': B,
        'step_g': step_g,
        'r_mat': r_mat,
        'adj': adj,
        'movable_set': set(raw_movable),
        'is_manhattan': is_manhattan,
        'mod_nets': mod_nets,
        'active_nets': active_nets,
    }

    pool = None
    if threads > 1:
        try:
            pool = Pool(processes=threads, initializer=_init_ordered_grid_worker, initargs=(state,))
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            ordered_movable = compute_connectivity_order(
                raw_movable, positions, center_offsets, r_mat, is_manhattan
            )
            order_rank = {el: idx for idx, el in enumerate(ordered_movable)}

            moves = []
            if pool is not None:
                n_chunks = max(1, threads * 2)
                chunk_size = max(1, (len(ordered_movable) + n_chunks - 1) // n_chunks)
                batches = [
                    (ordered_movable[s:s + chunk_size], positions)
                    for s in range(0, len(ordered_movable), chunk_size)
                ]
                for part in pool.map(_ordered_grid_worker, batches, chunksize=1):
                    moves.extend(part)
            else:
                _init_ordered_grid_worker(state)
                moves = _ordered_grid_worker((ordered_movable, positions))

            if not moves:
                break

            moves.sort(key=lambda x: (order_rank[x[1]], -x[0]))
            applied = apply_ordered_moves(moves, positions, bboxes, inner_rect, B)
            if applied == 0:
                break
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return {i: positions[i] for i in range(n)}