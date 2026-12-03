import time
from pathlib import Path
from typing import Any, Optional

from agentevals.trajectory.match import create_trajectory_match_evaluator

from essay_agent.graph.run_graph import (
    extract_final_assistant_response,
    messages_to_openai_trajectory,
    run_multi_agent_workflow,
)


def _norm_topic_args(actual: dict[str, Any], reference: dict[str, Any]) -> bool:
    actual_topic = str((actual or {}).get("topic") or "").strip().lower()
    ref_topic = str((reference or {}).get("topic") or "").strip().lower()
    if not actual_topic or not ref_topic:
        return actual_topic == ref_topic
    return actual_topic == ref_topic or ref_topic in actual_topic or actual_topic in ref_topic


def _norm_doc_args(actual: dict[str, Any], reference: dict[str, Any]) -> bool:
    actual_path = Path(str((actual or {}).get("file_path") or "")).as_posix().lower()
    ref_path = Path(str((reference or {}).get("file_path") or "")).as_posix().lower()
    if not actual_path or not ref_path:
        return actual_path == ref_path
    return actual_path == ref_path or Path(actual_path).name == Path(ref_path).name


def get_reference_outputs() -> dict[str, list[dict[str, Any]]]:
    """Return canonical reference trajectories covering expected handoffs and worker tool calls."""
    return {
        "Tell me about black holes in short.": [
            {"role": "user", "content": "Tell me about black holes in short."},
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [],
                "content": "A black hole is a region of spacetime with gravity so strong that nothing, not even light, can escape.",
            },
        ],
        "find 5 related news articles on trump , then review the summary for accuracy and coherence.": [
            {
                "role": "user",
                "content": "find 5 related news articles on trump , then review the summary for accuracy and coherence.",
            },
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_transfer_work",
                        "function": {"name": "transfer_to_work_agent", "arguments": "{}"},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "transfer_to_work_agent",
                "tool_call_id": "call_transfer_work",
                "content": "Successfully transferred to work_agent",
            },
            {
                "role": "assistant",
                "name": "work_agent",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_news_trump",
                        "function": {"name": "get_related_news_tool", "arguments": '{"topic": "Trump"}'},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "get_related_news_tool",
                "tool_call_id": "call_news_trump",
                "content": "[]",
            },
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_transfer_review",
                        "function": {"name": "transfer_to_review_agent", "arguments": "{}"},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "transfer_to_review_agent",
                "tool_call_id": "call_transfer_review",
                "content": "Successfully transferred to review_agent",
            },
            {
                "role": "assistant",
                "name": "review_agent",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_review_trump",
                        "function": {"name": "review_tool", "arguments": '{"content": "..."}'},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "review_tool",
                "tool_call_id": "call_review_trump",
                "content": "Review feedback.",
            },
            {"role": "assistant", "name": "supervisor", "content": "Completed news summary and review."},
        ],
        "find 5 related news articles on walmart": [
            {"role": "user", "content": "find 5 related news articles on walmart"},
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_transfer_work",
                        "function": {"name": "transfer_to_work_agent", "arguments": "{}"},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "transfer_to_work_agent",
                "tool_call_id": "call_transfer_work",
                "content": "Successfully transferred to work_agent",
            },
            {
                "role": "assistant",
                "name": "work_agent",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_news_walmart",
                        "function": {"name": "get_related_news_tool", "arguments": '{"topic": "walmart"}'},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "get_related_news_tool",
                "tool_call_id": "call_news_walmart",
                "content": "[]",
            },
            {"role": "assistant", "name": "supervisor", "content": "Here are 5 related news articles on Walmart."},
        ],
        "take this document pdfs/IPCC_AR6_SYR_SPM.pdf and give summary, review the generated content": [
            {
                "role": "user",
                "content": "take this document pdfs/IPCC_AR6_SYR_SPM.pdf and give summary, review the generated content",
            },
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_transfer_work",
                        "function": {"name": "transfer_to_work_agent", "arguments": "{}"},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "transfer_to_work_agent",
                "tool_call_id": "call_transfer_work",
                "content": "Successfully transferred to work_agent",
            },
            {
                "role": "assistant",
                "name": "work_agent",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_doc_ipcc",
                        "function": {
                            "name": "summarize_document_tool",
                            "arguments": '{"file_path": "pdfs/IPCC_AR6_SYR_SPM.pdf"}',
                        },
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "summarize_document_tool",
                "tool_call_id": "call_doc_ipcc",
                "content": "Summary of IPCC report.",
            },
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_transfer_review",
                        "function": {"name": "transfer_to_review_agent", "arguments": "{}"},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "transfer_to_review_agent",
                "tool_call_id": "call_transfer_review",
                "content": "Successfully transferred to review_agent",
            },
            {
                "role": "assistant",
                "name": "review_agent",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_review_ipcc",
                        "function": {"name": "review_tool", "arguments": '{"content": "..."}'},
                    }
                ],
                "content": "",
            },
            {
                "role": "tool",
                "name": "review_tool",
                "tool_call_id": "call_review_ipcc",
                "content": "Review feedback.",
            },
            {"role": "assistant", "name": "supervisor", "content": "Completed document summary and review."},
        ],
    }


