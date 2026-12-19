"""A stand-in for `claude remote-control`."""
import sys
import time

if "--trust-fail" in sys.argv:
    print("Workspace not trusted. Trust this directory? [y/N]")
    sys.exit(1)
print("Remote Control is on")
print("Open https://claude.ai/code/session_abc123 on your phone")
sys.stdout.flush()
time.sleep(60)
