from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
import json
import logging
import re
import zipfile

import httpx
import pandas as pd
from ollama import ResponseError
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import ValidationError
from xlrd.biffh import XLRDError

from i18n import translate


EXCEL_EXTENSIONS = {".xls", ".xlsx"}
COTTON_QUOTATION_SHEETS = (
    {
        "key": "quotation_summary",
        "worksheet": "COTTON",
        "table": "cotton_quotation_summary",
        "product": "棉花",
        "columns": (
            ("image_label", "图片", "TEXT"),
            ("batch_number", "批号", "TEXT"),
            ("crop_year", "CROP", "TEXT"),
            ("processor", "加工单位", "TEXT"),
            ("origin", "产地", "TEXT"),
            ("package_count", "包数", "INTEGER"),
            ("gross_weight_tons", "毛重(吨)", "REAL"),
            ("tare_weight_kg", "皮重(kg)", "REAL"),
            ("net_weight_tons", "净重(吨)", "REAL"),
            ("standard_weight_tons", "公重(吨)", "REAL"),
            ("moisture_percent", "回潮率(%)", "REAL"),
            ("impurity_percent", "含杂率(%)", "REAL"),
            ("micronaire", "马克隆值", "REAL"),
            ("length_mm", "长度(mm)", "REAL"),
            ("uniformity_percent", "整齐度(%)", "REAL"),
            ("color_grade", "颜色级", "TEXT"),
            ("strength_average", "断裂比强度_平均", "REAL"),
            ("strength_min", "断裂比强度_最小", "REAL"),
            ("strength_max", "断裂比强度_最大", "REAL"),
            ("gross_price_cny_per_ton", "毛重单价(元/吨)", "REAL"),
            ("basis_cny_per_ton", "基差(元/吨)", "REAL"),
            ("red_note", "红字备注", "TEXT"),
            ("product", "产品", "TEXT"),
        ),
    },
)
QUOTATION_SHEETS = (
    *COTTON_QUOTATION_SHEETS,
    {
        "key": "sesame",
        "worksheet": "SESAME",
        "table": "sesame_quotation_summary",
        "product": "芝麻",
        "columns": (
            ("batch_number", "批号", "TEXT"),
            ("processor", "加工单位", "TEXT"),
            ("crop_year", "CROP", "TEXT"),
            ("origin", "产地", "TEXT"),
            ("package_count", "包数", "INTEGER"),
            ("gross_weight_tons", "毛重(吨)", "REAL"),
            ("tare_weight_kg", "皮重(kg)", "REAL"),
            ("net_weight_tons", "净重(吨)", "REAL"),
            ("oil_percent", "含油率(%)", "REAL"),
            ("ffa_percent", "FFA(%)", "REAL"),
            ("purity_percent", "净度(%)", "REAL"),
            ("admixture_percent", "Admixture（%）", "REAL"),
            ("moisture_percent", "Moisture(%)", "REAL"),
            ("price_usc_per_mt", "单价(USC/Mt)", "REAL"),
            ("red_note", "红字备注", "TEXT"),
            ("product", "产品", "TEXT"),
        ),
    },
    {
        "key": "peanut",
        "worksheet": "PEANUT",
        "table": "peanut_quotation_summary",
        "product": "花生",
        "columns": (
            ("batch_number", "批号", "TEXT"),
            ("processor", "加工单位", "TEXT"),
            ("crop_year", "CROP", "TEXT"),
            ("origin", "产地", "TEXT"),
            ("package_count", "包数", "INTEGER"),
            ("gross_weight_tons", "毛重(吨)", "REAL"),
            ("tare_weight_kg", "皮重(kg)", "REAL"),
            ("net_weight_tons", "净重(吨)", "REAL"),
            ("oil_percent", "含油率(%)", "REAL"),
            ("size_per_oz", "Size (per oz)", "REAL"),
            ("split_percent", "Split (%)", "REAL"),
            ("ffa_percent", "FFA(%)", "REAL"),
            ("purity_percent", "净度(%)", "REAL"),
            ("admixture_percent", "Admixture（%）", "REAL"),
            ("moisture_percent", "Moisture(%)", "REAL"),
            ("aflatoxin_ppb", "Alfatoxin (ppd)", "REAL"),
            ("price_usc_per_mt", "单价(USC/Mt)", "REAL"),
            ("red_note", "红字备注", "TEXT"),
            ("product", "产品", "TEXT"),
        ),
    },
    {
        "key": "peanut_meal",
        "worksheet": "PEANUT MEAL",
        "table": "peanut_meal_quotation_summary",
        "product": "花生粕",
        "columns": (
            ("batch_number", "批号", "TEXT"),
            ("processor", "加工单位", "TEXT"),
            ("crop_year", "CROP", "TEXT"),
            ("origin", "产地", "TEXT"),
            ("package_count", "包数", "INTEGER"),
            ("gross_weight_tons", "毛重(吨)", "REAL"),
            ("tare_weight_kg", "皮重(kg)", "REAL"),
            ("net_weight_tons", "净重(吨)", "REAL"),
            ("oil_percent", "含油率(%)", "REAL"),
            ("protein_percent", "Protein (%)", "REAL"),
            ("fiber_percent", "Fiber (%)", "REAL"),
            ("ffa_percent", "FFA(%)", "REAL"),
            ("admixture_percent", "Admixture（%）", "REAL"),
            ("moisture_percent", "Moisture(%)", "REAL"),
            ("aflatoxin_ppb", "Alfatoxin (ppd)", "REAL"),
            ("price_usc_per_mt", "单价(USC/Mt)", "REAL"),
            ("red_note", "红字备注", "TEXT"),
            ("product", "产品", "TEXT"),
        ),
    },
)
COTTON_QUOTATION_HEADER_ALIASES = {
    "批次号": "batch_number",
    "棉花批号": "batch_number",
    "产品名称": "product",
    "品名": "product",
    "加工厂": "processor",
    "生产单位": "processor",
    "轧花厂": "processor",
    "地区": "origin",
    "产地/地区": "origin",
    "产地（中文）": "origin",
    "总包数": "package_count",
    "毛重": "gross_weight_tons",
    "净重": "net_weight_tons",
    "公重": "standard_weight_tons",
    "马克隆": "micronaire",
    "长度": "length_mm",
    "整齐度": "uniformity_percent",
    "单价(元/吨)": "gross_price_cny_per_ton",
    "价格(元/吨)": "gross_price_cny_per_ton",
    "基差": "basis_cny_per_ton",
    "断裂比平均": "strength_average",
    "断裂比最小": "strength_min",
    "断裂比最大": "strength_max",
    "batch": "batch_number",
    "batchno": "batch_number",
    "batchnumber": "batch_number",
    "crop": "crop_year",
    "product": "product",
    "lotnumber": "batch_number",
    "processor": "processor",
    "manufacturer": "processor",
    "origin": "origin",
    "region": "origin",
    "packagecount": "package_count",
    "grossweightton": "gross_weight_tons",
    "netweightton": "net_weight_tons",
    "standardweightton": "standard_weight_tons",
    "micronaire": "micronaire",
    "lengthmm": "length_mm",
    "uniformity": "uniformity_percent",
    "grossprice(cny/ton)": "gross_price_cny_per_ton",
    "grossprice(cny/tonne)": "gross_price_cny_per_ton",
    "basis(cny/ton)": "basis_cny_per_ton",
    "basis(cny/tonne)": "basis_cny_per_ton",
}
COTTON_QUOTATION_REQUIRED_FIELDS = {"batch_number"}
COTTON_QUOTATION_CONTEXT_FIELDS = {"processor", "origin"}
COTTON_QUOTATION_SIGNAL_FIELDS = {
    "basis_cny_per_ton",
    "color_grade",
    "gross_price_cny_per_ton",
    "impurity_percent",
    "length_mm",
    "micronaire",
    "moisture_percent",
    "strength_average",
    "strength_max",
    "strength_min",
}


