"""Wake \\synology (DS215j, 192.168.178.65)."""

from wol_helper import wake_and_report

if __name__ == "__main__":
    wake_and_report("syn")
