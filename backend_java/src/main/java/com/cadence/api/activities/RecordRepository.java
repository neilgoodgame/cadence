package com.cadence.api.activities;

import jakarta.persistence.QueryHint;
import java.time.Instant;
import java.util.Collection;
import java.util.List;
import java.util.stream.Stream;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.jpa.repository.QueryHints;
import org.springframework.data.repository.query.Param;

public interface RecordRepository extends JpaRepository<Record, RecordId> {

	// record is range-partitioned on ts into ~126 monthly partitions that can't be pruned by
	// activity_id, so the per-activity FK cascade visits every partition. Deleting an account's
	// activities through the cascade therefore means dozens of partition-wide deletes in one
	// transaction - enough to take the database down. This clears the athlete's records in a
	// single set-based statement so the cascades afterwards find nothing left to do.
	@Modifying
	@Query(value = "DELETE FROM record WHERE activity_id IN (SELECT id FROM activity WHERE athlete_id = :athleteId)",
			nativeQuery = true)
	void deleteByAthleteId(@Param("athleteId") String athleteId);

	@Query("select r from Record r where r.id.activityId = :activityId order by r.t")
	List<Record> findByActivityIdOrderByT(@Param("activityId") String activityId);

	/** Issue #540 (phase 6): for ActivityStreamPatchService.unpatchStream, which only ever
	 * needs to restore a bounded handful of previously-patched seconds - using
	 * findByActivityIdOrderByT there would fully hydrate every Record entity on the activity
	 * into the persistence context just to touch a few dozen of them, the same full-table-load
	 * pattern this repository's own comments elsewhere warn caused a real OOM in staging.
	 *
	 * <p>Issue #698: no ts predicate here means no partition pruning - the {@code t in :ts}
	 * list probes every monthly partition of record (staging's Undo measured ~50x its pruned cost this way). Callers should use the {@code ...AndTsBetweenAndTIn} variants
	 * below with a window from {@link RecordLookupWindow}, keeping this unbounded form only as
	 * the short-result fallback that makes the bounded probe safe. */
	@Query("select r from Record r where r.id.activityId = :activityId and r.t in :ts")
	List<Record> findByActivityIdAndTIn(@Param("activityId") String activityId, @Param("ts") Collection<Integer> ts);

	/** Same entity query with the partition-pruning ts window (see RecordLookupWindow and
	 * findByActivityIdAndTIn above). The bound reaches SQL as bound parameters, which is what
	 * lets Postgres prune at plan time; a subquery for the same range would not. */
	@Query("select r from Record r where r.id.activityId = :activityId and r.id.ts >= :tsStart "
			+ "and r.id.ts < :tsEnd and r.t in :ts")
	List<Record> findByActivityIdAndTsBetweenAndTIn(@Param("activityId") String activityId,
			@Param("tsStart") Instant tsStart, @Param("tsEnd") Instant tsEnd, @Param("ts") Collection<Integer> ts);

	/** Issue #687: the same seconds as scalars rather than entities, for
	 * ActivityStreamPatchService.unpatchStream's bulk restore - it needs each second's own {@code ts}
	 * only to steer the bulk UPDATE onto the right partition (record is partitioned on ts, and the
	 * join below prunes by it), not the field values, which the UPDATE compares in-database. */
	interface StreamSecond {
		int getT();

		Instant getTs();
	}

	@Query("select r.t as t, r.id.ts as ts from Record r where r.id.activityId = :activityId and r.t in :ts")
	List<StreamSecond> findStreamSecondsByActivityIdAndTIn(@Param("activityId") String activityId,
			@Param("ts") Collection<Integer> ts);

	/** Same scalars with the partition-pruning ts window (see RecordLookupWindow and
	 * findByActivityIdAndTIn's note on why the unbounded form survives only as a fallback). */
	@Query("select r.t as t, r.id.ts as ts from Record r where r.id.activityId = :activityId "
			+ "and r.id.ts >= :tsStart and r.id.ts < :tsEnd and r.t in :ts")
	List<StreamSecond> findStreamSecondsByActivityIdAndTsBetweenAndTIn(@Param("activityId") String activityId,
			@Param("tsStart") Instant tsStart, @Param("tsEnd") Instant tsEnd, @Param("ts") Collection<Integer> ts);

