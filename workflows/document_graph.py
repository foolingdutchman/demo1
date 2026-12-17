"""LangGraph workflow for analyzing uploaded business documents."""

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from workflows.nodes import (
    _analyze_spreadsheet,
    _analyze_text,
    _export_document,
    _extract_document,
    _recognize_document,
    _validate_document,
)
from workflows.routing import _route_document
from workflows.state import DocumentAnalysisState


DATABASE_PATH = Path(__file__).resolve().parent.parent / "data" / "document_workflow.db"


def build_document_graph(checkpointer=None):
    """Build and compile the document analysis workflow."""
    graph = StateGraph(DocumentAnalysisState)
    graph.add_node("recognize", _recognize_document)
    graph.add_node("extract", _extract_document)
    graph.add_node("validate", _validate_document)
    graph.add_node("export", _export_document)
    graph.add_node("analyze_spreadsheet", _analyze_spreadsheet)
    graph.add_node("analyze_text", _analyze_text)
    graph.add_conditional_edges(
        START,
        _route_document,
        {
            "pdf": "recognize",
            "image": "recognize",
            "spreadsheet": "analyze_spreadsheet",
            "text": "analyze_text",
        },
    )
    graph.add_edge("recognize", "extract")
    graph.add_edge("extract", "validate")
    graph.add_edge("validate", "export")
    for node in ("export", "analyze_spreadsheet", "analyze_text"):
        graph.add_edge(node, END)
    return graph.compile(checkpointer=checkpointer)


document_graph = build_document_graph()


def run_document_workflow(state: DocumentAnalysisState, thread_id: str) -> DocumentAnalysisState:
    """Run or resume a document task with SQLite checkpoints."""
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    config = {"configurable": {"thread_id": thread_id}}
    with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as connection, connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_workflow_runs (
                task_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT, error TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_workflow_attempts (
                id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT, error TEXT
            )"""
        )
    with SqliteSaver.from_conn_string(str(DATABASE_PATH)) as checkpointer:
        graph = build_document_graph(checkpointer)
        snapshot = graph.get_state(config)
        resume = bool(snapshot.next)
        if resume:
            previous = snapshot.values
            if any(previous.get(key) != state.get(key) for key in ("filename", "content", "expected_category")):
                raise ValueError("Pending workflow input differs from the requested document")
            task_id = previous["task_id"]
            graph_input = None
        else:
            task_id = uuid4().hex
            graph_input = {key: None for key in DocumentAnalysisState.__annotations__}
            graph_input.update({"locale": "zh-CN", **state, "task_id": task_id})
        with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as connection, connection:
            connection.execute(
                """INSERT INTO document_workflow_runs (task_id, thread_id, status)
                   VALUES (?, ?, 'running')
                   ON CONFLICT(task_id) DO UPDATE SET status='running', finished_at=NULL, error=NULL""",
                (task_id, thread_id),
            )
            connection.execute(
                """UPDATE document_workflow_attempts
                   SET status='interrupted', finished_at=CURRENT_TIMESTAMP
                   WHERE task_id=? AND status='running'""",
                (task_id,),
            )
            attempt_id = connection.execute(
                "INSERT INTO document_workflow_attempts (task_id, status) VALUES (?, 'running')",
                (task_id,),
            ).lastrowid
        try:
            result = graph.invoke(graph_input, config)
        except Exception as error:
            logging.exception("Document workflow %s failed", task_id)
            with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as connection, connection:
                connection.execute(
                    """UPDATE document_workflow_runs
                       SET status='failed', finished_at=CURRENT_TIMESTAMP, error=?
                       WHERE task_id=?""",
                    (f"{type(error).__name__}: {error}", task_id),
                )
                connection.execute(
                    """UPDATE document_workflow_attempts
                       SET status='failed', finished_at=CURRENT_TIMESTAMP, error=? WHERE id=?""",
                    (f"{type(error).__name__}: {error}", attempt_id),
                )
            raise
        with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as connection, connection:
            connection.execute(
                """UPDATE document_workflow_runs
                   SET status='complete', finished_at=CURRENT_TIMESTAMP WHERE task_id=?""",
                (task_id,),
            )
            connection.execute(
                """UPDATE document_workflow_attempts
                   SET status='complete', finished_at=CURRENT_TIMESTAMP WHERE id=?""",
                (attempt_id,),
            )
        return result
