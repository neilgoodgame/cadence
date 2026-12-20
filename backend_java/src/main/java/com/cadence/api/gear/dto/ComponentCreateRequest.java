package com.cadence.api.gear.dto;

import java.time.LocalDate;

/**
 * Create body for both POST /v1/gear/components and the bikes/{bikeId}/components shortcut
 * (issue #690). A part can be created unfitted (no bikeId) or fitted: bikeId + installedOn
 * create its first installation window; installedOn defaults to today when bikeId is given.
 * A past installedOn backfills the part's totals from the rides on that bike since then.
 * Limits left null stay unset (the per-type suggestions in ComponentTypes are prefills).
 */
public record ComponentCreateRequest(
		String name,
		String type,
		String brand,
		String model,
		Integer km,
		Integer limitKm,
		Double limitHours,
		Integer limitDays,
		String bikeId,
		LocalDate installedOn) {
}
