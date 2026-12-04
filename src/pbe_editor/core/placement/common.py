import math
from enum import Enum
from common.core.models_base import TextType


class Metric(Enum):
    EUCLIDEAN = "euclidean"
    MANHATTAN = "manhattan"


class OptimizationMode(Enum):
    NONE = "none"
    D_C = "c"
    D_C2 = "c2"
    D_C4 = "c4"


def arc_points(cx, cy, sx, sy, angle_deg, segments=16):
    r = math.hypot(sx - cx, sy - cy)
    if r < 1e-9:
        return [(cx, cy), (sx, sy)]
    a1 = math.atan2(sy - cy, sx - cx)
    sweep = math.radians(angle_deg)
    pts = []
    for i in range(segments + 1):
        t = i / segments
        a = a1 + t * sweep
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def rotate_offset(dx, dy, angle_deg):
    if not angle_deg:
        return (dx, dy)
    rad = math.radians(angle_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    return (dx * cos_a - dy * sin_a, dx * sin_a + dy * cos_a)


def get_local_bbox(module):
    fp = module.footprint
    xs, ys = [], []
    for pad in fp.pads:
        xs.extend([pad.x - pad.width / 2, pad.x + pad.width / 2])
        ys.extend([pad.y - pad.height / 2, pad.y + pad.height / 2])
    for line in fp.lines:
        xs.extend([line.x, line.x2])
        ys.extend([line.y, line.y2])
    for circle in fp.circles:
        xs.extend([circle.x - circle.radius, circle.x + circle.radius])
        ys.extend([circle.y - circle.radius, circle.y + circle.radius])
    for arc in fp.arcs:
        for px, py in arc_points(arc.x, arc.y, arc.sx, arc.sy, arc.angle, 16):
            xs.append(px)
            ys.append(py)
    for text in fp.texts:
        if getattr(text, 'text_type', None) in (TextType.REFERENCE, TextType.VALUE, 0):
            continue
        xs.append(text.x)
        ys.append(text.y)
    if not xs:
        return (-1.0, -1.0, 1.0, 1.0)
    return (min(xs), min(ys), max(xs), max(ys))


def get_board_edge_rect(board):
    xs, ys = [], []
    for line in board.lines:
        if line.layer == "Edge.Cuts":
            xs.extend([line.x1, line.x2])
            ys.extend([line.y1, line.y2])
    if not xs:
        raise ValueError("На плате отсутствует контур Edge.Cuts. Нарисуйте границы платы.")
    if max(xs) - min(xs) <= 0 or max(ys) - min(ys) <= 0:
        raise ValueError("Границы платы нулевого размера.")
    return (min(xs), min(ys), max(xs), max(ys))


class BoardSnapshot:
    def __init__(self, board):
        self.edge_rect = get_board_edge_rect(board)
        self.modules = []
        for m in board.modules:
            bbox = get_local_bbox(m)
            self.modules.append({
                'uid': m.uid,
                'reference': m.reference,
                'x': m.x,
                'y': m.y,
                'angle': m.angle,
                'pad_nets': dict(m.pad_nets),
                'pads': {pad.number: (pad.x, pad.y) for pad in m.footprint.pads},
                'bbox': bbox,
                'center_offset': ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0),
            })


def mst_length(points, is_manhattan: bool) -> float:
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


def build_connectivity_matrix(snapshot):
    """Построение симметричной матрицы связей R = ||r_ij|| размером N x N."""
    n = len(snapshot.modules)
    r_mat = [[0.0] * n for _ in range(n)]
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
                r_mat[u][v] += 1.0
                r_mat[v][u] += 1.0
    return r_mat


def pick_directive_element(bboxes, r_mat, mode: str):
    """Выбор директивного (неподвижного) элемента: none / largest / most_connected."""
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
    return max(range(n), key=lambda i: (sum(r_mat[i]), -i))


def within_inner(gx, gy, lb, inner_rect) -> bool:
    return (
        gx + lb[0] >= inner_rect[0] - 1e-9
        and gy + lb[1] >= inner_rect[1] - 1e-9
        and gx + lb[2] <= inner_rect[2] + 1e-9
        and gy + lb[3] <= inner_rect[3] + 1e-9
    )


def boxes_overlap(xi, yi, lbi, xj, yj, lbj, B) -> bool:
    return (
        xi + lbi[0] < xj + lbj[2] + B - 1e-9
        and xi + lbi[2] > xj + lbj[0] - B + 1e-9
        and yi + lbi[1] < yj + lbj[3] + B - 1e-9
        and yi + lbi[3] > yj + lbj[1] - B + 1e-9
    )


def collides_any(gx, gy, lb, positions, bboxes, B, ex1, ex2=-1) -> bool:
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


def _find_valid_near_center(base_x, base_y, lb, positions, bboxes, inner_rect, B, ex1, ex2, step=1.25):
    """Подбирает допустимую позицию в пределах ±step от целевого центра при разнице габаритов корпусов."""
    offsets = (
        (0.0, 0.0),
        (step, 0.0), (-step, 0.0), (0.0, step), (0.0, -step),
        (step, step), (step, -step), (-step, step), (-step, -step),
    )
    for dx, dy in offsets:
        nx = round(base_x + dx, 6)
        ny = round(base_y + dy, 6)
        if within_inner(nx, ny, lb, inner_rect) and not collides_any(nx, ny, lb, positions, bboxes, B, ex1, ex2):
            return (nx, ny)
    return None


def can_swap_centers(i, j, positions, bboxes, center_offsets, inner_rect, B, snap_step=1.25):
    """Проверка геометрической допустимости обмена позиций корпусов i и j с учётом зазоров A и B."""
    lb_i = bboxes[i]
    lb_j = bboxes[j]
    ox_i, oy_i = center_offsets[i]
    ox_j, oy_j = center_offsets[j]
    cur_xi, cur_yi = positions[i]
    cur_xj, cur_yj = positions[j]

    target_xi = cur_xj + ox_j - ox_i
    target_yi = cur_yj + oy_j - oy_i
    target_xj = cur_xi + ox_i - ox_j
    target_yj = cur_yi + oy_i - oy_j

    pos_i = _find_valid_near_center(target_xi, target_yi, lb_i, positions, bboxes, inner_rect, B, i, j, snap_step)
    if pos_i is None:
        return None
    pos_j = _find_valid_near_center(target_xj, target_yj, lb_j, positions, bboxes, inner_rect, B, i, j, snap_step)
    if pos_j is None:
        return None

    new_xi, new_yi = pos_i
    new_xj, new_yj = pos_j
    if boxes_overlap(new_xi, new_yi, lb_i, new_xj, new_yj, lb_j, B):
        return None
    return (new_xi, new_yi, new_xj, new_yj)


def center_nets_wire(net_codes, positions, center_offsets, active_nets, is_manhattan, override=None) -> float:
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
        total += mst_length(pts, is_manhattan)
    return total


def exact_swap_gain(i, j, swapped_pos, positions, center_offsets, mod_nets, active_nets, is_manhattan) -> float:
    nxi, nyi, nxj, nyj = swapped_pos
    affected = sorted(set(mod_nets[i]) | set(mod_nets[j]))
    if not affected:
        return 0.0
    before = center_nets_wire(affected, positions, center_offsets, active_nets, is_manhattan)
    after = center_nets_wire(
        affected,
        positions,
        center_offsets,
        active_nets,
        is_manhattan,
        override={i: (nxi, nyi), j: (nxj, nyj)},
    )
    return before - after


def find_sector_neighbors(i, movable_set, positions, center_offsets):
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