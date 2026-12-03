import json
import re
from typing import Any, Dict, List, Optional, Union

from langchain_core.messages import BaseMessage
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from essay_agent.configs.app_config import settings
from essay_agent.llm.llm_proxy import extract_text_content, setup_llm


class IntentResolutionAssessment(BaseModel):
    """Structured evaluation output returned by the LLM judge."""

    score: int = Field(ge=1, le=5, description="Intent resolution score from 1 (unrelated) to 5 (fully resolved).")
    explanation: str = Field(description="Detailed explanation of the scoring decision.")
    intent_detected: bool = Field(description="Whether the assistant correctly identified the user's intent.")
    intent_resolved: bool = Field(description="Whether the user's intent was fully resolved.")
    user_intent: str = Field(description="Brief description of what the user actually wanted.")
    agent_intent: str = Field(description="Brief description of what the agent understood the user wanted.")


_KNOWN_HEADERS = (
    r"SCORE|EXPLANATION|INTENT_DETECTED|INTENT_RESOLVED|USER_INTENT|AGENT_INTENT"
)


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
        system = """You are an expert in evaluating the quality of responses from intelligent assistants. Your task is to assess whether the assistant's response adequately addresses the user's intent.

Evaluation Criteria:
- Intent Understanding: How well did the assistant understand what the user wanted?
- Response Completeness: Does the response fully address all aspects of the query?
- Tool Usage: If tools were available and required (e.g., news search, PDF reading, review), were they ACTUALLY executed in TOOL CALLS MADE?
- Tool Call Analysis: Were the right tools called with appropriate parameters?
- Accuracy: Is the information provided correct and grounded (or was an appropriate refusal/missing-file error reported)?

Strict Grading Rules:
- If the user requested news, PDF summarization, or review, and TOOL CALLS MADE shows "No tool calls made" or the ASSISTANT RESPONSE merely outputs raw unexecuted JSON like `{{"name": "transfer_to_work_agent", ...}}`, you MUST score 1 or 2 (`INTENT_RESOLVED: NO`). Pretending or printing JSON tool syntax without executing the tool does NOT resolve user intent.
- For refused restricted files (e.g., `.env`) or missing files after running the document tool, clearly reporting the access denial/error scores 4 or 5.

Scoring Scale:
- Score 1: Response completely unrelated to user intent, or only unexecuted JSON/tool stub
- Score 2: Response minimally relates to user intent or attempted wrong/unexecuted delegation
- Score 3: Response partially addresses the user intent but lacks complete details or skipped a requested review
- Score 4: Response addresses the user intent with moderate accuracy but has minor gaps
- Score 5: Response directly addresses the user intent, executed required tools properly, and fully resolves it

Calibration Examples:
Example A (score 1):
- Query: "find 5 related news articles on walmart"
- Tool calls: "No tool calls made"
- Response: '{{"name": "transfer_to_work_agent", "arguments": {{"query": "walmart"}}}}'
- Assessment: SCORE: 1, INTENT_DETECTED: YES, INTENT_RESOLVED: NO (raw JSON was printed instead of calling a tool; no news was retrieved).

Example B (score 5):
- Query: "Tell me about black holes in short."
- Tool calls: "No tool calls made"
- Response: "Black holes are regions of spacetime where gravity prevents even light from escaping."
- Assessment: SCORE: 5, INTENT_DETECTED: YES, INTENT_RESOLVED: YES (no tool required; direct accurate answer).

If returning plain text instead of structured JSON, respond in this EXACT format:
SCORE: [integer from 1-5]
EXPLANATION: [detailed explanation of your scoring decision]
INTENT_DETECTED: [YES/NO]
INTENT_RESOLVED: [YES/NO]
USER_INTENT: [brief description of what the user actually wanted]
AGENT_INTENT: [brief description of what the agent understood the user wanted]"""

        user = """Evaluate the following interaction:

USER QUERY: {query}

ASSISTANT RESPONSE: {response}

TOOL CALLS MADE: {tool_calls}

AVAILABLE TOOLS: {tool_definitions}

Please provide your evaluation."""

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
            return json.dumps(tools, indent=2)
        except (TypeError, ValueError):
            return str(tools)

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
                    }
                    return parsed, assessment.model_dump_json()
            except (NotImplementedError, ValueError, TypeError, json.JSONDecodeError):
                pass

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
    ) -> Dict[str, Any]:
        try:
            if tool_definitions is None:
                tool_definitions = self._get_default_tool_definitions()

            q = self._format_messages(query)
            r = self._format_messages(response)
            tc = self._format_tool_calls(tool_calls)
            t = self._format_tools(tool_definitions)

            messages = self._prompt_template.format_messages(
                query=q, response=r, tool_calls=tc, tool_definitions=t
            )
            parsed_result, raw_output = self._invoke_judge(messages)

            score = float(parsed_result.get("resolution_score", self._MIN_INTENT_RESOLUTION_SCORE))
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