	/** Just (t, distance_km), as scalars rather than managed Record entities - for callers that
	 * scan many activities' streams inside one transaction, where every entity a full
	 * findByActivityIdOrderByT loads stays in the persistence context until the transaction ends.
	 * RaceBlockService's goal-pace scan over every run in a training block did exactly that and
	 * took the backend OOM in staging. */
	interface TimeDistance {
		int getT();

		Double getDistanceKm();
	}

	@Query("select r.t as t, r.distanceKm as distanceKm from Record r where r.id.activityId = :activityId order by r.t")
	List<TimeDistance> findTimeDistanceByActivityIdOrderByT(@Param("activityId") String activityId);

	/** Just (t, power, distance_km), as scalars rather than managed Record entities - for
	 * ThresholdHistoryCalculator, which scans every one of an athlete's activities in a window
	 * (up to a whole year for the calibration tooling's list_threshold_candidates) inside one
	 * request. Loading full Record entities there (as findByActivityIdOrderByT does) means every
	 * entity from every activity's full 1 Hz stream stays in the persistence context for the
	 * whole request - the same full-entity-materialization cost already called out above and on
	 * StreamRow below as having taken the backend OOM elsewhere, just reached by scanning many
	 * activities in one call instead of one huge one. */
	interface PowerTimeDistance {
		int getT();

		Integer getPower();

		Double getDistanceKm();
	}

	@Query("select r.t as t, r.power as power, r.distanceKm as distanceKm from Record r "
			+ "where r.id.activityId = :activityId order by r.t")
	List<PowerTimeDistance> findPowerTimeDistanceByActivityIdOrderByT(@Param("activityId") String activityId);

	/** Same three columns, but for *every* activity in `activityIds` at once, scoped by
	 * `[tsStart, tsEnd)` - one query instead of one per activity (see issue #500: a threshold-
	 * calibration scan over a whole year of activities timed out/502'd, because each per-activity
	 * findByActivityIdOrderByT-style call has no ts predicate to prune on, so it fans out across
	 * every one of record's ~126 monthly partitions - cheap once, ruinous once per activity in a
	 * ~100-200-activity request). Callers pad tsEnd past the activity window's own end (an
	 * activity starting right at the edge can still have records running past it) - generous
	 * padding still prunes to a handful of partitions, nowhere near all of them. Grouped by
	 * activity id in application code; ordered by t within each activity for callers (durations/
	 * best-effort scans) that need it in series order. */
	interface PowerTimeDistanceRow extends PowerTimeDistance {
		String getActivityId();
	}

	@Query("select r.id.activityId as activityId, r.t as t, r.power as power, r.distanceKm as distanceKm "
			+ "from Record r where r.id.activityId in :activityIds and r.id.ts >= :tsStart and r.id.ts < :tsEnd "
			+ "order by r.id.activityId, r.t")
	List<PowerTimeDistanceRow> findPowerTimeDistanceByActivityIdInAndTsBetween(
			@Param("activityIds") List<String> activityIds, @Param("tsStart") Instant tsStart, @Param("tsEnd") Instant tsEnd);

	/** A concrete projection avoids a Spring proxy per sample during whole-history scans. */
	record ReplaySample(String activityId, int t, Integer power, Double distanceKm) implements PowerTimeDistance {
		@Override
		public int getT() {
			return t;
		}

		@Override
		public Integer getPower() {
			return power;
		}

		@Override
		public Double getDistanceKm() {
			return distanceKm;
		}
	}

	/** Replay must see every sample, including those outside the padded activity window. */
	@Query("select new com.cadence.api.activities.RecordRepository$ReplaySample(r.id.activityId, r.t, r.power, r.distanceKm) "
			+ "from Record r where r.id.activityId in :activityIds order by r.id.activityId, r.t")
	List<ReplaySample> findPowerTimeDistanceByActivityIdIn(@Param("activityIds") List<String> activityIds);

