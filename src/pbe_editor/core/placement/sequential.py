import math
import time
from dataclasses import dataclass
from enum import Enum
from multiprocessing import Pool

from pbe_editor.core.placement.common import (
    BoardSnapshot,
    Metric,
    OptimizationMode,
    mst_length,
    rotate_offset,
)


class DirectiveMode(Enum):
    LARGEST = "largest"
    MOST_CONNECTED = "most_connected"


class DirectivePosition(Enum):
    CENTER = "center"
    TOP_LEFT = "top_left"
    BOTTOM_LEFT = "bottom_left"


class JMethod(Enum):
    M_331 = "3.3.1"
    M_333 = "3.3.3"
    M_335 = "3.3.5"
    M_336 = "3.3.6"


@dataclass
class PlacementParams:
    A: float = 2.0
    B: float = 2.0
    C: float = 1.25
    metric: Metric = Metric.EUCLIDEAN
    j_method: JMethod = JMethod.M_335
    directive_mode: DirectiveMode = DirectiveMode.LARGEST
    directive_position: DirectivePosition = DirectivePosition.CENTER
    threads: int = 1
    optimization_mode: OptimizationMode = OptimizationMode.D_C2


@dataclass
class PlacementResult:
    positions: dict[int, tuple[float, float]]
    time_seconds: float
    num_footprints: int
    num_connections: int
    wire_euclidean: float
    wire_manhattan: float
    directive_ref: str = ""
    threads_used: int = 1
    board_width: float = 0.0
    board_length: float = 0.0
    seq_wire_euclidean: float = 0.0
    seq_wire_manhattan: float = 0.0
    seq_time_seconds: float = 0.0
    opt_time_seconds: float = 0.0


def calc_J_331(c_331, i, placed):
    best = 0.0
    for j in placed:
        w = c_331[i][j]
        if w > best:
            best = w
    return best


def calc_J_333(c, i, placed):
    s = 0.0
    for j in placed:
        s += c[i][j]
    return s


def calc_J_335(c, i, placed, unplaced):
    placed_sum = 0.0
    unplaced_sum = 0.0
    ci = c[i]
    for j in placed:
        placed_sum += ci[j]
    for j in unplaced:
        if j != i:
            unplaced_sum += ci[j]
    return placed_sum - unplaced_sum


def calc_J_336(c, i, placed, unplaced, n):
    placed_sum = 0.0
    total_sum = 0.0
    ci = c[i]
    for j in range(n):
        if j == i:
            continue
        total_sum += ci[j]
        if j in placed:
            placed_sum += ci[j]
    return (placed_sum / total_sum) if total_sum > 0 else 0.0


def calc_J(c, c_331, j_method, i, placed, unplaced, n):
    if j_method == JMethod.M_331:
        return calc_J_331(c_331, i, placed)
    if j_method == JMethod.M_333:
        return calc_J_333(c, i, placed)
    if j_method == JMethod.M_335:
        return calc_J_335(c, i, placed, unplaced)
    if j_method == JMethod.M_336:
        return calc_J_336(c, i, placed, unplaced, n)
    return 0.0


def pick_next_element(c, c_331, j_method, unplaced, placed, n):
    if not unplaced:
        return None, 0.0
    scores = {i: calc_J(c, c_331, j_method, i, placed, unplaced, n) for i in unplaced}
    best_i = max(scores, key=lambda x: (scores[x], -x))
    return best_i, scores[best_i]


def pick_best_position(pi, placed_positions, metric):
    gx, gy = pi
    total = 0.0
    if metric == "manhattan":
        for jx, jy, w in placed_positions:
            if w == 0:
                continue
            total += w * (abs(gx - jx) + abs(gy - jy))
    else:
        for jx, jy, w in placed_positions:
            if w == 0:
                continue
            dx = gx - jx
            dy = gy - jy
            total += w * (dx * dx + dy * dy) ** 0.5
    return total


