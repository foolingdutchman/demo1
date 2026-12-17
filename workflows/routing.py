"""Routing for the document analysis workflow."""

from pathlib import Path

from workflows.state import DocumentAnalysisState


def _route_document(state: DocumentAnalysisState) -> str:
    if state.get("text") is not None:
        if not isinstance(state["text"], str):
            raise TypeError("text must be a string")
        return "text"

    filename = state.get("filename")
    if not filename:
        raise ValueError("filename is required when analyzing file content")

    content = state.get("content")
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes when analyzing a file")

    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        return "pdf"
    if extension in {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
    }:
        return "image"
    if extension in {".xls", ".xlsx"}:
        return "spreadsheet"
    raise ValueError(f"Unsupported document extension: {extension or '(none)'}")