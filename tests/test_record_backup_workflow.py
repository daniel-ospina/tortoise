"""Guard record-backup.yml runner selection and dispatch-only surface (#11193)."""

from pathlib import Path

import yaml


_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "record-backup.yml"


def test_record_backup_workflow_uses_ipv6_capable_self_hosted_runner():
    data = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    on_block = data.get("on") if "on" in data else data.get(True)
    assert list(on_block.keys()) == ["workflow_dispatch"], on_block
    job = data["jobs"]["record-backup"]
    assert job["runs-on"] == ["self-hosted", "self-hosted-x64"], job["runs-on"]
