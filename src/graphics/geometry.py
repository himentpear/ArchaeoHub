"""Homogeneous transforms use image-edge coordinates, not invented character boxes."""
import numpy as np


def rotation_matrix(width, height, degrees):
    degrees %= 360
    return np.asarray({
        0: [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        90: [[0, -1, height], [1, 0, 0], [0, 0, 1]],
        180: [[-1, 0, width], [0, -1, height], [0, 0, 1]],
        270: [[0, 1, 0], [-1, 0, width], [0, 0, 1]],
    }[degrees], dtype=float)


def transform_points(points, matrix):
    points = np.c_[np.asarray(points, dtype=float), np.ones(len(points))] @ np.asarray(matrix).T
    return (points[:, :2] / points[:, 2:]).tolist()


def box_polygon(box):
    x0,y0,x1,y1 = box
    return [[x0,y0],[x1,y0],[x1,y1],[x0,y1]]


def bounds(points):
    p=np.asarray(points)
    return [float(p[:,0].min()),float(p[:,1].min()),float(p[:,0].max()),float(p[:,1].max())]


def iou(a,b):
    area=lambda r:max(0,r[2]-r[0])*max(0,r[3]-r[1])
    inter=area([max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3])])
    return inter/max(1e-9,area(a)+area(b)-inter)


def coverage(a,b):
    inter=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    return inter/max(1e-9,(a[2]-a[0])*(a[3]-a[1]))


def _clip_edge(points, coordinate, limit, keep_above):
    if not points:
        return []
    clipped = []
    previous = points[-1]
    previous_inside = previous[coordinate] >= limit if keep_above else previous[coordinate] <= limit
    for point in points:
        inside = point[coordinate] >= limit if keep_above else point[coordinate] <= limit
        if inside != previous_inside:
            fraction = (limit - previous[coordinate]) / (point[coordinate] - previous[coordinate])
            crossing = [a + (b - a) * fraction for a, b in zip(previous, point)]
            crossing[coordinate] = limit
            clipped.append(crossing)
        if inside:
            clipped.append(list(point))
        previous, previous_inside = point, inside
    return clipped


def _polygon_area(points):
    return abs(sum(a[0] * b[1] - a[1] * b[0] for a, b in zip(points, points[1:] + points[:1]))) / 2


def cell_source_polygon(cell, region, image_size):
    """Project a deskewed cell onto the visible part of the source raster."""
    raw = cell["polygon_source"]
    width, height = image_size
    if len(raw) < 3 or not all(len(point) == 2 and all(np.isfinite(point)) for point in raw):
        raise ValueError("Invalid cell source polygon")
    if all(0 <= x <= width and 0 <= y <= height for x, y in raw):
        return raw
    if not all(-1 <= x <= width + 1 and -1 <= y <= height + 1 for x, y in raw):
        angle = abs(region.get("deskew_degrees", 0.0))
        bbox = cell.get("bbox")
        crop = region.get("crop_size")
        transform = region.get("crop_to_source")
        if (not .08 <= angle <= 3 or not bbox or not crop or transform is None
                or not 0 <= bbox[0] < bbox[2] <= crop[0]
                or not 0 <= bbox[1] < bbox[3] <= crop[1]):
            raise ValueError("Cell anchor outside source image")
        projected = transform_points(box_polygon(bbox), transform)
        if len(raw) != len(projected) or not np.allclose(raw, projected, rtol=0, atol=1e-6):
            raise ValueError("Cell anchor outside source image")
    clipped = raw
    for axis, limit, keep_above in ((0, 0, True), (0, width, False), (1, 0, True), (1, height, False)):
        clipped = _clip_edge(clipped, axis, limit, keep_above)
    area = _polygon_area(raw)
    if len(clipped) < 3 or area <= 0 or _polygon_area(clipped) < area * .95:
        raise ValueError("Cell anchor outside source image")
    return clipped
