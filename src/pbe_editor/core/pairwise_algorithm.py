import math
from multiprocessing import Pool


_GRID_STATE = None


def _init_grid_worker(state):
    global _GRID_STATE
    _GRID_STATE = state


def calc_connectivity_matrix(snapshot):
    n = len(snapshot.modules)
    c = [[0.0] * n for _ in range(n)]
    nets = {}
    for i, mod in enumerate(snapshot.modules):
        for pad_net in mod['pad_nets'].values():
            if pad_net.net_code <= 0 or not pad_net.net_name:
                continue
            nets.setdefault(pad_net.net_code, set()).add(i)
    for mod_set in nets.values():
        m_list = list(mod_set)
        for idx1 in range(len(m_list)):
            for idx2 in range(idx1 + 1, len(m_list)):
                u, v = m_list[idx1], m_list[idx2]
                c[u][v] += 1.0
                c[v][u] += 1.0
    return c


def pick_directive_element(bboxes, c, mode):
    if mode == "none":
        return None
    n = len(bboxes)
    if n == 0:
        return None
    if mode == "largest":
        return max(
            range(n),
            key=lambda i: ((bboxes[i][2] - bboxes[i][0]) * (bboxes[i][3] - bboxes[i][1]), -i),
        )
    return max(range(n), key=lambda i: (sum(c[i]), -i))


def _mst_wire(points, is_manhattan):
    m = len(points)
    if m < 2:
        return 0.0
    in_tree = [False] * m
    min_d = [float('inf')] * m
    min_d[0] = 0.0
    total = 0.0
    for _ in range(m):
        best = -1
        best_d = float('inf')
        for idx in range(m):
            if not in_tree[idx] and min_d[idx] < best_d:
                best_d = min_d[idx]
                best = idx
        if best == -1:
            break
        in_tree[best] = True
        total += best_d
        bx, by = points[best]
        for idx in range(m):
            if in_tree[idx]:
                continue
            ix, iy = points[idx]
            dx = abs(ix - bx)
            dy = abs(iy - by)
            d = (dx + dy) if is_manhattan else math.hypot(dx, dy)
            if d < min_d[idx]:
                min_d[idx] = d
    return total


def _within_inner(gx, gy, lb, inner_rect):
    return (
        gx + lb[0] >= inner_rect[0] - 1e-9
        and gy + lb[1] >= inner_rect[1] - 1e-9
        and gx + lb[2] <= inner_rect[2] + 1e-9
        and gy + lb[3] <= inner_rect[3] + 1e-9
    )


def _collides_any(gx, gy, lb, positions, bboxes, B, ex1, ex2=-1):
    x0 = gx + lb[0]
    y0 = gy + lb[1]
    x1 = gx + lb[2]
    y1 = gy + lb[3]
    for j, (px, py) in enumerate(positions):
        if j == ex1 or j == ex2:
            continue
        olb = bboxes[j]
        if (
            x0 < px + olb[2] + B - 1e-9
            and x1 > px + olb[0] - B + 1e-9
            and y0 < py + olb[3] + B - 1e-9
            and y1 > py + olb[1] - B + 1e-9
        ):
            return True
    return False


def _boxes_overlap(xi, yi, lbi, xj, yj, lbj, B):
    return (
        xi + lbi[0] < xj + lbj[2] + B - 1e-9
        and xi + lbi[2] > xj + lbj[0] - B + 1e-9
        and yi + lbi[1] < yj + lbj[3] + B - 1e-9
        and yi + lbi[3] > yj + lbj[1] - B + 1e-9
    )


def _can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B):
    lb_i = bboxes[i]
    lb_j = bboxes[j]
    ox_i, oy_i = center_offsets[i]
    ox_j, oy_j = center_offsets[j]
    cur_xi, cur_yi = positions[i]
    cur_xj, cur_yj = positions[j]

    new_xi = cur_xj + ox_j - ox_i
    new_yi = cur_yj + oy_j - oy_i
    new_xj = cur_xi + ox_i - ox_j
    new_yj = cur_yi + oy_i - oy_j

    if not _within_inner(new_xi, new_yi, lb_i, inner_rect):
        return None
    if not _within_inner(new_xj, new_yj, lb_j, inner_rect):
        return None
    if _boxes_overlap(new_xi, new_yi, lb_i, new_xj, new_yj, lb_j, B):
        return None
    if _collides_any(new_xi, new_yi, lb_i, positions, bboxes, B, i, j):
        return None
    if _collides_any(new_xj, new_yj, lb_j, positions, bboxes, B, i, j):
        return None
    return (new_xi, new_yi, new_xj, new_yj)