class ExcelAnalysisError(Exception):
    pass


WAREHOUSE_HEADER_ALIASES = {
    "container_number": (
        "集装箱号", "箱号", "柜号", "container", "containerno", "container number",
    ),
    "gross_weight": (
        "毛重", "总毛重", "grossweight", "gross weight", "gwt",
    ),
    "tare_weight": (
        "皮重", "总皮重", "tareweight", "tare weight", "tare",
    ),
    "net_weight": (
        "净重", "总净重", "netweight", "net weight", "nwt",
    ),
    "package_count": (
        "包数", "总包数", "packages", "packagecount", "package count",
    ),
    "package_variance": (
        "溢短包数", "溢/短包数", "溢短包", "overshort", "over/short", "packagevariance",
    ),
    "net_weight_variance": (
        "净重盈亏", "净重盈亏数", "净重增减", "netweightvariance",
        "net weight variance", "weightvariance",
    ),
    "bl_number": (
        "提单号", "提单号码", "blnumber", "b/lno", "billofladingno",
        "bill of lading number",
    ),
}
WAREHOUSE_TOTAL_LABELS = {
    "合计", "总计", "总重量", "汇总", "subtotal", "total", "grandtotal",
}


def normalize_warehouse_header(value):
    if value is None or pd.isna(value):
        return ""
    return re.sub(
        r"[\s:：/_()（）\-.+]",
        "",
        str(value),
    ).casefold()


