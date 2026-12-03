import math
import time
from dataclasses import dataclass
from enum import Enum

from pbe_editor.core import pairwise_algorithm as algo
from pbe_editor.core.autoplacer import (
    Metric,
    OptimizationMode,
    _BoardSnapshot,
    _mst_length,
)


class PairwiseAlgoVersion(Enum):
    MATRIX_CLASSIC = "matrix_classic"
    MATRIX_UPDATED = "matrix_updated"
    ORDERED_CLASSIC = "ordered_classic"
    ORDERED_UPDATED = "ordered_updated"


@dataclass
class PairwiseParams:
    A: float = 2.0
    B: float = 2.0
    C: float = 1.25
    algo_version: PairwiseAlgoVersion = PairwiseAlgoVersion.MATRIX_CLASSIC
    metric: Metric = Metric.EUCLIDEAN
    directive_mode: "PairwiseDirectiveMode" = None
    optimization_mode: OptimizationMode = OptimizationMode.D_C2
    threads: int = 1

    def __post_init__(self):
        if self.directive_mode is None:
            self.directive_mode = PairwiseDirectiveMode.NONE


class PairwiseDirectiveMode(Enum):
    NONE = "none"
    LARGEST = "largest"
    MOST_CONNECTED = "most_connected"


@dataclass
class PairwiseResult:
    positions: dict[int, tuple[float, float]]
    time_seconds: float
    num_footprints: int
    num_connections: int
    wire_euclidean: float
    wire_manhattan: float
    directive_ref: str = ""
    board_width: float = 0.0
    board_length: float = 0.0
    pair_wire_euclidean: float = 0.0
    pair_wire_manhattan: float = 0.0
    pair_time_seconds: float = 0.0
    opt_time_seconds: float = 0.0
    shifted_count: int = 0
    threads_used: int = 1


def snapshot_center_wire_lengths(snapshot):
    nets = {}
    for i, mod in enumerate(snapshot.modules):
        for pad_net in mod['pad_nets'].values():
            if pad_net.net_code <= 0 or not pad_net.net_name:
                continue
            nets.setdefault(pad_net.net_code, set()).add(i)

    euc = 0.0
    man = 0.0
    for mod_set in nets.values():
        if len(mod_set) < 2:
            continue
        pts = [
            (
                snapshot.modules[i]['x'] + snapshot.modules[i]['center_offset'][0],
                snapshot.modules[i]['y'] + snapshot.modules[i]['center_offset'][1],
            )
            for i in sorted(mod_set)
        ]
        euc += _mst_length(pts, Metric.EUCLIDEAN)
        man += _mst_length(pts, Metric.MANHATTAN)
    return euc, man