def _center_nets_wire(net_codes, positions, center_offsets, active_nets, is_manhattan, override=None):
    total = 0.0
    for code in net_codes:
        pts = []
        for m_idx in active_nets[code]:
            if override is not None and m_idx in override:
                px, py = override[m_idx]
            else:
                px, py = positions[m_idx]
            ox, oy = center_offsets[m_idx]
            pts.append((px + ox, py + oy))
        total += _mst_wire(pts, is_manhattan)
    return total


def _swap_exact_gain(i, j, new_pos_tuple, positions, center_offsets, mod_nets, active_nets, is_manhattan):
    nxi, nyi, nxj, nyj = new_pos_tuple
    affected = sorted(set(mod_nets[i]) | set(mod_nets[j]))
    if not affected:
        return 0.0
    before = _center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
    after = _center_nets_wire(
        affected,
        positions,
        center_offsets,
        active_nets,
        is_manhattan,
        override={i: (nxi, nyi), j: (nxj, nyj)},
    )
    return before - after


def _find_sector_neighbors(i, movable_set, positions, center_offsets):
    cx = positions[i][0] + center_offsets[i][0]
    cy = positions[i][1] + center_offsets[i][1]
    candidates = []
    for j in movable_set:
        if j == i:
            continue
        jx = positions[j][0] + center_offsets[j][0]
        jy = positions[j][1] + center_offsets[j][1]
        dx, dy = jx - cx, jy - cy
        if abs(dx) < 1e-9 and abs(dy) < 1e-9:
            continue
        dist = math.hypot(dx, dy)
        angle = math.atan2(dy, dx)
        sector = int(math.floor((angle + math.pi) / (math.pi / 4.0))) % 8
        candidates.append((dist, sector, j))
    if not candidates:
        return []
    sector_best = {}
    for dist, sector, j in candidates:
        if sector not in sector_best or dist < sector_best[sector][0]:
            sector_best[sector] = (dist, j)
    res = {j for _d, j in sector_best.values()}
    candidates.sort()
    for _d, _s, j in candidates[:4]:
        res.add(j)
    return sorted(res)


def _element_weighted_order(movable, positions, center_offsets, c, is_manhattan):
    scores = []
    for i in movable:
        cxi = positions[i][0] + center_offsets[i][0]
        cyi = positions[i][1] + center_offsets[i][1]
        total = 0.0
        for j in movable:
            if j == i or c[i][j] == 0.0:
                continue
            cxj = positions[j][0] + center_offsets[j][0]
            cyj = positions[j][1] + center_offsets[j][1]
            d = (abs(cxi - cxj) + abs(cyi - cyj)) if is_manhattan else math.hypot(cxi - cxj, cyi - cyj)
            total += c[i][j] * d
        scores.append((i, total))
    scores.sort(key=lambda t: (-t[1], t[0]))
    return [i for i, _ in scores]


def _classic_batch_task(args):
    pair_slice, positions, bboxes, center_offsets, inner_rect, B, mod_nets, active_nets, is_manhattan = args
    out = []
    for i, j in pair_slice:
        swapped = _can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is None:
            continue
        gain = _swap_exact_gain(
            i, j, swapped, positions, center_offsets, mod_nets, active_nets, is_manhattan
        )
        if gain > 1e-9:
            out.append((gain, i, j, swapped))
    return out