def _warehouse_field(header):
    normalized = normalize_warehouse_header(header)
    matches = [
        (len(alias_normalized), field)
        for field, aliases in WAREHOUSE_HEADER_ALIASES.items()
        for alias in aliases
        if (alias_normalized := normalize_warehouse_header(alias))
        and normalized == alias_normalized
    ]
    if matches:
        return max(matches)[1]
    matches = [
        (len(alias_normalized), field)
        for field, aliases in WAREHOUSE_HEADER_ALIASES.items()
        for alias in aliases
        if (alias_normalized := normalize_warehouse_header(alias))
        and len(alias_normalized) >= 2
        and alias_normalized in normalized
    ]
    if matches:
        return max(matches)[1]
    return None


def _warehouse_text(value):
    if value is None or pd.isna(value):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _warehouse_number(value):
    text = _warehouse_text(value)
    if not text:
        return None
    match = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", text)
    if not match:
        return None
    return format(Decimal(match.group(0).replace(",", "")), "f")


def _find_bl_number(data):
    for row in data.iloc[:30].itertuples(index=False, name=None):
        for index, cell in enumerate(row):
            text = _warehouse_text(cell)
            if _warehouse_field(text) == "bl_number" and index + 1 < len(row):
                candidate = _warehouse_text(row[index + 1])
                if candidate:
                    return candidate
            matched = re.search(
                r"(?:B/?L(?:\s*(?:NO\.?|NUMBER))?|提单号)\s*[:：]?\s*"
                r"([A-Za-z0-9][A-Za-z0-9./-]{2,})",
                text,
                re.IGNORECASE,
            )
            if matched:
                return matched.group(1).strip()
    return None


def _find_weighing_place(sheets):
    for _, data in sheets:
        for row in data.iloc[:30].itertuples(index=False, name=None):
            for index, cell in enumerate(row):
                text = _warehouse_text(cell)
                match = re.fullmatch(r"计重地点\s*[:：]\s*(.+)", text)
                if match:
                    return match.group(1).strip()
                if re.fullmatch(r"计重地点\s*[:：]?", text) and index + 1 < len(row):
                    value = _warehouse_text(row[index + 1])
                    if value:
                        return value
    return None


def _decimal_sum(values):
    total = Decimal(0)
    found = False
    for value in values:
        try:
            total += Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            continue
        found = True
    return format(total, "f") if found else None


def _row_number_after_label(data, labels):
    wanted = {normalize_warehouse_header(label) for label in labels}
    for row in data.itertuples(index=False, name=None):
        for index, cell in enumerate(row):
            normalized = normalize_warehouse_header(cell)
            if normalized not in wanted and not any(label in normalized for label in wanted):
                continue
            inline = _warehouse_number(cell)
            if inline is not None and normalized not in {
                normalize_warehouse_header(label) for label in labels
            }:
                return inline
            for candidate in row[index + 1:]:
                value = _warehouse_number(candidate)
                if value is not None:
                    return value
    return None


