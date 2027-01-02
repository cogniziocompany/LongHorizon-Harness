"""Red when a junit report holds a skip, or fewer tests than were collected (easybutt0n-493)."""
import re
import sys
import xml.etree.ElementTree as ET


def verdict(junit: str, collected: str) -> tuple[bool, str]:
    root = ET.fromstring(junit)
    suites = root.findall("testsuite") or [root]
    ran, skipped, bad = (sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "skipped", "failures"))
    bad += sum(int(s.get("errors", 0)) for s in suites)
    found = re.findall(r"(\d+) tests? collected", collected)
    defined = int(found[-1]) if found else 0
    line = f"{ran} ran, {skipped} skipped, {bad} failed, {defined} defined"
    return defined > 0 and ran >= defined and skipped == 0 and bad == 0, line


if __name__ == "__main__":
    good, words = verdict(open(sys.argv[1]).read(), open(sys.argv[2]).read())
    print("cgroup delegated run:", words)
    if not good:
        print("::error::the cgroup cases did not all run inside the delegated cgroup")
    sys.exit(0 if good else 1)
