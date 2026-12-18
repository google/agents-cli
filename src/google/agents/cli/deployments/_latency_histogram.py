# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Mergeable latency histograms, so percentiles roll up across buckets and agents.

A percentile of many buckets or agents is never a mean or median of their
percentiles: it comes from one merged distribution. Turn latencies
use the fixed log-scale `LATENCY_BOUNDS_MS`, so any two turn histograms merge by
adding counts. Cloud Monitoring distributions carry their own bucket options and
are merged as they are when the bounds agree.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# 10 ms to about 10.9 minutes, each bound sqrt(2) times the last: 33 bounds, so
# 34 counts with the overflow. An interpolated percentile is within one step.
LATENCY_BOUNDS_MS: tuple[float, ...] = tuple(
    float(round(10 * 2 ** (i / 2))) for i in range(33)
)


@dataclass(frozen=True)
class LatencyHistogram:
    """Counts per bucket: `counts[i]` is below `bounds_ms[i]`, the last one above every bound."""

    bounds_ms: tuple[float, ...]
    counts: tuple[int, ...]

    @property
    def total(self) -> int:
        return sum(self.counts)

    def to_dict(self) -> dict[str, Any]:
        return {"bounds_ms": list(self.bounds_ms), "counts": list(self.counts)}


@dataclass(frozen=True)
class LatencySample:
    """One bucket's or reading's latency input to `rollup_p95`."""

    turns: int
    p95_ms: float | None
    histogram: LatencyHistogram | None


def _non_negative_float(value: Any) -> float | None:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    ):
        return float(value)
    return None


def sample_from_bucket(bucket: Mapping[str, Any]) -> LatencySample:
    """Build a `LatencySample` from a `trace-series/v1` bucket dict."""
    raw_turns = bucket.get("turns")
    turns = (
        raw_turns
        if isinstance(raw_turns, int)
        and not isinstance(raw_turns, bool)
        and raw_turns > 0
        else 0
    )
    return LatencySample(
        turns=turns,
        p95_ms=_non_negative_float(bucket.get("p95_ms")),
        histogram=histogram_from_dict(bucket.get("latency_histogram")),
    )


def rollup_p95(samples: Iterable[LatencySample]) -> float | None:
    """Exact p95_ms when a single active sample covers the window, else merged histogram p95."""
    active: list[tuple[float | None, LatencyHistogram | None]] = []
    for sample in samples:
        exact = _non_negative_float(sample.p95_ms)
        has_hist = sample.histogram is not None and sample.histogram.total > 0
        if sample.turns > 0 or has_hist:
            active.append((exact, sample.histogram))
    if len(active) == 1 and active[0][0] is not None:
        return active[0][0]
    return percentile(merge_histograms(hist for _, hist in active), 95)


def histogram_of(durations_ms: Iterable[float]) -> LatencyHistogram:
    """Bucket durations on the fixed `LATENCY_BOUNDS_MS`."""
    counts = [0] * (len(LATENCY_BOUNDS_MS) + 1)
    for value in durations_ms:
        counts[bisect.bisect_right(LATENCY_BOUNDS_MS, value)] += 1
    return LatencyHistogram(LATENCY_BOUNDS_MS, tuple(counts))


def histogram_from_dict(raw: Any) -> LatencyHistogram | None:
    """A `latency_histogram` object from `trace-series/v1`, or None when it is malformed."""
    if not isinstance(raw, Mapping):
        return None
    bounds = raw.get("bounds_ms")
    counts = raw.get("counts")
    if not isinstance(bounds, list) or not isinstance(counts, list):
        return None
    if len(counts) != len(bounds) + 1 or not bounds:
        return None
    if not all(_is_number(b) for b in bounds) or not all(
        isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts
    ):
        return None
    return LatencyHistogram(tuple(float(b) for b in bounds), tuple(counts))