def _pair_layout_containers(data):
    containers = {}
    for header_index, row in enumerate(
        data.iloc[:30].itertuples(index=False, name=None)
    ):
        starts = [
            index for index, header in enumerate(row)
            if _warehouse_field(header) == "container_number"
        ]
        groups = []
        for start in starts:
            group = {}
            for index in range(start, min(start + 8, len(row))):
                field = _warehouse_field(row[index])
                if field in {
                    "container_number", "gross_weight", "tare_weight",
                    "net_weight", "package_count", "package_variance",
                    "net_weight_variance",
                }:
                    group.setdefault(field, index)
            if {
                "container_number", "gross_weight", "tare_weight", "net_weight",
            } <= group.keys():
                groups.append(group)
        if not groups:
            continue
        for values in data.iloc[header_index + 1:].itertuples(index=False, name=None):
            for group in groups:
                container = _warehouse_text(values[group["container_number"]])
                if (
                    not container
                    or not re.fullmatch(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9-]{5,}", container)
                ):
                    continue
                if normalize_warehouse_header(container) in {
                    "小计", "合计", "总计", "subtotal", "total",
                }:
                    continue
                entry = containers.setdefault(container, {"container_number": container})
                for field in (
                    "gross_weight", "tare_weight", "net_weight",
                    "package_count", "package_variance", "net_weight_variance",
                ):
                    if field not in group:
                        continue
                    value = _warehouse_number(values[group[field]])
                    if value is not None:
                        entry[field] = value
        if containers:
            return list(containers.values())
    return []


def _pair_layout_packages(data, containers):
    if not containers:
        return
    by_number = {entry["container_number"]: entry for entry in containers}
    for header_index, row in enumerate(
        data.iloc[:30].itertuples(index=False, name=None)
    ):
        starts = [
            index for index, header in enumerate(row)
            if _warehouse_field(header) == "container_number"
        ]
        groups = []
        for start in starts:
            package_index = next(
                (
                    index
                    for index in range(start + 1, min(start + 6, len(row)))
                    if _warehouse_field(row[index]) == "package_count"
                ),
                None,
            )
            if package_index is not None:
                groups.append((start, package_index))
        if not groups:
            continue
        for values in data.iloc[header_index + 1:].itertuples(index=False, name=None):
            for container_index, package_index in groups:
                container = _warehouse_text(values[container_index])
                if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9-]{5,}", container):
                    continue
                package_count = _warehouse_number(values[package_index])
                if container in by_number and package_count is not None:
                    by_number[container]["package_count"] = package_count


def _extract_standard_warehouse_layout(sheets):
    containers = []
    bl_number = None
    for _sheet_name, data in sheets:
        bl_number = bl_number or _find_bl_number(data)
        parsed = _pair_layout_containers(data)
        if parsed:
            containers = parsed
    for _sheet_name, data in sheets:
        _pair_layout_packages(data, containers)
    if not containers or not bl_number:
        return None

    summary = {
        "gross_weight": None,
        "tare_weight": None,
        "net_weight": None,
        "package_count": None,
        "package_variance": None,
        "net_weight_variance": None,
    }
    label_fields = {
        "gross_weight": ("总毛重", "总毛重："),
        "tare_weight": ("总皮重", "总皮重："),
        "net_weight": ("总净重", "总净重："),
        "package_count": ("总包数", "总包数："),
        "package_variance": ("溢/短包数", "溢/短包数："),
        "net_weight_variance": (
            "净重盈亏", "净重盈（+）/亏（-）", "净重盈（+）/亏（-）：",
        ),
    }
    for _sheet_name, data in sheets:
        for field, labels in label_fields.items():
            if summary[field] is None:
                summary[field] = _row_number_after_label(data, labels)
    for field in (
        "gross_weight", "tare_weight", "net_weight", "package_count",
        "package_variance", "net_weight_variance",
    ):
        if summary[field] is None:
            summary[field] = _decimal_sum(
                entry.get(field) for entry in containers
            )

    unit = "KG"
    return {
        "sheet_name": next(
            (name for name, data in sheets if _pair_layout_containers(data)),
            sheets[0][0],
        ),
        "bl_number": bl_number,
        "weight_unit": unit,
        "total_gross_weight": summary["gross_weight"],
        "total_tare_weight": summary["tare_weight"],
        "total_net_weight": summary["net_weight"],
        "total_package_count": summary["package_count"],
        "package_variance": summary["package_variance"],
        "net_weight_variance": summary["net_weight_variance"],
        "containers": containers,
    }


