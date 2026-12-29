package com.cadence.api.activities;

import com.cadence.api.athletes.ThresholdField;
import com.cadence.api.athletes.ThresholdHistoryRepository;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.Set;

/** Exclusive cutoffs for earlier activities rated on the first measured power, independent of decay.
 * Use currentFrom including corrections, as ZoneService does. A retry must cover the same
 * activities even if the ledger committed before the TSS batches finished. */
public record PowerFallback(Instant bike, Instant run) {

	public static final PowerFallback NONE = new PowerFallback(null, null);

	public static PowerFallback before(ThresholdHistoryRepository history, String athleteId,
			Set<ThresholdField> fields, LocalDate start) {
		return new PowerFallback(
				fields.contains(ThresholdField.FTP) ? cutoff(history, athleteId, ThresholdField.FTP, start) : null,
				fields.contains(ThresholdField.CRITICAL_RUN_POWER)
						? cutoff(history, athleteId, ThresholdField.CRITICAL_RUN_POWER, start) : null);
	}

	private static Instant cutoff(ThresholdHistoryRepository history, String athleteId,
			ThresholdField field, LocalDate start) {
		return history.firstCurrentFrom(athleteId, field)
				.filter(start::isAfter).orElse(start).atStartOfDay(ZoneOffset.UTC).toInstant();
	}
}
