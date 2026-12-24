import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
NAMED = "ARG HOSTBOX_BASE=hostbox-template-base\nFROM $HOSTBOX_BASE\n"


def test_agent_declares_its_default_hosts_and_checks_each_download():
    source = (ROOT / "templates/agent/Dockerfile").read_text()
    assert source.startswith(NAMED)
    label = re.search(r"hostbox\.egress_hosts='(.*?)'", source)[1]
    hosts = ["api.anthropic.com", "pypi.org", "files.pythonhosted.org"]
    assert json.loads(label) == [*hosts, "registry.npmjs.org"]
    assert len(set(re.findall(r"\b[0-9a-f]{128}\b", source))) == 5
    assert source.index("sha512sum -c") < source.index("tar ")
