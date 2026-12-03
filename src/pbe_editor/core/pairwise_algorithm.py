import math
from multiprocessing import Pool


_W_C = None
_W_D = None
_W_N = 0
_W_M = 0

_GRID_STATE = None


def _init_worker(c, d_mat):
    global _W_C, _W_D, _W_N, _W_M
    _W_C = c
    _W_D = d_mat
    _W_N = len(c)
    _W_M = len(d_mat)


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


def distance(p1, p2, metric_name):
    dx = abs(p1[0] - p2[0])
    dy = abs(p1[1] - p2[1])
    if metric_name == "manhattan":
        return dx + dy
    return math.hypot(dx, dy)


def _node_distances(nodes, metric_name):
    m = len(nodes)
    d = [[0.0] * m for _ in range(m)]
    for i in range(m):
        xi, yi = nodes[i]
        di = d[i]
        for j in range(i + 1, m):
            xj, yj = nodes[j]
            dx = abs(xi - xj)
            dy = abs(yi - yj)
            dist = (dx + dy) if metric_name == "manhattan" else math.hypot(dx, dy)
            di[j] = dist
            d[j][i] = dist
    return d


def _v1_p_rows_task(args):
    start_row, end_row, r = args
    d_mat = _W_D
    m = _W_M
    res = []
    for i in range(start_row, end_row):
        ri = r[i]
        pi = [0.0] * m
        for j in range(m):
            dj = d_mat[j]
            s = 0.0
            for k in range(m):
                s += ri[k] * dj[k]
            pi[j] = s
        res.append((i, pi))
    return res


def _v1_dl_rows_task(args):
    start_row, end_row, assignment, fixed_elem, r, p = args
    d_mat = _W_D
    m = _W_M
    out = []
    for i in range(start_row, end_row):
        if fixed_elem is not None and assignment[i] == fixed_elem:
            continue
        ri = r[i]
        di = d_mat[i]
        pi = p[i]
        pii = pi[i]
        for j in range(i + 1, m):
            if fixed_elem is not None and assignment[j] == fixed_elem:
                continue
            if assignment[i] < 0 and assignment[j] < 0:
                continue
            q_ij = (pi[j] - pii) + (p[j][i] - p[j][j])
            dl_ij = 2.0 * ri[j] * di[j] + q_ij
            if dl_ij < -1e-9:
                out.append((dl_ij, i, j))
    return out


