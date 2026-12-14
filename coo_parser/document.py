"""
Normalized crop regions for the supplied one-page Sudan COO layout.
Coordinates are (x1, y1, x2, y2), each in [0, 1].
They are starting values and should be calibrated against the actual scan.
"""
SUDAN_COO_V1 = {
    "certificate_header": (0.51, 0.025, 0.98, 0.265),
    "exporter":           (0.055, 0.055, 0.515, 0.145),
    "producer":           (0.055, 0.145, 0.515, 0.255),
    "consignee":          (0.055, 0.255, 0.515, 0.365),
    "transport":          (0.055, 0.365, 0.515, 0.535),
    "remarks":            (0.515, 0.335, 0.975, 0.425),
    "goods_table":        (0.055, 0.425, 0.975, 0.725),
    "exporter_declaration": (0.055, 0.72, 0.435, 0.96),
    "certification":      (0.435, 0.72, 0.69, 0.96),
    "customs_verification": (0.69, 0.72, 0.975, 0.96),
}

# Column coordinates are relative to the goods_table crop.
GOODS_COLUMNS_V1 = {
    "item_no": (0.00, 0.00, 0.09, 1.00),
    "marks": (0.09, 0.00, 0.22, 1.00),
    "description": (0.22, 0.00, 0.42, 1.00),
    "hs_code": (0.42, 0.00, 0.57, 1.00),
    "origin_criterion": (0.57, 0.00, 0.66, 1.00),
    "weight_quantity": (0.66, 0.00, 0.84, 1.00),
    "invoice": (0.84, 0.00, 1.00, 1.00),
}

# V2: measured inside the rectified border, not on the original page.
GOODS_COLUMNS = {
    "item_no": (0.00, 0.00, 0.079, 1.00),
    "marks": (0.079, 0.00, 0.275, 1.00),
    "description": (0.275, 0.00, 0.500, 1.00),
    "hs_code": (0.500, 0.00, 0.604, 1.00),
    "origin_criterion": (0.604, 0.00, 0.706, 1.00),
    "weight_quantity": (0.706, 0.00, 0.883, 1.00),
    "invoice": (0.883, 0.00, 1.00, 1.00),
}

SUDAN_COO_V2 = {
    # 右上标题和证书编号
    "certificate_header": (0.50, 0.00, 1.00, 0.236),

    # 左侧基本信息
    "exporter": (0.00, 0.00, 0.50, 0.091),
    "producer": (0.00, 0.091, 0.50, 0.176),
    "consignee": (0.00, 0.176, 0.50, 0.265),
    "transport": (0.00, 0.265, 0.50, 0.394),

    # 右侧信息
    "official_use": (0.50, 0.236, 1.00, 0.307),
    "remarks": (0.50, 0.307, 1.00, 0.394),

    # 货物表格
    "goods_table": (0.00, 0.394, 1.00, 0.706),

    # 底部三个签章区域
    "exporter_declaration": (0.00, 0.706, 0.415, 1.00),
    "certification": (0.415, 0.706, 0.705, 1.00),
    "customs_verification": (0.705, 0.706, 1.00, 1.00),
}


TEMPLATES = {"sudan_coo_v1": SUDAN_COO_V1, "sudan_coo_v2": SUDAN_COO_V2}
