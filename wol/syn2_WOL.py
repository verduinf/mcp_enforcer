"""Wake \\synology2 (DS218play, 192.168.178.59)."""

from wol_helper import wake_and_report

if __name__ == "__main__":
    wake_and_report("syn2")
