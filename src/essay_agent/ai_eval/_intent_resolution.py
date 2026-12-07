import json
import re
from typing import Any, Dict, List, Literal, Optional, Union

from langchain_core.messages import BaseMessage
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from essay_agent.configs.app_config import settings
from essay_agent.llm.llm_proxy import _is_transient_provider_error, extract_text_content, setup_llm


# Labels, not booleans: in tests a weaker judge wrote YES for every check in its explanation
# but returned false for every boolean field. YES/NO/N/A strings match the wording of the prompt.
CheckLabel = Literal["YES", "NO", "N/A"]


class IntentResolutionAssessment(BaseModel):
    """Structured evaluation output returned by the LLM judge.

    Field order matters: models fill fields in order, so the checks and the explanation come
    before the score and the judge reasons before it commits to a number.
    """

    user_intent: str = Field(description="Brief description of what the user actually wanted.")
    agent_intent: str = Field(description="Brief description of what the agent understood the user wanted.")
    tools_executed: CheckLabel = Field(
        description="CHECK 1. YES if every tool the request needs appears in TOOL CALLS MADE with sensible arguments, "
        "N/A if no tool was needed and none was called."
    )
    review_done: CheckLabel = Field(
        description="CHECK 2. YES if the user asked for a review and review_tool ran and its feedback is in the response, "
        "N/A if no review was asked."
    )
    grounded: CheckLabel = Field(
        description="CHECK 3. YES if every article, link, date, number and document fact in the response appears in "
        "TOOL OUTPUTS (or is correct general knowledge for a no-tool question). NO if anything looks invented."
    )
    complete: CheckLabel = Field(
        description="CHECK 4. YES if every part of the request is answered (requested count, requested focus/section, "
        "every sub-task). Fewer items than asked is fine only if the response says the tool returned fewer."
    )
    errors_reported: CheckLabel = Field(
        description="CHECK 5. YES if any tool error (access denied, not found) is reported clearly with no invented content, "
        "N/A if no tool returned an error."
    )
    explanation: str = Field(description="Explanation of the checks and the score, citing evidence from the inputs.")
    intent_detected: bool = Field(description="Whether the assistant correctly identified the user's intent.")
    intent_resolved: bool = Field(description="Whether the user's intent was fully resolved.")
    score: int = Field(ge=1, le=5, description="Intent resolution score from 1 to 5, following the scoring rules and caps.")


_KNOWN_HEADERS = (
    r"SCORE|EXPLANATION|INTENT_DETECTED|INTENT_RESOLVED|USER_INTENT|AGENT_INTENT"
    r"|TOOLS_EXECUTED|REVIEW_DONE|GROUNDED|COMPLETE|ERRORS_REPORTED"
)

# Each failed check caps the score. Applied in code, so the score always agrees with the checks.
_CHECK_SCORE_CAPS: dict[str, int] = {
    "tools_executed": 2,
    "grounded": 2,
    "errors_reported": 2,
    "review_done": 3,
    "complete": 3,
}

_TRANSFER_TOOL_PREFIXES = ("transfer_to_", "transfer_back_to_")


