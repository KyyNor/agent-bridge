"""Launch the profile merger without exposing the Bridge installation."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

from agent_bridge.core.domain import ValidationError
from agent_bridge.dsh.merge_diagnostics import MergeTrace

_WORKER_FILES = ("profile_merge.py", "merge_diagnostics.py", "relocate-log.mjs", "relocated-attachments.mjs")
_BOOTSTRAP = "import runpy,sys; sys.path.insert(0,sys.argv[1]); sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0],run_name='__main__')"


def run_profile_merge(
    launcher, identity, *, source: Path, bots: Path, stage: Path, scratch: Path, trace: MergeTrace,
):
    env = {"HOME": str(identity.home), "PATH": os.environ.get("PATH", os.defpath)}

    def run(command, timeout):
        return launcher.run_once(
            command=command, env=env, cwd=identity.home, identity=identity, timeout_seconds=timeout,
            isolated_process_group=True,
        )

    # Verify accessibility as the target UID. A base interpreter may also live
    # inside a private uv installation, so try the system interpreters as well.
    trace.enter("python_probe", "python_unavailable")
    last_error = None
    for executable in dict.fromkeys((sys._base_executable, sys.executable, "/usr/bin/python3", "/usr/local/bin/python3")):
        if not executable:
            continue
        try:
            probe = run([executable, "-IS", "-c", "import sys; sys.exit(sys.version_info < (3, 10))"], 5)
        except (OSError, ValidationError) as exc:
            last_error = exc
            continue
        trace.worker_result = probe
        if probe.returncode == 0:
            break
    else:
        raise ValidationError("迁移需要目标 Linux 用户可执行的 Python 3.10 或更新版本") from last_error

    # Only packaged code goes here. The directory stays owned by the service
    # user and the target UID cannot modify it. No profile data or keys enter it.
    trace.enter("worker_bundle", "worker_bundle_failed")
    with tempfile.TemporaryDirectory(prefix="agent-bridge-dsh-merge-", dir="/tmp") as directory:
        bundle = Path(directory)
        package = Path(__file__).parent
        for name in _WORKER_FILES:
            target = bundle / name
            shutil.copyfile(package / name, target)
            target.chmod(0o644)
        dependency = bundle / "yaml"
        dependency.mkdir(mode=0o755)
        dependency.chmod(0o755)
        for python_source in Path(yaml.__file__).parent.glob("*.py"):
            target = dependency / python_source.name
            shutil.copyfile(python_source, target)
            target.chmod(0o644)
        bundle.chmod(0o755)
        trace.enter("worker_launch", "worker_launch_failed")
        result = run(
            [executable, "-ISB", "-c", _BOOTSTRAP, str(bundle), str(bundle / "profile_merge.py"),
             str(source), str(bots), str(stage), str(scratch)],
            180,
        )

    trace.enter("worker", "worker_diagnostic_unavailable")
    trace.worker_result = result
    return result
