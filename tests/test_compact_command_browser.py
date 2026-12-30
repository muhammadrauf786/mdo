"""Manual compaction stays bound to the selected session until the command returns."""
from test_tool_call_groups_browser import ROOT, main

if __name__ == "__main__":
    main(ROOT / "tests/fixtures/compact-command-browser.html", "compact-command")
