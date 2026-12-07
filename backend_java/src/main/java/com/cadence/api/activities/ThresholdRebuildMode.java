package com.cadence.api.activities;

import com.fasterxml.jackson.annotation.JsonCreator;
import com.fasterxml.jackson.annotation.JsonValue;
import java.util.Locale;

/** When a real merge runs the athlete-wide threshold-ledger/TSS rebuild that follows it (the
 * target's own stats are always re-derived straight away).
 *
 * <ul>
 * <li>{@code QUEUE}: as a {@code ThresholdRebuildJob} after the merge commits - the API default,
 * since inline the rebuild can outlast CloudFront's 120s origin timeout.</li>
 * <li>{@code SKIP}: not at all - the athlete rebuilds later from Preferences.</li>
 * <li>{@code INLINE}: inside the merge's own transaction. Internal only, for ingest-time
 * auto-merge, which runs inside the upload batch's own job and must finish its rebuild before
 * the batch's next step. Not accepted from the API.</li>
 * </ul> */
public enum ThresholdRebuildMode {
	QUEUE, SKIP, INLINE;

	@JsonValue
	public String wireValue() {
		return name().toLowerCase(Locale.ROOT);
	}

	/** Only the exact lowercase API values - the same set Django's serializer accepts. */
	@JsonCreator
	public static ThresholdRebuildMode fromWireValue(String value) {
		if (QUEUE.wireValue().equals(value)) {
			return QUEUE;
		}
		if (SKIP.wireValue().equals(value)) {
			return SKIP;
		}
		throw new IllegalArgumentException("threshold_rebuild must be queue or skip.");
	}
}
