#!/usr/bin/env python3
import json
import os

for c in json.load(open(os.environ.get("CAMLIVE_CAMS", "/app/data/cameras.json"), encoding="utf-8")):
    print(c["id"])
