"""Use the same model client requirements at admission and reply time."""

from importlib import metadata


def verified_model_stack(agentscope_version: str) -> bool:
    try:
        return (
            agentscope_version == "2.0.6"
            and metadata.version("openai") == "3.46.0"
            and metadata.version("httpx2") == "2.17.0"
        )
    except (metadata.PackageNotFoundError, OSError, ValueError):
        return False


if __name__ == "__main__":
    import json
    import sys
    from pathlib import Path

    version = metadata.version("agentscope")
    result = (version, verified_model_stack(version))
    Path(sys.argv[1]).write_text(json.dumps(result), encoding="utf-8")
