"""Run Chronos-Bolt in an independent Python environment."""

import json
import sys

import torch
from chronos import BaseChronosPipeline

if __name__ == "__main__":
    pipeline = BaseChronosPipeline.from_pretrained(sys.argv[1], device_map="cpu",
                                                   local_files_only=True)
    context = torch.tensor(json.load(sys.stdin), dtype=torch.float32)
    with torch.inference_mode():
        quantiles, _ = pipeline.predict_quantiles([context], prediction_length=2, quantile_levels=[0.5])
    print(float(quantiles[0, -1, 0]))