def analyze_warehouse_manifest(file_bytes):
    try:
        with pd.ExcelFile(BytesIO(file_bytes)) as workbook:
            sheets = [
                (
                    sheet_name,
                    pd.read_excel(
                        workbook, sheet_name=sheet_name, header=None, dtype=object
                    ),
                )
                for sheet_name in workbook.sheet_names
            ]
            standard_layout = _extract_standard_warehouse_layout(sheets)
            if standard_layout is not None:
                standard_layout["weighing_place"] = _find_weighing_place(sheets)
                return standard_layout
            candidates = []
            for sheet_name, data in sheets:
                for header_index, row in enumerate(
                    data.iloc[:30].itertuples(index=False, name=None)
                ):
                    fields = {}
                    for column_index, header in enumerate(row):
                        field = _warehouse_field(header)
                        if field is not None and field != "bl_number":
                            fields.setdefault(field, column_index)
                    required = {
                        "container_number", "gross_weight", "tare_weight",
                        "net_weight", "package_count",
                    }
                    if required <= fields.keys():
                        candidates.append((len(fields), sheet_name, data, header_index, fields))
            if not candidates:
                return None
            _score, sheet_name, data, header_index, fields = max(
                candidates, key=lambda item: item[0]
            )
            bl_number = None
            bl_columns = [
                index
                for index, header in enumerate(data.iloc[header_index])
                if _warehouse_field(header) == "bl_number"
            ]
            total = {}
            containers = []
            for row in data.iloc[header_index + 1:].itertuples(index=False, name=None):
                raw = {
                    field: _warehouse_text(row[column_index])
                    for field, column_index in fields.items()
                    if column_index < len(row)
                }
                row_bl = next(
                    (
                        _warehouse_text(row[column_index])
                        for column_index in bl_columns
                        if column_index < len(row)
                    ),
                    "",
                )
                if row_bl:
                    bl_number = bl_number or row_bl
                label = normalize_warehouse_header(raw.get("container_number"))
                values = {
                    "container_number": raw.get("container_number", ""),
                    **{
                        field: _warehouse_number(raw.get(field))
                        for field in (
                            "gross_weight", "tare_weight", "net_weight",
                            "package_count", "package_variance",
                            "net_weight_variance",
                        )
                    },
                }
                if label in {
                    normalize_warehouse_header(value)
                    for value in WAREHOUSE_TOTAL_LABELS
                }:
                    total = {
                        key: value for key, value in values.items()
                        if key != "container_number" and value is not None
                    }
                    continue
                if not values["container_number"]:
                    continue
                if values["gross_weight"] or values["net_weight"] or values["package_count"]:
                    containers.append(values)
            bl_number = bl_number or _find_bl_number(data)
            for field in (
                "gross_weight", "tare_weight", "net_weight", "package_count",
                "package_variance", "net_weight_variance",
            ):
                if total.get(field) is None:
                    total[field] = _decimal_sum(
                        container.get(field) for container in containers
                    )
            unit = "KG"
            header_text = " ".join(
                _warehouse_text(data.iloc[header_index, column_index])
                for column_index in fields.values()
            )
            if re.search(r"吨|MT|TON", header_text, re.IGNORECASE):
                unit = "MT"
            receipt = {
                "sheet_name": sheet_name,
                "bl_number": bl_number,
                "weight_unit": unit,
                "weighing_place": _find_weighing_place(sheets),
                "total_gross_weight": total.get("gross_weight"),
                "total_tare_weight": total.get("tare_weight"),
                "total_net_weight": total.get("net_weight"),
                "total_package_count": total.get("package_count"),
                "package_variance": total.get("package_variance"),
                "net_weight_variance": total.get("net_weight_variance"),
                "containers": containers,
            }
            if not bl_number or not containers:
                return None
            return receipt
    except (
        ImportError,
        InvalidFileException,
        OSError,
        ValueError,
        XLRDError,
        zipfile.BadZipFile,
    ) as error:
        raise ExcelAnalysisError(str(error)) from error


def normalize_cotton_quotation_header(value):
    if value is None or pd.isna(value):
        return ""
    return re.sub(r"\s+", "", str(value)).replace("（", "(").replace("）", ")").replace(
        "_", ""
    ).casefold()


