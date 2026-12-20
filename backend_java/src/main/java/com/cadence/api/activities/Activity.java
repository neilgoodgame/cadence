package com.cadence.api.activities;

import com.cadence.api.athletes.BikePowerSource;
import com.cadence.api.athletes.CadenceSource;
import com.cadence.api.athletes.HrSource;
import com.cadence.api.athletes.RunningPowerSource;
import com.cadence.api.common.domain.Sport;
import com.cadence.api.common.id.PrefixedIdEntity;
import com.cadence.api.gear.Bike;
import com.cadence.api.gear.Shoe;
import com.cadence.api.users.User;
import com.cadence.api.workouts.Workout;
import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.JoinColumn;
import jakarta.persistence.ManyToOne;
import jakarta.persistence.Table;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

@Entity
@Table(name = "activity")
public class Activity extends PrefixedIdEntity {

	@ManyToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "athlete_id", nullable = false)
	private User athlete;

	@Column(nullable = false)
	private Sport sport;

	@Column(nullable = false)
	private Environment environment = Environment.OUTDOOR;

	@Column(name = "has_gps", nullable = false)
	private boolean hasGps;

	@Column(nullable = false)
	private String name;

	@Column(name = "start_date", nullable = false)
	private Instant startDate;

	@Column(nullable = false)
	private String source = "";

	// Recording device from the file's metadata (FIT file_id), e.g. "Zwift" or
	// "Garmin Epix Gen2". Empty when the format doesn't carry it (GPX/TCX).
	@Column(nullable = false)
	private String device = "";

	@Column(name = "moving_time", nullable = false)
	private int movingTime;

	/** Wall-clock elapsed time (includes pauses) - see issue #498. Nullable because historical
	 * rows backfilled before this column existed, and any future ingest path that doesn't set
	 * it explicitly, have no better source than movingTime; readers should fall back to
	 * movingTime rather than treat null as zero. */
	@Column(name = "elapsed_seconds")
	private Integer elapsedSeconds;

	@Column(name = "distance_km", nullable = false)
	private double distanceKm;

	@Column(name = "distance_source", nullable = false)
	private DistanceSource distanceSource = DistanceSource.GPS;

	// Which of the two candidate running-power readings this run's Record.power was actually
	// resolved from - see ParseFileTasklet's power-source resolution. Only ever set for
	// FIT-sourced run activities where the file's own ambiguity (native vs Stryd developer
	// field) made a choice necessary; null for every other sport/format, where there's no such
	// choice to record. Recomputes (best efforts, derived stats, threshold history) compare this
	// against the athlete's *current* runningPowerSource preference, not just at ingest - so
	// this is a record of what was true about the file, not a frozen policy snapshot.
	@Column(name = "power_source")
	private RunningPowerSource powerSource;

	// Issue #499/#503 phase 1. Which of pedals/trainer this bike activity's primary power
	// stream was last attached from, if any - set only when an attach (ActivityMergeApplyService's
	// attach copyMode) or a set_primary_source swap chose a stream. Null for an activity that's
	// never had a second power source attached (the common case - just a single file's own
	// reading, with nothing to prefer between). Unlike powerSource, this isn't set at parse time
	// (a single FIT file has no such ambiguity to record - only two separate recordings do).
	@Column(name = "bike_power_source")
	private BikePowerSource bikePowerSource;

	// Issue #503 phase 3. Which tagged source this activity's primary heartrate/cadence stream
	// was last attached/swapped from, if any - same "null until a manual swap" shape as
	// bikePowerSource above, but there's no classify()-by-device fallback for either: the tag
	// only ever exists if the athlete supplied one at attach time.
	@Column(name = "hr_source")
	private HrSource hrSource;

	@Column(name = "cadence_source")
	private CadenceSource cadenceSource;

	@Column(name = "avg_power")
	private Integer avgPower;

	@Column(name = "norm_power")
	private Integer normPower;

	private Double intensity;

	@Column(nullable = false)
	private int tss;

	@Column(name = "avg_hr")
	private Integer avgHr;

	@Column(name = "max_hr")
	private Integer maxHr;

	private Integer ascent;

	/**
	 * Extended stats (Activity Analysis "Stats" tab). All computed once at ingest from the
	 * record stream, same pattern as avgPower/maxHr above - null whenever the source data
	 * needed for that one metric wasn't present. Matches the Python backend's
	 * 0011_activity_avg_cadence_activity_avg_left_balance_pct_and_more migration.
	 */
	@Column(name = "max_power")
	private Integer maxPower;

	@Column(name = "avg_cadence")
	private Integer avgCadence;

	@Column(name = "max_cadence")
	private Integer maxCadence;

	/** km/h. */
	@Column(name = "max_speed")
	private Double maxSpeed;

	/** Metres. */
	@Column(name = "total_descent")
	private Integer totalDescent;

	/** Metres. */
	@Column(name = "elevation_min")
	private Integer elevationMin;

	/** Metres. */
	@Column(name = "elevation_max")
	private Integer elevationMax;

	/** Power-based estimate only - see {@link com.cadence.api.uploads.UploadCalculations#caloriesFromWorkKj}. */
	@Column(name = "calories")
	private Integer calories;

	/** Edwards' TRIMP: sum over HR zones of (minutes in zone * zone number 1-5). */
	@Column(name = "trimp")
	private Double trimp;

	/** % of power from the left leg (dual-sided/balance-capable power meters only). Right % = 100 - this. */
	@Column(name = "avg_left_balance_pct")
	private Double avgLeftBalancePct;

	@Column(name = "start_weight_kg")
	private Double startWeightKg;

	@Column(name = "end_weight_kg")
	private Double endWeightKg;

	@Column(name = "fluids_ml")
	private Integer fluidsMl;

	/** Stryd-derived (run only) or manually set via PATCH for activities with no sensor data - see ActivityService.updateActivity. */
	@Column(name = "avg_air_temp")
	private Double avgAirTemp;

	@Column(name = "avg_humidity")
	private Integer avgHumidity;

	/** CORE body-temperature sensor developer fields - unlike avgAirTemp/avgHumidity above, a
	 * CORE sensor is commonly paired for any sport, so these are never sport-gated. Never
	 * user-settable via PATCH (see ActivityService.updateActivity), unlike avgAirTemp/avgHumidity. */
	@Column(name = "avg_heat_strain")
	private Double avgHeatStrain;

	@Column(name = "max_heat_strain")
	private Double maxHeatStrain;

	@Column(name = "avg_core_temp")
	private Double avgCoreTemp;

	@Column(name = "max_core_temp")
	private Double maxCoreTemp;

	@Column(name = "avg_skin_temp")
	private Double avgSkinTemp;

	@Column(name = "max_skin_temp")
	private Double maxSkinTemp;

	/** Garmin's Firstbeat-derived training load, from a FIT session message (no GPX/TCX equivalent). Device-computed, never user-settable. */
	@Column(name = "aerobic_training_effect")
	private Double aerobicTrainingEffect;

	@Column(name = "anaerobic_training_effect")
	private Double anaerobicTrainingEffect;

	@Column(name = "training_effect_label", nullable = false)
	private String trainingEffectLabel = "";

	// Aerobic decoupling (Pw:HR) - see ActivityDecouplingCalculator. Bike/run with a power
	// stream only; null/false everywhere else. decoupling_pct/ef_first/ef_second/
	// decoupling_halves are null/empty whenever decouplingQualified is false (not computed,
	// not just hidden) - decoupling_vi/decoupling_if/steady_seconds/decouplingHot/
	// decoupling_avg_temp/decoupling_avg_core are still populated where computable, since the
	// UI shows them in the qualification checks row even on a not-scored session.
	@Column(name = "decoupling_pct")
	private Double decouplingPct;

	@Column(name = "ef_first")
	private Double efFirst;

	@Column(name = "ef_second")
	private Double efSecond;

	@Column(name = "steady_seconds")
	private Integer steadySeconds;

	@Column(name = "decoupling_qualified", nullable = false)
	private boolean decouplingQualified;

	/** Every failing qualification-check reason code, not just the first. Empty when qualified. */
	@JdbcTypeCode(SqlTypes.JSON)
	@Column(name = "decoupling_reasons", nullable = false)
	private List<String> decouplingReasons = List.of();

	@Column(name = "decoupling_vi")
	private Double decouplingVi;

	@Column(name = "decoupling_if")
	private Double decouplingIf;

	@Column(name = "decoupling_avg_temp")
	private Double decouplingAvgTemp;

	@Column(name = "decoupling_avg_core")
	private Double decouplingAvgCore;

	@Column(name = "decoupling_avg_skin")
	private Double decouplingAvgSkin;

	// Two independent severity tiers, both athlete-configurable (User.decouplingWarmAirTemp/
	// SkinTemp/decouplingHotAirTemp/SkinTemp) and both read from air/skin temp only - NOT core
	// temp, which climbs toward 38 C on any long steady session from sustained effort alone
	// (even on a cool day), so it's informational only (decouplingAvgCore above) and no longer
	// gates either flag. decouplingWarm is an OR of its two thresholds; decouplingHot is an AND
	// - a stricter bar.
	@Column(name = "decoupling_warm", nullable = false)
	private boolean decouplingWarm;

	@Column(name = "decoupling_hot", nullable = false)
	private boolean decouplingHot;

	// % of steady-window samples with a non-null HR/power reading, 0-100 - the real numbers
	// behind the "HR 100% · power 100%" checks-row chip. Always populated whenever there's a
	// steady window to measure (same "qualified or not" availability as decouplingVi above).
	@Column(name = "decoupling_hr_coverage_pct")
	private Double decouplingHrCoveragePct;

	@Column(name = "decoupling_power_coverage_pct")
	private Double decouplingPowerCoveragePct;

	/** [{start_s, end_s, power, hr, ef}, ...] - one entry per half, for the Stats card's halves table. */
	@JdbcTypeCode(SqlTypes.JSON)
	@Column(name = "decoupling_halves", nullable = false)
	private List<Map<String, Object>> decouplingHalves = List.of();

	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "workout_id")
	private Workout workout;

	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "bike_id")
	private Bike bike;

	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "shoe_id")
	private Shoe shoe;

	/** Set on the per-leg children of a multisport activity; null everywhere else. DB cascades child deletion. */
	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "parent_activity_id")
	private Activity parentActivity;

	/**
	 * Set on a duplicate recording of another activity (the "primary"); null everywhere else.
	 * Only the primary counts toward training load. DB sets this null when the primary is
	 * deleted - a duplicate is a full activity, not a dependent like a multisport leg.
	 */
	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "primary_activity_id")
	private Activity primaryActivity;

	@Override
	protected String idPrefix() {
		return "act";
	}

	public User getAthlete() {
		return athlete;
	}

	public void setAthlete(User athlete) {
		this.athlete = athlete;
	}

	public Sport getSport() {
		return sport;
	}

	public void setSport(Sport sport) {
		this.sport = sport;
	}

	public Environment getEnvironment() {
		return environment;
	}

	public void setEnvironment(Environment environment) {
		this.environment = environment;
	}

	public boolean isHasGps() {
		return hasGps;
	}

	public void setHasGps(boolean hasGps) {
		this.hasGps = hasGps;
	}

	public String getName() {
		return name;
	}

	public void setName(String name) {
		this.name = name;
	}

	public Instant getStartDate() {
		return startDate;
	}

	public void setStartDate(Instant startDate) {
		this.startDate = startDate;
	}

	public String getSource() {
		return source;
	}

	public void setSource(String source) {
		this.source = source;
	}

	public String getDevice() {
		return device;
	}

	public void setDevice(String device) {
		this.device = device;
	}

	public int getMovingTime() {
		return movingTime;
	}

	public void setMovingTime(int movingTime) {
		this.movingTime = movingTime;
	}

	public Integer getElapsedSeconds() {
		return elapsedSeconds;
	}

	public void setElapsedSeconds(Integer elapsedSeconds) {
		this.elapsedSeconds = elapsedSeconds;
	}

	/** The activity's time as far as gear totals are concerned (issue #689): moving time,
	 * falling back to elapsed seconds when the file carried no moving time. Never negative. */
	public int gearTimeSeconds() {
		int seconds = movingTime > 0 ? movingTime : (elapsedSeconds == null ? 0 : elapsedSeconds);
		return Math.max(seconds, 0);
	}

	public double getDistanceKm() {
		return distanceKm;
	}

	public void setDistanceKm(double distanceKm) {
		this.distanceKm = distanceKm;
	}

	public DistanceSource getDistanceSource() {
		return distanceSource;
	}

	public void setDistanceSource(DistanceSource distanceSource) {
		this.distanceSource = distanceSource;
	}

	public RunningPowerSource getPowerSource() {
		return powerSource;
	}

	public void setPowerSource(RunningPowerSource powerSource) {
		this.powerSource = powerSource;
	}

	/** Whether this activity's own resolved running-power source still matches the athlete's
	 * *current* runningPowerSource preference - false only when both are set and they disagree.
	 * A null powerSource (pre-feature activity, a non-FIT format, or a non-run sport) always
	 * matches: there's nothing to compare against, so its power is trusted exactly as it was
	 * before this preference existed. Checked by every consumer of running power (best efforts,
	 * TSS/derived stats, criticalRunPower threshold history) before trusting avgPower/
	 * Record.power for a run. */
	public boolean matchesRunningPowerPreference(User athlete) {
		return powerSource == null || powerSource == athlete.getRunningPowerSource();
	}

	public BikePowerSource getBikePowerSource() {
		return bikePowerSource;
	}

	public void setBikePowerSource(BikePowerSource bikePowerSource) {
		this.bikePowerSource = bikePowerSource;
	}

	public HrSource getHrSource() {
		return hrSource;
	}

	public void setHrSource(HrSource hrSource) {
		this.hrSource = hrSource;
	}

	public CadenceSource getCadenceSource() {
		return cadenceSource;
	}

	public void setCadenceSource(CadenceSource cadenceSource) {
		this.cadenceSource = cadenceSource;
	}

	/** Same shape as matchesRunningPowerPreference, plus: the athlete's preference itself can be
	 * ANY (unlike runningPowerSource, which has no "no preference" value), which always matches
	 * regardless of this activity's own bikePowerSource. */
	public boolean matchesBikePowerPreference(User athlete) {
		return athlete.getBikePowerSource() == BikePowerSource.ANY || bikePowerSource == null
				|| bikePowerSource == athlete.getBikePowerSource();
	}

	public Integer getAvgPower() {
		return avgPower;
	}

	public void setAvgPower(Integer avgPower) {
		this.avgPower = avgPower;
	}

	public Integer getNormPower() {
		return normPower;
	}

	public void setNormPower(Integer normPower) {
		this.normPower = normPower;
	}

	public Double getIntensity() {
		return intensity;
	}

	public void setIntensity(Double intensity) {
		this.intensity = intensity;
	}

	public int getTss() {
		return tss;
	}

	public void setTss(int tss) {
		this.tss = tss;
	}

	public Integer getAvgHr() {
		return avgHr;
	}

	public void setAvgHr(Integer avgHr) {
		this.avgHr = avgHr;
	}

	public Integer getMaxHr() {
		return maxHr;
	}

	public void setMaxHr(Integer maxHr) {
		this.maxHr = maxHr;
	}

	public Integer getAscent() {
		return ascent;
	}

	public void setAscent(Integer ascent) {
		this.ascent = ascent;
	}

	public Integer getMaxPower() {
		return maxPower;
	}

	public void setMaxPower(Integer maxPower) {
		this.maxPower = maxPower;
	}

	public Integer getAvgCadence() {
		return avgCadence;
	}

	public void setAvgCadence(Integer avgCadence) {
		this.avgCadence = avgCadence;
	}

	public Integer getMaxCadence() {
		return maxCadence;
	}

	public void setMaxCadence(Integer maxCadence) {
		this.maxCadence = maxCadence;
	}

	public Double getMaxSpeed() {
		return maxSpeed;
	}

	public void setMaxSpeed(Double maxSpeed) {
		this.maxSpeed = maxSpeed;
	}

	public Integer getTotalDescent() {
		return totalDescent;
	}

	public void setTotalDescent(Integer totalDescent) {
		this.totalDescent = totalDescent;
	}

	public Integer getElevationMin() {
		return elevationMin;
	}

	public void setElevationMin(Integer elevationMin) {
		this.elevationMin = elevationMin;
	}

	public Integer getElevationMax() {
		return elevationMax;
	}

	public void setElevationMax(Integer elevationMax) {
		this.elevationMax = elevationMax;
	}

	public Integer getCalories() {
		return calories;
	}

	public void setCalories(Integer calories) {
		this.calories = calories;
	}

	public Double getTrimp() {
		return trimp;
	}

	public void setTrimp(Double trimp) {
		this.trimp = trimp;
	}

	public Double getAvgLeftBalancePct() {
		return avgLeftBalancePct;
	}

	public void setAvgLeftBalancePct(Double avgLeftBalancePct) {
		this.avgLeftBalancePct = avgLeftBalancePct;
	}

	public Double getStartWeightKg() {
		return startWeightKg;
	}

	public void setStartWeightKg(Double startWeightKg) {
		this.startWeightKg = startWeightKg;
	}

	public Double getEndWeightKg() {
		return endWeightKg;
	}

	public void setEndWeightKg(Double endWeightKg) {
		this.endWeightKg = endWeightKg;
	}

	public Integer getFluidsMl() {
		return fluidsMl;
	}

	public void setFluidsMl(Integer fluidsMl) {
		this.fluidsMl = fluidsMl;
	}

	public Double getAvgAirTemp() {
		return avgAirTemp;
	}

	public void setAvgAirTemp(Double avgAirTemp) {
		this.avgAirTemp = avgAirTemp;
	}

	public Integer getAvgHumidity() {
		return avgHumidity;
	}

	public void setAvgHumidity(Integer avgHumidity) {
		this.avgHumidity = avgHumidity;
	}

	public Double getAvgHeatStrain() {
		return avgHeatStrain;
	}

	public void setAvgHeatStrain(Double avgHeatStrain) {
		this.avgHeatStrain = avgHeatStrain;
	}

	public Double getMaxHeatStrain() {
		return maxHeatStrain;
	}

	public void setMaxHeatStrain(Double maxHeatStrain) {
		this.maxHeatStrain = maxHeatStrain;
	}

	public Double getAvgCoreTemp() {
		return avgCoreTemp;
	}

	public void setAvgCoreTemp(Double avgCoreTemp) {
		this.avgCoreTemp = avgCoreTemp;
	}

	public Double getMaxCoreTemp() {
		return maxCoreTemp;
	}

	public void setMaxCoreTemp(Double maxCoreTemp) {
		this.maxCoreTemp = maxCoreTemp;
	}

	public Double getAvgSkinTemp() {
		return avgSkinTemp;
	}

	public void setAvgSkinTemp(Double avgSkinTemp) {
		this.avgSkinTemp = avgSkinTemp;
	}

	public Double getMaxSkinTemp() {
		return maxSkinTemp;
	}

	public void setMaxSkinTemp(Double maxSkinTemp) {
		this.maxSkinTemp = maxSkinTemp;
	}

	public Double getAerobicTrainingEffect() {
		return aerobicTrainingEffect;
	}

	public void setAerobicTrainingEffect(Double aerobicTrainingEffect) {
		this.aerobicTrainingEffect = aerobicTrainingEffect;
	}

	public Double getAnaerobicTrainingEffect() {
		return anaerobicTrainingEffect;
	}

	public void setAnaerobicTrainingEffect(Double anaerobicTrainingEffect) {
		this.anaerobicTrainingEffect = anaerobicTrainingEffect;
	}

	public String getTrainingEffectLabel() {
		return trainingEffectLabel;
	}

	public void setTrainingEffectLabel(String trainingEffectLabel) {
		this.trainingEffectLabel = trainingEffectLabel;
	}

	public Double getDecouplingPct() {
		return decouplingPct;
	}

	public void setDecouplingPct(Double decouplingPct) {
		this.decouplingPct = decouplingPct;
	}

	public Double getEfFirst() {
		return efFirst;
	}

	public void setEfFirst(Double efFirst) {
		this.efFirst = efFirst;
	}

	public Double getEfSecond() {
		return efSecond;
	}

	public void setEfSecond(Double efSecond) {
		this.efSecond = efSecond;
	}

	public Integer getSteadySeconds() {
		return steadySeconds;
	}

	public void setSteadySeconds(Integer steadySeconds) {
		this.steadySeconds = steadySeconds;
	}

	public boolean isDecouplingQualified() {
		return decouplingQualified;
	}

	public void setDecouplingQualified(boolean decouplingQualified) {
		this.decouplingQualified = decouplingQualified;
	}

	public List<String> getDecouplingReasons() {
		return decouplingReasons;
	}

	public void setDecouplingReasons(List<String> decouplingReasons) {
		this.decouplingReasons = decouplingReasons;
	}

	public Double getDecouplingVi() {
		return decouplingVi;
	}

	public void setDecouplingVi(Double decouplingVi) {
		this.decouplingVi = decouplingVi;
	}

	public Double getDecouplingIf() {
		return decouplingIf;
	}

	public void setDecouplingIf(Double decouplingIf) {
		this.decouplingIf = decouplingIf;
	}

	public Double getDecouplingAvgTemp() {
		return decouplingAvgTemp;
	}

	public void setDecouplingAvgTemp(Double decouplingAvgTemp) {
		this.decouplingAvgTemp = decouplingAvgTemp;
	}

	public Double getDecouplingAvgCore() {
		return decouplingAvgCore;
	}

	public void setDecouplingAvgCore(Double decouplingAvgCore) {
		this.decouplingAvgCore = decouplingAvgCore;
	}

	public Double getDecouplingAvgSkin() {
		return decouplingAvgSkin;
	}

	public void setDecouplingAvgSkin(Double decouplingAvgSkin) {
		this.decouplingAvgSkin = decouplingAvgSkin;
	}

	public boolean isDecouplingWarm() {
		return decouplingWarm;
	}

	public void setDecouplingWarm(boolean decouplingWarm) {
		this.decouplingWarm = decouplingWarm;
	}

	public boolean isDecouplingHot() {
		return decouplingHot;
	}

	public void setDecouplingHot(boolean decouplingHot) {
		this.decouplingHot = decouplingHot;
	}

	public Double getDecouplingHrCoveragePct() {
		return decouplingHrCoveragePct;
	}

	public void setDecouplingHrCoveragePct(Double decouplingHrCoveragePct) {
		this.decouplingHrCoveragePct = decouplingHrCoveragePct;
	}

	public Double getDecouplingPowerCoveragePct() {
		return decouplingPowerCoveragePct;
	}

	public void setDecouplingPowerCoveragePct(Double decouplingPowerCoveragePct) {
		this.decouplingPowerCoveragePct = decouplingPowerCoveragePct;
	}

	public List<Map<String, Object>> getDecouplingHalves() {
		return decouplingHalves;
	}

	public void setDecouplingHalves(List<Map<String, Object>> decouplingHalves) {
		this.decouplingHalves = decouplingHalves;
	}

	public Workout getWorkout() {
		return workout;
	}

	public void setWorkout(Workout workout) {
		this.workout = workout;
	}

	public Bike getBike() {
		return bike;
	}

	public void setBike(Bike bike) {
		this.bike = bike;
	}

	public Shoe getShoe() {
		return shoe;
	}

	public void setShoe(Shoe shoe) {
		this.shoe = shoe;
	}

	public Activity getParentActivity() {
		return parentActivity;
	}

	public void setParentActivity(Activity parentActivity) {
		this.parentActivity = parentActivity;
	}

	public Activity getPrimaryActivity() {
		return primaryActivity;
	}

	public void setPrimaryActivity(Activity primaryActivity) {
		this.primaryActivity = primaryActivity;
	}
}
