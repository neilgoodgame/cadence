package com.cadence.api.gear;

import com.cadence.api.common.paging.DataListResponse;
import com.cadence.api.gear.dto.ComponentCreateRequest;
import com.cadence.api.gear.dto.ComponentResponse;
import com.cadence.api.gear.dto.ComponentTypeResponse;
import com.cadence.api.gear.dto.ComponentUpdateRequest;
import com.cadence.api.gear.dto.ServiceRecordCreateRequest;
import com.cadence.api.gear.dto.ServiceRecordResponse;
import com.cadence.api.security.AccessGuard;
import com.cadence.api.users.User;
import com.cadence.api.users.UserService;
import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class ComponentController {

	private final GearService gearService;
	private final UserService userService;
	private final AccessGuard accessGuard;
	private final GearMapper gearMapper;

	public ComponentController(GearService gearService, UserService userService, AccessGuard accessGuard,
			GearMapper gearMapper) {
		this.gearService = gearService;
		this.userService = userService;
		this.accessGuard = accessGuard;
		this.gearMapper = gearMapper;
	}

	/** Issue #690: the athlete's components, fitted or not (#695's move/unfit features will
	 * lean on this being a full list; the UI gear screen groups by bike with
	 * currentBikeId/installations telling it where each part lives). */
	@GetMapping("/v1/gear/components")
	public DataListResponse<ComponentResponse> listComponents() {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		return new DataListResponse<>(gearService.listComponentResponsesForAthlete(athleteId));
	}

	@PostMapping("/v1/gear/components")
	@ResponseStatus(HttpStatus.CREATED)
	public ComponentResponse createComponent(@RequestBody ComponentCreateRequest request) {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireWrite(athleteId);
		User athlete = userService.getById(athleteId);
		Component component = gearService.createComponent(athlete, request, null);
		return gearService.toComponentResponse(component);
	}

	/** Shortcut kept for parity with the old shape (issue #690): "add a component to this bike"
	 * in one step - the path bike also becomes the component's installation bike. */
	@PostMapping("/v1/gear/bikes/{bikeId}/components")
	@ResponseStatus(HttpStatus.CREATED)
	public ComponentResponse createComponentForBike(@PathVariable String bikeId,
			@RequestBody ComponentCreateRequest request) {
		Bike bike = gearService.getBike(bikeId);
		accessGuard.requireWrite(bike.getAthlete().getId());
		Component component = gearService.createComponent(bike.getAthlete(), request, bike);
		return gearService.toComponentResponse(component);
	}

	@PatchMapping("/v1/gear/components/{id}")
	public ComponentResponse updateComponent(@PathVariable String id, @RequestBody ComponentUpdateRequest request) {
		Component component = gearService.getComponent(id);
		accessGuard.requireWrite(component.getAthlete().getId());
		Component updated = gearService.updateComponent(component, request);
		return gearService.toComponentResponse(updated);
	}

	@DeleteMapping("/v1/gear/components/{id}")
	@ResponseStatus(HttpStatus.NO_CONTENT)
	public void deleteComponent(@PathVariable String id) {
		Component component = gearService.getComponent(id);
		accessGuard.requireWrite(component.getAthlete().getId());
		gearService.deleteComponent(id);
	}

	@PostMapping("/v1/gear/components/{componentId}/service")
	@ResponseStatus(HttpStatus.CREATED)
	public ServiceRecordResponse logService(@PathVariable String componentId,
			@RequestBody(required = false) ServiceRecordCreateRequest request) {
		Component component = gearService.getComponent(componentId);
		accessGuard.requireWrite(component.getAthlete().getId());
		ServiceRecordCreateRequest body = request != null ? request : new ServiceRecordCreateRequest(null, null, null,
				null);
		return gearMapper.toResponse(gearService.logService(component, body));
	}

	/** Issue #690: the suggested-limit prefills as shared server data (one constant in
	 * ComponentTypes per backend, served here) - the add form reads this instead of carrying
	 * its own copy of the table. */
	@GetMapping("/v1/gear/component-types")
	public DataListResponse<ComponentTypeResponse> componentTypes() {
		String athleteId = accessGuard.effectiveAthleteId();
		accessGuard.requireRead(athleteId);
		List<ComponentTypeResponse> types = ComponentTypes.ALL.stream().map(type -> {
			ComponentTypes.SuggestedLimit limit = ComponentTypes.suggested(type);
			return new ComponentTypeResponse(type, limit.km() == 0 ? null : limit.km(),
					limit.days() == 0 ? null : limit.days());
		}).toList();
		return new DataListResponse<>(types);
	}
}