def extract_cotton_quotation_rows(file_bytes):
    columns = COTTON_QUOTATION_SHEETS[0]["columns"]
    field_by_header = {
        normalize_cotton_quotation_header(header): column
        for column, header, _column_type in columns
    }
    field_by_header.update(
        {
            normalize_cotton_quotation_header(header): column
            for header, column in COTTON_QUOTATION_HEADER_ALIASES.items()
        }
    )
    best_candidate = None
    try:
        with pd.ExcelFile(BytesIO(file_bytes)) as workbook:
            for sheet_name in workbook.sheet_names:
                data = pd.read_excel(
                    workbook,
                    sheet_name=sheet_name,
                    header=None,
                    dtype=object,
                )
                for header_row, row in enumerate(
                    data.iloc[:15].itertuples(index=False, name=None)
                ):
                    header_map = {}
                    for column_index, header in enumerate(row):
                        field = field_by_header.get(
                            normalize_cotton_quotation_header(header)
                        )
                        if field is not None and field not in header_map.values():
                            header_map[column_index] = field
                    fields = set(header_map.values())
                    has_context = bool(fields & COTTON_QUOTATION_CONTEXT_FIELDS)
                    has_signal = bool(fields & COTTON_QUOTATION_SIGNAL_FIELDS)
                    if (
                        len(fields) >= 5
                        and COTTON_QUOTATION_REQUIRED_FIELDS.issubset(fields)
                        and has_context
                        and has_signal
                        and (
                            best_candidate is None
                            or len(fields) > len(best_candidate["header_map"])
                        )
                    ):
                        best_candidate = {
                            "data": data,
                            "header_map": header_map,
                            "header_row": header_row,
                            "score": len(fields),
                            "sheet_name": sheet_name,
                        }
    except (
        ImportError,
        InvalidFileException,
        OSError,
        ValueError,
        XLRDError,
        zipfile.BadZipFile,
    ) as error:
        raise ExcelAnalysisError(str(error)) from error

    if best_candidate is None:
        return None

    records = []
    data = best_candidate["data"]
    for source_row_number in range(best_candidate["header_row"] + 2, len(data) + 1):
        row = data.iloc[source_row_number - 1].tolist()
        values = {column: None for column, _header, _kind in columns}
        for column_index, field in best_candidate["header_map"].items():
            if column_index >= len(row):
                continue
            value = row[column_index]
            if pd.isna(value):
                continue
            if hasattr(value, "item") and not isinstance(value, (str, bytes)):
                value = value.item()
            if field == "batch_number":
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                value = str(value).strip()
            elif isinstance(value, datetime):
                value = value.isoformat()
            elif not isinstance(value, (int, float, str, bytes)):
                value = str(value)
            values[field] = value
        if any(value is not None for value in values.values()):
            records.append((source_row_number, values))

    return best_candidate["sheet_name"], records


def extract_template_quotation_rows(file_bytes):
    matches = []
    cotton = extract_cotton_quotation_rows(file_bytes)
    if cotton is not None and cotton[1]:
        matches.append((COTTON_QUOTATION_SHEETS[0], *cotton))
    with pd.ExcelFile(BytesIO(file_bytes)) as workbook:
        for config in QUOTATION_SHEETS[1:]:
            if config["worksheet"] not in workbook.sheet_names:
                continue
            data = pd.read_excel(workbook, sheet_name=config["worksheet"], header=None, dtype=object)
            headers = {
                normalize_cotton_quotation_header(header): column
                for column, header, _kind in config["columns"]
            }
            for index, row in enumerate(data.iloc[:15].itertuples(index=False, name=None)):
                mapping = {
                    position: headers[normalize_cotton_quotation_header(value)]
                    for position, value in enumerate(row)
                    if normalize_cotton_quotation_header(value) in headers
                }
                if len(set(mapping.values())) < 5 or not {
                    "batch_number", "price_usc_per_mt"
                }.issubset(mapping.values()):
                    continue
                records = []
                for row_index in range(index + 1, len(data)):
                    values = {column: None for column, _header, _kind in config["columns"]}
                    for position, field in mapping.items():
                        value = data.iat[row_index, position]
                        if pd.isna(value):
                            continue
                        if hasattr(value, "item"):
                            value = value.item()
                        if isinstance(value, float) and value.is_integer():
                            value = int(value)
                        values[field] = value
                    if any(value is not None for value in values.values()):
                        records.append((row_index + 1, values))
                if records:
                    matches.append((config, config["worksheet"], records))
                break
    return matches