# 1. Матричный классический (групповой батчевый обмен пар центров корпусов)
def solve_matrix_classic(
    c,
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
    n = len(c)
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

    pool = None
    if threads > 1 and len(all_pairs) >= 120:
        try:
            pool = Pool(processes=threads)
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            candidates = []
            if pool is not None:
                step = max(1, (len(all_pairs) + threads * 2 - 1) // (threads * 2))
                tasks = [
                    (
                        all_pairs[s:s + step],
                        positions,
                        bboxes,
                        center_offsets,
                        inner_rect,
                        B,
                        mod_nets,
                        active_nets,
                        is_manhattan,
                    )
                    for s in range(0, len(all_pairs), step)
                ]
                try:
                    for part in pool.map(_classic_batch_task, tasks, chunksize=1):
                        candidates.extend(part)
                except Exception:
                    candidates = _classic_batch_task(
                        (all_pairs, positions, bboxes, center_offsets, inner_rect, B, mod_nets, active_nets, is_manhattan)
                    )
            else:
                candidates = _classic_batch_task(
                    (all_pairs, positions, bboxes, center_offsets, inner_rect, B, mod_nets, active_nets, is_manhattan)
                )

            if not candidates:
                break

            candidates.sort(key=lambda t: (-t[0], t[1], t[2]))
            used = set()
            applied = 0
            for _gain, i, j, _swapped in candidates:
                if i in used or j in used:
                    continue
                swapped_now = _can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
                if swapped_now is None:
                    continue
                gain_now = _swap_exact_gain(
                    i, j, swapped_now, positions, center_offsets, mod_nets, active_nets, is_manhattan
                )
                if gain_now <= 1e-9:
                    continue
                nxi, nyi, nxj, nyj = swapped_now
                positions[i] = (nxi, nyi)
                positions[j] = (nxj, nyj)
                used.add(i)
                used.add(j)
                applied += 1

            if applied == 0:
                break
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return {i: positions[i] for i in range(n)}


# 3. Упорядоченный классический (обход в порядке убывания связности, обмен центров с соседями)
def solve_ordered_classic(
    c,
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
    n = len(c)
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
    order = _element_weighted_order(movable, positions, center_offsets, c, is_manhattan)

    for _ in range(max_iters):
        improved = False
        for i in order:
            best_gain = 1e-9
            best_j = None
            best_swap = None
            for j in _find_sector_neighbors(i, movable_set, positions, center_offsets):
                swapped = _can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
                if swapped is None:
                    continue
                gain = _swap_exact_gain(
                    i, j, swapped, positions, center_offsets, mod_nets, active_nets, is_manhattan
                )
                if gain > best_gain:
                    best_gain = gain
                    best_j = j
                    best_swap = swapped
            if best_j is not None and best_swap is not None:
                nxi, nyi, nxj, nyj = best_swap
                positions[i] = (nxi, nyi)
                positions[best_j] = (nxj, nyj)
                improved = True
                order = _element_weighted_order(movable, positions, center_offsets, c, is_manhattan)
                break
        if not improved:
            break

    return {i: positions[i] for i in range(n)}


def _eval_grid_candidates_for_element(i, positions, state, top_k=10):
    inner_rect = state['inner_rect']
    bboxes = state['bboxes']
    center_offsets = state['center_offsets']
    B = state['B']
    step_g = state['step_g']
    c = state['c']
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

    for j in _find_sector_neighbors(i, movable_set, positions, center_offsets):
        swapped = _can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B)
        if swapped is None:
            continue
        new_xi, new_yi, new_xj, new_yj = swapped
        lb_j = bboxes[j]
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
        wij = c[i][j]
        if wij > 0.0:
            d_old = (abs(cur_cxi - cur_cxj) + abs(cur_cyi - cur_cyj)) if is_manhattan else math.hypot(cur_cxi - cur_cxj, cur_cyi - cur_cyj)
            d_new = (abs(ncxi - ncxj) + abs(ncyi - ncyj)) if is_manhattan else math.hypot(ncxi - ncxj, ncyi - ncyj)
            fast_gain += wij * (d_old - d_new)

        if fast_gain > 1e-9:
            candidates.append((fast_gain, j, new_xi, new_yi, new_xj, new_yj))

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
            if _collides_any(gx, gy, lb_i, positions, bboxes, B, i):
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
    top_candidates = candidates[:top_k]

    exact_moves = []
    for _fg, j, nxi, nyi, nxj, nyj in top_candidates:
        if j >= 0:
            affected = sorted(set(mod_nets[i]) | set(mod_nets[j]))
            base_w = _center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
            new_w = _center_nets_wire(
                affected, positions, center_offsets, active_nets, is_manhattan,
                override={i: (nxi, nyi), j: (nxj, nyj)},
            )
        else:
            affected = mod_nets[i]
            base_w = _center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
            new_w = _center_nets_wire(
                affected, positions, center_offsets, active_nets, is_manhattan,
                override={i: (nxi, nyi)},
            )

        gain = base_w - new_w
        if gain > 1e-9:
            exact_moves.append((gain, i, j, nxi, nyi, nxj, nyj))

    exact_moves.sort(key=lambda x: (-x[0], x[1], x[2]))
    return exact_moves


def _grid_worker_batch(args):
    indices, positions, all_candidates = args
    res = []
    for i in indices:
        mvs = _eval_grid_candidates_for_element(i, positions, _GRID_STATE)
        if mvs:
            if all_candidates:
                res.extend(mvs[:3])
            else:
                res.append(mvs[0])
    return res


def _run_grid_solver(
    c,
    initial_positions,
    inner_rect,
    bboxes,
    center_offsets,
    B,
    C,
    fixed_elem,
    metric_name,
    active_nets,
    matrix_batch_mode=False,
    max_iters=60,
    threads=1,
):
    n = len(c)
    positions = [initial_positions[i] for i in range(n)]
    if n == 0:
        return {}

    adj = [
        [(j, c[i][j]) for j in range(n) if j != i and c[i][j] > 0.0]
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

    if matrix_batch_mode:
        movable = sorted(raw_movable)
    else:
        movable = _element_weighted_order(raw_movable, positions, center_offsets, c, is_manhattan)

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
        'c': c,
        'adj': adj,
        'movable_set': set(raw_movable),
        'is_manhattan': is_manhattan,
        'mod_nets': mod_nets,
        'active_nets': active_nets,
    }

    pool = None
    if threads > 1 and len(movable) >= 6:
        try:
            pool = Pool(processes=threads, initializer=_init_grid_worker, initargs=(state,))
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            if not matrix_batch_mode:
                movable = _element_weighted_order(raw_movable, positions, center_offsets, c, is_manhattan)

            moves = []
            if pool is not None:
                n_chunks = max(1, threads * 2)
                chunk_size = max(1, (len(movable) + n_chunks - 1) // n_chunks)
                batches = [
                    (movable[s:s + chunk_size], positions, matrix_batch_mode)
                    for s in range(0, len(movable), chunk_size)
                ]
                try:
                    for part in pool.map(_grid_worker_batch, batches, chunksize=1):
                        moves.extend(part)
                except Exception:
                    _init_grid_worker(state)
                    moves = _grid_worker_batch((movable, positions, matrix_batch_mode))
            else:
                _init_grid_worker(state)
                moves = _grid_worker_batch((movable, positions, matrix_batch_mode))

            if not moves:
                break

            moves.sort(key=lambda x: (-x[0], x[1], x[2]))

            locked_elems = set()
            used_holes = set()
            applied_pairs = []
            applied = 0
            for _gain, i, j, nxi, nyi, nxj, nyj in moves:
                if i in locked_elems or (j >= 0 and j in locked_elems):
                    continue
                lb_i = bboxes[i]
                if not _within_inner(nxi, nyi, lb_i, inner_rect):
                    continue
                if _collides_any(nxi, nyi, lb_i, positions, bboxes, B, i, j):
                    continue
                if j >= 0:
                    if matrix_batch_mode and any(
                        c[i][u] > 0 or (v >= 0 and c[i][v] > 0) or c[j][u] > 0 or (v >= 0 and c[j][v] > 0)
                        for u, v in applied_pairs
                    ):
                        continue
                    lb_j = bboxes[j]
                    if not _within_inner(nxj, nyj, lb_j, inner_rect):
                        continue
                    if _boxes_overlap(nxi, nyi, lb_i, nxj, nyj, lb_j, B):
                        continue
                    if _collides_any(nxj, nyj, lb_j, positions, bboxes, B, i, j):
                        continue
                    positions[i] = (nxi, nyi)
                    positions[j] = (nxj, nyj)
                    locked_elems.add(i)
                    locked_elems.add(j)
                    if matrix_batch_mode:
                        applied_pairs.append((i, j))
                else:
                    hole_key = (round(nxi, 6), round(nyi, 6))
                    if hole_key in used_holes:
                        continue
                    if matrix_batch_mode and any(
                        c[i][u] > 0 or (v >= 0 and c[i][v] > 0)
                        for u, v in applied_pairs
                    ):
                        continue
                    positions[i] = (nxi, nyi)
                    locked_elems.add(i)
                    used_holes.add(hole_key)
                    if matrix_batch_mode:
                        applied_pairs.append((i, -1))
                applied += 1

            if applied == 0:
                break
            if matrix_batch_mode:
                applied_pairs = []
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return {i: positions[i] for i in range(n)}


# 2. Матричный обновленный
def solve_matrix_updated(
    c,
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
    return _run_grid_solver(
        c=c,
        initial_positions=initial_positions,
        inner_rect=inner_rect,
        bboxes=bboxes,
        center_offsets=center_offsets,
        B=B,
        C=C,
        fixed_elem=fixed_elem,
        metric_name=metric_name,
        active_nets=active_nets,
        matrix_batch_mode=True,
        max_iters=max_iters,
        threads=threads,
    )


# 4. Упорядоченный обновленный
def solve_ordered_updated(
    c,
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
    return _run_grid_solver(
        c=c,
        initial_positions=initial_positions,
        inner_rect=inner_rect,
        bboxes=bboxes,
        center_offsets=center_offsets,
        B=B,
        C=C,
        fixed_elem=fixed_elem,
        metric_name=metric_name,
        active_nets=active_nets,
        matrix_batch_mode=False,
        max_iters=max_iters,
        threads=threads,
    )