package com.cadence.api.gear;

import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.GeneratedValue;
import jakarta.persistence.GenerationType;
import jakarta.persistence.Id;
import jakarta.persistence.JoinColumn;
import jakarta.persistence.ManyToOne;
import jakarta.persistence.Table;
import java.time.LocalDate;

/**
 * One period during which a component was fitted to a bike (issue #690). The component's totals
 * track the activities on the bike it was on that day, so ride contributions follow the part
 * across bikes through these windows; a ride only counts into the bike (and the components
 * fitted there) it was actually on. Windows never overlap per component and there is at most
 * one open (removedOn null) window, enforced in GearService and hard-guaranteed for the open
 * case by a partial unique index (V117).
 *
 * <p>No Stripe-style id: installation windows are never addressed as API resources (the response
 * only carries bikeId/installedOn/removedOn), matching the internal-table convention.
 */
@Entity
@Table(name = "component_installation")
public class ComponentInstallation {

	@Id
	@GeneratedValue(strategy = GenerationType.IDENTITY)
	private Long id;

	@ManyToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "component_id", nullable = false)
	private Component component;

	@ManyToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "bike_id", nullable = false)
	private Bike bike;

	@Column(name = "installed_on", nullable = false)
	private LocalDate installedOn;

	/** Null = still fitted. Exclusive upper bound of the window, like the bike-change code's
	 * "date &lt; removedOn" reading of the issue rule. */
	@Column(name = "removed_on")
	private LocalDate removedOn;

	public Long getId() {
		return id;
	}

	public Component getComponent() {
		return component;
	}

	public void setComponent(Component component) {
		this.component = component;
	}

	public Bike getBike() {
		return bike;
	}

	public void setBike(Bike bike) {
		this.bike = bike;
	}

	public LocalDate getInstalledOn() {
		return installedOn;
	}

	public void setInstalledOn(LocalDate installedOn) {
		this.installedOn = installedOn;
	}

	public LocalDate getRemovedOn() {
		return removedOn;
	}

	public void setRemovedOn(LocalDate removedOn) {
		this.removedOn = removedOn;
	}
}