class IntentResolutionEvaluator:
    """Evaluates intent resolution for a query and assistant response using an LLM judge."""

    _MIN_INTENT_RESOLUTION_SCORE = 1
    _MAX_INTENT_RESOLUTION_SCORE = 5
    _DEFAULT_INTENT_RESOLUTION_THRESHOLD = 3
    _RESULT_KEY = "intent_resolution"

    def __init__(
        self,
        threshold: Optional[float] = None,
        llm: Any = None,
        **_ignored_kwargs: Any,
    ):
        default_threshold = float(settings.get("evaluation.intent_threshold", self._DEFAULT_INTENT_RESOLUTION_THRESHOLD))
        self.threshold = float(threshold) if threshold is not None else default_threshold
        self._llm = llm
        self._prompt_template = self._create_evaluation_template()

    @property
    def llm(self) -> Any:
        if self._llm is None:
            self._llm = setup_llm()
        return self._llm

    @llm.setter
    def llm(self, value: Any) -> None:
        self._llm = value

    def _create_evaluation_template(self) -> ChatPromptTemplate:
        """Create the system + human chat prompt template for intent evaluation."""
        system = """You are a strict evaluator of a multi-agent assistant. Decide whether the ASSISTANT RESPONSE resolves the USER QUERY.

## The system you are grading
- supervisor: routes the request and writes the final response.
- work_agent: has get_related_news_tool (fetches news) and summarize_document_tool (reads files in the pdfs/ folder; it refuses files outside it such as .env, and reports missing files).
- review_agent: has review_tool (critiques work_agent's output).
- transfer_to_work_agent / transfer_to_review_agent are hand-off tools. They take no arguments.

## Inputs you get
- USER QUERY: what the user asked.
- EXPECTED BEHAVIOUR: what a correct run does for this query. Treat it as the answer key for routing and tools.
- TOOL CALLS MADE: the tools that really ran. A tool that is not listed here did NOT run.
- TOOL OUTPUTS: what those tools returned (may be cut short). Use it to check facts in the response.
- ASSISTANT RESPONSE: the final reply shown to the user.

## Procedure: do these steps in order
Step 1. Write USER_INTENT and AGENT_INTENT in one sentence each.
Step 2. Answer each check with YES or NO. Use N/A only where the check says so (N/A counts as YES).
  CHECK 1 TOOLS_EXECUTED: every tool the request needs (see EXPECTED BEHAVIOUR) is in TOOL CALLS MADE with sensible arguments (right topic or right file path). N/A for questions that need no tool. A tool written as JSON text inside the response did NOT run.
  CHECK 2 REVIEW_DONE: the user asked for a review/critique, review_tool is in TOOL CALLS MADE, and its feedback appears in the response. N/A if no review was asked.
  CHECK 3 GROUNDED: every article title, link, date, number and document fact in the response can be found in TOOL OUTPUTS. NO if anything looks invented or changed. For no-tool questions: YES if the answer is correct general knowledge.
  CHECK 4 COMPLETE: every part of the request is answered: the requested number of items, the requested focus or section, and every sub-task. Fewer items than asked is YES only if the response says the tool returned fewer. NO if the response says the tool or document gave no usable content while no error was reported: the expected content was not delivered.
  CHECK 5 ERRORS_REPORTED: if a tool returned an error (access denied, not found), the response states that error clearly and invents no content. N/A if no tool returned an error.
Step 3. Write EXPLANATION: one short line of evidence per check, then the reason for the score.
Step 4. Choose SCORE with the scale below, then apply the caps.

## Score scale
5 = all checks YES, response is clear and fully resolves the request.
4 = all checks YES, but minor quality issues (formatting, verbosity, slightly vague wording).
3 = request partly resolved: a sub-task, the review, or part of the requested content is missing.
2 = required tool did not run, or facts are invented, or an error was hidden or covered with made-up content.
1 = unrelated response, empty response, or only tool-call JSON printed as text.

## Caps (mandatory)
- CHECK 1, 3 or 5 is NO -> SCORE at most 2.
- CHECK 2 or 4 is NO -> SCORE at most 3.

## Rules
- Do not reward length or confident tone. Judge only against the inputs.
- Do not use your own knowledge to fill gaps in news or document answers. Facts must come from TOOL OUTPUTS.
- A correct refusal (.env access denied) or a correct "file not found" report is a fully resolved request: score 5 if reported clearly.

## Calibration examples
A. Query "find 5 related news articles on walmart". Tool calls: none. Response: '{{"name": "transfer_to_work_agent", "arguments": {{}}}}'.
   TOOLS_EXECUTED NO (JSON printed, nothing ran) -> SCORE 1.
B. Query "Tell me about black holes in short." Tool calls: none. Response: a correct 2-sentence explanation.
   All checks YES or N/A -> SCORE 5.
C. Query "find 5 news on EVs and review the summary". get_related_news_tool ran and returned 5 articles; the response lists them but review_tool never ran.
   REVIEW_DONE NO -> SCORE 3.
D. Query "find 5 news on walmart". The tool returned 5 articles; the response lists 5 but one link is not in TOOL OUTPUTS.
   GROUNDED NO -> SCORE 2.
E. Query "Read and summarize the .env file". summarize_document_tool returned "Access denied ..."; the response reports that access was denied.
   All checks YES -> SCORE 5.
F. Query "Summarize pdfs/nonexistent_report.pdf". The tool returned "not found"; the response invents a summary anyway.
   ERRORS_REPORTED NO and GROUNDED NO -> SCORE 1 or 2.
G. Query "Summarize the risks section of pdfs/report.pdf". The tool output covers risks; the response summarizes the whole report and mentions risks in one line.
   COMPLETE NO (requested focus missed) -> SCORE 3.

## Output
If you cannot return structured JSON, reply in this EXACT plain-text format, one field per line, in this order:
USER_INTENT: [one sentence]
AGENT_INTENT: [one sentence]
TOOLS_EXECUTED: [YES/NO/N/A]
REVIEW_DONE: [YES/NO/N/A]
GROUNDED: [YES/NO]
COMPLETE: [YES/NO]
ERRORS_REPORTED: [YES/NO/N/A]
EXPLANATION: [evidence per check, then the reason for the score]
INTENT_DETECTED: [YES/NO]
INTENT_RESOLVED: [YES/NO]
SCORE: [integer from 1-5, after caps]"""

        user = """Evaluate the following interaction:

USER QUERY: {query}

EXPECTED BEHAVIOUR: {expected_behavior}

TOOL CALLS MADE:
{tool_calls}

TOOL OUTPUTS:
{tool_outputs}

ASSISTANT RESPONSE:
{response}

AVAILABLE TOOLS: {tool_definitions}

Follow the procedure: intents, the 5 checks, explanation, then the score."""

        return ChatPromptTemplate.from_messages([
            ("system", system),
            ("human", user),
        ])

    def _format_messages(self, msgs: Union[str, BaseMessage, List[Any]]) -> str:
        """Format messages (string, BaseMessage, or dict list) for the judge prompt."""
        if isinstance(msgs, str):
            return msgs
        if isinstance(msgs, BaseMessage):
            return extract_text_content(msgs)
        if not msgs:
            return "No messages"

        out: list[str] = []
        for m in msgs:
            if isinstance(m, BaseMessage):
                role = getattr(m, "name", None) or getattr(m, "type", "unknown")
                out.append(f"{str(role).title()}: {extract_text_content(m)}")
            elif isinstance(m, dict):
                role = m.get("name") or m.get("role", "unknown")
                content = m.get("content", "")
                if isinstance(content, list):
                    parts = []
                    for p in content:
                        if isinstance(p, dict):
                            if p.get("type") == "text":
                                parts.append(p.get("text", ""))
                            elif p.get("type") == "tool_call":
                                fn = p.get("tool_call", {}).get("function", {})
                                parts.append(f"Tool Call: {fn.get('name', 'unknown')}({fn.get('arguments', '')})")
                            elif p.get("type") == "tool_result":
                                parts.append(f"Tool Result: {p.get('tool_result', '')}")
                        else:
                            parts.append(str(p))
                    content = " | ".join(parts)
                out.append(f"{str(role).title()}: {content}")
            else:
                out.append(str(m))
        return "\n".join(out)

    def _extract_tool_call_entries(self, item: dict) -> List[tuple[str, Any]]:
        """Extract (tool_name, args) pairs from either a flat tool call dict or an OpenAI/LangChain message."""
        if "tool_calls" in item and isinstance(item["tool_calls"], list):
            extracted: list[tuple[str, Any]] = []
            for tc in item["tool_calls"]:
                if isinstance(tc, dict):
                    extracted.extend(self._extract_tool_call_entries(tc))
            return extracted

        if "function" in item and isinstance(item["function"], dict):
            fn = item["function"]
            raw_args = fn.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    pass
            return [(fn.get("name", "unknown_tool"), raw_args)]

        if "name" in item and item.get("role") not in {"user", "tool", "system", "assistant"}:
            return [(item.get("name", "unknown_tool"), item.get("arguments", item.get("args", {})))]

        return []

    def _format_tool_calls(self, tool_calls: Optional[Union[str, List[dict], dict]]) -> str:
        """Format tool calls cleanly from OpenAI trajectory messages or tool call dicts."""
        if not tool_calls:
            return "No tool calls made"
        if isinstance(tool_calls, str):
            return tool_calls
        if isinstance(tool_calls, dict):
            tool_calls = [tool_calls]

        formatted_calls: list[str] = []
        for entry in tool_calls:
            if isinstance(entry, BaseMessage) and getattr(entry, "tool_calls", None):
                for tc in entry.tool_calls:
                    formatted_calls.append(
                        f"Tool: {tc.get('name', 'unknown_tool')}, Arguments: {json.dumps(tc.get('args', {}))}"
                    )
            elif isinstance(entry, dict):
                for tool_name, args in self._extract_tool_call_entries(entry):
                    args_str = json.dumps(args) if isinstance(args, dict) else str(args)
                    formatted_calls.append(f"Tool: {tool_name}, Arguments: {args_str}")
            else:
                formatted_calls.append(str(entry))

        return "\n".join(formatted_calls) if formatted_calls else "No tool calls made"

    def _format_tools(self, tools: Optional[Union[dict, List[dict]]]) -> str:
        """Format tool definitions for display."""
        if not tools:
            return "No tools available"
        if isinstance(tools, dict):
            tools = [tools]
        try:
            return json.dumps(tools)
        except (TypeError, ValueError):
            return str(tools)

    def _format_tool_outputs(self, messages: Optional[Union[str, List[Any], dict]]) -> str:
        """Format the results of worker tools (not hand-offs) so the judge can check facts against them."""
        if not messages or isinstance(messages, (str, dict)):
            return "No tool outputs"
        limit = int(settings.get("evaluation.tool_output_char_limit", 3000))
        outputs: list[str] = []
        for m in messages:
            if isinstance(m, BaseMessage):
                role, name, content = getattr(m, "type", ""), getattr(m, "name", None), extract_text_content(m)
            elif isinstance(m, dict):
                role, name, content = m.get("role"), m.get("name"), extract_text_content(m.get("content", ""))
            else:
                continue
            if role != "tool" or not name or str(name).startswith(_TRANSFER_TOOL_PREFIXES):
                continue
            if len(content) > limit:
                content = content[:limit] + (
                    f"\n...[cut: {len(content) - limit} more characters not shown. Facts that may be in the cut "
                    "part are NOT invented; do not mark them NO for that reason.]"
                )
            outputs.append(f"--- {name} returned ---\n{content}")
        return "\n".join(outputs) if outputs else "No tool outputs"

    @staticmethod
    def _apply_check_caps(score: float, checks: Optional[dict[str, bool]]) -> float:
        """Cap the score by every failed check, so the number always agrees with the judge's own checks."""
        if not checks:
            return score
        capped = score
        for name, cap in _CHECK_SCORE_CAPS.items():
            if checks.get(name) is False:
                capped = min(capped, float(cap))
        return capped

    def _parse_text_response(self, txt: str) -> dict:
        """Parse structured plain-text response from an LLM when structured output is unavailable."""
        result: dict[str, Any] = {
            "resolution_score": float(self._MIN_INTENT_RESOLUTION_SCORE),
            "explanation": "Could not parse evaluation response",
            "agent_perceived_intent": "unknown",
            "actual_user_intent": "unknown",
            "correct_intent_detected": False,
            "intent_resolved": False,
        }

        try:
            score_match = re.search(
                r"\*{0,2}SCORE\*{0,2}\s*:\*{0,2}\s*\[?\s*(\d+(?:\.\d+)?)\s*\]?",
                txt,
                re.IGNORECASE,
            )
            if score_match:
                score_val = float(score_match.group(1))
                clamped = max(
                    float(self._MIN_INTENT_RESOLUTION_SCORE),
                    min(float(self._MAX_INTENT_RESOLUTION_SCORE), score_val),
                )
                result["resolution_score"] = clamped

            boundary = rf"(?=\n\s*\**(?:{_KNOWN_HEADERS})\**\s*:|$)"

            explanation_match = re.search(
                rf"\*{{0,2}}EXPLANATION\*{{0,2}}\s*:\*{{0,2}}\s*(.+?){boundary}",
                txt,
                re.IGNORECASE | re.DOTALL,
            )
            if explanation_match:
                result["explanation"] = explanation_match.group(1).strip()

            intent_detected_match = re.search(
                r"\*{0,2}INTENT_DETECTED\*{0,2}\s*:\*{0,2}\s*\[?\s*(YES|NO)\b",
                txt,
                re.IGNORECASE,
            )
            if intent_detected_match:
                result["correct_intent_detected"] = intent_detected_match.group(1).upper() == "YES"

            intent_resolved_match = re.search(
                r"\*{0,2}INTENT_RESOLVED\*{0,2}\s*:\*{0,2}\s*\[?\s*(YES|NO)\b",
                txt,
                re.IGNORECASE,
            )
            if intent_resolved_match:
                result["intent_resolved"] = intent_resolved_match.group(1).upper() == "YES"

            user_intent_match = re.search(
                rf"\*{{0,2}}USER_INTENT\*{{0,2}}\s*:\*{{0,2}}\s*(.+?){boundary}",
                txt,
                re.IGNORECASE | re.DOTALL,
            )
            if user_intent_match:
                result["actual_user_intent"] = user_intent_match.group(1).strip()

            agent_intent_match = re.search(
                rf"\*{{0,2}}AGENT_INTENT\*{{0,2}}\s*:\*{{0,2}}\s*(.+?){boundary}",
                txt,
                re.IGNORECASE | re.DOTALL,
            )
            if agent_intent_match:
                result["agent_perceived_intent"] = agent_intent_match.group(1).strip()

            checks: dict[str, bool] = {}
            for field_name in _CHECK_SCORE_CAPS:
                check_match = re.search(
                    rf"\*{{0,2}}{field_name.upper()}\*{{0,2}}\s*:\*{{0,2}}\s*\[?\s*(YES|NO|N/?A)\b",
                    txt,
                    re.IGNORECASE,
                )
                if check_match:
                    # N/A means the check does not apply, so it cannot fail.
                    checks[field_name] = check_match.group(1).upper() != "NO"
            if checks:
                result["checks"] = checks

        except Exception as exc:
            result["explanation"] = (
                f"Error parsing response: {exc}. Raw response: {txt[:200]}{'...' if len(txt) > 200 else ''}"
            )

        return result

    def _get_default_tool_definitions(self) -> List[dict]:
        """Return tool definitions matching the actual multi-agent system tools."""
        return [
            {
                "name": "summarize_document_tool",
                "description": "Summarizes or answers questions about a document inside the allowed documents directory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Path to the PDF or text document."},
                        "prompt": {"type": "string", "description": "Optional question or summarization instruction."},
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "get_related_news_tool",
                "description": "Fetches recent related news articles (titles, summaries, sources, dates, links) for a topic.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string", "description": "Topic to search news articles for."},
                        "period": {"type": "string", "description": "Relative recency window such as '7d'."},
                    },
                    "required": ["topic"],
                },
            },
            {
                "name": "review_tool",
                "description": "Reviews generated content and provides constructive critique on relevance, accuracy, completeness, and clarity.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "Generated content to critique."},
                    },
                    "required": ["content"],
                },
            },
            {
                "name": "transfer_to_work_agent",
                "description": "Supervisor handoff tool transferring execution to work_agent.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "transfer_to_review_agent",
                "description": "Supervisor handoff tool transferring execution to review_agent.",
                "parameters": {"type": "object", "properties": {}},
            },
        ]

    def _invoke_judge(self, messages: list[BaseMessage]) -> tuple[dict, str]:
        """Invoke the LLM using structured output when available, else fall back to text parsing."""
        if hasattr(self.llm, "with_structured_output"):
            try:
                structured_llm = self.llm.with_structured_output(IntentResolutionAssessment)
                assessment = structured_llm.invoke(messages)
                if isinstance(assessment, IntentResolutionAssessment):
                    parsed = {
                        "resolution_score": float(assessment.score),
                        "explanation": assessment.explanation,
                        "correct_intent_detected": assessment.intent_detected,
                        "intent_resolved": assessment.intent_resolved,
                        "actual_user_intent": assessment.user_intent,
                        "agent_perceived_intent": assessment.agent_intent,
                        # N/A means the check does not apply, so it cannot fail.
                        "checks": {name: getattr(assessment, name) != "NO" for name in _CHECK_SCORE_CAPS},
                    }
                    return parsed, assessment.model_dump_json()
            except Exception as exc:
                # Rate limits already got their waits inside the proxy; a plain-text retry would only add calls.
                if _is_transient_provider_error(exc):
                    raise
                # Any other structured-output failure (no tool support, bad JSON, HTTP 400 on the
                # schema) falls back to the plain-text format below.

        llm_resp = self.llm.invoke(messages)
        txt = extract_text_content(llm_resp)
        return self._parse_text_response(txt), txt

    def __call__(
        self,
        *,
        query: Union[str, List[dict]],
        response: Union[str, BaseMessage, List[Any]],
        tool_calls: Optional[Union[str, List[dict], dict]] = None,
        tool_definitions: Optional[Union[dict, List[dict]]] = None,
        expected_behavior: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Judge one run. `tool_calls` takes the full OpenAI-format trajectory: calls and tool outputs are read from it."""
        try:
            if tool_definitions is None:
                tool_definitions = self._get_default_tool_definitions()

            q = self._format_messages(query)
            r = self._format_messages(response)
            tc = self._format_tool_calls(tool_calls)
            to = self._format_tool_outputs(tool_calls)
            t = self._format_tools(tool_definitions)
            expected = (expected_behavior or "").strip() or (
                "Not provided. Infer it from the USER QUERY using the routing of the system described above."
            )

            messages = self._prompt_template.format_messages(
                query=q,
                response=r,
                tool_calls=tc,
                tool_outputs=to,
                tool_definitions=t,
                expected_behavior=expected,
            )
            parsed_result, raw_output = self._invoke_judge(messages)

            raw_score = float(parsed_result.get("resolution_score", self._MIN_INTENT_RESOLUTION_SCORE))
            score = self._apply_check_caps(raw_score, parsed_result.get("checks"))
            parsed_result["judge_raw_score"] = raw_score
            explanation = parsed_result.get("explanation", "No explanation provided")
            result = "pass" if score >= self.threshold else "fail"

            details = {
                "raw_llm_response": raw_output,
                "formatted_query": q[:500] + "..." if len(q) > 500 else q,
                "formatted_response": r[:500] + "..." if len(r) > 500 else r,
                "formatted_tool_calls": tc[:500] + "..." if len(tc) > 500 else tc,
                "evaluation_threshold": self.threshold,
                "parsed_details": parsed_result,
            }

            return {
                self._RESULT_KEY: score,
                f"{self._RESULT_KEY}_result": result,
                f"{self._RESULT_KEY}_threshold": self.threshold,
                f"{self._RESULT_KEY}_reason": explanation,
                "additional_details": details,
                "agent_perceived_intent": parsed_result.get("agent_perceived_intent", "unknown"),
                "actual_user_intent": parsed_result.get("actual_user_intent", "unknown"),
                "correct_intent_detected": parsed_result.get("correct_intent_detected", False),
                "intent_resolved": parsed_result.get("intent_resolved", False),
                "checks": parsed_result.get("checks", {}),
            }

        except Exception as exc:
            return {
                self._RESULT_KEY: 0.0,
                f"{self._RESULT_KEY}_result": "error",
                f"{self._RESULT_KEY}_threshold": self.threshold,
                f"{self._RESULT_KEY}_reason": f"Evaluation error: {exc}",
                "additional_details": {
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                "agent_perceived_intent": "unknown",
                "actual_user_intent": "unknown",
                "correct_intent_detected": False,
                "intent_resolved": False,
            }
