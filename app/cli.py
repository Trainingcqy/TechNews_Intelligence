"""Local CLI entrypoint for TechNews agent."""

from collections.abc import Callable
from datetime import datetime

from common.script_env import load_env


def main():
    load_env()

    from agent import run_turn
    from agent.context import model_history_item, user_history_item
    from common.db import close_db_pool

    history: list[dict] = []

    def ask(question: str) -> None:
        # The machine's local zone, as a fixed offset: Windows gives no zone database name.
        answer = run_turn(question, history, channel="cli", zone=datetime.now().astimezone().tzinfo)
        _print_answer(answer)
        if answer.status != "error":
            history.append(user_history_item(question))
            history.append(model_history_item(answer))

    try:
        print("Ready. Type 'exit' to quit.")
        while _read_and_ask(ask):
            pass
    finally:
        close_db_pool()
        print("Exited. Database connections closed.")


def _print_answer(answer) -> None:
    print(f"Agent: {answer.text}")
    for source in answer.sources:
        print(f"  [{source.n}] {source.title_zh or source.title} {source.url}")
    print()


def _read_and_ask(ask: Callable[[str], None]) -> bool:
    """Read one line and ask it; False once the user leaves with exit, quit or the end of input.

    An interrupt or an error ends only the current line.
    """
    try:
        user_input = input("You: ").strip()
        if not user_input:
            return True
        if user_input.lower() in ["exit", "quit"]:
            return False
        ask(user_input)
    except EOFError:
        return False
    except KeyboardInterrupt:
        print("\n[Info] Interrupted. Continue typing or use 'exit' to quit.")
    except Exception as e:
        print(f"[Error] {e}\n")
    return True


if __name__ == "__main__":
    main()