def choose_best_candidate(element_index, candidates, placed_positions, metric):
    best_pos = None
    best_f = float("inf")
    for pi in candidates:
        f = pick_best_position(pi, placed_positions, metric)
        if f < best_f or (f == best_f and (best_pos is None or pi < best_pos)):
            best_f = f
            best_pos = pi
    return best_pos, best_f


def _is_power_net(name):
    if not name:
        return False
    up = name.upper()
    for prefix in ("GND", "VCC", "VDD", "VSS", "AGND", "DGND",
                   "+5V", "+3V3", "+3.3V", "+12V", "-5V", "-12V"):
        if up.startswith(prefix):
            return True
    return False


def compute_omega(snapshot):
    n = len(snapshot.modules)
    if n <= 1:
        return {}
    nets_modules = {}
    net_names = {}
    for i, mod in enumerate(snapshot.modules):
        for pad_net in mod['pad_nets'].values():
            if pad_net.net_code > 0:
                nets_modules.setdefault(pad_net.net_code, set()).add(i)
                net_names[pad_net.net_code] = pad_net.net_name
    omega = {}
    for code, mods in nets_modules.items():
        if _is_power_net(net_names.get(code, "")):
            omega[code] = 0.3
        else:
            omega[code] = 1.0 - len(mods) / n
    return omega


def compute_connectivity_matrix(snapshot, lmbda=2):
    n = len(snapshot.modules)
    omega = compute_omega(snapshot)
    nets_by_mod = [set() for _ in range(n)]
    for i, mod in enumerate(snapshot.modules):
        for pad_net in mod['pad_nets'].values():
            if pad_net.net_code > 0:
                nets_by_mod[i].add(pad_net.net_code)
    net_sizes = {}
    for nets in nets_by_mod:
        for net in nets:
            net_sizes[net] = net_sizes.get(net, 0) + 1
    c = [[0.0] * n for _ in range(n)]
    c_331 = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            common = nets_by_mod[i] & nets_by_mod[j]
            if common:
                c[i][j] = c[j][i] = float(len(common))
                c_331[i][j] = c_331[j][i] = sum(
                    ((net_sizes[code] + lmbda) / net_sizes[code]) * omega.get(code, 1.0)
                    for code in common
                )
    return c, c_331


def pick_directive_element(bboxes, c, mode, directive_position=None):
    scores = []
    for i in range(len(bboxes)):
        if mode == "largest":
            lb = bboxes[i]
            score = (lb[2] - lb[0]) * (lb[3] - lb[1])
        else:
            score = sum(c[i])
        scores.append((i, score))
    scores.sort(key=lambda x: x[1], reverse=True)
    return scores[0][0]


def _J_task(args):
    c, c_331, jm, i, placed, unplaced, n = args
    return i, calc_J(c, c_331, jm, i, placed, unplaced, n)


def _F_task(args):
    conn_row, candidates, offset, placed_positions, metric_name = args
    ox, oy = offset
    return [
        (gx, gy, pick_best_position((gx + ox, gy + oy), placed_positions, metric_name))
        for gx, gy in candidates
    ]


