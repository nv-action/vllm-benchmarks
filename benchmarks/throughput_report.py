"""Summarize nonempty JSON benchmark samples with positive elapsed_ms."""

import json
import sys


def rate(sample):
    """Return the throughput in tokens per second."""
    return 1000 * sample["tokens"] / sample["elapsed_ms"]


def total_rate(samples):
    """Report total tokens divided by total elapsed time in seconds."""
    tokens = sum(row["tokens"] for row in samples)
    elapsed_ms = sum(row["elapsed_ms"] for row in samples)
    return tokens / elapsed_ms


def fastest_sample(samples):
    """Return the sample with the highest throughput."""
    return min(samples, key=rate)


if __name__ == "__main__":
    samples = json.load(sys.stdin)
    print(f"Total throughput: {total_rate(samples):.2f} tokens/s")
    print(f"Fastest sample: {fastest_sample(samples)['tokens']} tokens")
