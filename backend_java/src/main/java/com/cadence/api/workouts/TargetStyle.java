package com.cadence.api.workouts;

import com.fasterxml.jackson.annotation.JsonCreator;
import com.fasterxml.jackson.annotation.JsonValue;

/** How to read a step whose targetLow and targetHigh differ: a start-to-end ramp, or an
 * accepted band. */
public enum TargetStyle {
	RAMP, RANGE;

	@JsonValue
	public String wireValue() {
		return name().toLowerCase();
	}

	@JsonCreator
	public static TargetStyle fromWireValue(String value) {
		// An empty string means "not given", as it does in Django.
		if (value.isEmpty()) {
			return null;
		}
		for (TargetStyle style : values()) {
			if (style.wireValue().equals(value)) {
				return style;
			}
		}
		throw new IllegalArgumentException("target_style must be one of ramp, range.");
	}

	/** The style to store. Null when there's nothing to distinguish; a descending pair can only
	 * be a ramp; otherwise the caller's choice, defaulting to ramp for warmup/cool and range for
	 * everything else. Mirrors Django's resolve_target_style. */
	public static TargetStyle resolve(StepKind kind, Double low, Double high, TargetStyle requested) {
		if (low == null || high == null || low.doubleValue() == high.doubleValue()) {
			return null;
		}
		if (low > high) {
			return RAMP;
		}
		if (requested != null) {
			return requested;
		}
		return kind == StepKind.WARMUP || kind == StepKind.COOL ? RAMP : RANGE;
	}
}
