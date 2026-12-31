"""List private job totals or retry one unsettled record without running a VM."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.llm.budget_errors import LLMBudgetExceededError
from core.llm.dispatcher.vm_settlement import history, recover


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retry", metavar="JOB", help="use the original authenticated worker route")
    args = parser.parse_args()
    try:
        if args.retry is None:
            result = {"jobs": list(history())}
        else:
            result = recover(args.retry)
    except BlockingIOError:
        print('{"status": "busy"}')
        return 3
    except LLMBudgetExceededError:
        print('{"status": "budget_stop"}')
        return 4
    except (ValueError, OSError, RuntimeError):
        print('{"status": "unavailable"}')
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 1 if result.get("cost_is_lower_bound") else 0


if __name__ == "__main__":
    sys.exit(main())
