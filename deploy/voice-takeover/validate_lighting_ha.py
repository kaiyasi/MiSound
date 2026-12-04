"""Validate lighting script sequences inside an installed Home Assistant image.

Pass the candidate package as JSON on standard input. This checks script syntax
only; it does not start Home Assistant or exercise devices or concurrency.
"""
import asyncio
import json
import sys

from homeassistant.core import HomeAssistant
from homeassistant.helpers.config_validation import SCRIPT_SCHEMA, _validate_in_executor


async def main():
    package = json.load(sys.stdin)
    scripts = package["script"]
    hass = HomeAssistant("/tmp")
    for name, script in scripts.items():
        try:
            _validate_in_executor(hass, SCRIPT_SCHEMA, script["sequence"])
        except Exception as exc:
            raise ValueError(f"invalid script sequence: {name}") from exc
    print(f"Validated {len(scripts)} script sequences; runtime behavior not tested.")


if __name__ == "__main__":
    asyncio.run(main())
