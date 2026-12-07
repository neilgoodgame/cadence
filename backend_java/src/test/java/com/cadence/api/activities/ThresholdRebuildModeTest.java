package com.cadence.api.activities;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.Locale;
import org.junit.jupiter.api.Test;

class ThresholdRebuildModeTest {

	@Test
	void acceptsOnlyTheExactApiValues() {
		assertThat(ThresholdRebuildMode.fromWireValue("queue")).isEqualTo(ThresholdRebuildMode.QUEUE);
		assertThat(ThresholdRebuildMode.fromWireValue("skip")).isEqualTo(ThresholdRebuildMode.SKIP);
		// Same set Django's serializer accepts: no other casing, and never the internal inline mode.
		for (String rejected : new String[] { "QUEUE", "Skip", "inline", "INLINE", "" }) {
			assertThatThrownBy(() -> ThresholdRebuildMode.fromWireValue(rejected))
					.isInstanceOf(IllegalArgumentException.class);
		}
	}

	@Test
	void doesNotDependOnTheDefaultLocale() {
		Locale original = Locale.getDefault();
		Locale.setDefault(Locale.forLanguageTag("tr-TR"));
		try {
			assertThat(ThresholdRebuildMode.fromWireValue("skip")).isEqualTo(ThresholdRebuildMode.SKIP);
			assertThat(ThresholdRebuildMode.INLINE.wireValue()).isEqualTo("inline");
		}
		finally {
			Locale.setDefault(original);
		}
	}
}
