"""Reconstruct ERP evidence from the trace without opening an HTTP client."""

from harness.erp import TOOLS


class RecordedReads:
    def __init__(self, events: list[dict]) -> None:
        # A resumed invoice can repeat a read before reaching its next checkpoint.
        self.pending = {
            event["name"]: event
            for event in events
            if event["kind"] == "tool" and event["request"].get("method") == "GET"
        }

    def call(self, name: str, args: dict, **_) -> dict | None:
        event = self.pending.pop(name, None)
        if event is None:
            raise ValueError(f"replay is missing the {name} response")
        request, response = event["request"], event["result"]
        if (
            request.get("args") != args
            or request.get("path") != TOOLS[name].path.format(**args)
            or response.get("status") not in (200, 404)
            or "body" not in response
        ):
            raise ValueError(f"replay has a mismatched {name} response")
        return response["body"]


def recorded_actions(
    plan: list[tuple[str, dict]], events: list[dict], outcome: dict,
    legacy_intents: list[dict],
) -> list[str]:
    receipts: dict[str, set[tuple[str, str]]] = {}
    for event in events:
        request, result = event["request"], event["result"]
        if event["kind"] == "tool" and request.get("method") == "POST" and result.get("body"):
            tool, key, args, action_id = event["name"], request["idempotency_key"], request["args"], result["body"]["id"]
        elif (event["kind"], event["name"]) == ("workflow", "action_reused"):
            tool, key, args, action_id = request["tool"], request["key"], request["args"], result["id"]
        else:
            continue
        if (tool, args) not in plan:
            raise ValueError("replay has a receipt for a different action plan")
        receipts.setdefault(tool, set()).add((key, action_id))

    actions = []
    for tool, args in plan:
        matches = receipts.get(tool, set())
        action_type, _ = TOOLS[tool].action
        if not matches:
            # Older runs could reuse a scoped intent without tracing the reuse.
            matches = {
                (intent["key"], intent["receipt"])
                for intent in legacy_intents
                if intent["tool"] == tool and intent["args"] == args
                and f"{action_type}:{intent['receipt']}" in outcome["actions"]
            }
        if len(matches) > 1:
            raise ValueError("replay has conflicting action receipts")
        if matches:
            _, receipt = matches.pop()
            actions.append(f"{action_type}:{receipt}")
    if actions != outcome["actions"] or (outcome["status"] != "failed" and len(actions) != len(plan)):
        raise ValueError("replay action receipts differ from the stored outcome")
    return actions
