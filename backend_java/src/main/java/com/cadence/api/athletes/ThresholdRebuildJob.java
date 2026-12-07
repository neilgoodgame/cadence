package com.cadence.api.athletes;

import com.cadence.api.activities.Activity;
import com.cadence.api.common.id.PrefixedIdEntity;
import com.cadence.api.users.User;
import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.JoinColumn;
import jakarta.persistence.ManyToOne;
import jakarta.persistence.Table;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

/**
 * One queued run of the athlete-wide threshold-ledger/TSS rebuild that follows a merge (see
 * {@link ThresholdRebuildJobService}). The merge itself only re-derives the target's own stats;
 * this rebuild re-reads every later activity of the athlete, which on an old activity takes
 * minutes, so it runs after the merge commits and the client polls this row for progress.
 * Mirrors backend's athletes/models.py ThresholdRebuildJob - keep the two in sync.
 */
@Entity
@Table(name = "threshold_rebuild_job")
public class ThresholdRebuildJob extends PrefixedIdEntity {

	@ManyToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "athlete_id", nullable = false)
	private User athlete;

	@ManyToOne(fetch = FetchType.LAZY)
	@JoinColumn(name = "activity_id")
	private Activity activity;

	/** {@link ThresholdField} wire values, in rebuild order. */
	@JdbcTypeCode(SqlTypes.JSON)
	@Column(nullable = false)
	private List<String> fields;

	@Column(nullable = false)
	private LocalDate fromDate;

	@Column(nullable = false)
	private ThresholdRebuildJobStatus status = ThresholdRebuildJobStatus.QUEUED;

	/** A {@link ThresholdField} wire value while that field's ledger is rebuilding, then "tss". */
	private String phase;

	@Column(nullable = false)
	private int processedItems;

	private Integer totalItems;

	@Column(nullable = false, length = 500)
	private String errorMessage = "";

	@Column(nullable = false, updatable = false)
	private Instant createdAt = Instant.now();

	private Instant startedAt;

	private Instant completedAt;

	@Override
	protected String idPrefix() {
		return "trb";
	}

	public User getAthlete() {
		return athlete;
	}

	public void setAthlete(User athlete) {
		this.athlete = athlete;
	}

	public Activity getActivity() {
		return activity;
	}

	public void setActivity(Activity activity) {
		this.activity = activity;
	}

	public List<String> getFields() {
		return fields;
	}

	public void setFields(List<String> fields) {
		this.fields = fields;
	}

	public LocalDate getFromDate() {
		return fromDate;
	}

	public void setFromDate(LocalDate fromDate) {
		this.fromDate = fromDate;
	}

	public ThresholdRebuildJobStatus getStatus() {
		return status;
	}

	public void setStatus(ThresholdRebuildJobStatus status) {
		this.status = status;
	}

	public String getPhase() {
		return phase;
	}

	public void setPhase(String phase) {
		this.phase = phase;
	}

	public int getProcessedItems() {
		return processedItems;
	}

	public void setProcessedItems(int processedItems) {
		this.processedItems = processedItems;
	}

	public Integer getTotalItems() {
		return totalItems;
	}

	public void setTotalItems(Integer totalItems) {
		this.totalItems = totalItems;
	}

	public String getErrorMessage() {
		return errorMessage;
	}

	public void setErrorMessage(String errorMessage) {
		this.errorMessage = errorMessage;
	}

	public Instant getCreatedAt() {
		return createdAt;
	}

	public Instant getStartedAt() {
		return startedAt;
	}

	public void setStartedAt(Instant startedAt) {
		this.startedAt = startedAt;
	}

	public Instant getCompletedAt() {
		return completedAt;
	}

	public void setCompletedAt(Instant completedAt) {
		this.completedAt = completedAt;
	}
}