	/** Just (t, power, heartrate, cadence) for every activity in `activityIds` at once, scoped by
	 * [tsStart, tsEnd) - AgreementTrendService's batched equivalent of
	 * findPowerTimeDistanceByActivityIdInAndTsBetween above (see its own Javadoc for why a
	 * per-activity query doesn't scale here). Fetches all three fields regardless of which one a
	 * given trend call actually needs - cheap scalar columns, simpler than three separate
	 * queries. See ActivitySourceService#loadPrimarySeriesLookups. */
	interface PrimarySeriesRow {
		String getActivityId();

		int getT();

		Integer getPower();

		Integer getHeartrate();

		Integer getCadence();
	}

	@Query("select r.id.activityId as activityId, r.t as t, r.power as power, r.heartrate as heartrate, "
			+ "r.cadence as cadence from Record r where r.id.activityId in :activityIds "
			+ "and r.id.ts >= :tsStart and r.id.ts < :tsEnd order by r.id.activityId, r.t")
	List<PrimarySeriesRow> findPrimarySeriesByActivityIdInAndTsBetween(
			@Param("activityIds") List<String> activityIds, @Param("tsStart") Instant tsStart, @Param("tsEnd") Instant tsEnd);

	/** Just (power, heartrate), as scalars - ActivityIntensityHistogramService's lazy-backfill
	 * path builds an activity's intensity histogram from these without loading whole Record
	 * entities (see TimeDistance), and TssRecomputeService.rate scores TSS from them. A bulk
	 * re-rate calls rate() for every activity from a date onward inside one transaction, and
	 * full Record entities stayed in the persistence context until commit: re-rating ~19 months
	 * of rides took the staging backend OOM (#616). */
	interface PowerHeartrate {
		Integer getPower();

		Integer getHeartrate();

		Boolean getHrExcluded();

		/** The heart rate to derive stats from: null for a second excluded from HR metrics (issue
		 * #636 part 3b). */
		default Integer getHeartrateForStats() {
			return Boolean.TRUE.equals(getHrExcluded()) ? null : getHeartrate();
		}
	}

	@Query("select r.power as power, r.heartrate as heartrate, r.hrExcluded as hrExcluded from Record r"
			+ " where r.id.activityId = :activityId order by r.t")
	List<PowerHeartrate> findPowerHeartrateByActivityIdOrderByT(@Param("activityId") String activityId);

	/** Just (distance_km, altitude), as scalars - ActivitySectionsService builds an activity's
	 * elevation series from these without loading whole Record entities (see TimeDistance). */
	interface DistanceAltitude {
		Double getDistanceKm();

		Double getAltitude();
	}

	@Query("select r.distanceKm as distanceKm, r.altitude as altitude from Record r"
			+ " where r.id.activityId = :activityId and r.distanceKm is not null order by r.t")
	List<DistanceAltitude> findDistanceAltitudeByActivityIdOrderByT(@Param("activityId") String activityId);

	/** Issue #636 part 3b: gives every second of the activity back to HR-based stats. Called when
	 * the heart-rate stream is replaced wholesale (see StreamPatchRepository#invalidateActiveForField),
	 * which ends every active heartrate patch at once - and only those patches ever set the flag. */
	@Modifying(flushAutomatically = true)
	@Query("update Record r set r.hrExcluded = false where r.id.activityId = :activityId and r.hrExcluded = true")
	void clearHrExcluded(@Param("activityId") String activityId);

	@Query("select min(r.t) from Record r where r.id.activityId = :activityId")
	Integer findMinTByActivityId(@Param("activityId") String activityId);

