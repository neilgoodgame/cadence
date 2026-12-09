package com.cadence.api.athletes;

import com.cadence.api.common.jpa.LowercaseEnumConverter;
import jakarta.persistence.Converter;

@Converter(autoApply = true)
public class ThresholdRebuildJobStatusConverter extends LowercaseEnumConverter<ThresholdRebuildJobStatus> {

	public ThresholdRebuildJobStatusConverter() {
		super(ThresholdRebuildJobStatus.class);
	}
}
