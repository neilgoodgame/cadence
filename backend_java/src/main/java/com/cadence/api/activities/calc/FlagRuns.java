package com.cadence.api.activities.calc;

import java.util.ArrayList;
import java.util.Collection;
import java.util.Comparator;
import java.util.List;

/**
 * Issue #636 (part 1): turns a set of flagged seconds into [startT, endT] inclusive runs - the one
 * bit of run bookkeeping {@link CadenceLockDetector}, {@link HrPowerModel} and {@link SpikeDetector}
 * share. Mirrors backend's activities/flag_runs.py - keep the two in sync.
 */
public final class FlagRuns {

	private FlagRuns() {
	}

	public record Run(int startT, int endT) {

		public int length() {
			return endT - startT + 1;
		}
	}

	/** Groups seconds into runs, starting a new run whenever the next second is more than
	 * {@code maxGapS} after the previous one ({@code maxGapS=1} means strictly consecutive). */
	public static List<Run> runsFromSeconds(Collection<Integer> seconds, int maxGapS) {
		List<Integer> ordered = seconds.stream().sorted().distinct().toList();
		List<Run> runs = new ArrayList<>();
		if (ordered.isEmpty()) {
			return runs;
		}
		int start = ordered.get(0);
		int prev = start;
		for (int i = 1; i < ordered.size(); i++) {
			int t = ordered.get(i);
			if (t - prev > maxGapS) {
				runs.add(new Run(start, prev));
				start = t;
			}
			prev = t;
		}
		runs.add(new Run(start, prev));
		return runs;
	}

	public static List<Run> runsFromSeconds(Collection<Integer> seconds) {
		return runsFromSeconds(seconds, 1);
	}

	/** Merges runs separated by at most {@code maxGapS} seconds of unflagged data. */
	public static List<Run> mergeCloseRuns(List<Run> runs, int maxGapS) {
		List<Run> merged = new ArrayList<>();
		for (Run run : runs.stream().sorted(Comparator.comparingInt(Run::startT).thenComparingInt(Run::endT)).toList()) {
			if (!merged.isEmpty() && run.startT() - merged.get(merged.size() - 1).endT() - 1 <= maxGapS) {
				Run last = merged.remove(merged.size() - 1);
				merged.add(new Run(last.startT(), Math.max(last.endT(), run.endT())));
			}
			else {
				merged.add(run);
			}
		}
		return merged;
	}
}
