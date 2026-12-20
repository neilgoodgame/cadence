package com.cadence.api.gear;

import com.cadence.api.common.id.PrefixedIdEntity;
import com.cadence.api.users.User;
import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.FetchType;
import jakarta.persistence.JoinColumn;
import jakarta.persistence.ManyToOne;
import jakarta.persistence.Table;
import java.time.LocalDate;

@Entity
@Table(name = "component")
public class Component extends PrefixedIdEntity {

	@ManyToOne(fetch = FetchType.LAZY, optional = false)
	@JoinColumn(name = "athlete_id", nullable = false)
	private User athlete;

	/** One of {@link ComponentTypes#ALL}; see that class for what a component's type drives. */
	@Column(nullable = false)
	private String type = "other";

	@Column(nullable = false)
	private String brand = "";

	@Column(nullable = false)
	private String name = "";

	@Column(nullable = false)
	private int km;

	@Column(name = "limit_km")
	private Integer limitKm;

	@Column(nullable = false)
	private String model = "";

	@Column(name = "limit_hours")
	private Double limitHours;

	@Column(name = "limit_days")
	private Integer limitDays;

	// End of life (issue #690). Non-null means the part is no longer in service; closing the
	// open installation is done together with setting this so window math stays honest.
	@Column(name = "retired_on")
	private LocalDate retiredOn;

	// Accumulated time on activities linked while fitted, centi-hours, same rounding discipline
	// as Bike.hours (#689).
	@Column(nullable = false)
	private double hours;

	// Number of activities counted into km/hours above; every bike-linked ride counts as one
	// (#689 rule inherited by components).
	@Column(nullable = false)
	private int rides;

	@Override
	protected String idPrefix() {
		return "cmp";
	}

	public User getAthlete() {
		return athlete;
	}

	public void setAthlete(User athlete) {
		this.athlete = athlete;
	}

	public String getType() {
		return type;
	}

	public void setType(String type) {
		this.type = type;
	}

	public String getBrand() {
		return brand;
	}

	public void setBrand(String brand) {
		this.brand = brand;
	}

	public String getName() {
		return name;
	}

	public void setName(String name) {
		this.name = name;
	}

	public int getKm() {
		return km;
	}

	public void setKm(int km) {
		this.km = km;
	}

	public Integer getLimitKm() {
		return limitKm;
	}

	public void setLimitKm(Integer limitKm) {
		this.limitKm = limitKm;
	}

	public String getModel() {
		return model;
	}

	public void setModel(String model) {
		this.model = model;
	}

	public Double getLimitHours() {
		return limitHours;
	}

	public void setLimitHours(Double limitHours) {
		this.limitHours = limitHours;
	}

	public Integer getLimitDays() {
		return limitDays;
	}

	public void setLimitDays(Integer limitDays) {
		this.limitDays = limitDays;
	}

	public LocalDate getRetiredOn() {
		return retiredOn;
	}

	public void setRetiredOn(LocalDate retiredOn) {
		this.retiredOn = retiredOn;
	}

	public double getHours() {
		return hours;
	}

	public void setHours(double hours) {
		this.hours = hours;
	}

	public int getRides() {
		return rides;
	}

	public void setRides(int rides) {
		this.rides = rides;
	}
}