class PairwisePlacer:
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
        self.shifted_count = 0
        self.threads_used = max(1, int(getattr(params, "threads", 1)))

        self.c = algo.calc_connectivity_matrix(snapshot)

    def _get_box(self, i, gx, gy):
        lb = self.bboxes[i]
        return (gx + lb[0], gy + lb[1], gx + lb[2], gy + lb[3])

    def _within_board(self, box):
        return (
            box[0] >= self.inner_rect[0] - 1e-9
            and box[1] >= self.inner_rect[1] - 1e-9
            and box[2] <= self.inner_rect[2] + 1e-9
            and box[3] <= self.inner_rect[3] + 1e-9
        )

    def _collides_with(self, box, placed_dict, exclude=-1):
        for j, (px, py) in placed_dict.items():
            if j == exclude:
                continue
            ob = self._get_box(j, px, py)
            if (
                box[0] < ob[2] + self.p.B - 1e-9
                and box[2] > ob[0] - self.p.B + 1e-9
                and box[1] < ob[3] + self.p.B - 1e-9
                and box[3] > ob[1] - self.p.B + 1e-9
            ):
                return True
        return False

    def _clamp_to_inner(self, i, gx, gy):
        lb = self.bboxes[i]
        min_gx = self.inner_rect[0] - lb[0]
        max_gx = self.inner_rect[2] - lb[2]
        min_gy = self.inner_rect[1] - lb[1]
        max_gy = self.inner_rect[3] - lb[3]
        if min_gx > max_gx + 1e-9 or min_gy > max_gy + 1e-9:
            ref = self.snap.modules[i]['reference']
            raise RuntimeError(f"Корпус {ref} не помещается на плату с заданным отступом A.")
        nx = max(min_gx, min(max_gx, gx))
        ny = max(min_gy, min(max_gy, gy))
        return (nx, ny)

    def _snap_near(self, i, gx, gy):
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

    def _prepare_initial_positions(self, fixed_elem):
        shifted = 0
        placed = {}
        order = list(range(self.n))
        if fixed_elem is not None:
            order.remove(fixed_elem)
            order.insert(0, fixed_elem)

        for i in order:
            mod = self.snap.modules[i]
            ox, oy = mod['x'], mod['y']
            box = self._get_box(i, ox, oy)
            needs_move = False
            if not self._within_board(box) or self._collides_with(box, placed):
                needs_move = True

            if needs_move:
                tx, ty = self._clamp_to_inner(i, ox, oy)
                snapped = self._snap_near(i, tx, ty)
                cand = snapped if snapped is not None else (tx, ty)
                cbox = self._get_box(i, *cand)
                if self._within_board(cbox) and not self._collides_with(cbox, placed):
                    placed[i] = cand
                else:
                    placed[i] = self._find_nearest_free(i, tx, ty, placed)
                shifted += 1
            else:
                placed[i] = (ox, oy)

        self.shifted_count = shifted
        return placed

    def _find_nearest_free(self, i, target_x, target_y, placed):
        g = max(0.25, self.p.C)
        ix_lo = math.ceil((self.inner_rect[0] - self.bboxes[i][0]) / g - 1e-9)
        ix_hi = math.floor((self.inner_rect[2] - self.bboxes[i][2]) / g + 1e-9)
        iy_lo = math.ceil((self.inner_rect[1] - self.bboxes[i][1]) / g - 1e-9)
        iy_hi = math.floor((self.inner_rect[3] - self.bboxes[i][3]) / g + 1e-9)

        cx = max(ix_lo, min(ix_hi, round(target_x / g)))
        cy = max(iy_lo, min(iy_hi, round(target_y / g)))
        max_r = max(ix_hi - ix_lo, iy_hi - iy_lo) + 1

        for r in range(max_r + 1):
            best_pos = None
            best_dist = float('inf')
            for dx in range(-r, r + 1):
                ix = cx + dx
                if ix < ix_lo or ix > ix_hi:
                    continue
                dy_vals = range(-r, r + 1) if abs(dx) == r else (-r, r)
                for dy in dy_vals:
                    iy = cy + dy
                    if iy < iy_lo or iy > iy_hi:
                        continue
                    gx, gy = ix * g, iy * g
                    box = self._get_box(i, gx, gy)
                    if self._within_board(box) and not self._collides_with(box, placed):
                        d = math.hypot(gx - target_x, gy - target_y)
                        if d < best_dist:
                            best_dist = d
                            best_pos = (gx, gy)
            if best_pos is not None:
                return best_pos

        ref = self.snap.modules[i]['reference']
        raise RuntimeError(f"Не удалось разместить корпус {ref} без пересечений с заданным зазором B.")

    def _get_mod_center(self, i):
        ox, oy = self.center_offsets[i]
        if i in self.positions:
            gx, gy = self.positions[i]
            return (gx + ox, gy + oy)
        mod = self.snap.modules[i]
        return (mod['x'] + ox, mod['y'] + oy)

    def _get_active_net_modules(self):
        nets = {}
        for i, mod in enumerate(self.snap.modules):
            for pad_net in mod['pad_nets'].values():
                if pad_net.net_code <= 0 or not pad_net.net_name:
                    continue
                nets.setdefault(pad_net.net_code, set()).add(i)
        return {code: sorted(mods) for code, mods in nets.items() if len(mods) >= 2}

    def _calc_total_wire(self, metric):
        total = 0.0
        for mod_ids in self._get_active_net_modules().values():
            pts = [self._get_mod_center(i) for i in mod_ids]
            total += _mst_length(pts, metric)
        return total

    def _opt_step(self):
        if self.p.optimization_mode == OptimizationMode.D_C:
            return self.p.C
        if self.p.optimization_mode == OptimizationMode.D_C2:
            return self.p.C / 2.0
        if self.p.optimization_mode == OptimizationMode.D_C4:
            return self.p.C / 4.0
        return 0.0

    def _run_extra_optimization(self, fixed_elem):
        d = self._opt_step()
        if d <= 0:
            return
        active_nets = self._get_active_net_modules()
        if not active_nets:
            return

        mod_nets = [[] for _ in range(self.n)]
        net_lengths = {}
        for code, mod_ids in active_nets.items():
            pts = [self._get_mod_center(m_idx) for m_idx in mod_ids]
            net_lengths[code] = _mst_length(pts, self.p.metric)
            for m_idx in mod_ids:
                mod_nets[m_idx].append(code)

        directions = ((d, 0.0), (-d, 0.0), (0.0, d), (0.0, -d))
        for _ in range(100):
            improved = False
            for i in range(self.n):
                if fixed_elem is not None and i == fixed_elem:
                    continue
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
                        if not self._within_board(box) or self._collides_with(box, self.positions, i):
                            break
                        self.positions[i] = (nx, ny)
                        cand_lens = {}
                        cand_sub = 0.0
                        for code in incident:
                            pts = [self._get_mod_center(m_idx) for m_idx in active_nets[code]]
                            nl = _mst_length(pts, self.p.metric)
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
            return PairwiseResult(
                {}, 0.0, 0, 0, 0.0, 0.0, "",
                board_width, board_length, 0.0, 0.0, 0.0, 0.0, 0, 1,
            )

        pair_start = time.perf_counter()

        fixed_elem = algo.pick_directive_element(self.bboxes, self.c, self.p.directive_mode.value)
        init_pos = self._prepare_initial_positions(fixed_elem)
        active_nets = self._get_active_net_modules()

        metric_name = "manhattan" if self.p.metric == Metric.MANHATTAN else "euclidean"
        threads = self.threads_used

        if self.p.algo_version == PairwiseAlgoVersion.MATRIX_CLASSIC:
            self.positions = algo.solve_matrix_classic(
                self.c,
                init_pos,
                self.inner_rect,
                self.bboxes,
                self.center_offsets,
                self.p.B,
                fixed_elem,
                metric_name,
                active_nets,
                threads=threads,
            )
        elif self.p.algo_version == PairwiseAlgoVersion.MATRIX_UPDATED:
            self.positions = algo.solve_matrix_updated(
                self.c,
                init_pos,
                self.inner_rect,
                self.bboxes,
                self.center_offsets,
                self.p.B,
                self.p.C,
                fixed_elem,
                metric_name,
                active_nets,
                threads=threads,
            )
        elif self.p.algo_version == PairwiseAlgoVersion.ORDERED_CLASSIC:
            self.positions = algo.solve_ordered_classic(
                self.c,
                init_pos,
                self.inner_rect,
                self.bboxes,
                self.center_offsets,
                self.p.B,
                fixed_elem,
                metric_name,
                active_nets,
                threads=threads,
            )
        else:
            self.positions = algo.solve_ordered_updated(
                self.c,
                init_pos,
                self.inner_rect,
                self.bboxes,
                self.center_offsets,
                self.p.B,
                self.p.C,
                fixed_elem,
                metric_name,
                active_nets,
                threads=threads,
            )

        pair_duration = time.perf_counter() - pair_start

        pair_w_euc = self._calc_total_wire(Metric.EUCLIDEAN)
        pair_w_man = self._calc_total_wire(Metric.MANHATTAN)

        if self.p.optimization_mode != OptimizationMode.NONE:
            opt_start = time.perf_counter()
            self._run_extra_optimization(fixed_elem)
            opt_duration = time.perf_counter() - opt_start
            w_euc = self._calc_total_wire(Metric.EUCLIDEAN)
            w_man = self._calc_total_wire(Metric.MANHATTAN)
        else:
            opt_duration = 0.0
            w_euc = pair_w_euc
            w_man = pair_w_man

        total_duration = pair_duration + opt_duration
        conn_count = sum(len(v) - 1 for v in active_nets.values())
        directive_ref = self.snap.modules[fixed_elem]['reference'] if fixed_elem is not None else ""

        return PairwiseResult(
            self.positions,
            total_duration,
            self.n,
            conn_count,
            w_euc,
            w_man,
            directive_ref,
            board_width,
            board_length,
            pair_w_euc,
            pair_w_man,
            pair_duration,
            opt_duration,
            self.shifted_count,
            self.threads_used,
        )


def run_pairwise_placement(board, params):
    snapshot = _BoardSnapshot(board)
    before_euc, before_man = snapshot_center_wire_lengths(snapshot)
    result = PairwisePlacer(snapshot, params).run()
    return result, before_euc, before_man