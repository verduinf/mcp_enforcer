"""Wake \\synology3 (DS220j, 192.168.178.61)."""

from wol_helper import wake_and_report

if __name__ == "__main__":
    wake_and_report("syn3")
