"""Wake \\synology4 (DS223j, 192.168.178.64)."""

from wol_helper import wake_and_report

if __name__ == "__main__":
    wake_and_report("syn4")