class SequentialPlacer:
    def __init__(self, snapshot, params):
        self.snap = snapshot
        self.p = params
        self.n = len(snapshot.modules)

        self.edge_rect = snapshot.edge_rect
        self.inner_rect = (
            self.edge_rect[0] + params.A,
            self.edge_rect[1] + params.A,
            self.edge_rect[2] - params.A,
            self.edge_rect[3] - params.A,
        )
        if self.inner_rect[0] >= self.inner_rect[2] or self.inner_rect[1] >= self.inner_rect[3]:
            raise ValueError("Параметр A слишком велик для данной платы.")

        self.bboxes = [m['bbox'] for m in snapshot.modules]
        self.center_offsets = [m['center_offset'] for m in snapshot.modules]
        self.positions = {}
        self.placed = set()
        self.unplaced = set(range(self.n))

        self.c, self.c_331 = compute_connectivity_matrix(snapshot)

        self._pool = None
        self.threads_used = 1
        if params.threads > 1:
            try:
                self._pool = Pool(processes=params.threads)
                self.threads_used = params.threads
            except Exception:
                self._pool = None
                self.threads_used = 1

    def _shutdown_pool(self):
        if self._pool is not None:
            self._pool.terminate()
            self._pool.join()
            self._pool = None

    def _pick_directive(self):
        mode = "largest" if self.p.directive_mode == DirectiveMode.LARGEST else "most_connected"
        return pick_directive_element(self.bboxes, self.c, mode, self.p.directive_position.value)

    def _get_directive_pos(self, i):
        lb = self.bboxes[i]
        if self.p.directive_position == DirectivePosition.CENTER:
            cx = (self.edge_rect[0] + self.edge_rect[2]) / 2.0
            cy = (self.edge_rect[1] + self.edge_rect[3]) / 2.0
            return (cx - (lb[0] + lb[2]) / 2, cy - (lb[1] + lb[3]) / 2)
        if self.p.directive_position == DirectivePosition.TOP_LEFT:
            return (self.inner_rect[0] - lb[0], self.inner_rect[1] - lb[1])
        return (self.inner_rect[0] - lb[0], self.inner_rect[3] - lb[3])

    def _snap_to_grid(self, i, gx, gy):
        lb = self.bboxes[i]
        g = self.p.C
        ix_lo = math.ceil((self.inner_rect[0] - lb[0]) / g - 1e-9)
        ix_hi = math.floor((self.inner_rect[2] - lb[2]) / g + 1e-9)
        iy_lo = math.ceil((self.inner_rect[1] - lb[1]) / g - 1e-9)
        iy_hi = math.floor((self.inner_rect[3] - lb[3]) / g + 1e-9)
        if ix_lo > ix_hi or iy_lo > iy_hi:
            return None
        ix = max(ix_lo, min(ix_hi, round(gx / g)))
        iy = max(iy_lo, min(iy_hi, round(gy / g)))
        return (ix * g, iy * g)

    def _get_box(self, i, gx, gy):
        lb = self.bboxes[i]
        return (gx + lb[0], gy + lb[1], gx + lb[2], gy + lb[3])

    def _collides(self, box, exclude):
        for j in self.placed:
            if j == exclude:
                continue
            ob = self._get_box(j, *self.positions[j])
            if (box[0] < ob[2] + self.p.B and box[2] > ob[0] - self.p.B and
                    box[1] < ob[3] + self.p.B and box[3] > ob[1] - self.p.B):
                return True
        return False

    def _within_board(self, box):
        return (box[0] >= self.inner_rect[0] - 1e-9 and box[1] >= self.inner_rect[1] - 1e-9 and
                box[2] <= self.inner_rect[2] + 1e-9 and box[3] <= self.inner_rect[3] + 1e-9)

    def _get_candidates(self, i):
        if not self.placed:
            pos = self._snap_to_grid(i, *self._get_directive_pos(i))
            return [pos] if pos else []
        g = self.p.C
        candidates = []
        ix_range = range(int(math.ceil(self.inner_rect[0] / g)), int(math.floor(self.inner_rect[2] / g)) + 1)
        iy_range = range(int(math.ceil(self.inner_rect[1] / g)), int(math.floor(self.inner_rect[3] / g)) + 1)
        for ix in ix_range:
            for iy in iy_range:
                gx, gy = ix * g, iy * g
                box = self._get_box(i, gx, gy)
                if self._within_board(box) and not self._collides(box, i):
                    candidates.append((gx, gy))
        return candidates

    def _get_placed_positions(self, conn_row):
        result = []
        for j in self.placed:
            px, py = self.positions[j]
            ox, oy = self.center_offsets[j]
            result.append((px + ox, py + oy, conn_row[j]))
        return result

    def _compute_J_scores(self):
        items = list(self.unplaced)
        if not items:
            return {}
        jm = self.p.j_method.value
        if self._pool is None:
            return {i: calc_J(self.c, self.c_331, jm, i, self.placed, self.unplaced, self.n) for i in items}
        jobs = [(self.c, self.c_331, jm, i, self.placed, self.unplaced, self.n) for i in items]
        chunk = max(1, len(jobs) // (self.threads_used * 4))
        return dict(self._pool.map(_J_task, jobs, chunksize=chunk))

    def _compute_F_scores(self, best_i, cands):
        if not cands:
            return []
        conn = self.c_331 if self.p.j_method == JMethod.M_331 else self.c
        conn_row = conn[best_i]
        placed_positions = self._get_placed_positions(conn_row)
        metric_name = "manhattan" if self.p.metric == Metric.MANHATTAN else "euclidean"
        offset = self.center_offsets[best_i]
        ox, oy = offset
        if self._pool is None:
            return [
                ((gx, gy), pick_best_position((gx + ox, gy + oy), placed_positions, metric_name))
                for gx, gy in cands
            ]
        n_chunks = self.threads_used * 4
        chunk_size = max(1, (len(cands) + n_chunks - 1) // n_chunks)
        chunks = [cands[k:k + chunk_size] for k in range(0, len(cands), chunk_size)]
        jobs = [(conn_row, ch, offset, placed_positions, metric_name) for ch in chunks]
        out = []
        for ch in self._pool.map(_F_task, jobs, chunksize=1):
            for gx, gy, v in ch:
                out.append(((gx, gy), v))
        return out

    def _get_pad_abs(self, i, pad_num):
        mod = self.snap.modules[i]
        lx, ly = mod['pads'][pad_num]
        if i in self.positions:
            gx, gy = self.positions[i]
            return (gx + lx, gy + ly)
        rx, ry = rotate_offset(lx, ly, mod.get('angle', 0.0))
        return (mod['x'] + rx, mod['y'] + ry)

    def _calc_total_wire(self, is_manhattan: bool):
        total = 0.0
        for pins in self._get_net_pins().values():
            if len(pins) >= 2:
                pts = [self._get_pad_abs(i, pad_num) for _, pad_num, i in pins]
                total += mst_length(pts, is_manhattan)
        return total

    def _get_net_pins(self):
        nets = {}
        for i, mod in enumerate(self.snap.modules):
            pads = mod['pads']
            for pad_num, pad_net in mod['pad_nets'].items():
                if pad_net.net_code <= 0 or not pad_net.net_name or pad_num not in pads:
                    continue
                nets.setdefault(pad_net.net_code, []).append((mod['reference'], pad_num, i))
        for code in nets:
            nets[code].sort(key=lambda x: (x[0], x[1]))
        return nets

    def _opt_step(self):
        if self.p.optimization_mode == OptimizationMode.D_C:
            return self.p.C
        if self.p.optimization_mode == OptimizationMode.D_C2:
            return self.p.C / 2.0
        if self.p.optimization_mode == OptimizationMode.D_C4:
            return self.p.C / 4.0
        return 0.0

    def _run_extra_optimization(self):
        d = self._opt_step()
        if d <= 0:
            return
        net_pins = self._get_net_pins()
        active_nets = {code: pins for code, pins in net_pins.items() if len(pins) >= 2}
        if not active_nets:
            return

        is_man = (self.p.metric == Metric.MANHATTAN)
        mod_nets = [[] for _ in range(self.n)]
        net_lengths = {}
        for code, pins in active_nets.items():
            pts = [self._get_pad_abs(m_idx, pad_num) for _, pad_num, m_idx in pins]
            net_lengths[code] = mst_length(pts, is_man)
            seen = set()
            for _, _, m_idx in pins:
                if m_idx not in seen:
                    seen.add(m_idx)
                    mod_nets[m_idx].append(code)

        directions = ((d, 0.0), (-d, 0.0), (0.0, d), (0.0, -d))
        for _ in range(500):
            improved = False
            for i in range(self.n):
                incident = mod_nets[i]
                if not incident:
                    continue
                cur_x, cur_y = self.positions[i]
                cur_sub = sum(net_lengths[code] for code in incident)
                for dx, dy in directions:
                    while True:
                        nx = round((cur_x + dx) / d) * d
                        ny = round((cur_y + dy) / d) * d
                        box = self._get_box(i, nx, ny)
                        if not self._within_board(box) or self._collides(box, i):
                            break
                        self.positions[i] = (nx, ny)
                        cand_lens = {}
                        cand_sub = 0.0
                        for code in incident:
                            pts = [self._get_pad_abs(m_idx, pad_num) for _, pad_num, m_idx in active_nets[code]]
                            nl = mst_length(pts, is_man)
                            cand_lens[code] = nl
                            cand_sub += nl
                        if cand_sub < cur_sub - 1e-9:
                            cur_x, cur_y = nx, ny
                            cur_sub = cand_sub
                            for code, nl in cand_lens.items():
                                net_lengths[code] = nl
                            improved = True
                        else:
                            self.positions[i] = (cur_x, cur_y)
                            break
            if not improved:
                break

    def run(self):
        board_width = self.edge_rect[2] - self.edge_rect[0]
        board_length = self.edge_rect[3] - self.edge_rect[1]
        if self.n == 0:
            return PlacementResult(
                {}, 0.0, 0, 0, 0.0, 0.0, "", self.threads_used,
                board_width, board_length, 0.0, 0.0, 0.0, 0.0,
            )
        try:
            seq_start = time.perf_counter()
            idx = self._pick_directive()
            pos = self._snap_to_grid(idx, *self._get_directive_pos(idx))
            if pos is None:
                ref = self.snap.modules[idx]['reference']
                raise RuntimeError(f"Корпус {ref} не помещается на плату.")
            self.positions[idx] = pos
            self.placed.add(idx)
            self.unplaced.discard(idx)

            while self.unplaced:
                j_scores = self._compute_J_scores()
                best_i = max(j_scores, key=lambda x: (j_scores[x], -x))
                cands = self._get_candidates(best_i)
                if not cands:
                    ref = self.snap.modules[best_i]['reference']
                    raise RuntimeError(f"Корпус {ref} не помещается на плату с заданными зазорами.")
                f_scores = self._compute_F_scores(best_i, cands)
                best_pos = min(f_scores, key=lambda x: (x[1], x[0][1], x[0][0]))[0]
                self.positions[best_i] = best_pos
                self.placed.add(best_i)
                self.unplaced.discard(best_i)

            seq_duration = time.perf_counter() - seq_start
            seq_w_euc = self._calc_total_wire(False)
            seq_w_man = self._calc_total_wire(True)

            if self.p.optimization_mode != OptimizationMode.NONE:
                opt_start = time.perf_counter()
                self._run_extra_optimization()
                opt_duration = time.perf_counter() - opt_start
                w_euc = self._calc_total_wire(False)
                w_man = self._calc_total_wire(True)
            else:
                opt_duration = 0.0
                w_euc = seq_w_euc
                w_man = seq_w_man
        finally:
            self._shutdown_pool()

        total_duration = seq_duration + opt_duration
        conn_count = sum(len(v) - 1 for v in self._get_net_pins().values() if len(v) >= 2)
        return PlacementResult(
            self.positions, total_duration, self.n, conn_count, w_euc, w_man,
            self.snap.modules[idx]['reference'], self.threads_used,
            board_width, board_length, seq_w_euc, seq_w_man,
            seq_duration, opt_duration,
        )


def _snapshot_wire_lengths(snapshot):
    placer = SequentialPlacer.__new__(SequentialPlacer)
    placer.snap = snapshot
    placer.n = len(snapshot.modules)
    placer.positions = {}
    placer.placed = set()
    placer.unplaced = set(range(placer.n))
    return placer._calc_total_wire(False), placer._calc_total_wire(True)


def run_auto_placement(board, params, threads=1):
    snapshot = BoardSnapshot(board)
    before_euc, before_man = _snapshot_wire_lengths(snapshot)
    params.threads = threads
    result = SequentialPlacer(snapshot, params).run()
    return result, before_euc, before_man