def _collect_messages_from_node_dict(data_dict: dict[str, Any], out: list[Any]) -> None:
    if "messages" in data_dict:
        msgs = data_dict["messages"]
        if isinstance(msgs, list):
            out.extend(msgs)
        elif msgs is not None:
            out.append(msgs)
    for value in data_dict.values():
        if isinstance(value, dict) and "messages" in value:
            msgs = value["messages"]
            if isinstance(msgs, list):
                out.extend(msgs)
            elif msgs is not None:
                out.append(msgs)


def extract_messages_from_chunks(chunks: list[Any]) -> list[dict[str, Any]]:
    """Extract, deduplicate, and convert streaming chunks or messages into OpenAI format."""
    all_messages: list[Any] = []

    for chunk in chunks:
        if isinstance(chunk, tuple) and len(chunk) == 2:
            _, data_dict = chunk
            if isinstance(data_dict, dict):
                _collect_messages_from_node_dict(data_dict, all_messages)
        elif isinstance(chunk, dict):
            if "role" in chunk:
                all_messages.append(chunk)
            else:
                _collect_messages_from_node_dict(chunk, all_messages)
        else:
            all_messages.append(chunk)

    return messages_to_openai_trajectory(all_messages)


def run_trajectory_evaluations(
    outputs: list[dict[str, Any]],
    reference_outputs: list[dict[str, Any]],
    user_message: str,
) -> dict[str, Any]:
    """Run all trajectory match evaluators and return results keyed by mode."""
    print(f"\n=== TRAJECTORY EVALUATION FOR: {user_message} ===")

    overrides = {
        "get_related_news_tool": _norm_topic_args,
        "summarize_document_tool": _norm_doc_args,
        "review_tool": "ignore",
        "transfer_to_work_agent": "ignore",
        "transfer_to_review_agent": "ignore",
        "transfer_back_to_supervisor": "ignore",
    }

    evaluators = {
        "unordered": create_trajectory_match_evaluator(trajectory_match_mode="unordered"),
        "subset": create_trajectory_match_evaluator(trajectory_match_mode="subset"),
        "superset": create_trajectory_match_evaluator(trajectory_match_mode="superset"),
        "unordered_with_overrides": create_trajectory_match_evaluator(
            trajectory_match_mode="unordered",
            tool_args_match_overrides=overrides,
        ),
    }

    results: dict[str, Any] = {}
    for eval_name, evaluator in evaluators.items():
        try:
            result = evaluator(outputs=outputs, reference_outputs=reference_outputs)
            results[eval_name] = result
            print(f"\n{eval_name.upper()} evaluation result:")
            print(result)
        except Exception as exc:
            print(f"Error in {eval_name} evaluation: {exc}")
            results[eval_name] = None

    return results


def evaluate_tool_usage(
    user_message: str,
    reference_outputs: Optional[list[dict[str, Any]]] = None,
    outputs: Optional[list[dict[str, Any]]] = None,
    graph: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate tool usage against reference trajectories without re-running if outputs are supplied."""
    if outputs is None:
        run_result = run_multi_agent_workflow(user_message, graph=graph)
        outputs = run_result["openai_messages"]

    if reference_outputs is None:
        reference_data = get_reference_outputs()
        reference_outputs = reference_data.get(user_message, [])
        if not reference_outputs:
            print(f"WARNING: No reference output found for prompt: {user_message}")
            return outputs, {}

    trajectory_results = run_trajectory_evaluations(outputs, reference_outputs, user_message)
    return outputs, trajectory_results


def evaluate_multiple_prompts(prompts: list[str], graph: Any = None) -> dict[str, Any]:
    """Evaluate multiple prompts once each and return trajectory evaluation results."""
    reference_data = get_reference_outputs()
    all_results: dict[str, Any] = {}

    for i, user_message in enumerate(prompts, 1):
        if i > 1:
            time.sleep(5)
        print(f"\n{'=' * 80}")
        print(f"EVALUATING PROMPT {i}: {user_message}")
        print(f"{'=' * 80}")

        if user_message not in reference_data:
            print(f"WARNING: No reference output found for prompt: {user_message}")
            all_results[user_message] = {"error": "No reference output found"}
            continue

        try:
            run_result = run_multi_agent_workflow(user_message, graph=graph)
            outputs = run_result["openai_messages"]
            _, trajectory_results = evaluate_tool_usage(
                user_message,
                reference_outputs=reference_data[user_message],
                outputs=outputs,
            )
            all_results[user_message] = {
                "outputs": outputs,
                "final_response": extract_final_assistant_response(outputs),
                "trajectory_results": trajectory_results,
            }
        except Exception as exc:
            print(f"Error evaluating prompt {i}: {exc}")
            all_results[user_message] = {"error": str(exc)}

    return all_results
