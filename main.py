import time
from typing import Any, Optional

# Initialize .env and configuration before importing LLM-backed modules
from essay_agent.configs.app_config import settings
from essay_agent.ai_eval._intent_resolution import IntentResolutionEvaluator
from essay_agent.graph.evaluation import evaluate_tool_usage
from essay_agent.graph.run_graph import run_multi_agent_workflow


def evaluate_intent_resolution(
    user_message: str,
    response: Any,
    tool_calls: Any,
    evaluator: Optional[IntentResolutionEvaluator] = None,
) -> dict[str, Any]:
    """Evaluate intent resolution for a single prompt using a consistent execution trace."""
    judge = evaluator or IntentResolutionEvaluator(
        threshold=float(settings.get("evaluation.intent_threshold", 3))
    )
    response_str = str(response) if response else "No response generated"

    intent_result = judge(
        query=user_message,
        response=response_str,
        tool_calls=tool_calls,
    )

    return {
        "score": intent_result.get("intent_resolution", 0.0),
        "explanation": intent_result.get("intent_resolution_reason", "No explanation provided"),
        "result": intent_result.get("intent_resolution_result", "unknown"),
    }


def evaluate_single_prompt(
    user_message: str,
    graph: Any = None,
    evaluator: Optional[IntentResolutionEvaluator] = None,
) -> dict[str, Any]:
    """Run the multi-agent workflow once and evaluate both trajectory and intent resolution."""
    print(f"\n{'=' * 80}")
    print(f"EVALUATING PROMPT: {user_message}")
    print(f"{'=' * 80}")

    try:
        run_result = run_multi_agent_workflow(user_message, graph=graph)
        openai_messages = run_result["openai_messages"]
        final_response = run_result["final_response"] or "No response generated"

        _, trajectory_results = evaluate_tool_usage(
            user_message,
            outputs=openai_messages,
        )

        print("\n=== INTENT RESOLUTION EVALUATION ===")
        intent_results = evaluate_intent_resolution(
            user_message,
            final_response,
            openai_messages,
            evaluator=evaluator,
        )

        print(f"Intent Resolution Score: {intent_results['score']}/5")
        print(f"Result: {intent_results['result']}")
        print(f"Explanation: {intent_results['explanation']}")

        return {
            "trajectory_results": trajectory_results,
            "intent_results": intent_results,
            "response": final_response,
            "tool_calls": openai_messages,
        }
    except Exception as exc:
        print(f"Error evaluating prompt: {exc}")
        return {"error": str(exc)}


def evaluate_all_prompts(
    prompts: Optional[list[str]] = None,
    graph: Any = None,
    evaluator: Optional[IntentResolutionEvaluator] = None,
    delay_seconds: float = 5.0,
) -> dict[str, Any]:
    """Evaluate all configured test prompts sequentially."""
    test_prompts = prompts or [
        "Tell me about black holes in short.",
        "find 5 related news articles on trump , then review the summary for accuracy and coherence.",
    ]

    all_results: dict[str, Any] = {}
    for i, user_message in enumerate(test_prompts):
        if i > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        all_results[user_message] = evaluate_single_prompt(
            user_message,
            graph=graph,
            evaluator=evaluator,
        )

    print_evaluation_summary(all_results)
    return all_results


def print_evaluation_summary(all_results: dict[str, Any]) -> None:
    """Print a summary of all evaluation results."""
    print(f"\n{'=' * 80}")
    print("EVALUATION SUMMARY")
    print(f"{'=' * 80}")

    for i, (prompt, results) in enumerate(all_results.items(), 1):
        print(f"\nPrompt {i}: {prompt[:50]}...")
        if "error" in results:
            print(f"  ERROR: {results['error']}")
            continue

        intent_score = results.get("intent_results", {}).get("score", 0)
        print(f"  Intent Resolution Score: {intent_score}/5")

        trajectory_results = results.get("trajectory_results", {})
        for eval_type, result in trajectory_results.items():
            if result and isinstance(result, dict):
                score = result.get("score", 0)
                display_score = 1 if score is True else (0 if score is False else score)
                print(f"  {eval_type.title()} Trajectory Match: {display_score}")


def main() -> None:
    """Main entry point."""
    evaluate_all_prompts()


if __name__ == "__main__":
    main()
