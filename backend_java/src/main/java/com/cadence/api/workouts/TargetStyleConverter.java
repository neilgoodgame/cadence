package com.cadence.api.workouts;

import com.cadence.api.common.jpa.LowercaseEnumConverter;
import jakarta.persistence.Converter;

@Converter(autoApply = true)
public class TargetStyleConverter extends LowercaseEnumConverter<TargetStyle> {

	public TargetStyleConverter() {
		super(TargetStyle.class);
	}
}
