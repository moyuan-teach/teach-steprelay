"""Forward the previous module command to StepRelay."""
from steprelay.__main__ import client, demo, entrypoint, main, show, workers

__all__ = ["client", "demo", "main", "show", "workers"]

if __name__ == "__main__":
    entrypoint()
