"""State shared by the document analysis workflow."""

from typing import Any, TypedDict


class DocumentAnalysisState(TypedDict, total=False):
    filename: str
    content: bytes
    text: str
    pages: list[dict[str, Any]]
    locale: str
    analysis: dict[str, Any]
    expected_category: str
    task_id: str
    document: dict[str, Any]
    validation: dict[str, Any]
    exports: dict[str, str]