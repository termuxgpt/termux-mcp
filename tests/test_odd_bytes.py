import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent / "termux_mcp"


def test_no_command_output_is_decoded_strictly():
    strict = []
    for path in ROOT.rglob("*.py"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r'\btext=True\b|"text": True\b', line) and "errors" not in line:
                strict.append(f"{path.name}:{number}")
    assert strict == []
