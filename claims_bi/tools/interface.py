"""Describe the mutually exclusive report operations using shared JSON Schema definitions."""

from copy import deepcopy
from functools import lru_cache

from ..agent.intent import MENU


@lru_cache(maxsize=1)
def _schema() -> dict:
    """Publish one strict function so every operation uses the same definition of each role."""
    from openai import pydantic_function_tool

    definitions = {
        "RequestedView": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["text", "number", "table", "chart", "dashboard"]},
                "quote": {
                    "type": "string",
                    "description": "Words explicitly requesting the delivery format.",
                },
            },
            "required": ["format", "quote"],
            "additionalProperties": False,
        }
    }
    branches = []
    for operation, (record, description) in MENU.items():
        schema = pydantic_function_tool(record)["function"]["parameters"]
        definitions.update(schema.pop("$defs", {}))
        props = schema["properties"]
        del props["presentation"], props["presentation_quote"]
        schema["properties"] = {
            "operation": {"type": "string", "enum": [operation]},
            **props,
            "view": {
                "description": "Null for the default display, including ordinary counts, rankings and breakdowns.",
                "anyOf": [{"$ref": "#/$defs/RequestedView"}, {"type": "null"}],
            },
        }
        schema.update(required=list(schema["properties"]), description=description)
        definitions[record.__name__] = schema
        branches.append({"$ref": "#/$defs/" + record.__name__})
    group = definitions["Group"]
    named_grain = deepcopy(group)
    fields = named_grain["properties"]
    fields.pop("row_cue")
    named_grain["required"] = list(fields)
    distinct_dates = deepcopy(group)
    fields = distinct_dates["properties"]
    fields["dimension"] = {"type": "string", "enum": ["day"]}
    fields["row_cue"] = {
        "type": "string",
        "description": "Source words expressly requesting separate dates when no day or daily cadence is named.",
    }
    definitions["Group"] = {"anyOf": [named_grain, distinct_dates]}
    context = deepcopy(definitions["ReferenceContext"])
    context["properties"]["use"]["enum"].remove("definition_needed")
    definitions["AnalyticalContext"] = context
    for op in ("aggregate", "share", "change", "ranking", "registry"):
        branch = definitions[MENU[op][0].__name__]
        fields = branch["properties"]
        context_list = fields.pop("reference_context")
        context_list["items"] = {"$ref": "#/$defs/AnalyticalContext"}
        fields["reference_context"] = context_list
        branch["required"] = list(fields)
    for name, first, removed in (
        ("Population", "current_state", ()),
        ("Clock", "source", ("occurrence",)),
        ("CurrentState", "state", ("qualification", "state_expression")),
        ("LinkRoles", "relationship", ("eligibility", "relationship_quote")),
    ):
        fields = definitions[name]["properties"].copy()
        for key in removed:
            fields.pop(key)
        fields = {first: fields.pop(first), **fields}
        definitions[name].update(properties=fields, required=list(fields))
    clock = definitions["Clock"]
    sources = clock["properties"]["source"]["enum"]
    choices = [{"type": "null", "description": "Use the catalog date for this population and measure."}]
    for historical, evidence in (
        (True, "Quote the action taken, including its subject, object or historical qualifier."),
        (False, "Quote the words selecting the visit date or an effective decision date as the reporting basis."),
    ):
        choice = deepcopy(clock)
        selected = [source for source in sources if source.startswith("recorded_") == historical]
        choice["properties"]["source"]["enum"] = selected
        choice["properties"]["quote"]["description"] = evidence
        choices.append(choice)
    definitions["Population"]["properties"]["clock"]["anyOf"] = choices
    for key, kind in (
        ("RelativeWindow", None),
        ("RollingDays", "rolling_days"),
        ("NamedPeriod", "named_calendar"),
        ("DateWindow", "date_endpoints"),
        ("RelativeBaseline", None),
    ):
        fields = definitions[key]["properties"].copy()
        selector = {"type": "string", "enum": [kind]} if kind else fields.pop("kind")
        fields = {"kind": selector, **fields}
        definitions[key].update(properties=fields, required=list(fields))
    return {
        "type": "function",
        "name": "submit_report",
        "strict": True,
        "description": "Submit one business decision, with cited analytical roles when calculation is possible.",
        "parameters": {
            "type": "object",
            "properties": {"request": {"anyOf": branches}},
            "required": ["request"],
            "additionalProperties": False,
            "$defs": definitions,
        },
    }


def tool_menu() -> list[dict]:
    """Return the fixed report function without exposing shared mutable state."""
    return [deepcopy(_schema())]


