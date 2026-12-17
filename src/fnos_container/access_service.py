# SPDX-License-Identifier: MPL-2.0
"""Deploy the optional directory/ACL worker without granting new capabilities."""
from pathlib import Path

from .simulation import SIM_DIR, _exec

SERVICE = "fnos-volume-access.service"
SCRIPT = SIM_DIR + "/access_sync.py"
UNIT = "/etc/systemd/system/" + SERVICE
UNIT_TEXT = f"""[Unit]
Description=Reconcile fnOS bind volume users and application ACLs
After=postgresql.service fnos-storage-simulation.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I {SCRIPT}
Restart=on-failure
RestartSec=10
RuntimeDirectory=fnos-volume-access
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
"""


def configure(container, runtime, enabled):
    def execute(*args, **kwargs):
        return _exec(container, list(args), runtime=runtime, **kwargs)

    if not enabled:
        if execute("test", "-f", UNIT, check=False).returncode:
            return
        execute("systemctl", "disable", "--now", SERVICE)
        execute("python3", "-I", SCRIPT, "--clear")
        execute("rm", UNIT, SCRIPT)
        execute("systemctl", "daemon-reload")
        return

    for path, contents in (
        (SCRIPT, Path(__file__).with_name("access_sync.py").read_text(encoding="utf-8")),
        (UNIT, UNIT_TEXT),
    ):
        execute("sh", "-ec", 'cat > "$1.tmp" && mv "$1.tmp" "$1"', "sh", path,
                input_text=contents)
    execute("systemctl", "daemon-reload")
    execute("systemctl", "enable", SERVICE)
    execute("systemctl", "restart", SERVICE)
