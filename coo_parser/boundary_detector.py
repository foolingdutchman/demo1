
import cv2
import numpy as np


def order_points(pts):
    """将四个角点排序为左上、右上、右下、左下"""
    pts = np.asarray(pts, dtype="float32")

    s = pts.sum(axis=1)
    diff = np.diff(pts, axis=1).reshape(-1)

    return np.array([
        pts[np.argmin(s)],
        pts[np.argmin(diff)],
        pts[np.argmax(s)],
        pts[np.argmax(diff)]
    ], dtype="float32")


def detect_document_boundary(image):
    """
    检测 COO 外部矩形边框。
    返回四角坐标及检测置信度。
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

    # 去噪
    gray = cv2.GaussianBlur(gray, (5, 5), 0)

    # 边缘检测
    edges = cv2.Canny(gray, 35, 120)

    # 连接断开的边框
    kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT, (7, 7)
    )
    edges = cv2.morphologyEx(
        edges, cv2.MORPH_CLOSE, kernel,
        iterations=2
    )

    contours, _ = cv2.findContours(
        edges,
        cv2.RETR_EXTERNAL,
        cv2.CHAIN_APPROX_SIMPLE
    )

    h, w = gray.shape
    image_area = h * w

    candidates = []

    for contour in contours:
        area = cv2.contourArea(contour)

        # 排除太小或接近整张图片的轮廓
        if not image_area * 0.20 < area < image_area * 0.98:
            continue

        perimeter = cv2.arcLength(contour, True)

        for epsilon_rate in (0.015, 0.02, 0.03, 0.04):
            approx = cv2.approxPolyDP(
                contour,
                epsilon_rate * perimeter,
                True
            )

            if len(approx) != 4:
                continue

            points = approx.reshape(4, 2)

            if not cv2.isContourConvex(approx):
                continue

            points = order_points(points)

            top_left, top_right, bottom_right, bottom_left = points

            width = (
                np.linalg.norm(top_right - top_left)
                + np.linalg.norm(bottom_right - bottom_left)
            ) / 2

            height = (
                np.linalg.norm(bottom_left - top_left)
                + np.linalg.norm(bottom_right - top_right)
            ) / 2

            ratio = width / max(height, 1)

            # COO 页面通常是纵向矩形
            if not 0.45 < ratio < 1.05:
                continue

            candidates.append((area, points))
            break

    if not candidates:
        raise RuntimeError(
            "未能可靠检测 COO 外框，请检查图片质量或人工校准。"
        )

    # 选择面积最大的有效四边形
    area, points = max(candidates, key=lambda x: x[0])

    confidence = min(1.0, area / image_area)

    return points, confidence


def rectify_document(image, output_path=None):
    """
    裁剪外框并进行透视校正。
    输出统一方向的 COO 图片。
    """
    points, confidence = detect_document_boundary(image)

    tl, tr, br, bl = points

    width = int(max(
        np.linalg.norm(tr - tl),
        np.linalg.norm(br - bl)
    ))

    height = int(max(
        np.linalg.norm(bl - tl),
        np.linalg.norm(br - tr)
    ))

    if width < 300 or height < 400:
        raise RuntimeError("检测到的 COO 边框尺寸异常")

    destination = np.array([
        [0, 0],
        [width - 1, 0],
        [width - 1, height - 1],
        [0, height - 1]
    ], dtype="float32")

    matrix = cv2.getPerspectiveTransform(
        points, destination
    )

    rectified = cv2.warpPerspective(
        image,
        matrix,
        (width, height),
        borderMode=cv2.BORDER_REPLICATE
    )

    if output_path:
        cv2.imwrite(str(output_path), rectified)

    return rectified, confidence
