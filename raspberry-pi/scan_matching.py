# SPDX-License-Identifier: Apache-2.0
"""Local point-to-line scan matching for the rover's clockwise 2-degree bins."""
import math

import numpy as np


ANGLES = np.radians(-2 * np.arange(180))
BEAMS = np.column_stack((np.cos(ANGLES), np.sin(ANGLES)))
OFFSETS = np.arange(-4, 5)
SEARCH_YAW = np.radians(np.arange(-24, 25, 4))


def rotate(points, yaw):
    c, s = math.cos(yaw), math.sin(yaw)
    return points @ np.array(((c, s), (-s, c)))


class Keyframe:
    def __init__(self, pose, points, valid):
        self.pose = pose
        self.points = points
        self.ranges = np.where(valid, np.linalg.norm(points, axis=1), 0)
        before, after = np.roll(points, 1, axis=0), np.roll(points, -1, axis=0)
        tangent = after - before
        length = np.linalg.norm(tangent, axis=1)
        limit = 65 + .07 * np.linalg.norm(points, axis=1)
        self.valid = (valid & np.roll(valid, 1) & np.roll(valid, -1) & (length > 5)
                      & (np.linalg.norm(before-points, axis=1) < limit)
                      & (np.linalg.norm(after-points, axis=1) < limit))
        self.normals = tangent[:, ::-1].copy()
        self.normals[:, 0] *= -1
        self.normals /= np.maximum(1, length)[:, None]

    def observable(self):
        n = self.normals[self.valid]
        r = self.points[self.valid]
        if len(n) < 30:
            return False
        jacobian = np.column_stack((n, (r[:, 0]*n[:, 1]-r[:, 1]*n[:, 0])/1000))
        return np.linalg.eigvalsh(jacobian.T @ jacobian)[0] >= .025 * len(n)

    def relocalize(self, points):
        # Try the normal fast fit first. Occlusions can affect alternating
        # beams differently, so use the whole sweep before declaring a loss.
        for beams in (points[::2], points):
            for fit in (self.match, self.recover_turn):
                pose = fit(beams, self.pose)
                if pose is not None and self.confirms_pose(points, pose):
                    return pose
        return None

    def confirms_pose(self, points, pose):
        rx, ry, yaw = self.pose
        local = rotate(points, pose[2]-yaw) + rotate(np.asarray(pose[:2])-(rx, ry), -yaw)
        bins = np.rint(np.arctan2(-local[:, 1], local[:, 0]) * (90/math.pi)).astype(int) % 180
        # Near an occlusion edge the same surface may be measured one bin over.
        # Count an adjacent beam only if its endpoint is also close in millimetres.
        neighbors = (bins[:, None] + (-1, 0, 1)) % 180
        error = np.linalg.norm(local[:, None, :] - self.points[neighbors], axis=2)
        supported = np.any((self.ranges[neighbors] > 0) & (error < 110), axis=1)
        sectors = np.bincount(bins[supported] // 45, minlength=4)
        return np.mean(supported) >= .72 and np.count_nonzero(sectors >= 5) >= 3

    def recover_turn(self, points, prediction):
        # Compare full sweeps at several headings before refining locally. A
        # pivot with wheel slip can be well outside the fine matcher's basin.
        rx, ry, heading = self.pose
        origin = rotate(np.asarray(prediction[:2])-(rx, ry), -heading)
        angles = prediction[2] - heading + SEARCH_YAW
        c, s = np.cos(angles)[:, None], np.sin(angles)[:, None]
        x = origin[0] + c*points[:, 0] - s*points[:, 1]
        y = origin[1] + s*points[:, 0] + c*points[:, 1]
        bins = np.rint(np.arctan2(-y, x) * (90/math.pi)).astype(int) % 180
        ranges = self.ranges[bins]
        error = np.abs(np.hypot(x, y) - ranges)
        error[ranges == 0] = 350
        costs = np.mean(np.minimum(error, 350), axis=1)
        best = int(np.argmin(costs))
        if costs[best] > 165 or costs[best] + 15 > costs[len(costs)//2]:
            return None
        return self.match(points, (*prediction[:2], prediction[2]+SEARCH_YAW[best]))

    def match(self, points, prediction):
        rx, ry, heading = self.pose
        origin = rotate(np.array(prediction[:2]) - (rx, ry), -heading)
        offset = origin.copy()
        angle = prediction[2] - heading
        for iteration in range(10):
            rays = rotate(points, angle)
            positions = rays + offset
            bins = np.rint(np.arctan2(-positions[:, 1], positions[:, 0]) * (90/math.pi)).astype(int)
            candidates = (bins[:, None] + OFFSETS) % 180
            delta = self.points[candidates] - positions[:, None, :]
            distances = np.sum(delta*delta, axis=2)
            distances[~self.valid[candidates]] = np.inf
            nearest = distances.argmin(axis=1)
            rows = np.arange(len(bins))
            paired = distances[rows, nearest] < (230 if iteration == 0 else 160)**2
            index = candidates[rows, nearest]
            normals = self.normals[index]
            residual = np.sum((self.points[index]-positions)*normals, axis=1)
            paired &= np.abs(residual) < (130 if iteration == 0 else 80)
            if np.count_nonzero(paired) < max(18, .45 * len(points)):
                return None
            n, r, b = normals[paired], rays[paired], residual[paired]
            jacobian = np.column_stack((n, (r[:, 0]*n[:, 1]-r[:, 1]*n[:, 0])/1000))
            weights = np.minimum(1, 18 / np.maximum(1, np.abs(b)))
            transpose = jacobian.T * weights
            hessian = transpose @ jacobian
            if np.linalg.eigvalsh(hessian)[0] < .025 * len(n):
                return None
            step = np.linalg.solve(hessian, transpose @ b)
            offset += step[:2]
            angle += step[2] / 1000
            if np.linalg.norm(offset-origin) > 170 or abs(angle-(prediction[2]-heading)) > .13:
                return None
            if np.linalg.norm(step) < 1.2:
                if np.median(np.abs(b)) > 22:
                    return None
                xy = rotate(offset, heading) + (rx, ry)
                return float(xy[0]), float(xy[1]), angle + heading
        return None


class ScanMatcher:
    def __init__(self, pose):
        self.raw = self.pose = tuple(pose)
        self.frames = []
        self.aligned = True

    def update(self, raw, ranges, mast_bins):
        rotation = self.pose[2] - self.raw[2]
        dx, dy = rotate(np.asarray(raw[:2])-self.raw[:2], rotation)
        prediction = (self.pose[0]+dx, self.pose[1]+dy, self.pose[2]+math.remainder(raw[2]-self.raw[2], math.tau))
        self.raw, self.pose = tuple(raw), prediction
        self.aligned = not self.frames
        if len(ranges) != 180:
            return prediction
        mm = np.asarray(ranges)
        valid = (mm >= 100) & (mm <= 8000)
        valid[list(mast_bins)] = False
        if np.count_nonzero(valid) < 36:
            return prediction
        points = BEAMS * mm[:, None]
        nearby = sorted((math.dist(frame.pose[:2], prediction[:2]), i)
                        for i, frame in enumerate(self.frames))
        beams = points[valid][::2]
        for distance, index in nearby[:2]:
            if distance > 950:
                break
            frame = self.frames[index]
            matched = frame.match(beams, prediction)
            if matched is None:
                matched = frame.recover_turn(beams, prediction)
            if matched is not None:
                self.aligned = True
                # Avoid injecting sub-millimetre lidar quantisation into good odometry.
                if math.dist(matched[:2], prediction[:2]) > 2 or abs(matched[2]-prediction[2]) > .0015:
                    self.pose = matched
                break
        if self.aligned and (not nearby or nearby[0][0] > 420):
            reference = Keyframe(self.pose, points, valid)
            if reference.observable():
                if len(self.frames) == 160:
                    self.frames.pop(1)  # Keep the start of the draft as a revisit anchor.
                self.frames.append(reference)
        return self.pose
