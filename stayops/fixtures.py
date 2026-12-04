import os
from pathlib import Path

import yaml


def load_demo():
    source = Path(os.getenv("STAYOPS_DEMO_DATA", "stage-0/demo-data.yaml"))
    return yaml.safe_load(source.read_text(encoding="utf-8"))

