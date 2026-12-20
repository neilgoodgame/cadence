package com.cadence.api.gear.dto;

import java.time.LocalDate;
import java.util.List;

/**
 * The component wire shape after issue #690. Fitting is no longer one field: a component
 * carries its whole fitting history (installations, oldest first - the source of truth for
 * which bike it was on on any given day) plus a currentBikeId convenience for the UI
 * (null when unfitted or retired). Field naming follows the app-wide snake_case wire
 * convention.
 *
 * <p>Also the data-export file's component entry shape - ImportReader parses the same shape
 * back (see its ComponentImportEntry for the legacy-shape fallback).
 */
public record ComponentResponse(
		String id,
		String type,
		String brand,
		String name,
		String model,
		int km,
		double hours,
		int rides,
		Integer limitKm,
		Double limitHours,
		Integer limitDays,
		LocalDate retiredOn,
		String currentBikeId,
		List<Installation> installations) {

	public record Installation(String bikeId, LocalDate installedOn, LocalDate removedOn) {
	}
}
