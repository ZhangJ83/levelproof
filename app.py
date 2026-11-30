"""Entry point for running LevelProof web server."""
from app.server import agent_request, app, evaluate, main, make_result

__all__ = ["app", "agent_request", "evaluate", "make_result", "main"]

if __name__ == "__main__":
    main()
