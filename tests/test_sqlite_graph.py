
from pathlib import Path
from typing import TypedDict

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.sqlite import SqliteSaver


class TestState(TypedDict):
    message: str
    result: str


def process_node(state: TestState):
    return {
        "result": "Processed: " + state["message"]
    }


builder = StateGraph(TestState)

builder.add_node("process", process_node)
builder.add_edge(START, "process")
builder.add_edge("process", END)

graph_builder = builder


def main():

    db_dir = Path("data")
    db_dir.mkdir(exist_ok=True)

    db_path = db_dir / "workflow_test.db"

    with SqliteSaver.from_conn_string(
        str(db_path)
    ) as checkpointer:

        graph = graph_builder.compile(
            checkpointer=checkpointer
        )

        config = {
            "configurable": {
                "thread_id": "coo-test-001"
            }
        }

        result = graph.invoke(
            {"message": "COO document"},
            config=config
        )

        print("工作流执行结果：")
        print(result)

        print("\n保存的 Checkpoint：")
        saved = graph.get_state(config)
        print(saved.values)


if __name__ == "__main__":
    main()
