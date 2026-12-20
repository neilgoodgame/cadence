package com.cadence.api.gear.dto;

import java.time.LocalDate;

/**
 * Patch body, snake_case on the wire. installedOn edits the CURRENT installation's fitting
 * date (re-running its totals over the new window); retiredOn closes it (end of life).
 * Moving a part between bikes is #695, not this.
 */
public record ComponentUpdateRequest(
		String name,
		String type,
		String brand,
		String model,
		Integer km,
		Integer limitKm,
		Double limitHours,
		Integer limitDays,
		LocalDate installedOn,
		LocalDate retiredOn) {
}
