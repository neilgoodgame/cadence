package com.cadence.api.imports;

import java.time.LocalDate;
import java.util.List;

/**
 * Import-side counterpart of the export's component entry (issue #690). Declared as the full
 * new-shape record plus the legacy bike_id, so one parse handles both file generations: a file
 * written before #690 has bike_id/km/limit_km only and NO installations key (null here - that
 * is the discriminator ImportReader and GearService branch on), while a new file always carries
 * installations (possibly empty for an unfitted part). Field names map to the snake_case wire
 * naming; declaring every wire field also keeps deserialization from ever seeing an unknown
 * key. Carried km/hours/rides are ignored for new-shape imports - those totals get recomputed
 * from the installation windows after the activities section (see ImportReader).
 */
public record ComponentImportEntry(
		String id,
		String bikeId,
		String type,
		String brand,
		String name,
		String model,
		Integer km,
		Integer limitKm,
		Double hours,
		Integer rides,
		Double limitHours,
		Integer limitDays,
		LocalDate retiredOn,
		String currentBikeId,
		List<InstallationEntry> installations) {

	public record InstallationEntry(String bikeId, LocalDate installedOn, LocalDate removedOn) {
	}
}
