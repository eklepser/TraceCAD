import math
from multiprocessing import Pool


_W_C = None
_W_D = None
_W_N = 0
_W_M = 0


def _init_worker(c, d_mat):
    global _W_C, _W_D, _W_N, _W_M
    _W_C = c
    _W_D = d_mat
    _W_N = len(c)
    _W_M = len(d_mat)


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


def _v2_eval_elem_range(start_idx, end_idx, order, fixed_elem, elem_to_node, assignment, free_nodes, c, d_mat):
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


def _v2_worker_task(args):
    start_idx, end_idx, order, fixed_elem, elem_to_node, assignment, free_nodes = args
    return _v2_eval_elem_range(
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


def solve_version_2(c, nodes, assignment, fixed_elem, metric_name, max_iters=200, threads=1):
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
                    for part in pool.map(_v2_worker_task, tasks, chunksize=1):
                        moves.extend(part)
                except Exception:
                    moves = _v2_eval_elem_range(
                        0, n, order, fixed_elem, elem_to_node, assignment, free_nodes, c, d_mat
                    )
            else:
                moves = _v2_eval_elem_range(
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