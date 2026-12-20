package com.cadence.api.gear;

import com.cadence.api.activities.ActivityRepository;
import com.cadence.api.common.error.NotFoundException;
import com.cadence.api.common.error.ConflictException;
import com.cadence.api.common.error.ValidationException;
import com.cadence.api.gear.dto.BikeCreateRequest;
import com.cadence.api.gear.dto.BikeResponse;
import com.cadence.api.gear.dto.BikeUpdateRequest;
import com.cadence.api.gear.dto.ComponentCreateRequest;
import com.cadence.api.gear.dto.ComponentResponse;
import com.cadence.api.gear.dto.ComponentUpdateRequest;
import com.cadence.api.gear.dto.ServiceRecordCreateRequest;
import com.cadence.api.gear.dto.ServiceRecordResponse;
import com.cadence.api.users.User;
import java.time.LocalDate;
import java.util.List;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class GearService {

	/** Open-ended upper bound for the two window queries below. Deliberately NOT
	 * {@link LocalDate#MAX} (year +999999999): that is outside Postgres' date range, and binding
	 * it as a query parameter fails with "date out of range" (found by the #690 integration
	 * tests - it broke every component create/update/import that ran the one-per-type check or
	 * the backfill). Year 9999 matches the backend's datetime.date.max "far future" convention:
	 * no real ride or installation is ever dated that far out, so "less than" this is
	 * functionally "open to the future". */
	private static final LocalDate FAR_FUTURE = LocalDate.of(9999, 12, 31);

	private final BikeRepository bikeRepository;
	private final ComponentRepository componentRepository;
	private final ServiceRecordRepository serviceRecordRepository;
	private final ComponentInstallationRepository installationRepository;
	private final ActivityRepository activityRepository;
	private final GearMileageService gearMileageService;

	public GearService(BikeRepository bikeRepository, ComponentRepository componentRepository,
			ServiceRecordRepository serviceRecordRepository, ComponentInstallationRepository installationRepository,
			ActivityRepository activityRepository, GearMileageService gearMileageService) {
		this.bikeRepository = bikeRepository;
		this.componentRepository = componentRepository;
		this.serviceRecordRepository = serviceRecordRepository;
		this.installationRepository = installationRepository;
		this.activityRepository = activityRepository;
		this.gearMileageService = gearMileageService;
	}

	public List<Bike> listBikes(String athleteId) {
		return bikeRepository.findByAthleteIdOrderByIdDesc(athleteId);
	}

	public BikeResponse toBikeResponse(Bike bike) {
		// #690: "components on this bike" now means "open installation on this bike" - a part
		// that moved away or was retired stops counting, which is the point of the change.
		int count = (int) installationRepository.countByBikeIdAndRemovedOnIsNull(bike.getId());
		return new BikeResponse(bike.getId(), bike.getAthlete().getId(), bike.getName(), bike.getKind(),
				bike.getGroupset(), bike.getDistanceKm(), bike.getHours(), bike.getRides(), count);
	}

	@Transactional
	public Bike createBike(User athlete, BikeCreateRequest request) {
		Bike bike = new Bike();
		bike.setAthlete(athlete);
		bike.setName(request.name());
		bike.setKind(request.kind());
		bike.setGroupset(request.groupset() != null ? request.groupset() : "");
		bike.setDistanceKm(request.distanceKm() != null ? request.distanceKm() : 0);
		return bikeRepository.save(bike);
	}

	public Bike getBike(String id) {
		return bikeRepository.findById(id).orElseThrow(() -> new NotFoundException("No such bike."));
	}

	@Transactional
	public Bike updateBike(Bike bike, BikeUpdateRequest request) {
		if (request.name() != null) {
			bike.setName(request.name());
		}
		if (request.kind() != null) {
			bike.setKind(request.kind());
		}
		if (request.groupset() != null) {
			bike.setGroupset(request.groupset());
		}
		if (request.distanceKm() != null) {
			bike.setDistanceKm(request.distanceKm());
		}
		return bikeRepository.save(bike);
	}

	@Transactional
	public void deleteBike(String id) {
		bikeRepository.deleteById(id);
	}

	// ---- components (issue #690: athlete-owned parts with installation windows) ----

	/** The bike detail view's parts: components whose OPEN installation is on this bike.
	 * Assembled transactionally because the response walks installation->bike/component
	 * associations. */
	@Transactional(readOnly = true)
	public List<ComponentResponse> listComponentResponsesForBike(String bikeId) {
		return installationRepository.findByBikeIdAndRemovedOnIsNull(bikeId).stream()
				.map(installation -> toComponentResponse(installation.getComponent()))
				.toList();
	}

	@Transactional(readOnly = true)
	public List<ComponentResponse> listComponentResponsesForAthlete(String athleteId) {
		return componentRepository.findByAthleteIdOrderByIdDesc(athleteId).stream()
				.map(this::toComponentResponse)
				.toList();
	}

	@Transactional(readOnly = true)
	public ComponentResponse toComponentResponse(Component component) {
		List<ComponentInstallation> installations =
				installationRepository.findByComponentIdOrderByInstalledOnAsc(component.getId());
		List<ComponentResponse.Installation> entries = installations.stream()
				// getBike().getId() reads the association's identifier without touching the
				// lazy proxy's state - the one lazy call this assembly makes.
				.map(i -> new ComponentResponse.Installation(i.getBike().getId(), i.getInstalledOn(), i.getRemovedOn()))
				.toList();
		String currentBikeId = installations.stream()
				.filter(i -> i.getRemovedOn() == null)
				.reduce((first, second) -> second)
				.map(i -> i.getBike().getId())
				.orElse(null);
		return new ComponentResponse(component.getId(), component.getType(), component.getBrand(),
				component.getName(), component.getModel(), component.getKm(), component.getHours(),
				component.getRides(), component.getLimitKm(), component.getLimitHours(), component.getLimitDays(),
				component.getRetiredOn(), currentBikeId, entries);
	}

	public Component getComponent(String id) {
		return componentRepository.findById(id).orElseThrow(() -> new NotFoundException("No such component."));
	}

	/** {@code shortcutBike} is the bike from the bikes/{bikeId}/components shortcut path; the
	 * body's bikeId (or the create-list body's) decides the rest. Both present and different is
	 * a 400, not a silent choice. */
	@Transactional
	public Component createComponent(User athlete, ComponentCreateRequest request, Bike shortcutBike) {
		String type = request.type() == null || request.type().isEmpty() ? "other" : request.type();
		if (!ComponentTypes.ALL.contains(type)) {
			throw new ValidationException("Unknown component type: " + type);
		}
		Bike bike = shortcutBike;
		if (request.bikeId() != null && !request.bikeId().isEmpty()) {
			if (bike != null && !bike.getId().equals(request.bikeId())) {
				throw new ValidationException("bike_id in the body conflicts with the bike in the path.");
			}
			bike = getBike(request.bikeId());
			if (!bike.getAthlete().getId().equals(athlete.getId())) {
				throw new ValidationException("That bike belongs to another athlete.");
			}
		}

		Component component = new Component();
		component.setAthlete(athlete);
		component.setType(type);
		component.setBrand(request.brand() != null ? request.brand() : "");
		component.setName(request.name() != null ? request.name() : "");
		component.setModel(request.model() != null ? request.model() : "");
		component.setKm(request.km() != null ? request.km() : 0);
		component.setLimitKm(request.limitKm());
		component.setLimitHours(request.limitHours());
		component.setLimitDays(request.limitDays());
		component = componentRepository.save(component);

		if (bike != null) {
			LocalDate installedOn = request.installedOn() != null ? request.installedOn() : LocalDate.now();
			fitComponent(component, bike, installedOn, null, true);
		}
		return component;
	}

	/** Import-path counterpart of createComponent (issue #690), per file entry. Old-shape
	 * entries (pre-#690 files: flat bike_id + carried km, no installations) keep the old
	 * behavior - skipped unless their bike arrived in the same file - plus a today-fitted
	 * installation so the part tracks from import on. New-shape entries restore every window
	 * whose bike was restorable; a part whose windows all pointed at unknown bikes is still
	 * created (parts exist in the drawer now, the issue's own model). Their totals arrive from
	 * ImportReader's trailing pass, hence backfill=false here. */
	@Transactional
	public Component importComponents(User athlete, com.cadence.api.imports.ComponentImportEntry entry,
			java.util.Map<String, Bike> bikesByOldId) {
		if (entry.installations() == null) {
			Bike bike = entry.bikeId() == null ? null : bikesByOldId.get(entry.bikeId());
			if (bike == null) {
				return null;
			}
			Component legacy = new Component();
			legacy.setAthlete(athlete);
			legacy.setType("other");
			legacy.setName(entry.name() != null ? entry.name() : "");
			legacy.setModel(entry.model() != null ? entry.model() : "");
			legacy.setKm(entry.km() != null ? entry.km() : 0);
			legacy.setLimitKm(entry.limitKm());
			legacy = componentRepository.save(legacy);
			fitComponent(legacy, bike, LocalDate.now(), null, false);
			return legacy;
		}
		String type = entry.type() != null && ComponentTypes.ALL.contains(entry.type()) ? entry.type() : "other";
		Component component = new Component();
		component.setAthlete(athlete);
		component.setType(type);
		component.setBrand(entry.brand() != null ? entry.brand() : "");
		component.setName(entry.name() != null ? entry.name() : "");
		component.setModel(entry.model() != null ? entry.model() : "");
		component.setLimitKm(entry.limitKm());
		component.setLimitHours(entry.limitHours());
		component.setLimitDays(entry.limitDays());
		component.setRetiredOn(entry.retiredOn());
		component = componentRepository.save(component);
		for (com.cadence.api.imports.ComponentImportEntry.InstallationEntry window : entry.installations()) {
			Bike bike = window.bikeId() == null ? null : bikesByOldId.get(window.bikeId());
			if (bike == null || window.installedOn() == null) {
				continue;
			}
			fitComponent(component, bike, window.installedOn(), window.removedOn(), false);
		}
		return component;
	}

	/** Opens an installation window (after the one-per-type check) and, for live creates,
	 * backfills the part's totals from the rides on that bike since installedOn (issue #690's
	 * backfill). {@code backfill} is false on the import path, where the totals arrive from
	 * ImportReader's trailing aggregation instead - the same window sums, done once per
	 * component after the activities section rather than per entry before it. */
	private void fitComponent(Component component, Bike bike, LocalDate installedOn, LocalDate removedOn,
			boolean backfill) {
		if (!ComponentTypes.MULTI_ALLOWED.contains(component.getType())) {
			requireNoTypeConflict(bike.getId(), component.getType(), installedOn,
					removedOn != null ? removedOn : FAR_FUTURE, component.getId());
		}
		ComponentInstallation installation = new ComponentInstallation();
		installation.setComponent(component);
		installation.setBike(bike);
		installation.setInstalledOn(installedOn);
		installation.setRemovedOn(removedOn);
		installationRepository.save(installation);

		if (!backfill) {
			return;
		}
		List<GearMileageService.RideRow> rows = GearMileageService.rowStream(
				activityRepository.findVisibleBikeGearRowsByBikeSince(bike.getId(), installedOn,
						removedOn != null ? removedOn.minusDays(1) : FAR_FUTURE));
		if (!rows.isEmpty()) {
			gearMileageService.applyComponentRides(component, rows);
		}
	}

	@Transactional
	public Component updateComponent(Component component, ComponentUpdateRequest request) {
		// Re-fetch inside this transaction (same gotcha as ActivityService.updateActivity): the
		// caller hands in a detached instance whose counters predate this call. The trailing
		// componentRepository.save below would merge that stale copy over the row, silently
		// undoing whatever window-shift delta applyComponentRides/applyComponentDelta just
		// applied to the managed copy - the retract/add both became no-ops with a detached
		// argument. Working on the managed instance makes those writes stick.
		component = componentRepository.findById(component.getId())
				.orElseThrow(() -> new NotFoundException("No such component."));
		if (request.name() != null) {
			component.setName(request.name());
		}
		if (request.model() != null) {
			component.setModel(request.model());
		}
		if (request.brand() != null) {
			component.setBrand(request.brand());
		}
		if (request.limitKm() != null) {
			component.setLimitKm(request.limitKm());
		}
		if (request.limitHours() != null) {
			component.setLimitHours(request.limitHours());
		}
		if (request.limitDays() != null) {
			component.setLimitDays(request.limitDays());
		}
		if (request.km() != null) {
			component.setKm(request.km());
		}
		if (request.retiredOn() != null) {
			component.setRetiredOn(request.retiredOn());
		}

		boolean refit = request.installedOn() != null || request.retiredOn() != null;
		if (refit) {
			ComponentInstallation open = installationRepository
					.findFirstByComponentIdAndRemovedOnIsNull(component.getId()).orElse(null);
			if (open == null) {
				throw new ValidationException("That component is not currently fitted to a bike; "
						+ "moving or refitting parts comes with their own actions.");
			}
			String bikeId = open.getBike().getId();
			if (request.installedOn() != null) {
				LocalDate oldFrom = open.getInstalledOn();
				LocalDate newFrom = request.installedOn();
				if (!oldFrom.equals(newFrom)) {
					// Date edit = window shift. The moved-over dates are the only totals that
					// change: retract them from the old side before the edit, add them from the
					// new side after, so an overlap of old and new window is counted exactly
					// once either way.
					if (newFrom.isAfter(oldFrom)) {
						gearMileageService.applyComponentRides(component, GearMileageService.rowStream(
								activityRepository.findVisibleBikeGearRowsByBikeSince(bikeId, oldFrom,
										newFrom.minusDays(1))), -1);
					}
					else {
						gearMileageService.applyComponentRides(component, GearMileageService.rowStream(
								activityRepository.findVisibleBikeGearRowsByBikeSince(bikeId, newFrom,
										oldFrom.minusDays(1))), 1);
					}
					if (!ComponentTypes.MULTI_ALLOWED.contains(component.getType())) {
						requireNoTypeConflict(bikeId, component.getType(), newFrom, FAR_FUTURE,
								component.getId());
					}
					open.setInstalledOn(newFrom);
				}
			}
			if (request.retiredOn() != null) {
				// End of life closes the open window (the issue's own rule); a fitting-date edit
				// in the same patch then applies to the NEW window this leaves for a future
				// refit, which is a corner case - both flags at once is a 400 instead.
				if (request.installedOn() != null && !request.installedOn().isBefore(request.retiredOn())) {
					throw new ValidationException("installed_on must be earlier than retired_on.");
				}
				open.setRemovedOn(request.retiredOn());
			}
			installationRepository.save(open);
		}
		return componentRepository.save(component);
	}

	/** One-per-type (issue #690): at most one component of each type - except the MULTI_ALLOWED
	 * ones - may be fitted to a bike over any date range. Checked per installation, against
	 * same-type windows overlapping the new one. */
	private void requireNoTypeConflict(String bikeId, String type, LocalDate from, LocalDate to, String selfId) {
		if (!installationRepository.findTypeConflicts(bikeId, type, from, to, selfId).isEmpty()) {
			throw new ConflictException("A " + type + " is already fitted to that bike over those dates.");
		}
	}

	@Transactional
	public void deleteComponent(String id) {
		componentRepository.deleteById(id);
	}

	/** {@code reset} (the default) zeroes the component's accumulated distance, e.g. a fresh
	 * chain. #690 note: replacing a part is "create a new component fitted from the swap date"
	 * now (its window + backfill give it exactly its own rides); this keeps the old manual
	 * zero-the-counter behaviour, matching the bike docs' "manually editable too" stance. */
	@Transactional
	public ServiceRecord logService(Component component, ServiceRecordCreateRequest request) {
		ServiceRecord record = new ServiceRecord();
		record.setComponent(component);
		record.setAction(request.action());
		boolean reset = request.reset() == null || request.reset();
		record.setReset(reset);
		record.setNote(request.note() != null ? request.note() : "");
		record.setDate(request.date() != null ? request.date() : LocalDate.now());
		serviceRecordRepository.save(record);
		if (reset) {
			component.setKm(0);
			componentRepository.save(component);
		}
		return record;
	}
}
