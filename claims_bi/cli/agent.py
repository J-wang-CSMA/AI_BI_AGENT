"""Serve the assignment's single-JSON CLI and optional local receipts."""

from argparse import ArgumentParser
from contextlib import nullcontext
from datetime import date
import json
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from ..config import ConfigurationError, load_env
from ..agent.run_state import Run
from ..telemetry.tracing import annotate, trace_session
from ..presentation.views import FORMATS
from ..agent.service import answer


def write_receipt(directory, question, as_of, response):
    """Write full admitted results or a content-free record for privacy stops and errors."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    if response["route"] == "privacy" or response["outcome"] in {"restricted", "error"}:
        record = {key: response[key] for key in ("outcome", "path", "elapsed_ms")}
        if response["outcome"] == "error" and response["model_calls"]:
            record.update({key: response[key] for key in ("model_calls", "cost_status", "cost_usd", "tokens")})
    else:
        record = {"question": question, "as_of": as_of, "response": response}
    dest = root / (uuid4().hex + ".json")
    temp = dest.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


def main(started: float, traced: bool = False) -> None:
    """Measure the entire application path, including optional rendering and local export."""
    parser = ArgumentParser(description="Ask a business question about claims.")
    parser.add_argument("--question", required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--format", choices=FORMATS)
    parser.add_argument("--response-log-dir")
    args = parser.parse_args()
    load_env()
    with trace_session("agent.request") if traced else nullcontext():
        run = Run(started, requested_format=args.format, log_directory=args.response_log_dir)
        try:
            as_of = date.fromisoformat(args.as_of)
        except ValueError:
            response = run.finish("error", "Use an ISO reference date such as 2026-11-30.")
        else:
            try:
                if not args.question.strip():
                    response = run.finish("clarify", "Which claims question would you like answered?")
                else:
                    response = answer(args.question, as_of, run)
            except Exception as exc:
                from openai import APITimeoutError, BadRequestError

                run.path.append("request failed")
                if os.getenv("CLAIMS_DIAGNOSTICS") == "1":
                    import sys
                    print(type(exc).__name__, file=sys.stderr)
                if isinstance(exc, ConfigurationError):
                    message = str(exc)
                elif isinstance(exc, APITimeoutError):
                    message = "The model request timed out. Adjust OPENAI_TIMEOUT_SECONDS or use a lower reasoning effort."
                elif isinstance(exc, BadRequestError):
                    message = "The endpoint rejected the planning request. Check the model's Responses API, tool and reasoning settings."
                else:
                    message = "The agent could not complete this request. Check the model and database configuration and try again."
                response = run.finish("error", message)
        annotate(outcome=response["outcome"], route=response["route"], rows=len(response["rows"]))
        response["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
        if args.response_log_dir:
            try:
                write_receipt(args.response_log_dir, args.question, args.as_of, response)
            except OSError:
                response["path"].append("receipt unavailable")
        print(json.dumps(response, allow_nan=False, ensure_ascii=True))