	/** Decimated in the query itself rather than loading every 1Hz record and slicing in
	 * application code - a multi-hour activity's full record set is large enough that several of
	 * these firing concurrently (e.g. expanding zone bars on the Activities list) has taken the
	 * backend OOM in production. offset anchors the kept-every-Nth pattern to the activity's own
	 * first sample (t may not start at 0), matching what index-based slicing over the full
	 * ordered list used to pick. */
	@Query("select r from Record r where r.id.activityId = :activityId and mod(r.t - :offset, :step) = 0 "
			+ "order by r.t")
	List<Record> findByActivityIdDecimated(
			@Param("activityId") String activityId, @Param("offset") int offset, @Param("step") int step);

	/** Every scalar stream channel, as a lean projection rather than managed Record entities -
	 * StreamService builds its parallel-array response from this instead of
	 * findByActivityIdOrderByT/findByActivityIdDecimated. A full Record entity carries Hibernate's
	 * per-entity overhead (identity-map registration, a dirty-check snapshot of every field kept
	 * alongside the loaded instance) that a read-only projection skips entirely - for a multi-hour
	 * activity's full 1 Hz record set, at every column whether or not it's actually requested,
	 * that overhead was the dominant cost of a real OOM reproduced locally (see
	 * infra/scripts/stress-test-backend.sh) hammering this endpoint at full resolution. The
	 * fetchSize hint plus a Stream<> return type keeps the JDBC driver pulling rows from Postgres
	 * incrementally too, rather than buffering the full result set before Hibernate sees any of
	 * it - both matter together, since Stream<> alone doesn't change the driver's own buffering.
	 * Must be called inside a transaction that stays open for as long as the Stream is consumed
	 * (StreamController is @Transactional for exactly this). */
	interface StreamRow {
		int getT();

		Integer getPower();

		Integer getHeartrate();

		Integer getCadence();

		Double getAltitude();

		Double getLat();

		Double getLng();

		Double getSpeed();

		Double getDistanceKm();

		Double getAirTemp();

		Integer getHumidity();

		Double getCoreTemp();

		Double getSkinTemp();

		Double getHeatStrain();
	}

	@QueryHints(@QueryHint(name = "org.hibernate.fetchSize", value = "200"))
	@Query("select r.t as t, r.power as power, r.heartrate as heartrate, r.cadence as cadence, "
			+ "r.altitude as altitude, r.lat as lat, r.lng as lng, r.speed as speed, "
			+ "r.distanceKm as distanceKm, r.airTemp as airTemp, r.humidity as humidity, "
			+ "r.coreTemp as coreTemp, r.skinTemp as skinTemp, r.heatStrain as heatStrain "
			+ "from Record r where r.id.activityId = :activityId order by r.t")
	Stream<StreamRow> streamByActivityIdOrderByT(@Param("activityId") String activityId);

	@QueryHints(@QueryHint(name = "org.hibernate.fetchSize", value = "200"))
	@Query("select r.t as t, r.power as power, r.heartrate as heartrate, r.cadence as cadence, "
			+ "r.altitude as altitude, r.lat as lat, r.lng as lng, r.speed as speed, "
			+ "r.distanceKm as distanceKm, r.airTemp as airTemp, r.humidity as humidity, "
			+ "r.coreTemp as coreTemp, r.skinTemp as skinTemp, r.heatStrain as heatStrain "
			+ "from Record r where r.id.activityId = :activityId and mod(r.t - :offset, :step) = 0 "
			+ "order by r.t")
	Stream<StreamRow> streamByActivityIdDecimated(
			@Param("activityId") String activityId, @Param("offset") int offset, @Param("step") int step);

	long countByIdActivityId(String activityId);

	boolean existsByIdActivityIdAndAirTempIsNotNull(String activityId);

	/** One grouped-aggregate query across every matched activity at once (for
	 * WorkoutMatchService's comparison endpoint), not a per-activity loop. */
	interface ActivityAvgCoreTemp {
		String getActivityId();

		Double getAvgCoreTemp();
	}

	@Query("select r.id.activityId as activityId, avg(r.coreTemp) as avgCoreTemp from Record r "
			+ "where r.id.activityId in :activityIds group by r.id.activityId")
	List<ActivityAvgCoreTemp> findAvgCoreTempByActivityIdIn(@Param("activityIds") List<String> activityIds);
}
