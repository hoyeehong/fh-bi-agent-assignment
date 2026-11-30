"""Contract command 1:  python run_agent.py --question "..." --as-of 2026-11-30   (prints one JSON object)"""
import argparse
import traceback

from agent.loop import answer_question
from contract import log, to_json


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", required=True)
    ap.add_argument("--as-of", required=True)
    a = ap.parse_args()
    try:
        result = answer_question(a.question, a.as_of)
    except Exception as e:  # always emit valid JSON, keeping the traceback on stderr
        log(traceback.format_exc())
        result = {
            "status": "unanswerable",
            "answer": f"Internal error: {e}",
            "tables": [],
            "sql": [],
            "assumptions": [],
        }
    print(to_json(result))


if __name__ == "__main__":
    main()