def histogram_from_distribution(raw: Any) -> LatencyHistogram | None:
    """A Cloud Monitoring `distributionValue` as a histogram, or None without bucket options."""
    if not isinstance(raw, Mapping):
        return None
    bounds = _distribution_bounds(raw.get("bucketOptions"))
    if not bounds:
        return None
    raw_counts = raw.get("bucketCounts")
    counts = [0] * (len(bounds) + 1)
    if isinstance(raw_counts, list):
        # The API drops trailing zero buckets, so a short list is normal.
        for idx, value in enumerate(raw_counts[: len(counts)]):
            counts[idx] = _as_count(value)
    return LatencyHistogram(bounds, tuple(counts))


def merge_histograms(
    histograms: Iterable[LatencyHistogram | None],
) -> LatencyHistogram | None:
    """One histogram holding every count, or None when there is none to merge.

    None entries (a bucket or agent with no durations) are skipped.

    Histograms on the same bounds add bucket by bucket. When bounds differ, each
    bucket's count moves onto `LATENCY_BOUNDS_MS` at its upper bound, which can
    only overstate a percentile by one fixed step, never understate it.
    """
    items = [h for h in histograms if h is not None and h.counts]
    if not items:
        return None
    first = items[0].bounds_ms
    if all(h.bounds_ms == first for h in items):
        summed = [0] * (len(first) + 1)
        for h in items:
            for idx, count in enumerate(h.counts):
                summed[idx] += count
        return LatencyHistogram(first, tuple(summed))
    return merge_histograms(_rebucket(h) for h in items)


def percentile(histogram: LatencyHistogram | None, pct: float) -> float | None:
    """The `pct` percentile, interpolated inside its bucket; None when nothing was counted.

    Interpolates linearly as Cloud Monitoring's percentile reducers do. A
    percentile in the overflow bucket is reported as the last bound.
    """
    if histogram is None:
        return None
    total = histogram.total
    if total <= 0:
        return None
    rank = pct / 100 * total
    seen = 0
    bounds = histogram.bounds_ms
    for idx, count in enumerate(histogram.counts):
        if count <= 0:
            continue
        if seen + count >= rank:
            if idx >= len(bounds):
                return bounds[-1]
            upper = bounds[idx]
            lower = 0.0 if idx == 0 else bounds[idx - 1]
            lower = min(lower, upper)
            return lower + (upper - lower) * max(0.0, rank - seen) / count
        seen += count
    return bounds[-1]


def _rebucket(histogram: LatencyHistogram) -> LatencyHistogram:
    if histogram.bounds_ms == LATENCY_BOUNDS_MS:
        return histogram
    counts = [0] * (len(LATENCY_BOUNDS_MS) + 1)
    for idx, count in enumerate(histogram.counts):
        if count <= 0:
            continue
        if idx >= len(histogram.bounds_ms):
            counts[-1] += count
            continue
        upper = histogram.bounds_ms[idx]
        counts[bisect.bisect_left(LATENCY_BOUNDS_MS, upper)] += count
    return LatencyHistogram(LATENCY_BOUNDS_MS, tuple(counts))


def _distribution_bounds(options: Any) -> tuple[float, ...]:
    # https://cloud.google.com/monitoring/api/ref_v3/rest/v3/TypedValue#bucketoptions
    if not isinstance(options, Mapping):
        return ()
    explicit = options.get("explicitBuckets")
    if isinstance(explicit, Mapping):
        raw = explicit.get("bounds")
        if isinstance(raw, list) and all(_is_number(b) for b in raw):
            return tuple(float(b) for b in raw)
        return ()
    exponential = options.get("exponentialBuckets")
    if isinstance(exponential, Mapping):
        n = _as_count(exponential.get("numFiniteBuckets"))
        growth = exponential.get("growthFactor")
        scale = exponential.get("scale")
        if n > 0 and _is_number(growth) and _is_number(scale) and growth > 1:
            return tuple(float(scale) * float(growth) ** i for i in range(n + 1))
        return ()
    linear = options.get("linearBuckets")
    if isinstance(linear, Mapping):
        n = _as_count(linear.get("numFiniteBuckets"))
        width = linear.get("width")
        offset = linear.get("offset", 0)
        if n > 0 and _is_number(width) and _is_number(offset) and width > 0:
            return tuple(float(offset) + float(width) * i for i in range(n + 1))
    return ()


def _as_count(value: Any) -> int:
    # int64 values arrive as JSON strings.
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )
