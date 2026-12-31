# G1-G2 Historical Qualification Baseline

Date: 2026-12-31

Platform: Lenovo Googlebook, Apps Lab Debian 13
Architecture: x86-64
Python: 3.13.5
PyQt6: 6.9.0
Qt: 6.8.2
OneDrive client: 2.5.12

## Owner-reported physical acceptance

| Control | Result |
|---|---|
| Native launcher registration | PASS |
| Native application launch | PASS |
| Wayland rendering and scaling | PASS |
| Monitor initialization | PASS |
| Survival of minimization | PASS |
| Survival of terminal closure | PASS |
| Automatic remote modification receipt | PASS |
| Graceful monitor shutdown | PASS |

Overall: 8/8 PASS.

Additional runtime evidence confirmed initial
synchronization, local inotify monitoring, remote
WebSocket notifications, database maintenance,
and clean process exit with code 0.

## Integrity

The original prototype is preserved byte-for-byte.
Verify from the repository root:

    sha256sum -c qualification/g1-g2/SHA256SUMS

## Qualification limitations

This baseline does not establish host-level automatic
startup, restart persistence, concurrent account support,
or safe graphical selective-synchronization changes.

The prototype is historical evidence, not the permanent
production application.
