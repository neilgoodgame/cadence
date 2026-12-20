package com.cadence.api.gear.dto;

/** One entry of GET /v1/gear/component-types: a component type and its suggested create-form
 * limits (null = no suggested limit on that axis). Issue #690. */
public record ComponentTypeResponse(String type, Integer limitKm, Integer limitDays) {
}