def _compute_p_matrix(r, d_mat, pool, threads):
    m = len(r)
    p = [[0.0] * m for _ in range(m)]
    if pool is not None:
        step = max(1, (m + threads - 1) // threads)
        tasks = [(s, min(m, s + step), r) for s in range(0, m, step)]
        for part in pool.map(_v1_p_rows_task, tasks, chunksize=1):
            for i, row_vals in part:
                p[i] = row_vals
        return p

    for i in range(m):
        ri = r[i]
        pi = p[i]
        for j in range(m):
            dj = d_mat[j]
            s = 0.0
            for k in range(m):
                s += ri[k] * dj[k]
            pi[j] = s
    return p


def _v2_legacy_eval_elem_range(start_idx, end_idx, order, fixed_elem, elem_to_node, assignment, free_nodes, c, d_mat):
    n = len(c)
    moves = []
    for idx_k in range(start_idx, end_idx):
        ei = order[idx_k]
        if fixed_elem is not None and ei == fixed_elem:
            continue
        h = elem_to_node[ei]
        if h < 0:
            continue

        cei = c[ei]
        dh = d_mat[h]
        best_df = 0.0
        best_target = -1

        for idx_m in range(idx_k + 1, n):
            ej = order[idx_m]
            if fixed_elem is not None and ej == fixed_elem:
                continue
            k = elem_to_node[ej]
            if k < 0:
                continue
            cej = c[ej]
            dk = d_mat[k]
            df = 0.0
            for s in range(n):
                if s == ei or s == ej:
                    continue
                ps = elem_to_node[s]
                if ps >= 0:
                    df += (cei[s] - cej[s]) * (dh[ps] - dk[ps])
            if df > best_df + 1e-9:
                best_df = df
                best_target = k

        for u in free_nodes:
            du = d_mat[u]
            df = 0.0
            for s in range(n):
                if s == ei:
                    continue
                ps = elem_to_node[s]
                if ps >= 0:
                    df += cei[s] * (dh[ps] - du[ps])
            if df > best_df + 1e-9:
                best_df = df
                best_target = u

        if best_target != -1:
            moves.append((-best_df, h, best_target, ei, assignment[best_target]))

    return moves


def _v2_legacy_worker_task(args):
    start_idx, end_idx, order, fixed_elem, elem_to_node, assignment, free_nodes = args
    return _v2_legacy_eval_elem_range(
        start_idx, end_idx, order, fixed_elem, elem_to_node, assignment, free_nodes, _W_C, _W_D
    )


def solve_version_1(c, nodes, assignment, fixed_elem, metric_name, max_iters=200, threads=1):
    m = len(nodes)
    d_mat = _node_distances(nodes, metric_name)

    r = [[0.0] * m for _ in range(m)]
    for u in range(m):
        eu = assignment[u]
        if eu < 0:
            continue
        for v in range(u + 1, m):
            ev = assignment[v]
            if ev < 0:
                continue
            val = c[eu][ev]
            r[u][v] = val
            r[v][u] = val

    pool = None
    if threads > 1 and m >= 40:
        try:
            pool = Pool(processes=threads, initializer=_init_worker, initargs=(c, d_mat))
        except Exception:
            pool = None

    try:
        p = _compute_p_matrix(r, d_mat, pool, threads)

        for _ in range(max_iters):
            candidates = []
            if pool is not None:
                step = max(1, (m + threads - 1) // threads)
                tasks = [
                    (s, min(m, s + step), assignment, fixed_elem, r, p)
                    for s in range(0, m, step)
                ]
                try:
                    for part in pool.map(_v1_dl_rows_task, tasks, chunksize=1):
                        candidates.extend(part)
                except Exception:
                    _init_worker(c, d_mat)
                    candidates = _v1_dl_rows_task((0, m, assignment, fixed_elem, r, p))
            else:
                _init_worker(c, d_mat)
                candidates = _v1_dl_rows_task((0, m, assignment, fixed_elem, r, p))

            if not candidates:
                break

            candidates.sort(key=lambda x: (x[0], x[1], x[2]))

            selected = []
            used_nodes = set()
            for dl_ij, i, j in candidates:
                if i in used_nodes or j in used_nodes:
                    continue
                if any(r[i][u] > 0 or r[i][v] > 0 or r[j][u] > 0 or r[j][v] > 0 for u, v in selected):
                    continue
                selected.append((i, j))
                used_nodes.add(i)
                used_nodes.add(j)

            if not selected:
                break

            for i, j in selected:
                assignment[i], assignment[j] = assignment[j], assignment[i]
                for k in range(m):
                    r[i][k], r[j][k] = r[j][k], r[i][k]
                for k in range(m):
                    r[k][i], r[k][j] = r[k][j], r[k][i]

            p = _compute_p_matrix(r, d_mat, pool, threads)
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return assignment


def solve_version_2_legacy(c, nodes, assignment, fixed_elem, metric_name, max_iters=200, threads=1):
    n = len(c)
    m = len(nodes)
    d_mat = _node_distances(nodes, metric_name)

    elem_to_node = [-1] * n
    for u, e in enumerate(assignment):
        if e >= 0:
            elem_to_node[e] = u

    order = sorted(range(n), key=lambda e: (-sum(c[e]), e))

    pool = None
    if threads > 1 and n >= 40:
        try:
            pool = Pool(processes=threads, initializer=_init_worker, initargs=(c, d_mat))
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            free_nodes = [u for u in range(m) if assignment[u] < 0]
            moves = []

            if pool is not None:
                step = max(1, (n + threads - 1) // threads)
                tasks = [
                    (s, min(n, s + step), order, fixed_elem, elem_to_node, assignment, free_nodes)
                    for s in range(0, n, step)
                ]
                try:
                    for part in pool.map(_v2_legacy_worker_task, tasks, chunksize=1):
                        moves.extend(part)
                except Exception:
                    moves = _v2_legacy_eval_elem_range(
                        0, n, order, fixed_elem, elem_to_node, assignment, free_nodes, c, d_mat
                    )
            else:
                moves = _v2_legacy_eval_elem_range(
                    0, n, order, fixed_elem, elem_to_node, assignment, free_nodes, c, d_mat
                )

            if not moves:
                break

            moves.sort(key=lambda x: (x[0], x[1], x[2]))

            used_nodes = set()
            used_elems = set()
            applied = 0
            for _neg_gain, h, k, ei, ej in moves:
                if h in used_nodes or k in used_nodes:
                    continue
                if ei in used_elems or (ej >= 0 and ej in used_elems):
                    continue
                assignment[h] = ej
                assignment[k] = ei
                elem_to_node[ei] = k
                if ej >= 0:
                    elem_to_node[ej] = h
                used_nodes.add(h)
                used_nodes.add(k)
                used_elems.add(ei)
                if ej >= 0:
                    used_elems.add(ej)
                applied += 1

            if applied == 0:
                break
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return assignment


solve_version_2 = solve_version_2_legacy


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


def _eval_grid_element(i, positions, state):
    inner_rect = state['inner_rect']
    bboxes = state['bboxes']
    center_offsets = state['center_offsets']
    B = state['B']
    step_g = state['step_g']
    c = state['c']
    adj = state['adj']
    fixed_elem = state['fixed_elem']
    is_manhattan = state['is_manhattan']
    mod_nets = state['mod_nets']
    active_nets = state['active_nets']
    pads_by_mod = state['pads_by_mod']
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

    for j in range(n):
        if j == i or (fixed_elem is not None and j == fixed_elem):
            continue
        lb_j = bboxes[j]
        ox_j, oy_j = center_offsets[j]
        cur_xj, cur_yj = positions[j]

        new_xi = cur_xj + ox_j - ox_i
        new_yi = cur_yj + oy_j - oy_i
        new_xj = cur_xi + ox_i - ox_j
        new_yj = cur_yi + oy_i - oy_j

        if not _within_inner(new_xi, new_yi, lb_i, inner_rect):
            continue
        if not _within_inner(new_xj, new_yj, lb_j, inner_rect):
            continue
        if _collides_any(new_xi, new_yi, lb_i, positions, bboxes, B, i, j):
            continue
        if _collides_any(new_xj, new_yj, lb_j, positions, bboxes, B, i, j):
            continue
        if (
            new_xi + lb_i[0] < new_xj + lb_j[2] + B - 1e-9
            and new_xi + lb_i[2] > new_xj + lb_j[0] - B + 1e-9
            and new_yi + lb_i[1] < new_yj + lb_j[3] + B - 1e-9
            and new_yi + lb_i[3] > new_yj + lb_j[1] - B + 1e-9
        ):
            continue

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
        return None

    candidates.sort(key=lambda x: -x[0])
    top_candidates = candidates[:10]

    def _nets_wire(net_codes, override_pos):
        total = 0.0
        for code in net_codes:
            pts = []
            for m_idx, pad_num in active_nets[code]:
                lx, ly = pads_by_mod[m_idx][pad_num]
                px, py = override_pos.get(m_idx, positions[m_idx])
                pts.append((px + lx, py + ly))
            total += _mst_wire(pts, is_manhattan)
        return total

    best_exact_gain = 0.0
    best_move = None

    for _fg, j, nxi, nyi, nxj, nyj in top_candidates:
        if j >= 0:
            affected = sorted(set(mod_nets[i]) | set(mod_nets[j]))
            base_w = _nets_wire(affected, {})
            new_w = _nets_wire(affected, {i: (nxi, nyi), j: (nxj, nyj)})
        else:
            affected = mod_nets[i]
            base_w = _nets_wire(affected, {})
            new_w = _nets_wire(affected, {i: (nxi, nyi)})

        gain = base_w - new_w
        if gain > best_exact_gain + 1e-9:
            best_exact_gain = gain
            best_move = (gain, i, j, nxi, nyi, nxj, nyj)

    return best_move


def _grid_worker_batch(args):
    indices, positions = args
    res = []
    for i in indices:
        mv = _eval_grid_element(i, positions, _GRID_STATE)
        if mv is not None:
            res.append(mv)
    return res


def solve_version_2_grid(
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
    pads_by_mod,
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
    for code, pins in active_nets.items():
        seen = set()
        for m_idx, _pad_num in pins:
            if m_idx not in seen:
                seen.add(m_idx)
                mod_nets[m_idx].append(code)

    order = sorted(range(n), key=lambda e: (-sum(c[e]), e))
    movable = [i for i in order if fixed_elem is None or i != fixed_elem]
    if not movable:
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
        'c': c,
        'adj': adj,
        'fixed_elem': fixed_elem,
        'is_manhattan': (metric_name == "manhattan"),
        'mod_nets': mod_nets,
        'active_nets': active_nets,
        'pads_by_mod': pads_by_mod,
    }

    pool = None
    if threads > 1 and len(movable) >= 6:
        try:
            pool = Pool(processes=threads, initializer=_init_grid_worker, initargs=(state,))
        except Exception:
            pool = None

    try:
        for _ in range(max_iters):
            moves = []
            if pool is not None:
                n_chunks = max(1, threads * 2)
                chunk_size = max(1, (len(movable) + n_chunks - 1) // n_chunks)
                batches = [
                    (movable[s:s + chunk_size], positions)
                    for s in range(0, len(movable), chunk_size)
                ]
                try:
                    for part in pool.map(_grid_worker_batch, batches, chunksize=1):
                        moves.extend(part)
                except Exception:
                    _init_grid_worker(state)
                    moves = _grid_worker_batch((movable, positions))
            else:
                _init_grid_worker(state)
                moves = _grid_worker_batch((movable, positions))

            if not moves:
                break

            moves.sort(key=lambda x: (-x[0], x[1], x[2]))

            locked_elems = set()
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
                    lb_j = bboxes[j]
                    if not _within_inner(nxj, nyj, lb_j, inner_rect):
                        continue
                    if _collides_any(nxj, nyj, lb_j, positions, bboxes, B, i, j):
                        continue
                    if (
                        nxi + lb_i[0] < nxj + lb_j[2] + B - 1e-9
                        and nxi + lb_i[2] > nxj + lb_j[0] - B + 1e-9
                        and nyi + lb_i[1] < nyj + lb_j[3] + B - 1e-9
                        and nyi + lb_i[3] > nyj + lb_j[1] - B + 1e-9
                    ):
                        continue
                    positions[i] = (nxi, nyi)
                    positions[j] = (nxj, nyj)
                    locked_elems.add(i)
                    locked_elems.add(j)
                else:
                    positions[i] = (nxi, nyi)
                    locked_elems.add(i)
                applied += 1

            if applied == 0:
                break
    finally:
        if pool is not None:
            pool.terminate()
            pool.join()

    return {i: positions[i] for i in range(n)}