def summarize_sheet(data, locale="zh-CN"):
    missing_summary = pd.DataFrame(
        {
            translate(locale, "excel.data_type"): data.dtypes.astype(str),
            translate(locale, "excel.missing_count"): data.isna().sum(),
            translate(locale, "excel.missing_percent"): (data.isna().mean() * 100).round(2),
        }
    )
    numeric_data = data.select_dtypes(include="number")
    numeric_summary = numeric_data.describe().T if not numeric_data.empty else None
    return missing_summary, numeric_data, numeric_summary


def build_excel_analysis(file_bytes, locale="zh-CN"):
    try:
        warehouse_manifest = analyze_warehouse_manifest(file_bytes)
        if warehouse_manifest is not None:
            receipt = warehouse_manifest
            from docs_analysis.document_ai import analyze_document
            from docs_analysis.llm.ollama_client import analyze_document_with_qwen
            text = extract_excel_text(file_bytes)
            tables = [{"rows": [
                {"text": str(container), "cells": [
                    {"text": str(value), "bbox": None, "confidence": 1.0}
                    for value in container.values()
                ], "bbox": None}
                for container in receipt.get("containers") or []
            ], "bbox": None}]
            document_ai = analyze_document(
                text, tables=tables, category="warehouse_manifest",
            )
            analysis = {
                "type": "excel",
                "category": "warehouse_manifest",
                "status": "recognized",
                "fields": {"BL_NUMBER": receipt["bl_number"]},
                "waybill": {
                    "BL_NUMBER": receipt["bl_number"],
                },
                "warehouse_receipt": receipt,
                "matched": True,
                "text": text,
                "document_ai": document_ai,
            }
            try:
                analysis["qwen"] = analyze_document_with_qwen(text, tables=tables)
            except (httpx.RequestError, ResponseError, ValidationError, ValueError, OSError) as error:
                logging.warning("Qwen document validation failed: %s", error)
                analysis["qwen"] = None
                analysis["validation"] = {
                    "status": "needs_review",
                    "issues": [{"type": "qwen_error", "field": None, "detail": str(error)}],
                    "qwen_status": "failed",
                }
            else:
                qwen = analysis["qwen"]
                issues = []
                model_category = qwen.get("document_type")
                if model_category == "unknown":
                    issues.append({"type": "unrecognized", "field": "category", "source": "qwen"})
                elif model_category not in (None, "warehouse_manifest"):
                    issues.append({"type": "conflict", "field": "category", "source": "qwen"})
                model_number = qwen.get("fields", {}).get("BL_NUMBER")
                if model_number and str(model_number).strip().casefold() != str(receipt["bl_number"]).strip().casefold():
                    issues.append({"type": "conflict", "field": "BL_NUMBER", "source": "qwen"})
                if "BL_NUMBER" in qwen.get("evidence_status", {}).get("fields_without_evidence", []):
                    issues.append({"type": "missing_evidence", "field": "BL_NUMBER", "source": "qwen"})
                if issues:
                    analysis["validation"] = {
                        "status": "needs_review", "issues": issues, "qwen_status": "complete",
                    }
            return analysis
        sheets = []
        with pd.ExcelFile(BytesIO(file_bytes)) as workbook:
            if not workbook.sheet_names:
                raise ValueError(translate(locale, "excel.no_sheets"))

            for sheet_name in workbook.sheet_names:
                data = pd.read_excel(workbook, sheet_name=sheet_name)
                missing_summary, _, numeric_summary = summarize_sheet(data, locale)
                preview = json.loads(
                    data.head(20).to_json(orient="split", date_format="iso")
                )
                missing = [
                    {
                        "column": str(column),
                        "data_type": str(missing_summary.loc[column].iloc[0]),
                        "count": int(missing_summary.loc[column].iloc[1]),
                        "percent": float(missing_summary.loc[column].iloc[2]),
                    }
                    for column in data.columns
                ]
                summary = None
                if numeric_summary is not None:
                    summary_frame = numeric_summary.rename_axis("column").reset_index()
                    summary = json.loads(
                        summary_frame.to_json(orient="split", date_format="iso")
                    )
                sheets.append(
                    {
                        "name": str(sheet_name),
                        "rows": len(data),
                        "columns": len(data.columns),
                        "preview": preview,
                        "missing": missing,
                        "numeric_summary": summary,
                    }
                )

        from docs_analysis.document_ai import analyze_document

        text = "\n\n".join(
            f"Sheet: {sheet['name']}\n"
            + "\t".join(str(column) for column in sheet["preview"]["columns"])
            + "\n"
            + "\n".join(
                "\t".join("" if value is None else str(value) for value in row)
                for row in sheet["preview"]["data"]
            )
            for sheet in sheets
        )
        tables = [
            {
                "rows": [
                    {
                        "text": "\t".join(str(value) for value in row),
                        "cells": [
                            {"text": "" if value is None else str(value), "bbox": None, "confidence": 1.0}
                            for value in row
                        ],
                        "bbox": None,
                    }
                    for row in sheet["preview"]["data"]
                ],
                "bbox": None,
            }
            for sheet in sheets
        ]
        document_ai = analyze_document(text, tables=tables)
        from docs_analysis.llm.ollama_client import analyze_document_with_qwen
        qwen = analyze_document_with_qwen(text, tables=tables)
        classification = document_ai["classification"]["category"]
        return {
            "type": "excel", "sheets": sheets, "text": text,
            "category": classification, "category_label": classification,
            "matched": classification is not None,
            "fields": document_ai["semantic"]["fields"],
            "document_ai": document_ai,
            "qwen": qwen,
        }
    except (
        ImportError,
        InvalidFileException,
        OSError,
        ValueError,
        XLRDError,
        zipfile.BadZipFile,
    ) as error:
        raise ExcelAnalysisError(str(error)) from error