def unpack(raw: dict) -> tuple[str, dict]:
    """Translate the wire format to the durable operation without inferring business meaning."""
    if set(raw) != {"request"} or not isinstance(raw["request"], dict):
        raise ValueError("The planner returned an incomplete report request.")
    fields = deepcopy(raw["request"])
    operation = fields.pop("operation", None)
    if operation not in MENU or "view" not in fields:
        raise ValueError("The planner returned an unsupported operation envelope.")
    view = fields.pop("view")
    if view is not None and (
        not isinstance(view, dict) or set(view) != {"format", "quote"} or not isinstance(view["quote"], str)
    ):
        raise ValueError("The planner returned an invalid view.")
    fields["presentation"] = view["format"] if view else "auto"
    fields["presentation_quote"] = view["quote"] if view else None
    links = (fields.get("population") or {}).get("links")
    if isinstance(links, dict) and "eligibility" not in links:
        links["eligibility"] = (
            "same_link" if links.get("relationship") == "one_qualifying_product" else "same_claim"
        )
    period = fields.get("population", {}).get("window")
    for entry in (period, fields.get("baseline")):
        if isinstance(entry, dict) and entry.get("kind") in {
            "rolling_days",
            "named_calendar",
            "date_endpoints",
        }:
            entry.pop("kind")
    return operation, fields


def reconsider(operations: tuple[str, ...]) -> dict:
    """Reopen the decision only when its class itself is disputed."""
    tool = deepcopy(_schema())
    tool["name"] = "correct_operation"
    tool["description"] = (
        "Reconsider the decision using the confirmed reference or source. Preserve independently supported roles."
    )
    tool["parameters"]["properties"]["request"]["anyOf"] = [
        {"$ref": "#/$defs/" + MENU[op][0].__name__} for op in operations
    ]
    return tool


def check_replacement(first: dict, second: dict, allowed: tuple[str, ...], editable: tuple) -> None:
    """Conserve comparable accepted roles when a different analytical operation becomes necessary."""
    old_op, before = unpack(first)
    new_op, after = unpack(second)
    if new_op not in allowed:
        raise ValueError("The substituted operation was outside the permitted alternatives.")
    if old_op == "clarify":
        return
    mutable = {path[0] for path in editable}
    for field in (before.keys() & after.keys()) - mutable:
        if before[field] != after[field]:
            raise ValueError("An independently supported role was changed.")
    if new_op == old_op:
        return
    if {old_op, new_op} != {"aggregate", "registry"}:
        raise ValueError("A directory substitution would discard the requested analytical operation.")
    registry = after if new_op == "registry" else before
    facts = before if new_op == "registry" else after
    if "population" in facts and "filters" in registry:
        population = facts["population"]
        nonregistry = ("clock", "current_state", "window", "valuation", "links")
        if (
            any(population.get(field) for field in nonregistry)
            or population.get("filters") != registry["filters"]
        ):
            raise ValueError("A directory substitution would change an independent eligibility condition.")


def wire_paths(paths: tuple) -> list[list]:
    """Name the fields a repair can edit relative to its request object."""
    return [
        list(path)
        for path in dict.fromkeys(
            ("view",) if path[0] in {"presentation", "presentation_quote"} else path for path in paths
        )
    ]


def _at(node, path, definitions):
    """Find the exact schema of an object field or an item of an ordered collection."""
    if not path:
        return node
    if "$ref" in node:
        return _at(definitions[node["$ref"].rsplit("/", 1)[-1]], path, definitions)
    if "anyOf" in node:
        options = [choice for item in node["anyOf"] if (choice := _at(item, path, definitions)) is not None]
        if options:
            return options[0] if len(options) == 1 else {"anyOf": options}
        return None
    key, *tail = path
    nested = node.get("items") if isinstance(key, int) else node.get("properties", {}).get(key)
    return _at(nested, tail, definitions) if nested else None


def correction(operation: str, paths: tuple, *, previous_unit: str | None = None) -> tuple[dict, dict]:
    """Describe only the subtrees authorized by validation, retaining their actual types."""
    definitions = _schema()["parameters"]["$defs"]
    root = definitions[MENU[operation][0].__name__]
    permitted = sorted(map(tuple, wire_paths(paths)), key=len)
    fields, mapping = {}, {}
    for path in permitted:
        if any(path[: len(parent)] == parent for parent in mapping.values()):
            continue
        rule = _at(root, path, definitions)
        if not rule:
            continue
        if path == ("population", "window") and previous_unit:
            rule = deepcopy(definitions["RelativeWindow"])
            rule["properties"]["kind"] = {"type": "string", "enum": ["completed"]}
            rule["properties"]["unit"] = {"type": "string", "enum": [previous_unit]}
        name = "__".join(map(str, path))
        fields[name] = rule
        mapping[name] = path
    used = {}

    def collect(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].rsplit("/", 1)[-1]
                if name not in used:
                    used[name] = definitions[name]
                    collect(used[name])
            for part in node.values():
                collect(part)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    collect(fields)
    return {
        "type": "function",
        "name": "correct_fields",
        "strict": True,
        "description": "Return replacements for the identified fields of the previous request. Other fields are held fixed locally.",
        "parameters": {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
            **({"$defs": used} if used else {}),
        },
    }, mapping


def apply_correction(envelope: dict, updates: dict, mapping: dict) -> dict:
    """Apply permitted field replacements to a detached copy of the first submission."""
    if not mapping or not isinstance(updates, dict) or set(updates) != set(mapping):
        raise ValueError("The correction included unrecognized fields or omitted a required field.")
    repaired = deepcopy(envelope)
    for key, path in mapping.items():
        node = repaired["request"]
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = updates[key]
    return repaired
