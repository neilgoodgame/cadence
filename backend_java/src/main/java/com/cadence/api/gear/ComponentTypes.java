package com.cadence.api.gear;

import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * The component vocabulary of issue #690, kept in one place per backend (the issue's own
 * requirement - prefills are shared server-side data, not hard-coded in the frontend).
 *
 * <ul>
 *   <li>{@link #ALL} is the {@code component.type} domain (the V117 CHECK constraint lists the
 *       same values; a new type needs both).</li>
 *   <li>{@link #MULTI_ALLOWED} types may be fitted several times to one bike at a time; every
 *       other type is one-per-bike, enforced per installation date range in GearService.</li>
 *   <li>{@link #SUGGESTED} are create-form prefills only - a user (or import) can set any
 *       limits they like.</li>
 * </ul>
 */
public final class ComponentTypes {

	private ComponentTypes() {
	}

	public static final List<String> ALL = List.of(
			"chain", "cassette", "chainrings", "tyre_front", "tyre_rear", "inner_tube",
			"tubeless_sealant", "brake_pads", "brake_rotors", "brake_fluid", "bar_tape",
			"cables_housing", "bottom_bracket", "jockey_wheels", "headset", "hubs_bearings",
			"saddle", "pedals", "wheelset", "power_meter", "other");

	/** Exceptions to one-per-type: tubes and power meters come in sets/spares, and 'other' is
	 * deliberately unconstrained (it's also what every pre-#690 component became). */
	public static final Set<String> MULTI_ALLOWED = Set.of("other", "inner_tube", "power_meter");

	/** A prefill pair; 0 means "no suggested limit for that axis". */
	public record SuggestedLimit(int km, int days) {
	}

	private static final SuggestedLimit NONE = new SuggestedLimit(0, 0);

	public static final Map<String, SuggestedLimit> SUGGESTED = Map.ofEntries(
			Map.entry("chain", new SuggestedLimit(4000, 0)),
			Map.entry("cassette", new SuggestedLimit(12000, 0)),
			Map.entry("chainrings", new SuggestedLimit(20000, 0)),
			Map.entry("tyre_front", new SuggestedLimit(4000, 0)),
			Map.entry("tyre_rear", new SuggestedLimit(3000, 0)),
			Map.entry("tubeless_sealant", new SuggestedLimit(0, 120)),
			Map.entry("brake_pads", new SuggestedLimit(2000, 0)),
			Map.entry("brake_rotors", new SuggestedLimit(15000, 0)),
			Map.entry("brake_fluid", new SuggestedLimit(0, 365)),
			Map.entry("bar_tape", new SuggestedLimit(10000, 365)),
			Map.entry("cables_housing", new SuggestedLimit(8000, 365)),
			Map.entry("bottom_bracket", new SuggestedLimit(15000, 0)),
			Map.entry("jockey_wheels", new SuggestedLimit(15000, 0)),
			Map.entry("headset", new SuggestedLimit(20000, 0)),
			Map.entry("hubs_bearings", new SuggestedLimit(20000, 0)));

	public static SuggestedLimit suggested(String type) {
		return SUGGESTED.getOrDefault(type, NONE);
	}
}