def extract_excel_text(file_bytes):
    try:
        sheets = []
        with pd.ExcelFile(BytesIO(file_bytes)) as workbook:
            if not workbook.sheet_names:
                raise ValueError("Workbook contains no worksheets")
            for sheet_name in workbook.sheet_names:
                data = pd.read_excel(workbook, sheet_name=sheet_name)
                sheets.append(
                    f"Sheet: {sheet_name}\n{data.to_csv(index=False, na_rep='')}"
                )
        return "\n\n".join(sheets)
    except (
        ImportError,
        InvalidFileException,
        OSError,
        ValueError,
        XLRDError,
        zipfile.BadZipFile,
    ) as error:
        raise ExcelAnalysisError(str(error)) from error


def run_streamlit_app():
    import streamlit as st

    locale = st.session_state.get("excel_language", "zh-CN")
    locale = st.selectbox(
        translate(locale, "language.label"),
        ("zh-CN", "en"),
        format_func=lambda value: translate(
            value, "language.chinese" if value == "zh-CN" else "language.english"
        ),
        key="excel_language",
    )
    st.title(translate(locale, "excel.title"))
    uploaded_file = st.file_uploader(
        translate(locale, "excel.upload"), type=["xlsx", "xls"]
    )
    if uploaded_file is None:
        return

    try:
        with pd.ExcelFile(BytesIO(uploaded_file.getvalue())) as workbook:
            if not workbook.sheet_names:
                raise ValueError(translate(locale, "excel.no_sheets"))
            sheet_name = st.selectbox(translate(locale, "excel.sheet"), workbook.sheet_names)
            data = pd.read_excel(workbook, sheet_name=sheet_name)
    except (
        ImportError,
        InvalidFileException,
        OSError,
        ValueError,
        XLRDError,
        zipfile.BadZipFile,
    ) as error:
        st.error(translate(locale, "excel.read_error", error=error))
        return

    st.subheader(translate(locale, "excel.preview"))
    st.dataframe(data.head(20), use_container_width=True)

    st.subheader(translate(locale, "excel.basic_info"))
    col1, col2 = st.columns(2)
    col1.metric(translate(locale, "excel.rows"), len(data))
    col2.metric(translate(locale, "excel.columns"), len(data.columns))
    missing_summary, numeric_data, numeric_summary = summarize_sheet(data, locale)
    st.write(translate(locale, "excel.column_details"))
    st.dataframe(missing_summary, use_container_width=True)

    if numeric_summary is not None:
        st.subheader(translate(locale, "excel.numeric_summary"))
        st.dataframe(numeric_summary, use_container_width=True)
        column = st.selectbox(
            translate(locale, "excel.select_column"), numeric_data.columns
        )
        st.bar_chart(numeric_data[column].dropna().value_counts().sort_index())
    else:
        st.info(translate(locale, "excel.no_numeric"))


if __name__ == "__main__":
    run_streamlit_app()
